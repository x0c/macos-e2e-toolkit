"""Self-contained project scaffolder for Tests/E2E."""

from __future__ import annotations

import os
import stat
from pathlib import Path

CONFTEST_TEMPLATE = '''"""Pytest entry point for macOS background E2E tests."""

import os
import pathlib
import sys

try:
    import macos_e2e_harness  # noqa: F401
except ImportError:
    toolkit = pathlib.Path(
        os.environ.get("MACOS_E2E_TOOLKIT", pathlib.Path.home() / ".macos-e2e-toolkit")
    )
    sys.path.insert(0, str(toolkit / "harness"))

pytest_plugins = ["macos_e2e_harness.pytest_support"]
'''

E2E_JSON_TEMPLATE = """{
  "app_path": null,
  "bundle_id": null,
  "window_size": [720, 480],
  "launch_args": ["--e2e-window-size", "720x480"],
  "build": false,
  "configuration": "Debug",
  "artifacts": "Tests/E2E/artifacts",
  "baselines": "Tests/E2E/baselines",
  "templates": "Tests/E2E/templates"
}
"""

RUN_E2E_SH_TEMPLATE = """#!/bin/bash
# Deterministic E2E regression: no model, no network, window-scoped pixels only.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
if [[ "${E2E_UPDATE_BASELINES:-0}" == "1" ]]; then
  echo "updating baselines in Tests/E2E/baselines"
fi
if command -v macos-e2e >/dev/null 2>&1; then
  exec macos-e2e run "$ROOT" "$@"
fi
TOOLKIT="${MACOS_E2E_TOOLKIT:-$HOME/.macos-e2e-toolkit}"
if [[ -x "$TOOLKIT/.venv/bin/python" ]]; then
  exec "$TOOLKIT/.venv/bin/python" -m pytest Tests/E2E -p no:cacheprovider "$@"
fi
echo "error: macos-e2e not found on PATH. Install with: uv tool install git+https://github.com/x0c/macos-e2e-toolkit.git" >&2
exit 2
"""

ARTIFACTS_GITIGNORE = """*
!.gitignore
"""

SMOKE_TEST_TEMPLATE = '''"""Template smoke test. Replace identifiers with the app's real ones.

Contract (see SKILL.md):
  * the app must expose .accessibilityIdentifier on interactive controls
  * in --e2e-testing mode it must present its window without activation and
    disable transitions, so an occluded window still draws fresh pixels
"""

import pytest


def test_main_window_is_capturable(app, vision):
    shot = vision.capture("main-window")
    assert shot.window.title, "main window has no title"
    assert shot.image.width > 0 and shot.image.height > 0
    assert 1.0 <= shot.scale_x <= 4.0, f"unexpected backing scale {shot.scale_x}"


def test_window_visual_matches_baseline(vision):
    shot = vision.capture("main-window")
    # Start max_diff_ratio at 0.0 and raise only with evidence (or mask dynamic regions).
    vision.assert_visual("main-window", shot=shot, max_diff_ratio=0.0)


@pytest.mark.skip(reason="uncomment and use the app's real accessibility identifiers")
def test_button_press_changes_state(app, driver):
    before = driver.value("module.component.value")
    driver.press("module.component.action")
    driver.assert_value("module.component.value", equals="expected")
    assert driver.value("module.component.value") != before
'''


def scaffold_e2e(target_root: Path, *, force: bool = False) -> int:
    """Create a standard Tests/E2E layout in target_root (idempotent unless force=True)."""
    target = target_root.resolve()
    e2e = target / "Tests" / "E2E"
    for sub in ("baselines", "templates", "artifacts"):
        (e2e / sub).mkdir(parents=True, exist_ok=True)

    files: list[tuple[Path, str, bool]] = [
        (e2e / "conftest.py", CONFTEST_TEMPLATE, False),
        (e2e / "e2e.json", E2E_JSON_TEMPLATE, False),
        (e2e / "run_e2e.sh", RUN_E2E_SH_TEMPLATE, True),
        (e2e / "artifacts" / ".gitignore", ARTIFACTS_GITIGNORE, False),
        (e2e / "test_app_smoke.py", SMOKE_TEST_TEMPLATE, False),
    ]

    for path, content, executable in files:
        rel = path.relative_to(target)
        if path.exists() and not force:
            print(f"keep  {rel}")
            continue
        path.write_text(content, encoding="utf-8")
        if executable:
            mode = os.stat(path).st_mode
            os.chmod(path, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        print(f"write {rel}")

    print(
        f"\nTests/E2E ready in {target}\n\n"
        f"  next:   edit Tests/E2E/e2e.json  (app_path / bundle_id / launch_args)\n"
        f"          ./Tests/E2E/run_e2e.sh                 # deterministic regression\n"
        f"          E2E_UPDATE_BASELINES=1 ./Tests/E2E/run_e2e.sh   # refreeze baselines\n"
        f"  doctor: macos-e2e doctor\n"
    )
    return 0
