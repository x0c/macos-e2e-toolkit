"""The physical-cursor / foreground red line, enforced at runtime.

Every driver call is bracketed by a sample of two host-wide facts:
  * the hardware cursor position (CGEventGetLocation)
  * the frontmost application pid (NSWorkspace)

A frontmost change is always a hard failure. Cursor drift is attributable to the
harness only for calls that can deliver pointer events (pixel clicks); AX calls
cannot move the cursor, so the owner moving their own mouse must not fail them.
  * auto (default): enforce frontmost; enforce cursor equality only for pointer calls
  * all: also fail on any cursor drift, for unattended runs
  * frontmost: ignore cursor drift entirely (still enforces frontmost)
  * off: only with MACOS_E2E_UNSAFE=1
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

import AppKit
import Quartz

from .errors import E2EError, FocusViolation


@dataclass(frozen=True)
class FocusSample:
    cursor_x: float
    cursor_y: float
    frontmost_pid: int
    frontmost_name: str

    def as_dict(self) -> dict[str, object]:
        return {
            "cursor": [round(self.cursor_x, 1), round(self.cursor_y, 1)],
            "frontmost_pid": self.frontmost_pid,
            "frontmost_name": self.frontmost_name,
        }


def _cursor() -> tuple[float, float]:
    point = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return float(point.x), float(point.y)


def sample_focus() -> FocusSample:
    x, y = _cursor()
    app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    return FocusSample(x, y, int(app.processIdentifier()) if app else -1, str(app.localizedName()) if app else "")


def _mode() -> str:
    return os.environ.get("MACOS_E2E_GUARD", "auto").strip().lower()


class FocusGuard:
    """Brackets one unit of work and proves the red line held."""

    def __init__(self, label: str, mode: str | None = None, pointer: bool = False) -> None:
        self.label = label
        self.mode = (mode or _mode()).lower()
        self.pointer = pointer
        if self.mode == "off" and os.environ.get("MACOS_E2E_UNSAFE") != "1":
            raise E2EError(
                "MACOS_E2E_GUARD=off is refused unless MACOS_E2E_UNSAFE=1 is also set: "
                "disabling the cursor/focus guard silently is not allowed."
            )
        if self.mode not in {"auto", "all", "frontmost"}:
            raise E2EError(f"unknown guard mode {self.mode!r} (all|frontmost)")
        self.before: FocusSample | None = None
        self.after: FocusSample | None = None
        self.cursor_drift: tuple[float, float] = (0.0, 0.0)

    def __enter__(self) -> "FocusGuard":
        if self.mode == "off":
            raise E2EError("guard mode off has no samples; this branch must not be used")
        self.before = sample_focus()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.after = sample_focus()
        b, a = self.before, self.after
        if b is None:
            return False
        self.cursor_drift = (a.cursor_x - b.cursor_x, a.cursor_y - b.cursor_y)
        # Compare even when the body raised: a warp or focus steal followed by a
        # driver error must not be swallowed by that error.
        if a.frontmost_pid != b.frontmost_pid:
            raise FocusViolation(
                f"{self.label}: frontmost app changed from {b.frontmost_name}({b.frontmost_pid}) "
                f"to {a.frontmost_name}({a.frontmost_pid}); the harness must never steal focus"
            ) from exc
        moved = abs(self.cursor_drift[0]) > 2.0 or abs(self.cursor_drift[1]) > 2.0
        if moved and (self.mode == "all" or (self.mode == "auto" and self.pointer)):
            raise FocusViolation(
                f"{self.label}: physical cursor moved "
                f"({b.cursor_x:.1f},{b.cursor_y:.1f}) -> ({a.cursor_x:.1f},{a.cursor_y:.1f}) "
                + ("during a pointer-delivering call" if self.pointer else "")
                + ". If you moved it yourself, rerun with MACOS_E2E_GUARD=frontmost."
            ) from exc
        return False

    @contextmanager
    def watch(self) -> Iterator["FocusGuard"]:
        with self as guard:
            yield guard
