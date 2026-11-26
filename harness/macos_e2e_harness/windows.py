"""Window discovery, session-lock preflight, and window_id capture.

Capture uses `screencapture -l <window_id>`: it reads the window's own
WindowServer buffer, so an occluded window is captured without region screenshots
and without raising it. The returned PNG is at the display's backing scale
(2 px per point on Retina) and includes the title bar.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import AppKit
import Quartz
from PIL import Image, ImageStat

from .errors import CaptureError, ScreenLocked, WindowMinimized, WindowNotFound

MIN_WINDOW_AREA = 80 * 60
_DRIVER_OWNER_NAMES = {"cua-driver", "cuadriver"}


@dataclass(frozen=True)
class WindowInfo:
    window_id: int
    pid: int
    title: str
    x: float
    y: float
    width: float
    height: float
    layer: int
    is_on_screen: bool
    alpha: float

    @property
    def area(self) -> float:
        return self.width * self.height

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def session_lock_status() -> dict[str, Any]:
    """Inspect whether the macOS GUI session is currently locked or at loginwindow."""
    session = Quartz.CGSessionCopyCurrentDictionary() or {}
    front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    frontmost_pid = int(front.processIdentifier()) if front is not None else -1
    frontmost_name = str(front.localizedName() or "") if front is not None else ""
    screen_locked = bool(session.get("CGSSessionScreenIsLocked", False))
    on_console = bool(session.get("kCGSSessionOnConsoleKey", True))
    return {
        "locked": screen_locked or frontmost_name == "loginwindow",
        "screen_locked": screen_locked,
        "on_console": on_console,
        "frontmost_pid": frontmost_pid,
        "frontmost_name": frontmost_name,
    }


def is_screen_locked() -> bool:
    """Return True when the macOS GUI session is locked or showing loginwindow."""
    return bool(session_lock_status()["locked"])


def ensure_session_unlocked() -> None:
    """Fail fast before running AX/capture when macOS is at the lock screen."""
    status = session_lock_status()
    if status["locked"]:
        raise ScreenLocked(
            "macOS GUI session is locked "
            f"(screen_locked={status['screen_locked']}, frontmost={status['frontmost_name']!r}); "
            "window AX trees and window buffers are hidden behind loginwindow. "
            "Unlock the Mac and keep the display awake (`caffeinate -u -t 60`) before running E2E."
        )


def list_windows(pid: int | None = None, *, include_driver_overlay: bool = False) -> list[WindowInfo]:
    raw = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID) or []
    out: list[WindowInfo] = []
    for item in raw:
        owner = item.get("kCGWindowOwnerPID")
        if pid is not None and owner != pid:
            continue
        if pid is None and not include_driver_overlay:
            owner_name = str(item.get("kCGWindowOwnerName") or "").strip().lower()
            if owner_name in _DRIVER_OWNER_NAMES:
                continue
        bounds = item.get("kCGWindowBounds") or {}
        out.append(
            WindowInfo(
                window_id=int(item.get("kCGWindowNumber", 0)),
                pid=int(owner or 0),
                title=str(item.get("kCGWindowName") or ""),
                x=float(bounds.get("X", 0)),
                y=float(bounds.get("Y", 0)),
                width=float(bounds.get("Width", 0)),
                height=float(bounds.get("Height", 0)),
                layer=int(item.get("kCGWindowLayer", 0)),
                is_on_screen=bool(item.get("kCGWindowIsOnscreen", False)),
                alpha=float(item.get("kCGWindowAlpha", 1.0)),
            )
        )
    return out


def list_app_windows(pid: int, *, on_screen_only: bool = False) -> list[WindowInfo]:
    """Return usable windows belonging to `pid` (filtering tiny/invisible helper surfaces)."""
    return [
        w
        for w in list_windows(pid)
        if w.alpha > 0.05
        and w.width >= 80
        and w.height >= 60
        and w.area >= MIN_WINDOW_AREA
        and (not on_screen_only or w.is_on_screen)
    ]


def main_window(pid: int) -> WindowInfo:
    """The app's primary surface, at any window layer.

    Menu-bar apps, NSPanel and popover surfaces have no layer-0 window; layer 1000
    (screenSaver level) is legitimate. Prefer on-screen candidates, then titled,
    then the largest area, so a stray offscreen helper window never wins.
    """
    candidates = list_app_windows(pid)
    on_screen = [w for w in candidates if w.is_on_screen]
    pool = on_screen or candidates
    if not pool:
        raise WindowNotFound(
            f"pid {pid} has no capturable window yet. A SwiftUI WindowGroup launched with "
            "`open -g` does not create its window until activation; in --e2e-testing mode "
            "present the window yourself with orderBack(nil) (layer 0) or "
            "orderFrontRegardless() (floating panel)."
        )
    titled = [w for w in pool if w.title]
    pool = titled or pool
    return max(pool, key=lambda w: w.area)


def find_window(
    pid: int,
    *,
    title: str | None = None,
    title_contains: str | None = None,
    layer: int | None = None,
    timeout: float = 0.0,
) -> WindowInfo:
    """Find a window owned by `pid` matching title/layer criteria, polling up to `timeout`."""
    deadline = time.time() + max(0.0, timeout)
    last_windows: list[WindowInfo] = []
    while True:
        last_windows = list_app_windows(pid)
        matches = []
        for w in last_windows:
            if layer is not None and w.layer != layer:
                continue
            if title is not None and w.title != title:
                continue
            if title_contains is not None and title_contains.lower() not in w.title.lower():
                continue
            matches.append(w)
        if matches:
            on_screen = [w for w in matches if w.is_on_screen]
            pool = on_screen or matches
            return max(pool, key=lambda w: w.area)
        if time.time() >= deadline:
            break
        time.sleep(0.1)
    available = [(w.window_id, w.title, w.layer, w.is_on_screen) for w in last_windows]
    raise WindowNotFound(
        f"pid {pid} had no window matching title={title!r} title_contains={title_contains!r} "
        f"layer={layer!r}; available={available}"
    )


def floating_window(pid: int, layer: int | None = None) -> WindowInfo:
    """Largest on-screen window at a non-zero layer (panels, menu-bar surfaces)."""
    candidates = [
        w
        for w in list_app_windows(pid, on_screen_only=True)
        if w.layer != 0 and (layer is None or w.layer == layer)
    ]
    if not candidates:
        wanted = f"layer {layer}" if layer is not None else "a non-zero layer"
        raise WindowNotFound(f"pid {pid} has no on-screen window at {wanted}")
    return max(candidates, key=lambda w: w.area)


def window_by_id(window_id: int) -> WindowInfo:
    for window in list_windows(include_driver_overlay=True):
        if window.window_id == window_id:
            return window
    raise WindowNotFound(f"window_id {window_id} is not known to WindowServer")


def find_screencapture() -> str | None:
    """Resolve macOS `screencapture`, falling back to /usr/sbin when PATH omits it."""
    import os
    import shutil

    found = shutil.which("screencapture")
    if found:
        return found
    fallback = Path("/usr/sbin/screencapture")
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    return None


def capture_window(window_id: int, out_path: str | Path, timeout: float = 20.0) -> Image.Image:
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    binary = find_screencapture()
    if not binary:
        raise CaptureError("screencapture binary not found on PATH or at /usr/sbin/screencapture")
    try:
        proc = subprocess.run(
            [binary, "-x", "-o", "-l", str(window_id), str(path)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise CaptureError("screencapture timed out; the display may be locked or asleep") from exc
    if proc.returncode != 0 or not path.exists() or path.stat().st_size < 1000:
        detail = (proc.stderr or "").strip() or "empty file"
        raise CaptureError(
            f"screencapture failed for window {window_id}: {detail}. Check Screen Recording "
            "permission for this terminal and that the window is not minimized."
        )
    image = Image.open(path)
    image.load()
    mean = ImageStat.Stat(image.convert("RGB")).mean
    if max(mean) - min(mean) < 0.5 and max(mean) < 3:
        raise CaptureError(
            f"window {window_id} captured as a black frame; the window is minimized, on another "
            "Space, or the display is asleep."
        )
    return image


def occlusion_ratio(window_id: int) -> float:
    """Fraction of the window's area covered by layer-0 windows in front of it.

    1.0 means "fully occluded, still capturable": proof that a passing pixel
    test read the window's own buffer instead of a composited desktop.
    """
    windows = list_windows(include_driver_overlay=False)
    target = next((w for w in windows if w.window_id == window_id), None)
    if target is None or target.area <= 0:
        raise WindowNotFound(f"window_id {window_id} is not known to WindowServer")
    covered = 0.0
    tx2, ty2 = target.x + target.width, target.y + target.height
    for window in windows:  # front to back
        if window.window_id == window_id:
            break
        if window.layer != 0 or window.alpha <= 0.05:
            continue
        x1, y1 = max(target.x, window.x), max(target.y, window.y)
        x2, y2 = min(tx2, window.x + window.width), min(ty2, window.y + window.height)
        if x2 > x1 and y2 > y1:
            covered += (x2 - x1) * (y2 - y1)
    return min(covered / target.area, 1.0)


def ensure_drawable(window: WindowInfo) -> None:
    if not window.is_on_screen:
        raise WindowMinimized(
            f"window {window.window_id} ({window.title!r}) is minimized or on another Space, so it "
            "has no fresh backing store. Keep test windows non-minimized on the current Space; the "
            "harness never restores or raises a window for you."
        )


def display_scale(image: Image.Image, window: WindowInfo) -> tuple[float, float]:
    if window.width <= 0 or window.height <= 0:
        raise CaptureError(f"window {window.window_id} has no measurable bounds")
    return image.width / window.width, image.height / window.height
