"""Entry point for ``LiteratureManagerUI.exe`` — the windowed twin.

PyInstaller produces two executables from the same portable tree: the console
``LiteratureManager.exe`` for scripts, terminals and CodeBuddy, and this one for
a double-click with no black console window flashing behind the app. Both share
a single ``_internal/`` directory, so the suite is still a copy-and-go folder.

Kept deliberately tiny: make ``src`` importable in a source checkout, then hand
``sys.argv[1:]`` to :func:`litman.gui.launcher.main`.
"""

from __future__ import annotations

import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    _source = Path(__file__).resolve().parent / "src"
    if str(_source) not in sys.path:
        sys.path.insert(0, str(_source))

from litman.gui.launcher import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
