"""Build, background-launch, size and stop the app under test.

Launch contract: `open -g -n -a <bundle> --args --e2e-testing ...`
  - -g  never brings the app to the foreground (the owner keeps typing)
  - -n  a fresh instance per test run, so two agents never share a window
The harness then proves that neither the cursor nor the frontmost app changed.
"""

from __future__ import annotations

import fcntl
import os
import plistlib
import re
import shutil
import signal
import subprocess
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path

import AppKit

from .cua import CuaDriver
from .errors import E2EError, FocusViolation, WindowNotFound
from .guard import FocusGuard, FocusSample, sample_focus
from .windows import (
    WindowInfo,
    capture_window,
    ensure_drawable,
    ensure_session_unlocked,
    find_window,
    list_app_windows,
    main_window,
    window_by_id,
)


@dataclass
class LaunchResult:
    pid: int
    bundle_id: str
    app_path: Path
    window: WindowInfo
    launch_args: list[str]
    focus_before: FocusSample
    focus_after: FocusSample

    def as_dict(self) -> dict[str, object]:
        return {
            "pid": self.pid,
            "bundle_id": self.bundle_id,
            "app_path": str(self.app_path),
            "launch_args": self.launch_args,
            "window": self.window.as_dict(),
            "focus_before": self.focus_before.as_dict(),
            "focus_after": self.focus_after.as_dict(),
        }


def bundle_id_of(app_path: Path) -> str:
    info = app_path / "Contents" / "Info.plist"
    if not info.exists():
        raise E2EError(f"{app_path} is not an app bundle (no Contents/Info.plist)")
    with info.open("rb") as handle:
        return str(plistlib.load(handle).get("CFBundleIdentifier", ""))


