"""Portable entry point: `python main.py ...` forwards to the litman CLI."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from litman import cli  # noqa: E402


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] == "--tui":
        rest = [arg for arg in argv if arg != "--tui"]
        from litman.tui.launcher import run
        return run(rest[1] if rest and rest[0] == "--portable-root" and len(rest) > 1 else None)
    return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
