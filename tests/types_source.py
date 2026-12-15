"""Read ``ui/src/types.ts`` the way the compiler does (Wave 45B).

Wave 45B split the original 1,805-line ``ui/src/types.ts`` (122 exports) into
five domain modules under ``ui/src/types/`` and left the original path as a
pure barrel::

    export * from "./types/common";
    export * from "./types/discover";
    ...

The type-contract tests still assert on whole declaration blocks
(``export interface BibRecordDict { ... }``, ``export interface UiSettings {``),
so they need the same text the type checker ends up with rather than the
fifteen lines of the barrel.

This helper inlines the re-exports in declaration order — the same thing
``tsc`` does at compile time — so every existing ``assertIn("interface X", types)``
and every ``types.index("export interface X {")`` keeps working without
rewriting the assertions themselves.

Why the old single-file read is out of date (``AGENTS.md`` §3): the assertions
were never about "the file ``types.ts``", they were about "the module the UI
imports from ``./types``". Splitting the module moved the declarations to
``types/*.ts`` while keeping every import site byte-identical, so the contract
now spans the barrel plus its five targets.
"""

from __future__ import annotations

import re
from pathlib import Path

_EXPORT_RE = re.compile(
    r'^\s*export\s+(?:type\s+)?\*\s+from\s+["\']([^"\']+)["\']\s*;\s*$'
)


def read_types(path: Path | str) -> str:
    """Return ``path`` with every ``export * from "./…"`` replaced by its target."""
    return _expand(Path(path).resolve(), ())


def _resolve(specifier: str, base: Path) -> Path:
    """Resolve a TypeScript module specifier the way Node does.

    ``export * from "./types/common"`` names a module, not a file: the real
    target may be ``types/common.ts`` or ``types/common/index.ts``.
    """
    target = (base.parent / specifier).resolve()
    for candidate in (target, target.with_suffix(".ts"), target / "index.ts"):
        if candidate.is_file():
            return candidate
    return target


def _expand(path: Path, chain: tuple) -> str:
    if path in chain:
        names = " -> ".join(item.name for item in chain + (path,))
        raise RuntimeError("circular re-export: %s" % names)
    if not path.is_file():
        names = " -> ".join(item.name for item in chain + (path,))
        raise FileNotFoundError("missing re-export target: %s" % names)
    out: list = []
    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        match = _EXPORT_RE.match(line)
        if match is None:
            out.append(line)
            continue
        chunk = _expand(_resolve(match.group(1), path), chain + (path,))
        out.append(chunk if chunk.endswith("\n") else chunk + "\n")
    return "".join(out)
