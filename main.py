"""Portable CLI entry point for ``litman-cli.exe``.

Two doors, one binary:

* **no arguments** — the same Win11 WebView2 window the desktop executable opens,
  so someone who double-clicks the console build still lands somewhere sensible;
* **anything else** — forwarded verbatim to :func:`litman.cli.main`, so every
  subcommand, flag and exit code behaves exactly as documented.

The desktop twin lives in ``ui_main.py`` (``LiteratureManager.exe``: no console
window, double-click only). Both are built from this one tree and share a single
``_internal/`` directory, so the suite stays copy-and-go.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from litman import cli  # noqa: E402


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        from litman.gui.launcher import run
        from litman.portable import default_portable_root

        return run(str(default_portable_root()))
    return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
