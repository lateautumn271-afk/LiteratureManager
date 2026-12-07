"""Read ``ui/src/styles/app.css`` the way the bundler does (Wave 13).

Wave 13 split the original 3,967-line stylesheet into eleven modules behind an
``@import`` entry point. The layout contract tests still assert on whole
selector blocks (``.content { ... }``, ``@container (max-width: 860px)``), so
they need the same text a browser ends up with rather than the twenty-three
lines of the entry file.

This helper inlines the imports in declaration order, which is also the cascade
order — the same thing Vite does at build time, and the reason the built
``index-*.css`` is byte-identical to the pre-split build.
"""

from __future__ import annotations

import re
from pathlib import Path

_IMPORT_RE = re.compile(r'^\s*@import\s+["\']([^"\']+)["\']\s*;\s*$')


def read_stylesheet(path: Path | str) -> str:
    """Return ``path`` with every ``@import`` replaced by the file it names."""
    return _expand(Path(path).resolve(), ())


def _expand(path: Path, chain: tuple) -> str:
    if path in chain:
        names = " -> ".join(item.name for item in chain + (path,))
        raise RuntimeError("circular @import: %s" % names)
    if not path.is_file():
        names = " -> ".join(item.name for item in chain + (path,))
        raise FileNotFoundError("missing @import target: %s" % names)
    out: list = []
    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        match = _IMPORT_RE.match(line)
        if match is None:
            out.append(line)
            continue
        chunk = _expand((path.parent / match.group(1)).resolve(), chain + (path,))
        out.append(chunk if chunk.endswith("\n") else chunk + "\n")
    return "".join(out)
