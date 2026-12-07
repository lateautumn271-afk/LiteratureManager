"""Canonical naming and first-author classification (R4-19B / R4-21A / R4-24B / A-11).

Classification comes from the structured author field only. The final filename is
never parsed back to guess a category.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from . import zh_pinyin

DEFAULT_TEMPLATE = "{author} - {year} - {title}.pdf"
ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED = {"con", "prn", "aux", "nul"} | {"com%d" % i for i in range(1, 10)} | \
           {"lpt%d" % i for i in range(1, 10)}
MAX_COMPONENT = 150
MAX_PATH = 240
DIR_CHARS = 2


class NamingError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Naming:
    directory: str
    filename: str
    relative_path: str


def fold_author(name: str) -> str:
    decomposed = unicodedata.normalize("NFKD", name or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


#: A DOI at the head of the field: ``10.1666/0094-8373(2003)029`` and friends.
_AUTHOR_DOI_RE = re.compile(r"^10\.\d{4,9}", re.IGNORECASE)
#: Characters that never occur in a family name but do occur in identifiers.
_AUTHOR_BAD_CHARS_RE = re.compile(r"[\d_\[\]/\\]")
_AUTHOR_URL_RE = re.compile(r"https?://", re.IGNORECASE)


def is_valid_author_name(author: str) -> bool:
    """Can this be a first author's family name at all?

    Rejects identifiers that used to slip through when a filename was parsed as
    ``Author (Year) Title``: a SICI DOI such as
    ``10.1666_0094-8373(2003)029_0468_clofrt_2.0.co;2`` produced the folder
    ``10`` and a file name beginning with the DOI. Hyphens, apostrophes,
    particles, diacritics and CJK are fine — none of them needs a digit.
    """
    text = str(author or "").strip()
    if not text:
        return False
    if _AUTHOR_DOI_RE.match(text):
        return False
    if _AUTHOR_BAD_CHARS_RE.search(text):
        return False
    if _AUTHOR_URL_RE.search(text):
        return False
    return any(ch.isalpha() for ch in text)


def sanitize_component(text: str, *, fallback: str = "untitled") -> str:
    cleaned = ILLEGAL.sub(" ", fold_author(text)).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.strip(" .")
    if not cleaned:
        cleaned = fallback
    if cleaned.split(".")[0].lower() in RESERVED:
        cleaned = "_" + cleaned
    return cleaned[:MAX_COMPONENT].strip(" .") or fallback


def classify_directory(author: str) -> str:
    """First two letters of the folded family name, e.g. Zhang -> Zh.

    A Chinese name is bucketed by its **surname reading**, not by its first
    character: ``张``→``Zh``, ``王``→``Wa``, ``曾``→``Ze`` (not ``Ce``),
    ``欧阳``→``Ou``. That keeps ``张三`` and ``Zhang`` in the same folder, which
    is what makes a mixed Chinese/English library browseable. A surname outside
    the built-in table falls back to its single leading character — never to a
    two-character "surname" made of the given name.
    """
    text = str(author or "").strip()
    if not text:
        raise NamingError("E_AUTHOR_MISSING", "author field has no usable characters")
    if not is_valid_author_name(text):
        # Refusing here is what keeps ``plan_organize`` from creating a ``10/``
        # folder: the caller turns this into ``review_required``.
        raise NamingError("E_AUTHOR_INVALID", "author field is not a name: %s" % text[:60])
    folded = "".join(ch for ch in fold_author(text) if ch.isalnum())
    if not folded:
        raise NamingError("E_AUTHOR_MISSING", "author field has no usable characters")
    if zh_pinyin.has_cjk(folded):
        bucket = zh_pinyin.zh_surname_bucket(text)
        if bucket:
            return bucket
        return folded[:1]
    head = folded[:DIR_CHARS]
    return head[:1].upper() + head[1:]


def resolve_author(target, *, editor: str | None = None, institution: str | None = None) -> str:
    """First author, then editor/institution as documented fallbacks; never invented."""
    rejected = ""
    for candidate in (target.first_author_family, editor, institution):
        text = str(candidate or "").strip()
        if not text:
            continue
        if is_valid_author_name(text):
            return text
        rejected = rejected or text
    if rejected:
        raise NamingError("E_AUTHOR_INVALID",
                          "author field is not a name: %s" % rejected[:60])
    raise NamingError("E_AUTHOR_MISSING",
                      "no first author, editor or institution; refusing to invent one")


def doi_suffix(doi: str | None) -> str:
    if not doi:
        return ""
    return " [doi-%s]" % hashlib.sha256(doi.strip().lower().encode("utf-8")).hexdigest()[:8]


def _truncate_for_path(directory: Path, filename: str) -> str:
    stem, dot, ext = filename.rpartition(".")
    if not dot:
        stem, ext = filename, "pdf"
    budget = MAX_PATH - len(str(directory)) - 1
    if budget < 20:
        raise NamingError("E_PATH_TOO_LONG", "target directory leaves no room for a filename")
    allowed_stem = min(len(stem), max(10, budget - len(ext) - 1))
    return "%s.%s" % (stem[:allowed_stem].strip(" ."), ext)


def build_name(target, *, template: str | None = None, editor: str | None = None,
               institution: str | None = None) -> Naming:
    author = resolve_author(target, editor=editor, institution=institution)
    title = sanitize_component(target.title or "", fallback="untitled")
    year = str(target.year) if target.year else "nd"
    pattern = template or DEFAULT_TEMPLATE
    try:
        filename = pattern.format(author=sanitize_component(author), year=year, title=title,
                                  kind=target.kind, doi=sanitize_component(target.doi or "no-doi"))
    except (KeyError, IndexError) as exc:
        raise NamingError("E_TEMPLATE", "unsupported placeholder: %s" % exc) from exc
    filename = sanitize_component(filename, fallback="untitled.pdf")
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"
    directory = classify_directory(author)
    return Naming(directory=directory, filename=filename, relative_path=directory + "/" + filename)


def resolve_target_path(library_root: Path, naming: Naming, *, doi: str | None,
                        same_work: bool = False) -> Path:
    """Pick a path that never overwrites a different work (A-11)."""
    target_dir = library_root / naming.directory
    target_dir.mkdir(parents=True, exist_ok=True)
    candidate = target_dir / _truncate_for_path(target_dir, naming.filename)
    if not candidate.exists() or same_work:
        return candidate
    stem = candidate.stem
    suffix = doi_suffix(doi) or " [dup]"
    return target_dir / _truncate_for_path(target_dir, stem + suffix + ".pdf")
