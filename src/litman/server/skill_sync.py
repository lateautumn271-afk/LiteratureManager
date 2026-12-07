"""Portable skill discovery and multi-agent projection (V3.2 Wave 14).

Three questions, answered in one place:

1. *Where are the bundled skills?* — next to the EXEs in a portable deployment
   (``<portable_root>/skills``), inside ``_internal`` for a frozen build
   (``<_MEIPASS>/litman/skills``), or in the repo when running from source
   (``<repo>/skills``). ``bundled_skills_dir`` returns the first one that really
   contains a ``<name>/SKILL.md``.
2. *What is in them?* — ``list_bundled_skills`` reads only the YAML frontmatter
   (``name`` / ``description``) with a stdlib parser: a skill is shipped as data,
   not as an importable package, so pulling PyYAML into a 240 MB bundle for two
   strings would be absurd.
3. *How do the agent CLIs see them?* — ``sync_agent_skills`` copies each bundled
   skill into ``.codebuddy/skills``, ``.claude/skills`` and ``.agents/skills``
   under the workspace, so a zero-config user gets the same capability no matter
   which engine they open.

The invariant that matters most is a *negative* one: **a user-authored custom skill
folder is never deleted, renamed or rewritten.** Only directories whose name is in
the bundled set are candidates, and only those are ever replaced.

Two overwrite policies exist because there are two very different workspaces:

* the **portable root itself** — our workspace, our copies: keep them in sync with
  the bundle on every launch (cheap: identical trees are skipped);
* an **external custom ``campus_lit_dir``** — the user's own folder, possibly with
  hand-edited notes: fill in what is missing, never overwrite what is there.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

#: Where each supported agent engine looks for project-local skills. Relative to
#: the workspace, in the order the projection writes them.
AGENT_SKILL_DIRS: tuple[str, ...] = (
    ".codebuddy/skills",
    ".claude/skills",
    ".agents/skills",
)

#: The skill file every skill directory must contain.
SKILL_FILENAME = "SKILL.md"


class SkillSyncError(RuntimeError):
    """A projection step failed for a reason the caller may want to surface."""


# --------------------------------------------------------------------------- #
# discovery
# --------------------------------------------------------------------------- #


def _has_skill(directory: Path) -> bool:
    """True when ``directory`` holds at least one ``<name>/SKILL.md``."""
    try:
        if not directory.is_dir():
            return False
        for child in directory.iterdir():
            if child.is_dir() and (child / SKILL_FILENAME).is_file():
                return True
    except OSError:
        return False
    return False


def bundled_skills_dir(portable_root: Path | str,
                       *, include_repo_fallback: bool = True) -> Path | None:
    """First existing directory that really contains bundled skills.

    Order: portable bundle (next to the EXEs) → frozen ``_internal`` payload →
    repo ``skills/`` (source mode only). ``include_repo_fallback=False`` is for
    callers that must not confuse "this checkout has skills" with "this
    deployment ships skills" — the diagnostics probe is exactly that caller.
    """
    candidates: list[Path] = []
    text = str(portable_root or "").strip()
    if text:
        candidates.append(Path(text).expanduser() / "skills")
    meipass = str(getattr(sys, "_MEIPASS", "") or "")
    if meipass:
        candidates.append(Path(meipass) / "litman" / "skills")
    if include_repo_fallback:
        candidates.append(Path(__file__).resolve().parents[3] / "skills")

    for candidate in candidates:
        if _has_skill(candidate):
            return candidate
    return None


def parse_skill_frontmatter(text: str) -> dict:
    """Read the ``---`` block of a SKILL.md: flat ``key: value`` pairs only.

    Deliberately not a YAML parser. Skill frontmatter is two short strings; the
    stdlib version cannot fail on a colon inside a description, does not need
    PyYAML in the frozen bundle, and keeps the build lean.
    """
    lines = str(text or "").lstrip("\ufeff").splitlines()
    data: dict[str, str] = {}
    if not lines or lines[0].strip() != "---":
        return data
    for line in lines[1:]:
        stripped = line.strip()
        if stripped == "---":
            break
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition(":")
        if not separator:
            continue
        cleaned = value.strip().strip('"').strip("'")
        data[key.strip().casefold()] = cleaned
    return data


def list_bundled_skills(portable_root: Path | str,
                        *, include_repo_fallback: bool = True) -> list[dict]:
    """Every bundled skill as ``{name, description, dir, skill_md}``, sorted.

    ``name`` comes from the frontmatter when present, falling back to the folder
    name so a malformed skill still shows up (and can be diagnosed) instead of
    disappearing silently.
    """
    root = bundled_skills_dir(portable_root, include_repo_fallback=include_repo_fallback)
    if root is None:
        return []

    found: list[dict] = []
    try:
        children = sorted(
            (child for child in root.iterdir()
             if child.is_dir() and (child / SKILL_FILENAME).is_file()),
            key=lambda path: path.name.casefold())
    except OSError:
        return []

    for child in children:
        skill_md = child / SKILL_FILENAME
        try:
            meta = parse_skill_frontmatter(skill_md.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            meta = {}
        found.append({
            "name": str(meta.get("name") or child.name).strip(),
            "description": str(meta.get("description") or "").strip(),
            "dir": str(child),
            "skill_md": str(skill_md),
        })
    return found


# --------------------------------------------------------------------------- #
# projection
# --------------------------------------------------------------------------- #


def _tree_bytes(directory: Path) -> dict[str, bytes] | None:
    """``relative posix path -> bytes`` for a small tree; ``None`` when unreadable."""
    files: dict[str, bytes] = {}
    try:
        for path in sorted(directory.rglob("*")):
            if not path.is_file():
                continue
            files[path.relative_to(directory).as_posix()] = path.read_bytes()
    except OSError:
        return None
    return files


def _same_tree(source: Path, target: Path) -> bool:
    """Byte-identical trees, so a repeat sync costs one read and writes nothing.

    Size is checked first: a shipped skill is a handful of kilobytes, and this
    avoids reading both sides on a portable USB root where every miss is a real
    disk seek.
    """
    if not (target / SKILL_FILENAME).is_file():
        return False
    source_files = _tree_bytes(source)
    target_files = _tree_bytes(target)
    if source_files is None or target_files is None:
        return False
    if set(source_files) != set(target_files):
        return False
    return all(source_files[rel] == target_files[rel] for rel in source_files)


def _project(source: Path, target: Path) -> None:
    """Replace ``target`` with a fresh copy of ``source``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)


