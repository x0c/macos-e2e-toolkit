"""Typed failures so tests can distinguish a product bug from a harness problem."""


class E2EError(RuntimeError):
    """Base class for every harness failure."""


class EnvironmentBlocked(E2EError):
    """The host GUI environment cannot serve background observation/input right now."""


class ScreenLocked(EnvironmentBlocked):
    """The macOS session is locked or at loginwindow, hiding windows from AX/capture."""


class OffSpaceError(EnvironmentBlocked):
    """The target window is on another Space or its AX surface is unresolved."""


class CuaError(E2EError):
    """cua-driver is missing, not running, or returned an error."""


class PermissionMissing(E2EError):
    """Accessibility or Screen Recording is not granted to this execution host."""


class FocusViolation(E2EError):
    """The physical cursor moved or the frontmost app changed during an action."""


class WindowNotFound(E2EError):
    """No usable window belongs to the target pid or matched the selector."""


class WindowMinimized(E2EError):
    """The window is minimized or off the current Space, so it has no drawable buffer."""


class ElementNotFound(E2EError):
    """No accessibility element matched the requested identifier/role/label."""


class ActionRefused(E2EError):
    """The driver or harness policy refused the requested action."""


class CaptureError(E2EError):
    """Window capture failed, returned blank pixels, or disagreed with window geometry."""
