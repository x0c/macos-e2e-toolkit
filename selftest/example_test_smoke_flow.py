"""End-to-end smoke flow for the harness target.

Proves, in this order: background launch + fixed window + Retina capture,
cursor-free AX press with a state assertion, template location for a
custom-drawn Canvas, and a first-run baseline / second-run pixel regression.
"""

from pathlib import Path

import pytest

CANVAS = "smoke.canvas"
COUNTER = "smoke.counter.value"
BUTTON = "smoke.counter.increment"


def test_window_is_fixed_and_retina(app, vision):
    window = app.window
    assert (round(window.width), round(window.height)) == (720, 512)
    shot = vision.capture("window-initial")
    assert shot.scale_x == pytest.approx(2.0, abs=0.01)
    assert shot.scale_y == pytest.approx(2.0, abs=0.01)
    assert shot.image.size == (1440, 1024)
    assert shot.window.is_on_screen, "window must stay non-minimized, just behind other windows"


def test_ax_press_changes_state_without_cursor(app, driver):
    driver.assert_value(COUNTER, equals="Count: 0")
    located = driver.press(BUTTON)
    assert located.token, f"press used {located.route}; expected an AX element_token"
    driver.assert_value(COUNTER, equals="Count: 1")
    evidence = driver.guard_evidence
    assert evidence and evidence[-1]["tool"] == "click"
    before, after = evidence[-1]["before"], evidence[-1]["after"]
    assert abs(after["cursor"][0] - before["cursor"][0]) <= 0.5, "physical cursor moved"
    assert abs(after["cursor"][1] - before["cursor"][1]) <= 0.5, "physical cursor moved"
    assert before["frontmost_pid"] == after["frontmost_pid"], "frontmost app changed"


def test_canvas_template_locates_in_window(app, driver, vision):
    shot = vision.capture("canvas")
    hit = driver.ax().find(identifier=CANVAS)
    box = driver.screen_rect_to_pixels(hit.frame)
    template = vision.template_dir / "canvas.png"
    if not template.exists():
        vision.save_template("canvas", shot, box)
    match = vision.locate_template("canvas", shot=shot, threshold=0.9)
    expected_x, expected_y = hit.center
    assert match.center_screen_point[0] == pytest.approx(expected_x, abs=3)
    assert match.center_screen_point[1] == pytest.approx(expected_y, abs=3)
    # Retina conversion must round-trip back to the same AX point.
    assert match.center_px[0] == pytest.approx((expected_x - shot.window.x) * shot.scale_x, abs=6)


def test_window_visual_regression(app, vision):
    shot = vision.capture("after-increment")
    result = vision.assert_visual("after-increment", shot=shot, max_diff_ratio=0.0)
    assert result.passed, result.paths
    assert result.status in {"baseline_created", "match"}
