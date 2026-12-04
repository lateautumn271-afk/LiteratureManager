"""Portable entry point for ``LiteratureManager.exe``.

Three doors, one binary:

* **no arguments** — the Win11 WebView2 desktop window (V3.0 default);
* **``--tui``** — the original Textual workbench, kept for muscle memory and for
  machines without WebView2 (``--portable-root`` still selects the data root);
* **anything else** — forwarded verbatim to :func:`litman.cli.main`, so every
  existing subcommand, flag and exit code behaves exactly as it did in v2.x.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from litman import cli  # noqa: E402


def _root_from(args: list) -> str | None:
    """Accept both ``--portable-root <dir>`` and ``--portable-root=<dir>``."""
    for index, arg in enumerate(args):
        if arg == "--portable-root" and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith("--portable-root="):
            return arg.split("=", 1)[1]
    return None


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        from litman.gui.launcher import run
        from litman.portable import default_portable_root

        return run(str(default_portable_root()))
    if argv[0] == "--tui":
        from litman.portable import default_portable_root
        from litman.tui.launcher import run

        explicit = _root_from([arg for arg in argv if arg != "--tui"])
        return run(explicit or str(default_portable_root()))
    return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
