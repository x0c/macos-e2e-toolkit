#!/bin/bash
# Create a standard Tests/E2E layout in a Swift project and point it at the
# global harness. Idempotent: existing files are kept unless --force is given.
set -euo pipefail

FORCE=0
TARGET=""
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    -h|--help) echo "usage: bootstrap_swift_e2e.sh [--force] [project-root]"; exit 0 ;;
    *) TARGET="$arg" ;;
  esac
done
TARGET="${TARGET:-$(pwd)}"
TARGET="$(cd "$TARGET" && pwd)"
TOOLKIT="${MACOS_E2E_TOOLKIT:-$HOME/.macos-e2e-toolkit}"
VENV="$TOOLKIT/.venv/bin/python"
E2E="$TARGET/Tests/E2E"
PROJECT_NAME="$(basename "$TARGET")"

if [[ ! -x "$VENV" ]]; then
  echo "error: harness venv missing at $VENV" >&2
  exit 2
fi

mkdir -p "$E2E"/{baselines,templates,artifacts}

write() {
  local path="$1"
  if [[ -e "$path" && "$FORCE" != "1" ]]; then
    echo "keep  ${path#"$TARGET"/}"
    return
  fi
  cat > "$path"
  echo "write ${path#"$TARGET"/}"
}

write "$E2E/conftest.py" <<'PY'
import pathlib
import sys

TOOLKIT = pathlib.Path.home() / ".macos-e2e-toolkit"
sys.path.insert(0, str(TOOLKIT / "harness"))

pytest_plugins = ["macos_e2e_harness.pytest_support"]
PY

write "$E2E/e2e.json" <<JSON
{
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
JSON

write "$E2E/run_e2e.sh" <<'SH'
#!/bin/bash
# Deterministic E2E regression: no model, no network, window-scoped pixels only.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
TOOLKIT="${MACOS_E2E_TOOLKIT:-$HOME/.macos-e2e-toolkit}"
cd "$ROOT"
if [[ "${E2E_UPDATE_BASELINES:-0}" == "1" ]]; then
  echo "updating baselines in Tests/E2E/baselines"
fi
exec "$TOOLKIT/.venv/bin/python" -m pytest Tests/E2E -p no:cacheprovider "$@"
SH
chmod +x "$E2E/run_e2e.sh"

write "$E2E/artifacts/.gitignore" <<'GIT'
*
!.gitignore
GIT

write "$E2E/test_app_smoke.py" <<'PY'
"""Template smoke test. Replace identifiers with the app's real ones.

Contract (see ~/.macos-e2e-toolkit/SKILL.md):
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
    result = vision.assert_visual("main-window", shot=shot, max_diff_ratio=0.002)
    assert result.passed, f"visual regression: {result.paths}"


@pytest.mark.skip(reason="uncomment and use the app's real accessibility identifiers")
def test_button_press_changes_state(app, driver):
    before = driver.value("module.component.value")
    driver.press("module.component.action")
    driver.assert_value("module.component.value", equals="expected")
    assert driver.value("module.component.value") != before
PY

cat <<EOF

Tests/E2E ready in $TARGET

  next:  edit Tests/E2E/e2e.json  (app_path / bundle_id / launch_args)
         ./Tests/E2E/run_e2e.sh                 # deterministic regression
         E2E_UPDATE_BASELINES=1 ./Tests/E2E/run_e2e.sh   # refreeze baselines
  doctor: $TOOLKIT/.venv/bin/macos-e2e doctor

Project: $PROJECT_NAME   Toolkit: $TOOLKIT
EOF
