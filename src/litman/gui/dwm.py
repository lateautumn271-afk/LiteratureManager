"""Win32 DWM helpers for the native window shell (V3.0-M1).

Windows 11 exposes the Fluent material system through ``DwmSetWindowAttribute``.
Everything here is best-effort: on Windows 10, on a remote session, or when the
composition engine refuses the attribute, the call returns ``False`` and the
window keeps its default chrome. Nothing raises into the UI.
"""

from __future__ import annotations

import sys

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_SYSTEMBACKDROP_TYPE = 38

CORNER_DEFAULT = 0
CORNER_DO_NOT_ROUND = 1
CORNER_ROUND = 2
CORNER_ROUND_SMALL = 3

BACKDROP_AUTO = 0
BACKDROP_NONE = 1
BACKDROP_MICA = 2
BACKDROP_ACRYLIC = 3
BACKDROP_TABBED = 4

BACKDROP_NAMES = {
    "auto": BACKDROP_AUTO,
    "none": BACKDROP_NONE,
    "solid": BACKDROP_NONE,
    "mica": BACKDROP_MICA,
    "acrylic": BACKDROP_ACRYLIC,
    "tabbed": BACKDROP_TABBED,
}


def available() -> bool:
    return sys.platform == "win32"


def _dwm_set(hwnd: int, attribute: int, value: int) -> bool:
    if not available() or not hwnd:
        return False
    try:
        import ctypes

        dwmapi = ctypes.windll.dwmapi
        data = ctypes.c_int(value)
        result = dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(int(hwnd)), ctypes.c_uint(attribute),
            ctypes.byref(data), ctypes.sizeof(data))
        return result == 0
    except Exception:  # noqa: BLE001 - cosmetics must never break the app
        return False


def set_dark_titlebar(hwnd: int, dark: bool) -> bool:
    return _dwm_set(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, 1 if dark else 0)


def set_corner_preference(hwnd: int, preference: int = CORNER_ROUND) -> bool:
    return _dwm_set(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, int(preference))


def set_backdrop(hwnd: int, kind: str = "mica") -> bool:
    return _dwm_set(hwnd, DWMWA_SYSTEMBACKDROP_TYPE,
                    BACKDROP_NAMES.get(str(kind or "mica").casefold(), BACKDROP_MICA))


def apply_theme(hwnd: int, *, base: str = "light", backdrop: str = "mica") -> dict:
    """Apply title-bar darkness, rounded corners and the backdrop material."""
    dark = str(base or "light").casefold() == "dark"
    return {
        "dark_titlebar": set_dark_titlebar(hwnd, dark),
        "rounded": set_corner_preference(hwnd, CORNER_ROUND),
        "backdrop": set_backdrop(hwnd, backdrop),
    }


def window_handle(window=None) -> int:
    """Best-effort HWND for a pywebview window."""
    if not available():
        return 0
    native = getattr(window, "native", None)
    for accessor in ("Handle", "handle", "hwnd"):
        value = getattr(native, accessor, None)
        if value is None:
            continue
        try:
            handle = int(value.ToInt64()) if hasattr(value, "ToInt64") else int(value)
        except Exception:  # noqa: BLE001
            continue
        if handle:
            return handle
    try:
        import ctypes

        return int(ctypes.windll.user32.FindWindowW(None, "LiteratureManager") or 0)
    except Exception:  # noqa: BLE001
        return 0
