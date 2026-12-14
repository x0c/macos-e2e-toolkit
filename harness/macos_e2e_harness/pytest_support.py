"""Pytest fixtures: the whole contract for a project's Tests/E2E suite.

A project only needs `Tests/E2E/conftest.py` containing:

    pytest_plugins = ["macos_e2e_harness.pytest_support"]

and `Tests/E2E/e2e.json` describing the app.
"""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import shlex
import time
import warnings
from pathlib import Path

import pytest

from .app_lifecycle import AppLifecycle
from .errors import CaptureError
from .receipt import collect_oslog_issues, executable_sha256, inspect_app_bundle
from .safe_driver import SafeDriver
from .vision import RunRecorder, Vision
from .windows import ensure_session_unlocked


def _project_root() -> Path:
    return Path(os.environ.get("E2E_PROJECT_ROOT", Path.cwd())).resolve()


def _executable_sha256(app_path: Path) -> str | None:
    macos_dir = app_path / "Contents" / "MacOS"
    info = app_path / "Contents" / "Info.plist"
    exe_name = None
    if info.exists():
        try:
            with info.open("rb") as handle:
                exe_name = plistlib.load(handle).get("CFBundleExecutable")
        except Exception:  # noqa: BLE001
            exe_name = None

    candidates: list[Path] = []
    if exe_name:
        candidates.append(macos_dir / str(exe_name))
    candidates.append(macos_dir / app_path.stem)

    exe = next((p for p in candidates if p.is_file()), None)
    if exe is None and macos_dir.is_dir():
        executables = [p for p in macos_dir.iterdir() if p.is_file() and os.access(p, os.X_OK)]
        if len(executables) == 1:
            exe = executables[0]

    if exe is None or not exe.is_file():
        return None
    return hashlib.sha256(exe.read_bytes()).hexdigest()


def load_config() -> dict:
    root = _project_root()
    env_path = os.environ.get("E2E_CONFIG")
    path = Path(env_path) if env_path else root / "Tests" / "E2E" / "e2e.json"
    config = {
        "app_path": None,
        "bundle_id": None,
        "window_size": [720, 480],
        "launch_args": [],
        "build": False,
        "configuration": "Debug",
        "settle": 1.2,
        "session": os.environ.get("E2E_SESSION") or f"macos-e2e-{int(time.time())}",
        "artifacts": "Tests/E2E/artifacts",
        "baselines": "Tests/E2E/baselines",
        "templates": "Tests/E2E/templates",
    }
    if path.exists():
        config.update(json.loads(path.read_text(encoding="utf-8")))
    env_app = os.environ.get("E2E_APP_PATH", "").strip()
    if env_app:
        config["app_path"] = env_app
        config["app_path_source"] = "E2E_APP_PATH"
    extra = os.environ.get("E2E_EXTRA_ARGS", "").strip()
    if extra:
        config["launch_args"] = list(config.get("launch_args") or []) + shlex.split(extra)
    for key in ("app_path", "artifacts", "baselines", "templates"):
        value = config.get(key)
        if value and not Path(value).is_absolute():
            config[key] = str((root / value).resolve())
    return config


@pytest.fixture(scope="session")
def e2e_config() -> dict:
    return load_config()


_GUARDED_CALLS = 0
_DRIVER_EXECUTED = False
_RELAUNCH_COUNT = 0
_OSLOG_ISSUE_COUNT = 0
_EXECUTABLE_SHA256: str | None = None


@pytest.fixture(scope="session")
def recorder(e2e_config, request) -> RunRecorder:
    recorder = RunRecorder(e2e_config["artifacts"])
    recorder.set_context(
        project=str(_project_root()),
        app_path=e2e_config.get("app_path"),
        app_path_source=e2e_config.get("app_path_source"),
        bundle_id=e2e_config.get("bundle_id"),
        window_size=e2e_config.get("window_size"),
        launch_args=e2e_config.get("launch_args"),
        guard_mode=os.environ.get("MACOS_E2E_GUARD", "auto"),
    )
    yield recorder
    failed = getattr(request.session, "testsfailed", 0)
    recorder.finalize(status="failed" if failed else "completed", tests_failed=failed)


