"""Entry point for ``LiteratureManager.exe`` — the windowed desktop app.

PyInstaller produces two executables from the same portable tree:

* ``LiteratureManager.exe`` (this file) — ``console=False``: a double-click opens
  the Win11 window and nothing else. No black console flashing behind the app,
  so a first-time user cannot mistake it for a broken program;
* ``litman-cli.exe`` (``main.py``) — ``console=True``: a real stdout/stderr for
  terminals, scripts, CodeBuddy and Codex, plus every CLI subcommand.

Both share a single ``_internal/`` directory, so the suite is still a
copy-and-go folder.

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
