"""Read/write access to the macOS accessibility tree of the app under test.

Why this exists next to cua-driver:
  * AppKit exposes `.accessibilityIdentifier` as AXIdentifier. cua-driver's
    structured snapshot does not return that field, so identifier-based location
    happens here.
  * cua-driver's macOS snapshot only lists actionable elements; static text and
    custom Canvas surfaces have to be read (or located) another way.

Actions still go through cua-driver by element_token whenever possible. Direct
AXPress is only a fallback when the driver has no token for an element that
advertises AXPress, and it is equally cursor-free.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Iterable

import ApplicationServices as AS

from .errors import ElementNotFound, PermissionMissing, WindowNotFound
from .windows import window_by_id

_POINT = AS.kAXValueCGPointType
_SIZE = AS.kAXValueCGSizeType


def _attr(element, name: str) -> Any:
    err, value = AS.AXUIElementCopyAttributeValue(element, name, None)
    return value if err == 0 else None


def _actions(element) -> list[str]:
    err, names = AS.AXUIElementCopyActionNames(element, None)
    return list(names) if err == 0 and names else []


def _cv(value) -> tuple[float, float]:
    if value is None:
        return (0.0, 0.0)
    try:
        ok, point = AS.AXValueGetValue(value, _POINT, None)
        if ok:
            return (float(point.x), float(point.y))
    except Exception:
        pass
    return (0.0, 0.0)


def _sv(value) -> tuple[float, float]:
    if value is None:
        return (0.0, 0.0)
    try:
        ok, size = AS.AXValueGetValue(value, _SIZE, None)
        if ok:
            return (float(size.width), float(size.height))
    except Exception:
        pass
    return (0.0, 0.0)


@dataclass
class AXHit:
    element: Any
    role: str
    identifier: str
    label: str
    value: str | None
    frame: tuple[float, float, float, float]
    actions: list[str] = field(default_factory=list)

    @property
    def center(self) -> tuple[float, float]:
        x, y, w, h = self.frame
        return (x + w / 2, y + h / 2)

    def as_dict(self) -> dict[str, object]:
        return {
            "role": self.role,
            "identifier": self.identifier,
            "label": self.label,
            "value": self.value,
            "frame": [round(v, 2) for v in self.frame],
            "actions": self.actions,
        }


def require_trusted() -> None:
    if not AS.AXIsProcessTrusted():
        raise PermissionMissing(
            "This process is not trusted for Accessibility, so the AX tree cannot be read. "
            "Open System Settings > Privacy & Security > Accessibility and enable the terminal "
            "or IDE that runs the tests (Ghostty, iTerm2, Cursor, ...), then rerun."
        )


class AXApp:
    def __init__(self, pid: int, window_id: int | None = None, budget: int = 6000, max_depth: int = 40) -> None:
        require_trusted()
        self.pid = pid
        self.window_id = window_id
        self.budget = budget
        self.max_depth = max_depth
        self.root = AS.AXUIElementCreateApplication(pid)

    # --- windows ---------------------------------------------------------
    def window_element(self):
        windows = _attr(self.root, "AXWindows") or []
        if not windows:
            raise ElementNotFound(f"pid {self.pid} exposes no AX window")
        if self.window_id is not None:
            for window in windows:
                if _attr(window, "AXWindowNumber") == self.window_id:
                    return window
            try:
                cg = window_by_id(self.window_id)
            except WindowNotFound:
                cg = None
            if cg is not None:
                geo_matches = []
                for window in windows:
                    x, y = _cv(_attr(window, "AXPosition"))
                    w, h = _sv(_attr(window, "AXSize"))
                    if (
                        abs(x - cg.x) <= 4.0
                        and abs(y - cg.y) <= 4.0
                        and abs(w - cg.width) <= 4.0
                        and abs(h - cg.height) <= 4.0
                    ):
                        geo_matches.append(window)
                if geo_matches:
                    if cg.title:
                        for window in geo_matches:
                            if str(_attr(window, "AXTitle") or "") == cg.title:
                                return window
                    return geo_matches[0]
                if cg.title:
                    title_matches = [w for w in windows if str(_attr(w, "AXTitle") or "") == cg.title]
                    if len(title_matches) == 1:
                        return title_matches[0]
            available = [
                {
                    "title": _attr(w, "AXTitle"),
                    "window_number": _attr(w, "AXWindowNumber"),
                    "size": _sv(_attr(w, "AXSize")),
                }
                for w in windows
            ]
            raise ElementNotFound(
                f"pid {self.pid} has no AXWindow matching window_id={self.window_id}; available={available}"
            )
        return max(windows, key=lambda w: (_sv(_attr(w, "AXSize"))[0] * _sv(_attr(w, "AXSize"))[1]))

    def window_frame(self) -> tuple[float, float, float, float]:
        window = self.window_element()
        x, y = _cv(_attr(window, "AXPosition"))
        w, h = _sv(_attr(window, "AXSize"))
        return (x, y, w, h)

    # --- lookup ----------------------------------------------------------
    def walk(self) -> Iterable[AXHit]:
        stack: list[tuple[Any, int]] = [(self.window_element(), 0)]
        seen = 0
        while stack and seen < self.budget:
            element, depth = stack.pop()
            seen += 1
            x, y = _cv(_attr(element, "AXPosition"))
            w, h = _sv(_attr(element, "AXSize"))
            yield AXHit(
                element=element,
                role=str(_attr(element, "AXRole") or ""),
                identifier=str(_attr(element, "AXIdentifier") or ""),
                label=str(_attr(element, "AXTitle") or _attr(element, "AXDescription") or ""),
                value=_attr(element, "AXValue"),
                frame=(x, y, w, h),
                actions=_actions(element),
            )
            if depth >= self.max_depth:
                continue
            children = _attr(element, "AXChildren") or []
            for child in reversed(children):
                stack.append((child, depth + 1))

    def find(
        self,
        identifier: str | None = None,
        role: str | None = None,
        label: str | None = None,
        value_contains: str | None = None,
        timeout: float = 0.0,
    ) -> AXHit:
        deadline = time.time() + timeout
        while True:
            for hit in self.walk():
                if identifier is not None and hit.identifier != identifier:
                    continue
                if role is not None and hit.role != role:
                    continue
                if label is not None and label.lower() not in (hit.label or "").lower():
                    continue
                if value_contains is not None and value_contains.lower() not in str(hit.value or "").lower():
                    continue
                return hit
            if time.time() >= deadline:
                break
            time.sleep(0.1)
        raise ElementNotFound(
            f"no AX element matched identifier={identifier!r} role={role!r} label={label!r} "
            f"value_contains={value_contains!r} in pid {self.pid} window {self.window_id}"
        )

    # --- values ----------------------------------------------------------
    def value(self, identifier: str) -> str | None:
        try:
            hit = self.find(identifier=identifier)
        except ElementNotFound:
            return None
        raw = hit.value
        if raw is None:
            raw = hit.label
        return None if raw is None else str(raw)

    def wait_value(
        self,
        identifier: str,
        equals: str | None = None,
        contains: str | None = None,
        timeout: float = 5.0,
        interval: float = 0.05,
    ) -> str | None:
        deadline = time.time() + timeout
        last: str | None = None
        while True:
            hit = None
            try:
                hit = self.find(identifier=identifier)
            except ElementNotFound:
                pass
            if hit is not None:
                last = hit.value if hit.value is not None else hit.label
                text = None if last is None else str(last)
                if equals is not None and text == equals:
                    return text
                if contains is not None and text is not None and contains in text:
                    return text
                if equals is None and contains is None:
                    return text
            if time.time() >= deadline:
                return last
            time.sleep(interval)

    def assert_value(self, identifier: str, equals: str | None = None, contains: str | None = None, timeout: float = 5.0) -> str:
        actual = self.wait_value(identifier, equals=equals, contains=contains, timeout=timeout)
        expected = equals if equals is not None else f"contains {contains!r}"
        if (equals is not None and actual != equals) or (contains is not None and (actual is None or contains not in actual)):
            raise AssertionError(f"{identifier}: expected {expected}, got {actual!r}")
        return actual or ""

    # --- actions (fallback only) ----------------------------------------
    def press(self, identifier: str | None = None, *, hit: AXHit | None = None) -> None:
        target = hit or self.find(identifier=identifier)
        name = identifier or target.label or target.role
        if "AXPress" not in target.actions:
            raise ElementNotFound(f"{name} ({target.role}) does not advertise AXPress")
        err = AS.AXUIElementPerformAction(target.element, "AXPress")
        if err != 0:
            raise ElementNotFound(f"AXPress failed for {name} with AX error {err}")

    def set_value(self, identifier: str, text: str) -> None:
        hit = self.find(identifier=identifier)
        err = AS.AXUIElementSetAttributeValue(hit.element, "AXValue", text)
        if err != 0:
            raise ElementNotFound(f"setting AXValue failed for {identifier} with AX error {err}")