@pytest.fixture(scope="session")
def app(e2e_config, recorder) -> AppLifecycle:
    ensure_session_unlocked()
    lifecycle = AppLifecycle(
        app_path=Path(e2e_config["app_path"]) if e2e_config.get("app_path") else None,
        project_root=_project_root(),
        bundle_id=e2e_config.get("bundle_id"),
        window_size=tuple(e2e_config.get("window_size") or (720, 480)),
        launch_args=list(e2e_config.get("launch_args") or []),
        settle=float(e2e_config.get("settle", 1.2)),
        session=e2e_config.get("session", "macos-e2e"),
    )
    if e2e_config.get("build"):
        lifecycle.build(configuration=e2e_config.get("configuration", "Debug"))
    result = lifecycle.launch()
    bundle_info = inspect_app_bundle(result.app_path)
    global _EXECUTABLE_SHA256, _RELAUNCH_COUNT, _OSLOG_ISSUE_COUNT
    _EXECUTABLE_SHA256 = bundle_info.get("executable_sha256")
    recorder.set_context(
        launch=result.as_dict(),
        executable_sha256=bundle_info.get("executable_sha256"),
        codesign_authority=bundle_info.get("codesign_authority"),
        team_identifier=bundle_info.get("team_identifier"),
        entitlement_keys=bundle_info.get("entitlement_keys"),
        build_configuration=bundle_info.get("build_configuration"),
        short_version=bundle_info.get("short_version"),
        bundle_version=bundle_info.get("bundle_version"),
    )
    try:
        yield lifecycle
    finally:
        lifecycle.stop()
        _RELAUNCH_COUNT = lifecycle.relaunch_count
        oslog_issues = collect_oslog_issues(
            lifecycle.launched_pids,
            start_time=lifecycle.launch_started_at,
        )
        _OSLOG_ISSUE_COUNT = len(oslog_issues)
        recorder.set_context(
            relaunch_count=lifecycle.relaunch_count,
            launched_pids=lifecycle.launched_pids,
            oslog_issue_count=len(oslog_issues),
            oslog_issues=oslog_issues,
        )


@pytest.fixture(scope="session")
def driver(app, e2e_config, recorder) -> SafeDriver:
    safe = SafeDriver(app, session=e2e_config.get("session", "macos-e2e"))
    yield safe
    global _GUARDED_CALLS, _DRIVER_EXECUTED
    _DRIVER_EXECUTED = True
    _GUARDED_CALLS = len(safe.guard_evidence)
    recorder.add_step("guard_evidence", kind="evidence", calls=safe.guard_evidence)
    scale = None
    scale_error = None
    try:
        scale = list(safe.app_scale())
    except CaptureError as exc:
        scale_error = str(exc)
    recorder.set_context(
        scale=scale,
        scale_error=scale_error,
        guarded_calls=_GUARDED_CALLS,
        observation_only=_GUARDED_CALLS == 0,
    )
    if _GUARDED_CALLS == 0:
        warnings.warn(
            "macos-e2e: this suite made no guarded driver calls; it observed the app "
            "but verified no background action (manifest records observation_only=true)",
            stacklevel=1,
        )


@pytest.fixture(scope="session")
def vision(app, recorder, e2e_config) -> Vision:
    return Vision(
        app,
        recorder,
        tests_dir=_project_root() / "Tests" / "E2E",
        baseline_dir=e2e_config.get("baselines"),
        template_dir=e2e_config.get("templates"),
    )


def pytest_terminal_summary(terminalreporter) -> None:
    if not _DRIVER_EXECUTED:
        return
    sha_short = (_EXECUTABLE_SHA256 or "unknown")[:12]
    terminalreporter.write_line(
        f"macos-e2e: guarded_calls={_GUARDED_CALLS} relaunches={_RELAUNCH_COUNT} "
        f"oslog_issues={_OSLOG_ISSUE_COUNT} sha256={sha_short}"
        + (" (observation-only run: no background action was verified)" if _GUARDED_CALLS == 0 else "")
    )


def pytest_report_header(config) -> str:
    cfg = load_config()
    app_str = cfg.get("app_path") or "(discover)"
    if cfg.get("app_path_source") == "E2E_APP_PATH":
        app_str = f"{app_str} (from E2E_APP_PATH)"
    return (
        "macos-e2e: app={app} window={size} guard={guard} artifacts={artifacts}".format(
            app=app_str,
            size=cfg.get("window_size"),
            guard=os.environ.get("MACOS_E2E_GUARD", "auto"),
            artifacts=cfg.get("artifacts"),
        )
    )
