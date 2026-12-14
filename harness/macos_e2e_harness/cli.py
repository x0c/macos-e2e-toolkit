"""`macos-e2e` command line: doctor, bootstrap, windows, capture, do, run."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import ApplicationServices as AS
import Quartz

from .app_lifecycle import AppLifecycle
from .audit import audit_aggregate, audit_call
from .cua import CuaDriver, find_binary
from .errors import CaptureError
from .receipt import verify_receipt
from .scaffold import scaffold_e2e
from .windows import capture_window, find_screencapture, is_screen_locked, list_windows, main_window, window_by_id

PACKAGE_DIR = Path(__file__).resolve().parent


def _ok(flag: bool) -> str:
    return "ok  " if flag else "FAIL"


def doctor(args: argparse.Namespace) -> int:
    checks: list[tuple[str, bool, str]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))

    add("macOS", platform.system() == "Darwin", f"macOS {platform.mac_ver()[0]} ({platform.machine()})")
    binary = find_binary()
    version = ""
    if binary:
        proc = subprocess.run([binary, "--version"], capture_output=True, text=True)
        version = (proc.stdout or proc.stderr).strip().splitlines()[0] if (proc.stdout or proc.stderr) else ""
    add("cua-driver installed", bool(binary), version or "install: https://cua.ai/docs/cua-driver/quickstart")
    driver = CuaDriver()
    if binary and not args.no_start:
        try:
            driver.ensure_daemon()
        except Exception as exc:  # noqa: BLE001
            add("cua-driver daemon", False, str(exc))
            add("cua-driver socket", False, str(exc))
        else:
            add("cua-driver daemon", True, driver.status().splitlines()[0])
            add("cua-driver socket", driver.socket_healthy(), str(driver.socket_path()))
    elif binary:
        healthy = driver.socket_healthy()
        add("cua-driver daemon", healthy, driver.status().splitlines()[0] if healthy else "not running")
        add("cua-driver socket", healthy, str(driver.socket_path()))
    perms = driver.permissions() if binary else {"raw": ""}
    perms_detail = (
        f"accessibility={perms.get('accessibility')} screen_recording={perms.get('screen_recording')}"
        if "accessibility" in perms
        else str(perms.get("raw", ""))[:120]
    )
    add("accessibility (driver)", bool(perms.get("accessibility")), perms_detail)
    add("driver capture consent", True, "informational: window pixels come from screencapture, not the driver")
    add("accessibility (this process)", AS.AXIsProcessTrusted(), "needed for AX identifiers and text values")
    add("screen recording (this process)", bool(Quartz.CGPreflightScreenCaptureAccess()), "")
    sc_bin = find_screencapture()
    add("screencapture", bool(sc_bin), sc_bin or "missing /usr/sbin/screencapture")

    displays = Quartz.CGGetActiveDisplayList(16, None, None)
    awake = [not bool(Quartz.CGDisplayIsAsleep(d)) for d in (displays[1] or [])]
    add("display awake", any(awake), f"{sum(awake)}/{len(awake)} active displays awake")
    locked = is_screen_locked()
    add("screen unlocked", not locked, "unlocked" if not locked else "session is locked / loginwindow")
    add("harness package", (PACKAGE_DIR / "__init__.py").exists(), str(PACKAGE_DIR))
    add("pytest available", True, sys.executable)

    if args.json:
        print(json.dumps([{"check": n, "ok": o, "detail": d} for n, o, d in checks], indent=2))
    else:
        for name, ok, detail in checks:
            print(f"[{_ok(ok)}] {name:<32} {detail}")
        failed_names = {name for name, ok, _ in checks if not ok}
        print()
        if failed_names:
            print("Failures to fix:")
            hints: list[str] = []
            if failed_names & {"cua-driver installed", "cua-driver daemon", "cua-driver socket", "accessibility (driver)"}:
                hints.append("cua-driver / driver permissions: install from https://cua.ai/docs/cua-driver/quickstart and run `cua-driver permissions grant` once.")
            if failed_names & {"accessibility (this process)", "screen recording (this process)"}:
                hints.append("This terminal: System Settings > Privacy & Security > Accessibility and Screen Recording, enable the app hosting the agent.")
            if "screencapture" in failed_names:
                hints.append("screencapture: ensure /usr/sbin/screencapture is present and executable.")
            if failed_names & {"display awake", "screen unlocked"}:
                hints.append("Display / lock state: keep a display awake and unlock the macOS session (AX trees and background input are refused while locked).")
            for idx, hint in enumerate(hints, 1):
                print(f"  {idx}. {hint}")
        else:
            print("Harness ready. Next: macos-e2e run <project>   (scaffolds Tests/E2E if missing, then runs it)")
    return 0 if all(ok for _, ok, _ in checks) else 1


def cmd_bootstrap(args: argparse.Namespace) -> int:
    return scaffold_e2e(Path(args.path), force=args.force)


def _resolve_target(args: argparse.Namespace) -> tuple[int | None, int | None]:
    pid = args.pid
    if args.app and pid is None:
        import AppKit

        needle = args.app.lower()
        matches = [
            a
            for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications()
            if (a.localizedName() or "").lower() == needle or (a.bundleIdentifier() or "").lower() == needle
        ]
        if not matches:
            raise SystemExit(f"no running app named {args.app!r}")
        pid = int(matches[0].processIdentifier())
    return pid, args.window_id


def cmd_windows(args: argparse.Namespace) -> int:
    pid, _ = _resolve_target(args)
    windows = list_windows(pid)
    payload = [w.as_dict() for w in windows]
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        for w in windows:
            on = "on " if w.is_on_screen else "off"
            print(f"{w.window_id:>8} {on} layer={w.layer:<3} {w.width:>6.0f}x{w.height:<6.0f} "
                  f"@({w.x:.0f},{w.y:.0f}) pid={w.pid} {w.title or '(untitled)'}")
    return 0


def cmd_capture(args: argparse.Namespace) -> int:
    pid, window_id = _resolve_target(args)
    if window_id is None:
        if pid is None:
            raise SystemExit("pass --app, --pid or --window-id")
        window_id = main_window(pid).window_id
    out = Path(args.out or Path.cwd() / "capture.png")
    image = capture_window(window_id, out)
    window = window_by_id(window_id)
    print(json.dumps({
        "window_id": window_id,
        "pid": window.pid,
        "path": str(out),
        "pixels": [image.width, image.height],
        "points": [window.width, window.height],
        "scale": [image.width / window.width, image.height / window.height],
        "title": window.title,
    }, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """One command: scaffold if needed, then run the deterministic suite."""
    root = Path(args.path).resolve()
    if not (root / "Tests" / "E2E").exists() and (root / "app-macos" / "Tests" / "E2E").exists():
        print(f"macos-e2e: using {root / 'app-macos'} (Tests/E2E lives there)")
        root = root / "app-macos"
    e2e = root / "Tests" / "E2E"
    if not (e2e / "conftest.py").exists():
        done = scaffold_e2e(root, force=False)
        if done != 0:
            return done
    env = dict(os.environ)
    env.setdefault("E2E_PROJECT_ROOT", str(root))
    return subprocess.run(
        [sys.executable, "-m", "pytest", str(e2e), "-p", "no:cacheprovider", *args.pytest_args],
        cwd=str(root),
        env=env,
    ).returncode


def cmd_do(args: argparse.Namespace) -> int:
    """One background action against a running (or freshly launched) app."""
    import time

    import AppKit

    from .app_lifecycle import AppLifecycle
    from .safe_driver import SafeDriver
    from .windows import occlusion_ratio

    pid = args.pid
    bundle_id = args.app if args.app and "." in args.app else None
    if pid is None and args.app:
        needle = args.app.lower()
        for running in AppKit.NSWorkspace.sharedWorkspace().runningApplications():
            if (running.bundleIdentifier() or "").lower() == needle or (running.localizedName() or "").lower() == needle:
                pid = int(running.processIdentifier())
                bundle_id = running.bundleIdentifier()
                break

    lifecycle = AppLifecycle(bundle_id=bundle_id, app_path=args.app_path or None)
    launched = pid is None
    if launched:
        lifecycle.launch()
    else:
        lifecycle.attach(pid, window_id=args.window_id)
    if args.window_title:
        lifecycle.select_window(title_contains=args.window_title)

    driver = SafeDriver(lifecycle, session=f"macos-e2e-do-{int(time.time())}")
    out: dict[str, object] = {
        "pid": lifecycle.pid,
        "window_id": lifecycle.window_id,
        "window": lifecycle.window.as_dict(),
    }
    exit_code = 0
    try:
        if args.identifier or args.press:
            hit = driver.press(args.identifier, role=args.role, label=args.press)
            out["pressed"] = {
                "route": hit.route,
                "role": hit.hit.role,
                "identifier": hit.hit.identifier,
                "label": hit.hit.label,
            }
        if args.hotkey:
            parts = [p.strip() for p in args.hotkey.replace(",", "+").split("+") if p.strip()]
            out["hotkey"] = driver.hotkey(parts)
        if args.key:
            out["key"] = driver.press_key(args.key)
        if args.menu:
            menu_parts = [p.strip() for p in args.menu.split(">") if p.strip()]
            out["menu"] = driver.invoke_menu(menu_parts)
        if args.text:
            out["texts"] = driver.text()
        if args.labels:
            out["labels"] = driver.labels()
        if args.shot:
            try:
                image, _ = lifecycle.capture(args.shot)
                out["shot"] = {
                    "path": str(Path(args.shot).resolve()),
                    "pixels": list(image.size),
                    "occlusion": round(occlusion_ratio(lifecycle.window_id), 3),
                }
            except CaptureError as exc:
                out["shot_error"] = str(exc)
                exit_code = 1
        out["guarded_calls"] = len(driver.guard_evidence)
    finally:
        if launched:
            lifecycle.stop()
    print(json.dumps(out, indent=2, default=str))
    return exit_code


def cmd_verify_receipt(args: argparse.Namespace) -> int:
    """Verify that a built/installed .app matches a passing guarded E2E receipt."""
    manifest = Path(args.manifest) if args.manifest else Path(args.project).resolve() / "Tests" / "E2E" / "artifacts" / "latest" / "manifest.json"
    ok, report = verify_receipt(
        app_path=Path(args.app),
        manifest_path=manifest,
        require_relaunch=args.require_relaunch,
        require_signed=args.require_signed,
        max_oslog_issues=args.max_oslog_issues,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for item in report["checks"]:
            print(f"[{_ok(item['ok'])}] {item['check']:<28} {item['detail']}")
        if not ok:
            print(f"Receipt verification FAILED for {args.app} against {manifest}", file=sys.stderr)
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="macos-e2e", description="Local macOS Swift E2E harness")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser("doctor", help="probe permissions, driver, capture and displays")
    p_doctor.add_argument("--json", action="store_true")
    p_doctor.add_argument("--no-start", action="store_true", help="do not start the cua-driver daemon")
    p_doctor.add_argument("--start", action="store_true", help="start the cua-driver daemon (default)")
    p_doctor.set_defaults(func=doctor)

    p_boot = sub.add_parser("bootstrap", help="create Tests/E2E in a project")
    p_boot.add_argument("path", nargs="?", default=".")
    p_boot.add_argument("--force", action="store_true")
    p_boot.set_defaults(func=cmd_bootstrap)

    p_windows = sub.add_parser("windows", help="list windows for an app or pid")
    p_windows.add_argument("--app")
    p_windows.add_argument("--pid", type=int)
    p_windows.add_argument("--window-id", type=int)
    p_windows.add_argument("--json", action="store_true")
    p_windows.set_defaults(func=cmd_windows)

    p_capture = sub.add_parser("capture", help="capture one window by window_id")
    p_capture.add_argument("--app")
    p_capture.add_argument("--pid", type=int)
    p_capture.add_argument("--window-id", type=int)
    p_capture.add_argument("-o", "--out")
    p_capture.set_defaults(func=cmd_capture)

    p_do = sub.add_parser("do", help="one background action: press, hotkey, menu, read text, capture")
    p_do.add_argument("--app", help="bundle id or running app name")
    p_do.add_argument("--app-path", help="launch this .app when no instance is running")
    p_do.add_argument("--pid", type=int)
    p_do.add_argument("--window-id", type=int)
    p_do.add_argument("--window-title", help="select window whose title contains this text")
    p_do.add_argument("--press", help="match a label and AXPress it")
    p_do.add_argument("--identifier", help="match an accessibilityIdentifier and AXPress it")
    p_do.add_argument("--role", default="AXButton", help="role filter for --press (default AXButton)")
    p_do.add_argument("--hotkey", help="background hotkey, e.g. cmd+f")
    p_do.add_argument("--key", help="background single key, e.g. escape")
    p_do.add_argument("--menu", help="background menu path, e.g. View>Zoom In")
    p_do.add_argument("--text", action="store_true", help="print the window's AX text")
    p_do.add_argument("--labels", action="store_true", help="print the window's AX labels")
    p_do.add_argument("--shot", help="capture the window to this path")
    p_do.set_defaults(func=cmd_do)

    p_run = sub.add_parser("run", help="scaffold if needed, then run Tests/E2E (one command)")
    p_run.add_argument("path", nargs="?", default=".")
    p_run.add_argument("pytest_args", nargs=argparse.REMAINDER)
    p_run.set_defaults(func=cmd_run)

    p_audit_call = sub.add_parser("audit-call", help="timed cua-driver wrapper that logs to metrics.tsv")
    p_audit_call.add_argument("tool", help="cua-driver tool name, e.g. get_window_state")
    p_audit_call.add_argument("payload", help="JSON payload string")
    p_audit_call.add_argument("--log", type=Path, help="path to metrics.tsv (default: $CUA_AUDIT_LOG or ./metrics.tsv)")
    p_audit_call.add_argument("--session", help="session label (default: $CUA_AUDIT_SESSION or audit)")
    p_audit_call.set_defaults(func=lambda a: audit_call(a.tool, a.payload, log_path=a.log, session=a.session))

    p_audit_agg = sub.add_parser("audit-aggregate", help="aggregate <root>/*/metrics.tsv audit runs")
    p_audit_agg.add_argument("root", nargs="?", default=".", help="audit root directory")
    p_audit_agg.set_defaults(func=lambda a: audit_aggregate(Path(a.root)))

    p_verify = sub.add_parser("verify-receipt", help="verify a .app binary matches a passing guarded E2E manifest")
    p_verify.add_argument("--app", required=True, help="path to the built or installed .app bundle")
    p_verify.add_argument("--manifest", help="path to manifest.json (default: <project>/Tests/E2E/artifacts/latest/manifest.json)")
    p_verify.add_argument("--project", default=".", help="project root when --manifest is omitted")
    p_verify.add_argument("--require-relaunch", action="store_true", help="require at least one cold app.relaunch() in the run")
    p_verify.add_argument("--require-signed", action="store_true", help="require Developer ID or Apple Distribution signature")
    p_verify.add_argument("--max-oslog-issues", type=int, default=None, help="fail if captured OSLog fault/security issue count exceeds this limit")
    p_verify.add_argument("--json", action="store_true")
    p_verify.set_defaults(func=cmd_verify_receipt)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
