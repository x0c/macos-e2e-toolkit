"""Guard-railed action layer: the only path from a test to the app.

Red lines enforced here, not just documented:
  * no `move_cursor`, `bring_to_front`, `drag`, `scroll`-desktop or desktop-scope work
  * no `delivery_mode: "foreground"`, ever
  * every call is bracketed by the cursor/frontmost guard
  * a refused background action raises; it never silently escalates
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from .app_lifecycle import AppLifecycle
from .ax import AXApp, AXHit
from .cua import (
    CuaDriver,
    _extract_step_tool_and_args,
    assert_tool_allowed,
)
from .errors import ActionRefused, ElementNotFound, ScreenLocked
from .guard import FocusGuard
from .windows import WindowInfo

TARGETED_TOOLS = {
    "get_window_state", "click", "double_click", "type_text", "set_value",
    "press_key", "hotkey", "invoke_menu", "scroll",
    "set_window_frame", "verify_state", "zoom",
}
BACKGROUND_ONLY_TOOLS = {"press_key", "hotkey", "invoke_menu", "scroll", "run_steps"}

FRAME_TOLERANCE = 2.0


@dataclass
class Located:
    hit: AXHit
    token: str | None = None
    route: str = "ax-token"
    element: dict[str, Any] | None = None


@dataclass
class SafeDriver:
    app: AppLifecycle
    session: str = "macos-e2e"
    cua: CuaDriver = field(init=False)
    guard_evidence: list[dict[str, object]] = field(default_factory=list)
    call_attempts: int = 0
    _snapshot: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        self.cua = CuaDriver(session=self.session)
        self.cua.ensure_daemon()

    # --- target validation -----------------------------------------------
    def _validate_target_scope(self, tool: str, arguments: dict[str, Any]) -> bool:
        """Validate pid/window boundaries and return whether the call can deliver pointer events."""
        pointer_call = False
        if tool == "run_steps":
            if arguments.get("foreground_fallback") is True:
                raise ActionRefused("foreground_fallback=True is banned in SafeDriver")
            arguments.setdefault("pid", self.app.pid)
            arguments.setdefault("window_id", self.app.window.window_id)
            if int(arguments["pid"]) != int(self.app.pid):
                raise ActionRefused(f"run_steps targeted pid {arguments['pid']}, not {self.app.pid}")
            if int(arguments["window_id"]) != int(self.app.window.window_id):
                raise ActionRefused(
                    f"run_steps targeted window {arguments['window_id']}, not {self.app.window.window_id}"
                )
            for idx, step in enumerate(arguments.get("steps") or []):
                step_tool, step_args = _extract_step_tool_and_args(step)
                spid = step_args.get("pid")
                swid = step_args.get("window_id")
                if spid is not None and int(spid) != int(self.app.pid):
                    raise ActionRefused(f"run_steps[{idx}] targeted pid {spid}, not {self.app.pid}")
                if swid is not None and int(swid) != int(self.app.window.window_id):
                    raise ActionRefused(
                        f"run_steps[{idx}] targeted window {swid}, not {self.app.window.window_id}"
                    )
                if "app" in step_args or "window" in step_args:
                    raise ActionRefused(
                        f"run_steps[{idx}] must bind by pid/window_id or element_token, not app/window name"
                    )
                if (step_tool in {"click", "double_click"} and "x" in step_args) or step_tool == "scroll":
                    pointer_call = True
            return pointer_call

        if tool in TARGETED_TOOLS:
            if "element_token" not in arguments:
                window_id = arguments.get("window_id")
                if window_id is None:
                    raise ActionRefused(f"{tool} must name this app's window_id or an element_token")
                if int(window_id) != int(self.app.window.window_id):
                    raise ActionRefused(
                        f"{tool} targeted window {window_id}, but the app under test is "
                        f"{self.app.window.window_id}; cross-window input is banned"
                    )
            pid = arguments.get("pid")
            if pid is not None and int(pid) != int(self.app.pid):
                raise ActionRefused(f"{tool} targeted pid {pid}, not the app under test ({self.app.pid})")

        if tool in {"click", "double_click"} and "x" in arguments:
            arguments.setdefault("delivery_mode", "background")
            if arguments["delivery_mode"] != "background":
                raise ActionRefused("pixel clicks must use delivery_mode=background")
            pointer_call = True
        elif tool == "scroll":
            pointer_call = True
        return pointer_call

    # --- raw call --------------------------------------------------------
    def call(self, tool: str, /, **arguments: Any) -> dict[str, Any]:
        assert_tool_allowed(tool, arguments)
        pointer_call = self._validate_target_scope(tool, arguments)
        if tool in BACKGROUND_ONLY_TOOLS:
            arguments.setdefault("delivery_mode", "background")
            if arguments["delivery_mode"] != "background":
                raise ActionRefused(f"{tool} must use delivery_mode=background")
        self.call_attempts += 1
        guard = FocusGuard(tool, pointer=pointer_call)
        with guard:
            result = self.cua.call(tool, **arguments)
        delivery = result.get("delivery") if isinstance(result.get("delivery"), dict) else {}
        mode = delivery.get("mode")
        if mode not in (None, "background"):
            raise ActionRefused(f"{tool} was delivered as {mode!r}, not background")
        self.guard_evidence.append(
            {
                "tool": tool,
                "mode": guard.mode,
                "route": result.get("route"),
                "effect": result.get("effect"),
                "delivery_mode": mode,
                "cursor_drift": [round(v, 2) for v in guard.cursor_drift],
                "before": guard.before.as_dict() if guard.before else None,
                "after": guard.after.as_dict() if guard.after else None,
            }
        )
        return result

    # --- window switching ------------------------------------------------
    def switch_window(
        self,
        *,
        title: str | None = None,
        title_contains: str | None = None,
        window_id: int | None = None,
        timeout: float = 5.0,
    ) -> WindowInfo:
        window = self.app.select_window(
            title=title,
            title_contains=title_contains,
            window_id=window_id,
            timeout=timeout,
        )
        self._snapshot = None
        return window

    def reset_window(self) -> WindowInfo:
        window = self.app.reset_window()
        self._snapshot = None
        return window

    # --- observation -----------------------------------------------------
    def snapshot(
        self,
        *,
        elements: bool = True,
        query: str | None = None,
        max_elements: int = 600,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "pid": self.app.pid,
            "window_id": self.app.window.window_id,
            "include_screenshot": False,
            "tree_format": "elements" if elements else "markdown",
            "max_elements": max_elements,
        }
        if query:
            args["query"] = query
        if timeout_ms is not None:
            args["timeout_ms"] = timeout_ms
        data = self.call("get_window_state", **args)
        if data.get("degraded_reason") == "screen_locked":
            raise ScreenLocked("get_window_state reported degraded_reason='screen_locked'")
        if data.get("truncation_reason") in {"timeout", "app_lookup_timeout"} and timeout_ms is None:
            retry_args = dict(args)
            retry_args["timeout_ms"] = 5000
            retry_args["max_elements"] = max(max_elements, 800)
            data = self.call("get_window_state", **retry_args)
            if data.get("degraded_reason") == "screen_locked":
                raise ScreenLocked("get_window_state reported degraded_reason='screen_locked'")
        self._snapshot = data
        return data

    def ax(self) -> AXApp:
        return AXApp(self.app.pid, self.app.window.window_id)

    def locate_label(self, label: str, role: str = "AXButton") -> Located:
        """Target apps without an accessibilityIdentifier: match role + label."""
        return self.locate(identifier=None, role=role, label=label)

    def text(self, role: str | None = None, *, include_labels: bool = True) -> list[str]:
        """Text content in tree order: static text, text areas, fields, and headings.

        Raw AXValue walking also returns scrollbar geometry and duplicate editor
        projections; this filters to text-bearing roles and falls back to AXTitle/
        AXDescription when SwiftUI exposes static text only via label.
        """
        roles = {role} if role else {"AXStaticText", "AXTextArea", "AXTextField", "AXHeading"}
        seen: list[str] = []
        for hit in self.ax().walk():
            if hit.role not in roles:
                continue
            raw = hit.value if hit.value not in (None, "") else (hit.label if include_labels and hit.label else None)
            if raw in (None, ""):
                continue
            value = str(raw)
            if value not in seen:
                seen.append(value)
        return seen

    def labels(self, role: str | None = None) -> list[str]:
        """Unique non-empty AX labels (AXTitle / AXDescription) in tree order."""
        seen: list[str] = []
        for hit in self.ax().walk():
            if role is not None and hit.role != role:
                continue
            if hit.label and hit.label not in seen:
                seen.append(hit.label)
        return seen

    def values(self, role: str) -> list[str]:
        """Every non-empty AXValue for one role, duplicates removed."""
        out: list[str] = []
        for hit in self.ax().walk():
            if hit.role == role and hit.value not in (None, ""):
                value = str(hit.value)
                if value not in out:
                    out.append(value)
        return out

    def has_label(self, label: str, role: str | None = None) -> bool:
        return any(
            hit.label and label.lower() in hit.label.lower() and (role is None or hit.role == role)
            for hit in self.ax().walk()
        )

    def has_text(self, needle: str) -> bool:
        return any(needle.lower() in value.lower() for value in self.text())

    def locate(self, identifier: str | None = None, role: str | None = None, label: str | None = None) -> Located:
        """Resolve an accessibilityIdentifier to an action handle.

        Identifier → AX element (this process) → matching driver element by
        role+frame → element_token. Tokens are snapshot-scoped, so a fresh
        snapshot is taken on every locate.
        """
        if identifier is None and label is None:
            raise ElementNotFound("locate() needs an identifier or a label")
        ax = self.ax()
        try:
            hit = ax.find(identifier=identifier, role=role, label=label)
        except ElementNotFound:
            if role is None:
                raise
            # Rows, tabs and static labels often carry no button role. Retry
            # without the role filter, but only accept a unique match.
            matches = [
                candidate
                for candidate in ax.walk()
                if (identifier is None or candidate.identifier == identifier)
                and (label is None or label.lower() in (candidate.label or "").lower())
            ]
            if not matches:
                raise
            if len(matches) > 1:
                labels = sorted({f"{m.role}:{m.label or m.identifier}" for m in matches})[:6]
                raise ElementNotFound(
                    f"{label or identifier} matched {len(matches)} elements with different roles "
                    f"({', '.join(labels)}); pass role= to disambiguate"
                )
            hit = matches[0]
        snap = self.snapshot()
        candidates = []
        for element in snap.get("elements", []):
            frame = element.get("frame") or {}
            if element.get("role") != hit.role:
                continue
            if abs(float(frame.get("x", -999)) - hit.frame[0]) > FRAME_TOLERANCE:
                continue
            if abs(float(frame.get("y", -999)) - hit.frame[1]) > FRAME_TOLERANCE:
                continue
            if abs(float(frame.get("w", -999)) - hit.frame[2]) > FRAME_TOLERANCE:
                continue
            if abs(float(frame.get("h", -999)) - hit.frame[3]) > FRAME_TOLERANCE:
                continue
            candidates.append(element)
        if not candidates:
            return Located(hit=hit, token=None, route="axpress-direct")
        exact = [
            element
            for element in candidates
            if (element.get("label") or "") == hit.label and (element.get("description") or "") == hit.label
        ]
        element = (exact or candidates)[0]
        return Located(hit=hit, token=element["element_token"], route="ax-token", element=element)

    def value(self, identifier: str) -> str | None:
        return self.ax().value(identifier)

    def wait_value(self, identifier: str, equals: str | None = None, contains: str | None = None, timeout: float = 5.0) -> str | None:
        return self.ax().wait_value(identifier, equals=equals, contains=contains, timeout=timeout)

    def assert_value(self, identifier: str, equals: str | None = None, contains: str | None = None, timeout: float = 5.0) -> str:
        return self.ax().assert_value(identifier, equals=equals, contains=contains, timeout=timeout)

    # --- actions ---------------------------------------------------------
    def _target_args(
        self,
        *,
        identifier: str | None = None,
        role: str | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        if identifier is not None or label is not None or role is not None:
            located = self.locate(identifier=identifier, role=role, label=label)
            if located.token:
                return {"element_token": located.token}
        return {"pid": self.app.pid, "window_id": self.app.window.window_id}

    def press(self, identifier: str | None = None, role: str | None = "AXButton", label: str | None = None) -> Located:
        located = self.locate(identifier, role=role, label=label)
        if located.token:
            self.call("click", element_token=located.token)
        elif "AXPress" in located.hit.actions:
            self.ax().press(identifier, hit=located.hit)
            located.route = "axpress-direct"
        else:
            raise ElementNotFound(
                f"{identifier} ({located.hit.role}) has no driver token and no AXPress action; "
                "refusing to guess a click. Add an accessible action or use pixel_click explicitly."
            )
        return located

    def pixel_click(self, x_px: float, y_px: float, *, expect_background: bool = True) -> dict[str, Any]:
        """Background pixel click at window-local screenshot pixels (Canvas/custom views)."""
        window = self.app.window
        scale_x, scale_y = self.app_scale()
        if not (0 <= x_px < window.width * scale_x and 0 <= y_px < window.height * scale_y):
            raise ActionRefused(
                f"pixel_click({x_px:.0f},{y_px:.0f}) is outside window {window.window_id} "
                f"({window.width * scale_x:.0f}x{window.height * scale_y:.0f} px)"
            )
        result = self.call(
            "click",
            pid=self.app.pid,
            window_id=window.window_id,
            x=float(x_px),
            y=float(y_px),
            delivery_mode="background",
        )
        if expect_background and result.get("delivery", {}).get("mode") not in (None, "background"):
            raise ActionRefused(f"pixel click was not delivered in background mode: {result}")
        return result

    def type_text(self, identifier: str, text: str) -> Located:
        located = self.locate(identifier)
        if located.token:
            self.call("type_text", element_token=located.token, text=text)
            return located
        self.ax().set_value(identifier, text)
        located.route = "ax-value"
        return located

    def set_value(self, identifier: str, text: str) -> Located:
        located = self.locate(identifier)
        if located.token:
            self.call("set_value", element_token=located.token, value=text)
            return located
        self.ax().set_value(identifier, text)
        located.route = "ax-value"
        return located

    def press_key(
        self,
        key: str,
        modifiers: Sequence[str] | None = None,
        *,
        identifier: str | None = None,
        role: str | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "key": key,
            "delivery_mode": "background",
            **self._target_args(identifier=identifier, role=role, label=label),
        }
        if modifiers:
            args["modifiers"] = list(modifiers)
        return self.call("press_key", **args)

    def hotkey(
        self,
        keys: Sequence[str],
        *,
        identifier: str | None = None,
        role: str | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "keys": list(keys),
            "delivery_mode": "background",
            **self._target_args(identifier=identifier, role=role, label=label),
        }
        return self.call("hotkey", **args)

    def invoke_menu(self, menu_path: Iterable[str]) -> dict[str, Any]:
        path = list(menu_path)
        return self.call(
            "invoke_menu",
            pid=self.app.pid,
            window_id=self.app.window.window_id,
            path=path,
            delivery_mode="background",
        )

    def scroll(
        self,
        direction: str,
        amount: int = 3,
        *,
        identifier: str | None = None,
        role: str | None = None,
        label: str | None = None,
        by: str = "line",
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "direction": direction,
            "amount": int(amount),
            "by": by,
            "delivery_mode": "background",
            **self._target_args(identifier=identifier, role=role, label=label),
        }
        return self.call("scroll", **args)

    def run_steps(
        self,
        steps: Sequence[dict[str, Any]],
        *,
        delay_ms: int = 0,
        observe: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "pid": self.app.pid,
            "window_id": self.app.window.window_id,
            "steps": list(steps),
            "delivery_mode": "background",
            "foreground_fallback": False,
        }
        if delay_ms:
            args["delay_ms"] = int(delay_ms)
        if observe is not None:
            args["observe"] = dict(observe)
        return self.call("run_steps", **args)

    def verify_state(self, expect: list[dict[str, Any]], timeout_ms: int = 5000) -> dict[str, Any]:
        return self.call(
            "verify_state",
            pid=self.app.pid,
            window_id=self.app.window.window_id,
            expect=expect,
            timeout_ms=timeout_ms,
        )

    def screen_rect_to_pixels(self, frame: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
        window = self.app.window
        scale_x, scale_y = self.app_scale()
        x = (frame[0] - window.x) * scale_x
        y = (frame[1] - window.y) * scale_y
        return (round(x), round(y), round(frame[2] * scale_x), round(frame[3] * scale_y))

    def app_scale(self) -> tuple[float, float]:
        cached = getattr(self, "_scale", None)
        if cached:
            return cached
        image, window = self.app.capture("/tmp/macos-e2e-scale-probe.png")
        scale = (image.width / window.width, image.height / window.height)
        self._scale = scale
        return scale
