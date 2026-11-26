"""Thin, verified client for the `cua-driver` CLI.

Only the CLI surface is used (`cua-driver call <tool> '<json>'`). The daemon is
started from the calling terminal on purpose: on macOS 26+ the driver inherits
that terminal's Accessibility and Screen Recording grants, so no new TCC prompt
is required and no third-party binary is given standing screen access.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from .errors import ActionRefused, CuaError, ElementNotFound, OffSpaceError, ScreenLocked

BUNDLED_BIN = Path("/Applications/CuaDriver.app/Contents/MacOS/cua-driver")
DEFAULT_SOCKET = Path.home() / "Library" / "Caches" / "cua-driver" / "cua-driver.sock"
DEFAULT_SESSION = "macos-e2e"

# Enforced at the transport, so no caller (SafeDriver, raw CuaDriver, a test
# helper) can reach a tool that moves the hardware cursor, fronts a window, or
# addresses the whole desktop.
FORBIDDEN_TOOLS = {
    "move_cursor", "bring_to_front", "drag", "right_drag",
    "get_desktop_state", "page", "run_script", "right_click",
    "clipboard_write", "set_config",
}
ALLOWED_TOOLS = {
    "list_apps", "list_windows", "launch_app", "kill_app", "get_window_state",
    "get_screen_size", "click", "double_click", "type_text", "set_value",
    "press_key", "hotkey", "invoke_menu", "scroll", "run_steps",
    "set_window_frame", "verify_state", "zoom",
    "start_session", "end_session",
}
READ_ONLY_TOOLS = {
    "list_apps", "list_windows", "get_window_state", "get_screen_size",
    "verify_state", "zoom",
}
SAFE_KEYS = {
    "return", "enter", "tab", "escape", "space", "delete", "backspace",
    "up", "down", "left", "right", "home", "end", "pageup", "pagedown",
    *(f"f{i}" for i in range(1, 13)),
}
_MOD_ALIASES = {
    "command": "cmd",
    "control": "ctrl",
    "alt": "option",
}
DANGEROUS_HOTKEYS = {
    frozenset({"cmd", "q"}),
    frozenset({"cmd", "tab"}),
    frozenset({"cmd", "shift", "tab"}),
    frozenset({"cmd", "h"}),
    frozenset({"cmd", "option", "h"}),
    frozenset({"cmd", "m"}),
    frozenset({"cmd", "option", "m"}),
    frozenset({"cmd", "space"}),
    frozenset({"ctrl", "space"}),
    frozenset({"cmd", "option", "esc"}),
    frozenset({"cmd", "option", "escape"}),
    frozenset({"cmd", "ctrl", "q"}),
    frozenset({"ctrl", "left"}),
    frozenset({"ctrl", "right"}),
    frozenset({"ctrl", "up"}),
    frozenset({"ctrl", "down"}),
    frozenset({"cmd", "shift", "g"}),
}
_STALE_ELEMENT_CODES = {
    "stale_element_token", "element_not_found", "unknown_element", "stale_bare_row",
}
_SOCKET_ERROR_MARKERS = (
    "daemon transport error",
    "no such file or directory",
    "connection refused",
    "cua-driver.sock",
)


def _normalize_key_token(token: str) -> str:
    cleaned = str(token).lower().strip()
    return _MOD_ALIASES.get(cleaned, cleaned)


def _is_allowed_key_name(key: str) -> bool:
    lower = key.lower().strip()
    if lower in SAFE_KEYS:
        return True
    stripped = key.strip()
    return len(stripped) == 1 and 0x20 <= ord(stripped) <= 0x7E


def _extract_step_tool_and_args(step: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    if "tool" in step:
        tool = str(step["tool"])
        if isinstance(step.get("args"), dict):
            return tool, dict(step["args"])
        inline = {k: v for k, v in step.items() if k not in {"tool", "wait_for", "expect", "timeout_ms"}}
        return tool, inline
    for key in step:
        if key in ALLOWED_TOOLS or key in FORBIDDEN_TOOLS:
            val = step[key]
            return key, dict(val) if isinstance(val, dict) else {}
    return None, {}


def assert_tool_allowed(tool: str, arguments: dict[str, Any]) -> None:
    if tool in FORBIDDEN_TOOLS:
        raise ActionRefused(
            f"{tool} is banned by the harness: it can move the physical cursor or change focus. "
            "Use an element_token AX action, background press_key/hotkey/invoke_menu, or a background pixel click instead."
        )
    if tool not in ALLOWED_TOOLS:
        raise ActionRefused(f"{tool} is not on the harness tool allowlist")
    if arguments.get("delivery_mode") == "foreground":
        raise ActionRefused("delivery_mode=foreground is banned: it steals the owner's focus")
    if arguments.get("foreground_fallback") is True:
        raise ActionRefused("foreground_fallback=True is banned: background harness must fail closed")
    if arguments.get("scope") == "desktop":
        raise ActionRefused("desktop-scope input is banned: it addresses the whole screen")
    target = arguments.get("target")
    if isinstance(target, dict) and target.get("kind") == "desktop":
        raise ActionRefused("desktop-kind target is banned: it addresses the whole screen")

    if tool == "press_key":
        key = str(arguments.get("key", ""))
        if not _is_allowed_key_name(key):
            raise ActionRefused(f"press_key({key!r}) is not an allowed background key")
        modifiers = arguments.get("modifiers") or []
        if not isinstance(modifiers, (list, tuple)):
            raise ActionRefused("press_key modifiers must be a list")
        combo = frozenset([*(_normalize_key_token(m) for m in modifiers), _normalize_key_token(key)])
        if combo in DANGEROUS_HOTKEYS:
            raise ActionRefused(f"press_key combo {sorted(combo)} is banned: can switch focus, app, Space, or quit")

    elif tool == "hotkey":
        keys = arguments.get("keys")
        if not isinstance(keys, (list, tuple)) or len(keys) < 2:
            raise ActionRefused("hotkey requires a 'keys' list with modifier(s) and a key")
        norm = [_normalize_key_token(k) for k in keys]
        if not norm[-1] or not _is_allowed_key_name(str(keys[-1])):
            raise ActionRefused(f"hotkey target key {keys[-1]!r} is not an allowed background key")
        combo = frozenset(norm)
        if combo in DANGEROUS_HOTKEYS:
            raise ActionRefused(f"hotkey {list(keys)!r} is banned: can switch focus, app, Space, or quit")

    elif tool == "invoke_menu":
        if "menu_path" in arguments and "path" not in arguments:
            raise ActionRefused("invoke_menu requires 'path' (list of menu labels), not 'menu_path'")
        path = arguments.get("path")
        if not isinstance(path, (list, tuple)) or not path or not all(isinstance(p, str) and p.strip() for p in path):
            raise ActionRefused("invoke_menu requires a non-empty 'path' list of menu labels")

    elif tool == "run_steps":
        steps = arguments.get("steps")
        if not isinstance(steps, (list, tuple)) or not steps:
            raise ActionRefused("run_steps requires a non-empty 'steps' list")
        for idx, step in enumerate(steps):
            if not isinstance(step, dict):
                raise ActionRefused(f"run_steps step[{idx}] must be a dict")
            step_tool, step_args = _extract_step_tool_and_args(step)
            if step_tool is None:
                if "wait_for" in step or "expect" in step:
                    if step.get("delivery_mode") == "foreground" or step.get("scope") == "desktop":
                        raise ActionRefused(f"run_steps step[{idx}] uses banned foreground/desktop mode")
                    continue
                raise ActionRefused(f"run_steps step[{idx}] has no recognized tool")
            if step_tool == "run_steps":
                raise ActionRefused("nested run_steps is not allowed")
            assert_tool_allowed(step_tool, step_args)


def find_binary() -> str | None:
    found = shutil.which("cua-driver")
    if found:
        return found
    if BUNDLED_BIN.exists():
        return str(BUNDLED_BIN)
    return None


def _parse_socket_path(status_text: str) -> Path:
    match = re.search(r"^\s*socket:\s*(.+?)\s*$", status_text, re.MULTILINE)
    if match:
        return Path(match.group(1)).expanduser()
    return DEFAULT_SOCKET


class CuaDriver:
    """JSON-in/JSON-out wrapper with an explicit session label.

    The session label is not cosmetic: snapshots are scoped to a transport
    lease, so two separate `cua-driver call` processes only share an
    element_token when both pass the same `session` value.
    """

    def __init__(
        self,
        session: str = DEFAULT_SESSION,
        binary: str | None = None,
        timeout: float = 60.0,
        log_path: Path | None = None,
    ) -> None:
        self.session = session
        self.binary = binary or find_binary()
        self.timeout = timeout
        self.log_path = log_path or Path.home() / ".cache" / "macos-e2e" / "cua-driver.log"

    # --- lifecycle -------------------------------------------------------
    def require(self) -> str:
        if not self.binary:
            raise CuaError(
                "cua-driver is not installed. Install it with:\n"
                "  /bin/bash -c \"$(curl -fsSL https://cua.ai/driver/install.sh)\"\n"
                "then run `cua-driver permissions grant` once."
            )
        return self.binary

    def status(self) -> str:
        binary = self.require()
        proc = subprocess.run([binary, "status"], capture_output=True, text=True, timeout=30)
        return (proc.stdout or proc.stderr or "").strip()

    def socket_path(self) -> Path:
        return _parse_socket_path(self.status())

    def socket_healthy(self) -> bool:
        txt = self.status()
        if "is running" not in txt:
            return False
        return _parse_socket_path(txt).exists()

    def daemon_running(self) -> bool:
        return self.socket_healthy()

    def _cleanup_stale_daemons(self, binary: str) -> None:
        subprocess.run([binary, "stop"], capture_output=True, text=True, timeout=20)
        pgrep = subprocess.run(["pgrep", "-f", r"cua-driver.*serve"], capture_output=True, text=True, timeout=10)
        pids: list[int] = []
        for line in (pgrep.stdout or "").splitlines():
            line = line.strip()
            if line.isdigit():
                pid = int(line)
                if pid != os.getpid():
                    pids.append(pid)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.time() + 2.0
        while pids and time.time() < deadline:
            alive = []
            for pid in pids:
                try:
                    os.kill(pid, 0)
                    alive.append(pid)
                except ProcessLookupError:
                    pass
            if not alive:
                break
            pids = alive
            time.sleep(0.1)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if DEFAULT_SOCKET.exists():
            try:
                DEFAULT_SOCKET.unlink()
            except OSError:
                pass

    def ensure_daemon(self, wait: float = 12.0) -> None:
        binary = self.require()
        if self.socket_healthy():
            return
        self._cleanup_stale_daemons(binary)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("ab") as log:
            subprocess.Popen(
                [binary, "serve"],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                cwd=str(Path.home()),
            )
        deadline = time.time() + wait
        while time.time() < deadline:
            if self.socket_healthy():
                return
            time.sleep(0.25)
        raise CuaError(f"cua-driver daemon did not become healthy (socket missing); see {self.log_path}")

    def stop_daemon(self) -> None:
        if not self.binary:
            return
        subprocess.run([self.binary, "stop"], capture_output=True, text=True, timeout=20)

    # --- calls -----------------------------------------------------------
    def call(self, tool: str, /, **arguments: Any) -> dict[str, Any]:
        assert_tool_allowed(tool, arguments)
        return self._call(tool, dict(arguments))

    @staticmethod
    def _raise_for_refusal(tool: str, code: str, message: str, hint: str = "") -> None:
        detail = f"{tool} refused [{code}]: {message}" + (f" (hint: {hint})" if hint else "")
        if code == "screen_locked":
            raise ScreenLocked(detail)
        if code == "off_space_or_ax_unresolved":
            raise OffSpaceError(detail)
        if code in _STALE_ELEMENT_CODES:
            raise ElementNotFound(detail)
        raise ActionRefused(detail)

    def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        binary = self.require()
        daemon_retry = bool(arguments.pop("_daemon_retry", False))
        session_retry = bool(arguments.pop("_session_retry", False))
        arguments.setdefault("session", self.session)
        payload = json.dumps(arguments, separators=(",", ":"))
        proc = subprocess.run(
            [binary, "call", tool, payload],
            capture_output=True,
            text=True,
            timeout=self.timeout,
        )
        out = (proc.stdout or "").strip()
        err_text = (proc.stderr or "").strip()
        combined_lower = f"{out}\n{err_text}".lower()

        if proc.returncode != 0 and any(m in combined_lower for m in _SOCKET_ERROR_MARKERS):
            if tool in READ_ONLY_TOOLS and not daemon_retry:
                self.ensure_daemon()
                retry = dict(arguments)
                retry["_daemon_retry"] = True
                return self._call(tool, retry)
            raise CuaError(f"cua-driver {tool} transport failed (exit {proc.returncode}): {out or err_text}")

        if not out:
            detail = err_text or "no output"
            raise CuaError(f"cua-driver {tool} produced no output: {detail}")

        try:
            data = json.loads(out)
        except json.JSONDecodeError as exc:
            if "-25204" in out or "cannotcomplete" in out.lower():
                raise CuaError(
                    f"cua-driver {tool} failed with macOS AX -25204 (cannotComplete; "
                    f"app busy or off-Space): {out[:500]}"
                ) from exc
            raise CuaError(f"cua-driver {tool} failed (exit {proc.returncode}, non-JSON): {out[:500]}") from exc

        if isinstance(data, dict):
            refusal = data.get("refusal")
            if isinstance(refusal, dict):
                code = str(refusal.get("code") or "")
                msg = str(refusal.get("message") or "")
                hint = str(refusal.get("hint") or data.get("hint") or "")
                if code == "session_ended" and not session_retry:
                    self.call("start_session")
                    retry = dict(arguments)
                    retry["_session_retry"] = True
                    return self._call(tool, retry)
                self._raise_for_refusal(tool, code, msg, hint)
            if data.get("effect") == "refused" or (proc.returncode != 0 and data.get("code")):
                code = str(data.get("code") or "refused")
                msg = str(data.get("reason") or data.get("message") or out[:400])
                hint = str(data.get("hint") or "")
                if code == "session_ended" and not session_retry:
                    self.call("start_session")
                    retry = dict(arguments)
                    retry["_session_retry"] = True
                    return self._call(tool, retry)
                self._raise_for_refusal(tool, code, msg, hint)

        if proc.returncode != 0:
            raise CuaError(f"cua-driver {tool} exited {proc.returncode}: {out[:600]}")
        return data

    def permissions(self) -> dict[str, Any]:
        """Best-effort read of `cua-driver permissions status --json` (fallback text)."""
        binary = self.require()
        proc = subprocess.run(
            [binary, "permissions", "status", "--json"], capture_output=True, text=True, timeout=30
        )
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and out.startswith("{"):
            try:
                parsed = json.loads(out)
                return {
                    "accessibility": bool(parsed.get("accessibility")),
                    "screen_recording": bool(parsed.get("screen_recording")),
                    "raw": out,
                }
            except json.JSONDecodeError:
                pass
        proc_txt = subprocess.run(
            [binary, "permissions", "status"], capture_output=True, text=True, timeout=30
        )
        text = f"{proc_txt.stdout}\n{proc_txt.stderr}".lower()
        return {
            "accessibility": "accessibility" in text and "✅ on" in text,
            "screen_recording": "screen recording" in text and "✅ on" in text,
            "raw": text.strip(),
        }

    def env_base(self) -> dict[str, str]:
        env = dict(os.environ)
        env.setdefault("MACOS_E2E_SESSION", self.session)
        return env
