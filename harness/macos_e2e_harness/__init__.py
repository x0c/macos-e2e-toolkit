"""Shared test harness for local macOS Swift E2E runs.

Design contract:
  * Observation and input never touch the physical cursor or the frontmost app.
  * Every window operation names an explicit pid + window_id.
  * Assertions are deterministic: accessibility state first, window pixels second.
  * Any operation that would need foreground activation fails closed.

See ~/.macos-e2e-toolkit/SKILL.md for the operating procedure.
"""

from .errors import (
    ActionRefused,
    CaptureError,
    CuaError,
    E2EError,
    ElementNotFound,
    EnvironmentBlocked,
    FocusViolation,
    OffSpaceError,
    PermissionMissing,
    ScreenLocked,
    WindowMinimized,
    WindowNotFound,
)
from .guard import FocusGuard, sample_focus
from .windows import (
    WindowInfo,
    capture_window,
    display_scale,
    ensure_session_unlocked,
    find_window,
    is_screen_locked,
    list_app_windows,
    list_windows,
    main_window,
    occlusion_ratio,
    session_lock_status,
)
from .ax import AXApp, AXHit
from .app_lifecycle import AppLifecycle, LaunchResult
from .safe_driver import SafeDriver
from .vision import RunRecorder, Shot, Vision, DiffResult

__all__ = [
    "ActionRefused",
    "AppLifecycle",
    "AXApp",
    "AXHit",
    "CaptureError",
    "CuaError",
    "DiffResult",
    "E2EError",
    "ElementNotFound",
    "EnvironmentBlocked",
    "FocusGuard",
    "FocusViolation",
    "LaunchResult",
    "OffSpaceError",
    "PermissionMissing",
    "RunRecorder",
    "SafeDriver",
    "ScreenLocked",
    "Shot",
    "Vision",
    "WindowInfo",
    "WindowMinimized",
    "WindowNotFound",
    "capture_window",
    "display_scale",
    "ensure_session_unlocked",
    "find_window",
    "is_screen_locked",
    "list_app_windows",
    "list_windows",
    "main_window",
    "occlusion_ratio",
    "sample_focus",
    "session_lock_status",
]

__version__ = "0.2.0"