def sync_agent_skills(workspace_dir: Path | str, portable_root: Path | str,
                      *, overwrite_existing: bool | None = None) -> dict:
    """Project bundled skills into every agent skill dir under ``workspace_dir``.

    * ``overwrite_existing=None`` → policy follows the workspace: refresh inside
      the portable root (it is ours), create-if-missing in an external custom
      directory (it is the user's).
    * Repeat calls are idempotent: an identical tree is reported as ``skipped``
      and no file is rewritten.
    * Custom skills (any folder whose name is not a bundled skill) are never
      looked at, never mind deleted.
    """
    workspace = Path(workspace_dir).expanduser().resolve()
    source_root = bundled_skills_dir(portable_root)
    if source_root is None:
        return {"source": "", "workspace": str(workspace), "synced": [], "skipped": []}

    root_text = str(portable_root or "").strip()
    same_root = bool(root_text) and workspace == Path(root_text).expanduser().resolve()
    overwrite = same_root if overwrite_existing is None else bool(overwrite_existing)

    synced: list[dict] = []
    skipped: list[dict] = []

    for skill in list_bundled_skills(portable_root):
        name = str(skill["name"] or "").strip()
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            # A bundled folder name becomes a directory name on disk; refuse to
            # let a malformed frontmatter escape the skills root.
            skipped.append({"name": name, "target": "", "reason": "invalid-name"})
            continue
        source = Path(skill["dir"])
        for relative in AGENT_SKILL_DIRS:
            target = workspace / Path(relative) / name
            if target.exists() and (target / SKILL_FILENAME).is_file():
                if not overwrite:
                    # External custom workspace: a user-edited skill wins.
                    skipped.append({"name": name, "target": str(target),
                                    "reason": "exists"})
                    continue
                if _same_tree(source, target):
                    skipped.append({"name": name, "target": str(target),
                                    "reason": "up-to-date"})
                    continue
            _project(source, target)
            synced.append({"name": name, "target": str(target)})

    return {"source": str(source_root), "workspace": str(workspace),
            "synced": synced, "skipped": skipped}