def discover_app(project_root: Path, configuration: str = "Debug") -> Path:
    """Find a built .app without guessing: swift build path first, then xcodebuild settings."""
    root = project_root.resolve()
    direct = sorted(root.glob("*.app"))
    if direct:
        return direct[0]

    swift = shutil.which("swift")
    if swift and (root / "Package.swift").exists():
        proc = subprocess.run(
            [swift, "build", "-c", "debug" if configuration.lower() == "debug" else "release", "--show-bin-path"],
            cwd=root,
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            bin_dir = Path(proc.stdout.strip())
            for candidate in sorted(bin_dir.glob("*.app")) + sorted(bin_dir.parent.glob("*.app")):
                return candidate

    xcodebuild = shutil.which("xcodebuild")
    if xcodebuild and list(root.glob("*.xcodeproj")) + list(root.glob("*.xcworkspace")):
        proc = subprocess.run(
            [xcodebuild, "-configuration", configuration, "-showBuildSettings", "-json"],
            cwd=root,
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            import json

            settings = json.loads(proc.stdout)
            for entry in settings:
                values = entry.get("buildSettings", {})
                built = values.get("BUILT_PRODUCTS_DIR")
                product = values.get("FULL_PRODUCT_NAME")
                if built and product and product.endswith(".app"):
                    candidate = Path(built) / product
                    if candidate.exists():
                        return candidate
    installed = _installed_app(root)
    if installed is not None:
        return installed
    raise E2EError(
        f"no built .app found for {root} and no installed app named {root.name}; "
        "set \"build\": true in Tests/E2E/e2e.json, pass app_path explicitly, or build the project first"
    )


def _installed_app(project_root: Path) -> Path | None:
    """Last resort: an installed bundle with the project's product name."""
    names = {project_root.name}
    generator = project_root / "project.yml"
    if generator.exists():
        match = re.search(r"^name:\s*(\S+)", generator.read_text(), re.MULTILINE)
        if match:
            names.add(match.group(1))
    for base in (Path("/Applications"), Path.home() / "Applications"):
        for name in names:
            candidate = base / f"{name}.app"
            if candidate.exists():
                return candidate
    return None


@dataclass
class AppLifecycle:
    app_path: Path | None = None
    project_root: Path = Path.cwd()
    bundle_id: str | None = None
    window_size: tuple[float, float] = (720.0, 480.0)
    launch_args: list[str] = field(default_factory=list)
    window_id: int | None = None
    window_timeout: float = 20.0
    settle: float = 1.2
    session: str = field(default_factory=lambda: f"macos-e2e-{int(time.time())}")
    _pid: int | None = None
    _window: WindowInfo | None = None
    _result: LaunchResult | None = None
    launched_pids: list[int] = field(default_factory=list)
    relaunch_count: int = 0
    launch_started_at: str | None = None

    # --- build -----------------------------------------------------------
    def build(self, configuration: str = "Debug") -> Path:
        root = self.project_root.resolve()
        xcodeproj = list(root.glob("*.xcodeproj")) + list(root.glob("*.xcworkspace"))
        if xcodeproj:
            generator = root / "project.yml"
            if generator.exists() and shutil.which("xcodegen"):
                subprocess.run(["xcodegen", "generate"], cwd=root, check=True)
            scheme = None
            if generator.exists():
                match = re.search(r"^name:\s*(\S+)", generator.read_text(), re.MULTILINE)
                scheme = match.group(1) if match else None
            scheme = scheme or xcodeproj[0].stem
            cmd = [
                "xcodebuild", "-scheme", scheme,
                "-configuration", configuration,
                "-derivedDataPath", str(root / ".build" / "e2e-derived"),
            ]
            proc = subprocess.run(cmd + ["build"], cwd=root, capture_output=True, text=True)
            if proc.returncode != 0:
                raise E2EError(f"xcodebuild failed:\n{proc.stdout[-4000:]}\n{proc.stderr[-2000:]}")
        elif (root / "Package.swift").exists():
            proc = subprocess.run(["swift", "build", "-c", configuration.lower()], cwd=root, capture_output=True, text=True)
            if proc.returncode != 0:
                raise E2EError(f"swift build failed:\n{proc.stdout[-4000:]}\n{proc.stderr[-2000:]}")
        self.app_path = discover_app(root, configuration)
        return self.app_path

    # --- launch ----------------------------------------------------------
    @property
    def pid(self) -> int:
        if self._pid is None:
            raise E2EError("app is not running; call launch() first")
        return self._pid

    @property
    def window(self) -> WindowInfo:
        if self._window is None:
            raise E2EError("no window bound; call launch() first")
        return self._window

    def attach(
        self,
        pid: int | None = None,
        *,
        app: str | None = None,
        window_id: int | None = None,
        require_unlocked: bool = True,
    ) -> WindowInfo:
        """Bind an already-running instance by pid, bundle ID, or app name."""
        if require_unlocked:
            ensure_session_unlocked()
        if pid is None:
            if not app:
                raise E2EError("attach() requires pid or app name/bundle_id")
            needle = app.lower()
            matches = [
                running
                for running in AppKit.NSWorkspace.sharedWorkspace().runningApplications()
                if (running.bundleIdentifier() or "").lower() == needle
                or (running.localizedName() or "").lower() == needle
            ]
            if not matches:
                raise E2EError(f"no running app matching {app!r}")
            pid = int(matches[0].processIdentifier())
        self._pid = int(pid)
        if window_id is not None:
            target = window_by_id(int(window_id))
            if target.pid != self._pid:
                raise E2EError(f"window_id {window_id} belongs to pid {target.pid}, not {self._pid}")
            self._window = target
        else:
            self._window = main_window(self._pid)
        self.window_id = self._window.window_id
        return self._window

    def windows(self) -> list[WindowInfo]:
        return list_app_windows(self.pid)

    def select_window(
        self,
        *,
        title: str | None = None,
        title_contains: str | None = None,
        window_id: int | None = None,
        timeout: float = 5.0,
    ) -> WindowInfo:
        """Bind a different window owned by this app (e.g., Settings or a secondary sheet)."""
        if window_id is not None:
            win = window_by_id(int(window_id))
            if win.pid != self.pid:
                raise E2EError(f"window_id {window_id} belongs to pid {win.pid}, not {self.pid}")
        else:
            win = find_window(
                self.pid,
                title=title,
                title_contains=title_contains,
                timeout=timeout,
            )
        self._window = win
        self.window_id = win.window_id
        return win

    def reset_window(self) -> WindowInfo:
        """Re-bind the app's primary window."""
        self._window = main_window(self.pid)
        self.window_id = self._window.window_id
        return self._window

    def stabilize(self, timeout: float = 6.0, agreement: int = 3) -> WindowInfo:
        """Wait until WindowServer reports the same bounds repeatedly.

        A freshly launched window can settle 2-4 pt late; capturing a baseline
        mid-animation then fails every later diff on a 4 px size mismatch.
        """
        deadline = time.time() + timeout
        window = self.refresh_window()
        stable = 0
        while stable < agreement and time.time() < deadline:
            time.sleep(0.15)
            current = self.refresh_window()
            same = (round(current.width), round(current.height), round(current.x), round(current.y)) == (
                round(window.width), round(window.height), round(window.x), round(window.y)
            )
            stable = stable + 1 if same else 0
            window = current
        self._window = window
        return window

    def launch(self) -> LaunchResult:
        ensure_session_unlocked()
        if self.app_path is None:
            self.app_path = discover_app(self.project_root)
        app_path = Path(self.app_path).resolve()
        if not app_path.exists():
            raise E2EError(f"{app_path} does not exist; build the app first")
        bundle_id = self.bundle_id or bundle_id_of(app_path)
        self._acquire_lock(bundle_id)
        if self.launch_started_at is None:
            self.launch_started_at = time.strftime("%Y-%m-%d %H:%M:%S")
        args = list(self.launch_args)
        if "--e2e-testing" not in args:
            args.insert(0, "--e2e-testing")

        before = sample_focus()
        existing = {
            int(app.processIdentifier())
            for app in AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id)
        }
        proc = subprocess.run(
            ["open", "-g", "-n", "-a", str(app_path), "--args", *args],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            self._release_lock()
            raise E2EError(f"open -g failed: {(proc.stderr or proc.stdout).strip()}")
        try:
            pid = self._wait_pid(bundle_id, exclude=existing)
        except Exception:
            self._release_lock()
            raise
        self._pid = pid
        try:
            window = self._wait_window(pid)
        except Exception:
            self.stop()
            raise
        after = sample_focus()
        # The owner may switch apps while a background launch is settling; that is
        # their activity, not ours. The violation is the app under test becoming
        # frontmost or active.
        if after.frontmost_pid == pid or self._is_active(pid):
            self.stop()
            raise FocusViolation(
                "launching the app made it frontmost. Launch with `open -g` and present the window "
                "with orderBack(nil)/orderFrontRegardless() without activation."
            )

        self._pid = pid
        if pid not in self.launched_pids:
            self.launched_pids.append(pid)
        self._window = window
        self.window_id = window.window_id
        time.sleep(min(self.settle, 5.0))
        self.window_id = window.window_id
        self._window = self.stabilize()
        self._wait_ax_ready(pid, window.window_id)
        self._result = LaunchResult(
            pid=pid,
            bundle_id=bundle_id,
            app_path=app_path,
            window=self._window,
            launch_args=args,
            focus_before=before,
            focus_after=sample_focus(),
        )
        return self._result

    def relaunch(
        self,
        *,
        extra_args: list[str] | None = None,
        settle: float | None = None,
    ) -> LaunchResult:
        """Stop the running process cleanly and cold-launch a fresh instance for persistence checks."""
        old_pid = self._pid
        self.stop()
        saved_args = list(self.launch_args)
        saved_settle = self.settle
        try:
            if extra_args:
                self.launch_args = saved_args + list(extra_args)
            if settle is not None:
                self.settle = settle
            result = self.launch()
        finally:
            self.launch_args = saved_args
            self.settle = saved_settle
        if old_pid is not None and result.pid == old_pid:
            raise E2EError(f"relaunch bound the same pid {old_pid}; cold restart did not occur")
        self.relaunch_count += 1
        return result

    def _wait_ax_ready(self, pid: int, window_id: int, timeout: float = 8.0) -> bool:
        """Wait until the window exposes an AX tree, not just a WindowServer surface."""
        from .ax import AXApp

        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if list(AXApp(pid, window_id).walk()):
                    return True
            except Exception:  # noqa: BLE001 - not ready yet
                pass
            time.sleep(0.15)
        warnings.warn(
            f"pid {pid} window {window_id} exposed no AX elements after {timeout:.0f}s; "
            "the app may still be launching or its accessibility tree may be disabled",
            stacklevel=2,
        )
        return False

    def _wait_pid(self, bundle_id: str, timeout: float = 20.0, exclude: set[int] | None = None) -> int:
        """Return the pid that appeared because of this launch, never a pre-existing one."""
        deadline = time.time() + timeout
        exclude = exclude or set()
        while time.time() < deadline:
            matches = [
                app
                for app in AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id)
                if int(app.processIdentifier()) not in exclude
            ]
            if matches:
                newest = max(matches, key=lambda a: float(a.processIdentifier()))
                if newest.isFinishedLaunching():
                    return int(newest.processIdentifier())
            time.sleep(0.1)
        raise E2EError(
            f"{bundle_id} did not start a new instance within {timeout:.0f}s "
            f"(pre-existing pids {sorted(exclude)} were ignored)"
        )

    def _wait_window(self, pid: int, timeout: float | None = None) -> WindowInfo:
        deadline = time.time() + (timeout or self.window_timeout)
        last_error: Exception | None = None
        while time.time() < deadline:
            try:
                return main_window(pid)
            except WindowNotFound as exc:
                last_error = exc
                time.sleep(0.1)
        raise last_error or WindowNotFound(f"pid {pid} produced no window")

    # --- geometry --------------------------------------------------------
    def refresh_window(self) -> WindowInfo:
        if self.window_id is not None:
            self._window = window_by_id(self.window_id)
        else:
            self._window = main_window(self.pid)
            self.window_id = self._window.window_id
        return self._window

    def set_window_frame(
        self,
        width: float,
        height: float,
        x: float | None = None,
        y: float | None = None,
        cua: CuaDriver | None = None,
    ) -> WindowInfo:
        """Set WindowServer bounds in desktop points (title bar included)."""
        current = self.refresh_window()
        driver = cua or CuaDriver(session=self.session)
        driver.ensure_daemon()
        with FocusGuard("set_window_frame"):
            driver.call(
                "set_window_frame",
                pid=self.pid,
                window_id=current.window_id,
                x=float(current.x if x is None else x),
                y=float(current.y if y is None else y),
                width=float(width),
                height=float(height),
            )
        time.sleep(0.2)
        updated = self.refresh_window()
        if abs(updated.width - width) > 2 or abs(updated.height - height) > 2:
            raise E2EError(
                f"window frame readback disagreed: asked {width}x{height}, got "
                f"{updated.width}x{updated.height}"
            )
        return updated

    # --- capture / stop --------------------------------------------------
    def capture(self, out_path: str | Path):
        window = self.refresh_window()
        ensure_drawable(window)
        image = capture_window(window.window_id, out_path)
        return image, window

    def _acquire_lock(self, bundle_id: str) -> None:
        """One suite per app at a time: concurrent runs share windows and preferences."""
        if getattr(self, "_lock", None) is not None:
            return
        lock_dir = Path.home() / "Library" / "Caches" / "macos-e2e"
        lock_dir.mkdir(parents=True, exist_ok=True)
        path = lock_dir / f"{bundle_id}.lock"
        handle = open(path, "a+")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.seek(0)
            holder = handle.read().strip() or "unknown"
            handle.close()
            raise E2EError(
                f"another macos-e2e run holds {bundle_id} ({holder}, lock {path}). "
                "Two suites would share the app's windows, defaults and data root; "
                "wait for the other run to finish."
            )
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid {os.getpid()} started {time.strftime('%H:%M:%S')}\n")
        handle.flush()
        self._lock = handle

    def _release_lock(self) -> None:
        handle = getattr(self, "_lock", None)
        if handle is None:
            return
        self._lock = None
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()

    def stop(self, timeout: float = 8.0) -> None:
        if self._pid is None:
            self._release_lock()
            return
        pid = self._pid
        self._pid = None
        self._window = None
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            self._release_lock()
            return
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                self._release_lock()
                return
            time.sleep(0.1)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            self._release_lock()
            return
        self._release_lock()

    @staticmethod
    def _is_active(pid: int) -> bool:
        app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        return bool(app.isActive()) if app is not None else False

    def __enter__(self) -> "AppLifecycle":
        self.launch()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.stop()
        return False
