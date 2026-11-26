"""Unit tests for macos_e2e_harness policy, error classification, daemon healing, and window matching."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

HARNESS_DIR = Path(__file__).resolve().parent.parent / "harness"
if str(HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(HARNESS_DIR))

from macos_e2e_harness import (  # noqa: E402
    ActionRefused,
    AXApp,
    CaptureError,
    CuaError,
    ElementNotFound,
    OffSpaceError,
    ScreenLocked,
    WindowInfo,
)
from macos_e2e_harness.cua import CuaDriver, assert_tool_allowed  # noqa: E402
from macos_e2e_harness.pytest_support import _executable_sha256, pytest_report_header  # noqa: E402


def test_forbidden_tools_and_modes_blocked():
    for tool in ("move_cursor", "bring_to_front", "drag", "right_drag", "get_desktop_state", "run_script", "right_click", "clipboard_write", "set_config"):
        with pytest.raises(ActionRefused) as exc:
            assert_tool_allowed(tool, {})
        assert "invoke_menu" not in str(exc.value) or tool == "move_cursor" or "background" in str(exc.value)
    with pytest.raises(ActionRefused):
        assert_tool_allowed("click", {"delivery_mode": "foreground"})
    with pytest.raises(ActionRefused):
        assert_tool_allowed("click", {"scope": "desktop"})
    with pytest.raises(ActionRefused):
        assert_tool_allowed("click", {"target": {"kind": "desktop", "display_id": "primary"}})
    with pytest.raises(ActionRefused):
        assert_tool_allowed("run_steps", {"foreground_fallback": True, "steps": [{"tool": "click", "args": {}}]})


def test_dangerous_hotkeys_and_press_key_blocked():
    for bad in (["cmd", "q"], ["command", "tab"], ["cmd", "shift", "tab"], ["cmd", "h"], ["cmd", "m"], ["ctrl", "left"], ["cmd", "shift", "g"], ["ctrl", "space"]):
        with pytest.raises(ActionRefused):
            assert_tool_allowed("hotkey", {"keys": bad})
    with pytest.raises(ActionRefused):
        assert_tool_allowed("press_key", {"key": "q", "modifiers": ["cmd"]})
    with pytest.raises(ActionRefused):
        assert_tool_allowed("press_key", {"key": "invalid_long_key"})


def test_qualified_background_tools_allowed():
    assert_tool_allowed("press_key", {"key": "a"})
    assert_tool_allowed("press_key", {"key": "escape"})
    assert_tool_allowed("press_key", {"key": "f5"})
    assert_tool_allowed("hotkey", {"keys": ["cmd", "f"]})
    assert_tool_allowed("hotkey", {"keys": ["cmd", ","]})
    assert_tool_allowed("invoke_menu", {"path": ["View", "Zoom In"]})
    assert_tool_allowed("scroll", {"direction": "down", "amount": 3})
    assert_tool_allowed(
        "run_steps",
        {
            "delivery_mode": "background",
            "steps": [
                {"tool": "hotkey", "args": {"keys": ["cmd", "f"]}},
                {"press_key": {"key": "escape"}},
            ],
        },
    )


def test_invoke_menu_rejects_legacy_menu_path_and_nested_run_steps_rejected():
    with pytest.raises(ActionRefused):
        assert_tool_allowed("invoke_menu", {"menu_path": ["View", "Zoom In"]})
    with pytest.raises(ActionRefused):
        assert_tool_allowed("run_steps", {"steps": [{"tool": "run_steps", "args": {"steps": []}}]})
    with pytest.raises(ActionRefused):
        assert_tool_allowed("run_steps", {"steps": [{"tool": "hotkey", "args": {"keys": ["cmd", "q"]}}]})
    with pytest.raises(ActionRefused):
        assert_tool_allowed("run_steps", {"steps": [{"tool": "click", "args": {"delivery_mode": "foreground"}}]})


def test_refusal_and_non_json_error_classification(tmp_path):
    driver = CuaDriver(session="test-s", binary="/usr/bin/true", log_path=tmp_path / "cua.log")

    def fake_proc(stdout: str, rc: int = 1, stderr: str = ""):
        return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=rc)

    cases = [
        (json.dumps({"refusal": {"code": "screen_locked", "message": "locked"}}), ScreenLocked),
        (json.dumps({"code": "off_space_or_ax_unresolved", "effect": "refused", "reason": "other space"}), OffSpaceError),
        (json.dumps({"refusal": {"code": "background_unavailable", "message": "no bg", "hint": "skip"}}), ActionRefused),
        (json.dumps({"refusal": {"code": "stale_element_token", "message": "stale"}}), ElementNotFound),
        ("set_value failed: AXUIElementSetAttributeValue(AXValue) failed with error -25204", CuaError),
    ]
    for stdout, expected_exc in cases:
        with patch("subprocess.run", return_value=fake_proc(stdout, rc=1)):
            with pytest.raises(expected_exc) as exc_info:
                driver.call("press_key", key="escape")
            if expected_exc is CuaError:
                assert "-25204" in str(exc_info.value)


def test_zombie_daemon_missing_socket_recovery(tmp_path):
    sock = tmp_path / "cua-driver.sock"
    driver = CuaDriver(session="test-s", binary="/usr/bin/true", log_path=tmp_path / "cua.log")

    status_calls = [0]

    def fake_run(cmd, **kwargs):
        if cmd[1] == "status":
            status_calls[0] += 1
            return SimpleNamespace(stdout=f"Cua Driver daemon is running\n  socket: {sock}\n  pid: 99999\n", stderr="", returncode=0)
        if cmd[1] == "stop":
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        if cmd[0] == "pgrep":
            return SimpleNamespace(stdout="", stderr="", returncode=1)
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    def fake_popen(cmd, **kwargs):
        sock.write_text("", encoding="utf-8")
        return SimpleNamespace(pid=12345)

    with patch("subprocess.run", side_effect=fake_run), patch("subprocess.Popen", side_effect=fake_popen):
        assert not driver.socket_healthy()
        driver.ensure_daemon(wait=2.0)
        assert sock.exists()
        assert driver.socket_healthy()


def test_lock_screen_preflight_and_teardown_no_masking(monkeypatch, tmp_path):
    from macos_e2e_harness import app_lifecycle, pytest_support

    monkeypatch.setattr(app_lifecycle, "ensure_session_unlocked", lambda: (_ for _ in ()).throw(ScreenLocked("locked")))
    lc = app_lifecycle.AppLifecycle(app_path=tmp_path / "Missing.app", bundle_id="com.example.test")
    with pytest.raises(ScreenLocked):
        lc.launch()

    # Verify pytest_support driver fixture catches CaptureError during teardown
    fake_app = SimpleNamespace(
        pid=123,
        window=WindowInfo(1, 123, "Test", 0, 0, 800, 600, 0, True, 1.0),
        capture=MagicMock(side_effect=CaptureError("locked")),
    )
    fake_recorder = MagicMock()
    monkeypatch.setattr("macos_e2e_harness.pytest_support.SafeDriver", lambda app, session: SimpleNamespace(
        app=app,
        guard_evidence=[],
        app_scale=MagicMock(side_effect=CaptureError("window hidden")),
    ))
    gen = pytest_support.driver.__wrapped__(fake_app, {"session": "s"}, fake_recorder)
    next(gen)
    with pytest.raises(StopIteration):
        next(gen)
    fake_recorder.set_context.assert_called_once()
    kwargs = fake_recorder.set_context.call_args.kwargs
    assert kwargs["scale"] is None
    assert "window hidden" in kwargs["scale_error"]


def test_ax_window_element_matches_by_geometry_without_axwindownumber(monkeypatch):
    import macos_e2e_harness.ax as ax_mod

    monkeypatch.setattr(ax_mod.AS, "AXIsProcessTrusted", lambda: True)
    monkeypatch.setattr(ax_mod.AS, "AXUIElementCreateApplication", lambda pid: "ROOT")

    w_main = object()
    w_settings = object()

    def fake_attr(el, name):
        if el == "ROOT" and name == "AXWindows":
            return [w_main, w_settings]
        if el is w_main:
            return {"AXWindowNumber": None, "AXPosition": ("pt", 100, 100), "AXSize": ("sz", 720, 520), "AXTitle": "DemoEditor"}.get(name)
        if el is w_settings:
            return {"AXWindowNumber": None, "AXPosition": ("pt", 300, 200), "AXSize": ("sz", 480, 588), "AXTitle": "Settings"}.get(name)
        return None

    monkeypatch.setattr(ax_mod, "_attr", fake_attr)
    monkeypatch.setattr(ax_mod, "_cv", lambda v: (float(v[1]), float(v[2])) if v else (0.0, 0.0))
    monkeypatch.setattr(ax_mod, "_sv", lambda v: (float(v[1]), float(v[2])) if v else (0.0, 0.0))
    monkeypatch.setattr(
        ax_mod,
        "window_by_id",
        lambda wid: WindowInfo(wid, 42, "Settings", 300.0, 200.0, 480.0, 588.0, 0, True, 1.0),
    )

    ax = AXApp(42, window_id=999)
    assert ax.window_element() is w_settings


def test_pytest_report_header_reflects_e2e_app_path(monkeypatch, tmp_path):
    monkeypatch.setenv("E2E_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("E2E_APP_PATH", "/tmp/CustomBuild.app")
    header = pytest_report_header(None)
    assert "/tmp/CustomBuild.app (from E2E_APP_PATH)" in header


def test_executable_sha256_fallback_without_cfbundleexecutable(tmp_path):
    import hashlib
    import plistlib

    foo_app = tmp_path / "Foo.app"
    (foo_app / "Contents" / "MacOS").mkdir(parents=True)
    with (foo_app / "Contents" / "Info.plist").open("wb") as handle:
        plistlib.dump({}, handle)
    foo_payload = b"#!/bin/sh\necho foo\n"
    foo_exe = foo_app / "Contents" / "MacOS" / "Foo"
    foo_exe.write_bytes(foo_payload)
    foo_exe.chmod(0o755)
    assert _executable_sha256(foo_app) == hashlib.sha256(foo_payload).hexdigest()

    bar_app = tmp_path / "Bar.app"
    (bar_app / "Contents" / "MacOS").mkdir(parents=True)
    with (bar_app / "Contents" / "Info.plist").open("wb") as handle:
        plistlib.dump({}, handle)
    bar_payload = b"#!/bin/sh\necho bar\n"
    bar_exe = bar_app / "Contents" / "MacOS" / "BarBin"
    bar_exe.write_bytes(bar_payload)
    bar_exe.chmod(0o755)
    assert _executable_sha256(bar_app) == hashlib.sha256(bar_payload).hexdigest()


def test_find_screencapture_falls_back_when_usr_sbin_missing(monkeypatch):
    from macos_e2e_harness.windows import find_screencapture

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert find_screencapture() == "/usr/sbin/screencapture"


def test_terminal_summary_silent_when_driver_never_executed(monkeypatch):
    import macos_e2e_harness.pytest_support as ps

    lines: list[str] = []

    class FakeReporter:
        def write_line(self, text: str) -> None:
            lines.append(text)

    monkeypatch.setattr(ps, "_DRIVER_EXECUTED", False)
    ps.pytest_terminal_summary(FakeReporter())
    assert lines == []
