"""Read a page's source the way the bundler does (Wave 50A).

Wave 50B is going to split the three giant pages (``DiscoverPage.tsx`` /
``LibraryPage.tsx`` / ``AcquirePage.tsx``) into page-local submodules, the same
way Wave 45B split ``types.ts``. Every UI contract test asserts on *source
text* (``assertIn("const PUBLISHER_INLINE = 4;", page)``), so the moment a
declaration moves into ``./discover/SessionRows.tsx`` those assertions would go
red even though the page still behaves identically.

``read_page_source()`` gives those tests the same view the bundler has: the
entry ``.tsx`` **plus** every module that lives in the page's own subdirectory,
inlined in a deterministic order.

Rules (deliberately narrow — a wrong guess here silently changes what a test
sees, so the boundary is explicit):

* Only relative specifiers are considered (``./…`` / ``../…``). Bare package
  specifiers (``react``, ``lucide-react``) are never touched.
* A module is inlined **only if it resolves inside the page's own
  subdirectory**. By default that is ``<entry dir>/<stem lowercased>/`` with an
  optional ``Page`` / ``Shell`` / ``View`` / ``Panel`` suffix stripped, so
  ``pages/DiscoverPage.tsx`` owns ``pages/discover/`` and ``pages/DemoPage.tsx``
  owns ``pages/demo/``. Pass ``subdirs=`` to override. Shared surfaces
  (``../components/…``, ``../hooks/…``, ``../lib/…``) and sibling pages
  (``./HelpPage``) stay untouched: they are not "this page's body", and
  inlining them would make one page's contract depend on another's edits.
* ``.ts`` / ``.tsx`` / ``/index.ts`` / ``/index.tsx`` all resolve, exactly like
  Node does for an extension-less specifier.
* Every file is inlined **once**, at its first import site (depth-first,
  declaration order). A cycle therefore terminates instead of recursing, and a
  diamond never duplicates a module.
* A page that has not been split yet has no local submodule, so the function
  returns its text **verbatim** — zero side effects, safe to adopt file by file.

Inlined modules are appended after the entry text behind a marker comment
instead of being spliced into the import statement: the entry text itself is
never rewritten, so a test that asserts on the entry's exact import block keeps
passing.
"""

from __future__ import annotations

import re
from pathlib import Path

#: ``import … from "x";`` / ``import "x";`` / ``export … from "x";`` — the
#: braces may span lines, so the pattern runs over the whole text with DOTALL.
_IMPORT_RE = re.compile(
    r"""(?:^|\n)\s*(?:import|export)\b[^;]*?\bfrom\s*["']([^"']+)["']"""
    r"""|(?:^|\n)\s*import\s*["']([^"']+)["']""",
    re.S,
)

_MARKER = "\n/* ---- ui_source: %s ---- */\n"

#: 页面文件名允许带的结尾词：``DiscoverPage.tsx`` 的专属子目录叫 ``discover``。
_SUFFIXES = ("page", "shell", "view", "panel")


def _default_subdirs(entry: Path) -> tuple[str, ...]:
    stem = entry.stem.lower()
    names = [stem]
    for suffix in _SUFFIXES:
        if stem.endswith(suffix) and len(stem) > len(suffix):
            names.append(stem[:-len(suffix)])
    return tuple(dict.fromkeys(names))


def read_page_source(path: Path | str, subdirs: tuple[str, ...] | None = None) -> str:
    """Return ``path``'s text plus every page-local submodule it imports."""
    entry = Path(path).resolve()
    if not entry.is_file():
        raise FileNotFoundError("no such page: %s" % entry)
    if subdirs is None:
        subdirs = _default_subdirs(entry)
    roots = tuple((entry.parent / name).resolve() for name in subdirs)

    out: list[str] = [entry.read_text(encoding="utf-8")]
    seen: set[Path] = {entry}
    queue: list[Path] = [entry]
    while queue:
        current = queue.pop(0)
        for specifier in _specifiers(current.read_text(encoding="utf-8")):
            target = _resolve(specifier, current)
            if target is None or not _inside(target, roots) or target in seen:
                continue
            seen.add(target)
            out.append(_MARKER % specifier)
            out.append(target.read_text(encoding="utf-8"))
            queue.append(target)
    return "".join(out)


def _specifiers(text: str) -> list[str]:
    """Import/export specifiers in declaration order (duplicates kept)."""
    found: list[str] = []
    for match in _IMPORT_RE.finditer(text):
        specifier = match.group(1) or match.group(2)
        if specifier:
            found.append(specifier)
    return found


def _resolve(specifier: str, base: Path) -> Path | None:
    """Resolve a **relative** specifier the way Node does; ``None`` otherwise."""
    if not specifier.startswith(("./", "../")):
        return None
    target = (base.parent / specifier).resolve()
    for candidate in (target, target.with_suffix(".ts"), target.with_suffix(".tsx"),
                      target / "index.ts", target / "index.tsx"):
        if candidate.is_file():
            return candidate
    return None


def _inside(target: Path, roots: tuple[Path, ...]) -> bool:
    """True when ``target`` lives under one of the page's own subdirectories."""
    for root in roots:
        if target == root or root in target.parents:
            return True
    return False
