"""Second gate: bibliographic identity, with the evidence spelled out (R1-03/R3-12C/R6-38C).

Never returns a bare score. Every decision carries the extracted values and the
field-level comparisons that produced it, so a reviewer can re-check by hand.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from ..intake import doi as doi_mod

KINDS = ("ARTICLE", "BOOK", "CHAPTER")
TITLE_MATCH_THRESHOLD = 0.85

# R1-03 / V2.2-T1：HAL / 机构库封面页常把 DOI 包在 Unicode 括号里（⟨10.x/y⟩）。
# `intake/doi.py` 的 S0–S7 契约是冻结的，所以只在这一层做"喂进去之前先洗一遍"。
WRAPPER_CHARS = "⟨⟩⟪⟫〈〉《》【】「」『』"
_WRAPPER_RE = re.compile("[%s]" % re.escape(WRAPPER_CHARS))
# 尾部残留：NFKC 之后可能仍粘着 `⟩` `》` `）」` 这类非 ASCII 标点。
_TRAILING_WRAPPER_RE = re.compile(
    "[%s<>\\[\\](){}.,;:،。；：、·]+$" % re.escape(WRAPPER_CHARS))

# 数据 / 软件仓储的 DOI：它们指向"论文的配套数据"，不是论文本身。
# 封面页同时印着论文 DOI 与数据集 DOI 时，后者不该被当成"DOI 冲突"一票否决。
DATA_REPO_DOI_PREFIXES = (
    "10.5061/dryad", "10.5281/zenodo", "10.6084/", "10.7927/", "10.17632/",
    "10.15468/", "10.5066/", "10.17605/osf.io", "10.7910/dvn", "10.1594/pangaea",
)

ISBN10 = re.compile(r"\b(\d{9}[\dXx])\b")
ISBN13 = re.compile(r"\b(97[89]\d{10})\b")
EDITION = re.compile(r"\b(\d{1,2})\s*(?:st|nd|rd|th)?\s*(?:ed\.?|edition)\b|第\s*(\d{1,2})\s*版", re.I)
CHAPTER = re.compile(r"^\s*(chapter|ch\.)\s*(\d{1,3})\b", re.I | re.M)
YEAR = re.compile(r"\b(1[5-9]\d{2}|20\d{2})\b")


@dataclass(frozen=True)
class WorkTarget:
    doi: str | None = None
    title: str | None = None
    first_author_family: str | None = None
    year: int | None = None
    kind: str = "ARTICLE"
    isbn: str | None = None
    edition: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError("kind must be one of %s" % (KINDS,))


@dataclass
class IdentityResult:
    method: str
    evidence: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"method": self.method, "evidence": self.evidence}


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _words(text: str) -> list:
    return [w for w in re.split(r"[^0-9a-z\u4e00-\u9fff]+", _fold(text)) if w]


def title_similarity(left: str | None, right: str | None) -> float:
    """Token-containment ratio; deliberately conservative and explainable."""
    a, b = _words(left or ""), _words(right or "")
    if not a or not b:
        return 0.0
    left_set, right_set = set(a), set(b)
    overlap = len(left_set & right_set)
    return overlap / max(len(left_set), len(right_set))


def normalize_isbn(value: str | None) -> str | None:
    if not value:
        return None
    digits = re.sub(r"[^0-9Xx]", "", value).upper()
    if len(digits) == 10:
        total = sum((10 - index) * (10 if ch == "X" else int(ch)) for index, ch in enumerate(digits))
        if total % 11:
            return None
        body = "978" + digits[:9]
        check = (10 - sum((1 if i % 2 == 0 else 3) * int(ch) for i, ch in enumerate(body)) % 10) % 10
        return body + str(check)
    if len(digits) == 13:
        total = sum((1 if index % 2 == 0 else 3) * int(ch) for index, ch in enumerate(digits))
        return digits if total % 10 == 0 else None
    return None


def sanitize_doi_wrapped_line(line: str) -> str:
    """把 Unicode 包裹符换成空格，别让它们粘进 DOI 键里。"""
    return _WRAPPER_RE.sub(" ", line or "")


def strip_wrapper_edges(key: str) -> str:
    """去掉键首尾残留的包裹符/非 ASCII 标点（不动键内部的合法字符）。"""
    text = (key or "").strip()
    text = text.lstrip(WRAPPER_CHARS)
    return _TRAILING_WRAPPER_RE.sub("", text).strip()


def extract_dois(text: str) -> list:
    found = []
    for line in (text or "").splitlines():
        for item in doi_mod.normalize_line(sanitize_doi_wrapped_line(line)):
            key = strip_wrapper_edges(item.key) if item.key else None
            if key and key not in found:
                found.append(key)
    return found


def is_data_repository_doi(doi: str | None) -> bool:
    """数据集/软件仓储 DOI（Dryad、Zenodo、Figshare、Pangaea…），不是论文本身。"""
    key = (doi or "").strip().lower()
    return bool(key) and any(key.startswith(prefix) for prefix in DATA_REPO_DOI_PREFIXES)


def extract_isbns(text: str) -> list:
    values = []
    for pattern in (ISBN13, ISBN10):
        for match in pattern.findall(text or ""):
            normal = normalize_isbn(match)
            if normal and normal not in values:
                values.append(normal)
    return values


def extract_editions(text: str) -> list:
    found = []
    for match in EDITION.finditer(text or ""):
        number = match.group(1) or match.group(2)
        if number and int(number) not in found:
            found.append(int(number))
    return found


def has_chapter_marker(text: str) -> bool:
    return bool(CHAPTER.search(text or ""))


def _corpus(metadata: dict, text_sample: str) -> str:
    parts = [str(value) for value in (metadata or {}).values() if value]
    parts.append(text_sample or "")
    return "\n".join(parts)


def classify_identity(metadata: dict, text_sample: str, target: WorkTarget,
                      *, page_count: int = 0, has_text_layer: bool = True) -> IdentityResult:
    corpus = _corpus(metadata, text_sample)
    dois = extract_dois(corpus)
    isbns = extract_isbns(corpus)
    editions = extract_editions(corpus)
    chapter = has_chapter_marker(text_sample or corpus)

    target_doi = (target.doi or "").strip().lower() or None
    target_isbn = normalize_isbn(target.isbn)
    target_edition = None
    if target.edition:
        parsed = extract_editions(str(target.edition))
        target_edition = parsed[0] if parsed else None

    # Compare the title against the metadata title and against each short line,
    # then keep the best score: comparing against the whole page would dilute it.
    candidates = []
    meta_title = str((metadata or {}).get("title") or "").strip()
    if meta_title:
        candidates.append(meta_title)
    page_lines = []
    for line in (text_sample or "").splitlines():
        line = line.strip()
        if line:
            page_lines.append(line)
        if 0 < len(line) <= 300:
            candidates.append(line)
    # 长标题在首页常被折成 2–3 行；只比对单行会把分数砍半，因此再追加
    # 连续 2 行 / 3 行的空格拼接窗口（单窗 <= 400 字符，避免把整段正文拼进来）。
    head_lines = page_lines[:40]
    for size in (2, 3):
        for start in range(0, len(head_lines) - size + 1):
            window = " ".join(head_lines[start:start + size])
            if len(window) <= 400:
                candidates.append(window)

    # 逐词换行排版（Elsevier 首页常见：`Winners\n and\n losers\n in\n a\n long-term`）
    # 会让上面 2–3 行窗口只凑到 3 个词，标题分数被稀释成 0.17。这里按**词**而非
    # 按行滑窗：取首页前 1500 字符的词序列（上限 220 词），用目标标题的词数 n
    # 与 n+2（容忍连字符/上标把词拆开）做局部连续窗口，取最大相似度。
    target_word_count = len(_words(target.title or ""))
    if target_word_count >= 4:
        head_words = _words((text_sample or "")[:1500])[:220]
        if head_words:
            for size in (target_word_count, target_word_count + 2):
                if size > len(head_words):
                    continue
                for start in range(0, len(head_words) - size + 1):
                    candidates.append(" ".join(head_words[start:start + size]))

    title_score = max((title_similarity(target.title, c) for c in candidates), default=0.0)
    author_hit = bool(target.first_author_family) and \
        _fold(target.first_author_family) in _fold(corpus)

    # 出版年：先精确匹配；未命中再给 ±1 年（online-first 与卷期印刷年常见跨 1 年）。
    year_exact = bool(target.year) and str(target.year) in corpus
    year_tolerance_used = False
    year_hit = year_exact
    if not year_hit and isinstance(target.year, int) and not isinstance(target.year, bool) \
            and 1000 <= target.year <= 2999:
        for delta in (-1, 1):
            if str(target.year + delta) in corpus:
                year_hit = True
                year_tolerance_used = True
                break
    isbn_hit = bool(target_isbn) and target_isbn in isbns

    evidence = {
        "target": {"doi": target_doi, "title": target.title, "kind": target.kind,
                   "isbn": target_isbn, "edition": target_edition,
                   "year": target.year, "first_author_family": target.first_author_family},
        "extracted": {"dois": dois, "isbns": isbns, "editions": editions,
                      "chapter_marker": chapter, "page_count": page_count,
                      "has_text_layer": has_text_layer},
        "fields": {"title_similarity": round(title_score, 4),
                   "title_threshold": TITLE_MATCH_THRESHOLD,
                   "author_family_found": author_hit, "year_found": year_hit,
                   "year_exact": bool(year_exact),
                   "year_tolerance_used": bool(year_tolerance_used),
                   "isbn_matched": isbn_hit},
    }

    if not has_text_layer:
        evidence["reason"] = "no_text_layer"
        return IdentityResult("INSUFFICIENT_EVIDENCE", evidence)

    # --- conflicts first: a conflict is never downgraded to "match" -----------
    if target_doi and dois and target_doi not in dois:
        # 唯一例外：提取到的**全部**是数据集/软件仓储 DOI，而目标本身不是——
        # 封面页把"论文 DOI + 配套数据 DOI"都印上了，不能因此判成两篇论文。
        only_repositories = all(is_data_repository_doi(found) for found in dois)
        strong_match = (not is_data_repository_doi(target_doi)
                        and only_repositories
                        and len(_words(target.title or "")) >= 4
                        and title_score >= 0.90
                        and author_hit and year_hit)
        if strong_match:
            evidence["ignored_repository_dois"] = list(dois)
        else:
            evidence["reason"] = "doi_conflict"
            evidence["conflict"] = {"target_doi": target_doi, "found_dois": dois}
            return IdentityResult("CONFLICT", evidence)

    if target.kind == "BOOK" and chapter:
        evidence["reason"] = "kind_conflict"
        evidence["conflict"] = {"target_kind": "BOOK", "candidate_looks_like": "CHAPTER"}
        return IdentityResult("CONFLICT", evidence)

    if target.kind == "CHAPTER" and not chapter and target_edition and editions:
        evidence["reason"] = "kind_conflict"
        evidence["conflict"] = {"target_kind": "CHAPTER", "candidate_looks_like": "BOOK"}
        return IdentityResult("CONFLICT", evidence)

    if target_edition is not None and editions and target_edition not in editions:
        evidence["reason"] = "edition_conflict"
        evidence["conflict"] = {"target_edition": target_edition, "found": editions}
        return IdentityResult("CONFLICT", evidence)

    if target_isbn and isbns and target_isbn not in isbns:
        evidence["reason"] = "isbn_conflict"
        evidence["conflict"] = {"target_isbn": target_isbn, "found": isbns}
        return IdentityResult("CONFLICT", evidence)

    # --- positive identification ---------------------------------------------
    if target_doi and target_doi in dois:
        evidence["reason"] = "doi_match"
        return IdentityResult("MATCHED_BY_DOI", evidence)

    title_ok = title_score >= TITLE_MATCH_THRESHOLD
    if (title_ok and author_hit and year_hit) or (isbn_hit and (title_ok or author_hit)):
        evidence["reason"] = "composite_evidence"
        return IdentityResult("MATCHED_BY_COMPOSITE_EVIDENCE", evidence)

    evidence["reason"] = "insufficient_fields"
    return IdentityResult("INSUFFICIENT_EVIDENCE", evidence)
