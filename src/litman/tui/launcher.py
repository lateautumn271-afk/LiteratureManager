"""TUI launcher: detects textual and fails with an actionable message if absent."""

from __future__ import annotations

import sys

INSTALL_HINT = (
    "Textual 未安装，无法启动工作台。\n"
    "Textual is not installed, so the workbench cannot start.\n"
    "请安装: pip install \"literature-manager[tui]\"  或  pip install \"textual>=8.0\""
)
EXIT_TUI_MISSING = 4


def textual_available() -> bool:
    try:
        import textual  # noqa: F401
    except Exception:  # noqa: BLE001 - a broken install behaves like a missing one
        return False
    return True


def run(portable_root: str | None = None, *, stream=None) -> int:
    """Run the workbench. Returns a deterministic exit code instead of raising."""
    out = stream or sys.stderr
    if portable_root is None:
        from ..portable import default_portable_root
        portable_root = str(default_portable_root())
    if not textual_available():
        print(INSTALL_HINT, file=out)
        return EXIT_TUI_MISSING
    from .app import LitmanApp
    try:
        LitmanApp(portable_root).run()
    except Exception as exc:  # noqa: BLE001 - never traceback at the user
        print("工作台启动失败 / workbench failed: %s: %s" % (type(exc).__name__, exc), file=out)
        return 1
    return 0
