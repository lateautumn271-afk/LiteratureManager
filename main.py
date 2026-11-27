"""Portable entry point: `python main.py ...` forwards to the litman CLI."""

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
    if not argv or argv[0] == "--tui":
        from litman.portable import default_portable_root
        from litman.tui.launcher import run

        explicit = _root_from([arg for arg in argv if arg != "--tui"])
        return run(explicit or str(default_portable_root()))
    return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
