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
    #: 期刊名 / 卷号 / 页码范围：老扫描件 OCR 漏掉年份时，这三项是**独立**的
    #: 书目证据（不是从标题里推出来的）。全部可选，缺省 None 表示"没有这项证据"。
    journal: str | None = None
    volume: str | None = None
    pages: str | None = None
    #: 学位授予单位（``"北京师范大学"``）。中文硕博论文没有期刊名，封面/页眉上
    #: 印的学校名就是那份"venue"级别的独立证据。
    institution: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError("kind must be one of %s" % (KINDS,))


@dataclass
class IdentityResult:
    method: str
    evidence: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"method": self.method, "evidence": self.evidence}


# 旧 Type1 PDF 常把 "ü" 抽成 "u" + U+00A8（间隔分音符），而不是预组合字符。
# NFKD 会把 U+00A8 拆成「空格 + U+0308」，于是 _fold("Lu\u00a8thi") == "lu thi"，
# 与 "luthi" 完全对不上——姓氏一挂，整条文献就降级成 NEED_REVIEW。
_SPACING_DIACRITICS_RE = re.compile(
    r"(?<=[A-Za-z])[\u00a8\u00b4\u00b8\u02c6\u02da\u02dc](?=[A-Za-z])")


def _strip_spacing_diacritics(text: str) -> str:
    return _SPACING_DIACRITICS_RE.sub("", text or "")


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", _strip_spacing_diacritics(text))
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


#: A run of two or more CJK ideographs. Chinese has no word spaces, so the
#: whitespace splitter above returned *one* token for a whole Chinese title and
#: any two different titles scored 0.0 — a correct Chinese PDF was then refused
#: as ``INSUFFICIENT_EVIDENCE``. Overlapping 2-grams fix that without a
#: segmenter (no jieba): ``基因编辑技术`` → {基因, 因编, 编辑, 辑技, 技术}.
#:
#: This is the **one** implementation of that idea: :mod:`litman.archive.metadata_guard`
#: (the rename guard) imports it for its own CJK tokens, so the identity gate and
#: the guard can never drift apart on what "the same Chinese title" means.
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def has_cjk(text: str | None) -> bool:
    return bool(_CJK_CHAR_RE.search(str(text or "")))


def _cjk_char_count(text: str | None) -> int:
    """汉字个数（"≥6 个汉字才算一个像样的中文标题"这条阈值的唯一来源）。"""
    return len(_CJK_CHAR_RE.findall(str(text or "")))


#: 作者字段里除了姓名之外的常见杂物：上标数字、通讯作者星号、括号单位、顿号。
_CN_AUTHOR_NOISE = "0123456789*†‡§¶①②③④⑤⑥⑦⑧⑨⑩"
_CN_AUTHOR_SPLIT = re.compile(r"[,，、;；/]")
#: 括号里的单位/职称先行整体剔除：``王小明（北京大学）`` 的姓名是三字，不是七字。
_CN_BRACKETS_RE = re.compile(r"[（(【\[][^）)】\]]*[）)】\]]")


def extract_cn_first_author(target: str | None) -> str:
    """中文第一作者的**纯净汉字姓名**；不足两个汉字一律返回空串。

    为什么要这条：``"张"`` 是一个常见汉字，任何一篇中文论文的正文里都能找到它。
    只要允许单字匹配，身份闸门就等于对所有中文 PDF 一律放行——那比"不够聪明"
    严重得多。所以这里只有两种结果：两个汉字以上的姓名，或者"没有可用姓名"。
    """
    text = str(target or "").strip()
    if not text or not has_cjk(text):
        return ""
    text = _CN_BRACKETS_RE.sub(" ", text)
    first = _CN_AUTHOR_SPLIT.split(text)[0].strip()
    for noise in _CN_AUTHOR_NOISE:
        first = first.replace(noise, "")
    name = "".join(ch for ch in first if "\u4e00" <= ch <= "\u9fff")
    if name.endswith("等") and len(name) >= 3:
        name = name[:-1]
    return name if len(name) >= 2 else ""


def cn_author_hit(target_author: str | None, corpus: str) -> bool:
    """中文姓名是否出现在正文 / PDF 元数据里。

    汉字之间允许 0–3 个空白：中文 PDF 抽取出来常是 ``张  三``、``王 小 明``，
    甚至被折行切开（``张\\n三``）。英文作者仍走 :func:`_fold` 的整串包含，
    一字不动。
    """
    name = extract_cn_first_author(target_author)
    if not name or not corpus:
        return False
    pattern = r"\s{0,3}".join(re.escape(ch) for ch in name)
    return bool(re.search(pattern, corpus))


def cjk_bigrams(text: str | None) -> set:
    """Overlapping 2-grams of every CJK run in ``text`` (folded first)."""
    folded = _fold(str(text or ""))
    grams: set = set()
    for run in _CJK_RUN_RE.findall(folded):
        for index in range(len(run) - 1):
            grams.add(run[index:index + 2])
    return grams


def cjk_title_similarity(left: str | None, right: str | None) -> float | None:
    """2-gram containment over the *larger* set; ``None`` when either side is not CJK.

    Same denominator choice as :func:`title_similarity`: extra words must cost
    something. Line-broken Chinese titles score ~0.88 while a genuinely different
    title stays far below the 0.85 threshold, so the existing gate keeps working
    unchanged — it simply stops treating Chinese as unmeasurable.
    """
    mine, theirs = cjk_bigrams(left), cjk_bigrams(right)
    if not mine or not theirs:
        return None
    return round(len(mine & theirs) / max(len(mine), len(theirs)), 4)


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


# arXiv 预印本首页左侧的竖排水印不是 DOI 形式，而是 `arXiv:2103.12345v1 [cs.CL] 15 Mar 2021`。
# 目标 DOI 为 `10.48550/arXiv.<id>` 时，这个侧栏编号是"就是这一篇"的直接证据，
# 但 `extract_dois()` 只认 `10.x/y` 形式，抓不到它 —— 于是真论文被判成 CONFLICT。
_ARXIV_DOI_RE = re.compile(r"^10\.48550/arxiv\.(.+)$", re.I)
_ARXIV_VERSION_RE = re.compile(r"v\d+$", re.I)


def arxiv_id_of(doi: str | None) -> str | None:
    """从 `10.48550/arXiv.2103.12345v2` 里取出裸编号（去版本号）。"""
    match = _ARXIV_DOI_RE.match((doi or "").strip())
    if not match:
        return None
    identifier = _ARXIV_VERSION_RE.sub("", match.group(1).strip())
    return identifier or None


def arxiv_sidebar_match(corpus: str, doi: str | None) -> str | None:
    """在正文里找"**本目标**的 arXiv 编号"的侧栏/链接写法；命中则返回原文片段。

    只匹配目标自己的编号，不做"抽出任意 arXiv id"——否则正文顺带提到别人的
    预印本编号（`as shown in arXiv:2401.99999`）就会造成假阳性。
    """
    identifier = arxiv_id_of(doi)
    if not identifier or not corpus:
        return None
    body = re.escape(identifier)
    pattern = re.compile(
        r"arxiv\s*:\s*" + body + r"(?:v\d+)?"                      # 左侧竖排水印
        + r"|arxiv\.org/(?:abs|pdf)/" + body + r"(?:v\d+)?"        # 页脚 / 超链接
        + r"|10\.48550/arxiv\." + body + r"(?:v\d+)?",             # 显式 DOI 写法
        re.I)
    match = pattern.search(corpus)
    return match.group(0) if match else None


def _corpus(metadata: dict, text_sample: str) -> str:
    parts = [str(value) for value in (metadata or {}).values() if value]
    parts.append(text_sample or "")
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# 期刊 / 卷 / 页码命中（OCR 缺年份时的独立书目证据）
# --------------------------------------------------------------------------- #
#: 太泛的期刊名不能当证据："Journal of …"、"Review"、"Science" 这类词任何一篇
#: 文献的参考文献里都可能出现；只保留它们做"精确整串包含"的资格，不参与覆盖率。
_GENERIC_JOURNAL_WORDS = frozenset({
    "journal", "review", "letters", "science", "nature", "proceedings",
    "transactions", "bulletin", "annals", "research", "studies", "report",
    "international", "american", "european", "british", "society", "quarterly",
})


def journal_hit_in(target_journal: str | None, corpus: str) -> bool:
    """期刊名命中：折叠后整串精确包含，或实词覆盖率 >= 0.85（且至少两个实词）。

    这里刻意保守：既然要靠它救人，就不能让它靠"journal of"这种泛词放水。
    """
    folded = " ".join(_words(target_journal or ""))
    if len(folded) < 6:
        return False
    compact = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", _fold(corpus or ""))
    if folded in compact:
        return True
    words = [word for word in _words(target_journal or "")
             if len(word) >= 3 and word not in _GENERIC_JOURNAL_WORDS]
    if len(words) < 2:
        return False
    found = sum(1 for word in words if word in compact)
    return found / len(words) >= 0.85


_CN_DEGREE_RE = re.compile(r"(博士|硕士)(?:学位)?(?:研究生)?(?:论文)?")


def institution_hit_in(target_institution: str | None, corpus: str) -> bool:
    """学位授予单位命中：去掉空白后整串包含（≥4 个字符）。

    中文 PDF 的封面常写 ``北京 师范大学`` 或把校名折成两行，所以比的是**去空白**
    的紧凑串。少于 4 个字符的"单位名"（``"北大"`` 之类口语简称）不当证据。
    """
    name = "".join(ch for ch in _fold(str(target_institution or ""))
                   if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    if len(name) < 4:
        return False
    compact = "".join(ch for ch in _fold(corpus or "")
                      if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    return bool(compact) and name in compact


def is_thesis_with_degree(target: WorkTarget, corpus: str) -> bool:
    """是不是"封面写了学位授予单位、正文写了硕/博"的学位论文。

    这条只用来**免除**卷号与页码的要求：学位论文本来就没有卷号页码，硬要一项
    就等于永远判不过。
    """
    if not target.institution or target.kind != "ARTICLE":
        return False
    return institution_hit_in(target.institution, corpus) and bool(_CN_DEGREE_RE.search(corpus))


def volume_hit_in(target_volume: str | None, corpus: str) -> bool:
    """卷号命中：``Vol. 31`` / ``Volume 31`` / ``No. 31``，或独立数字边界。"""
    digits = re.sub(r"[^0-9]", "", str(target_volume or ""))
    if not digits:
        return False
    body = r"0*%s(?![0-9])" % digits
    folded = _fold(corpus or "")
    if re.search(r"(?:vol(?:ume)?\.?\s*|no\.?\s*|number\s*)" + body, folded, re.I):
        return True
    return bool(re.search(r"(?<![0-9])" + body, folded))


def pages_hit_in(target_pages: str | None, corpus: str) -> bool:
    """页码范围命中：``453-479`` / ``453–479``，或 ``pp. 453`` / ``pages 453``。"""
    numbers = re.findall(r"[0-9]{1,5}", str(target_pages or ""))
    if not numbers:
        return False
    folded = _fold(corpus or "")
    if len(numbers) >= 2:
        span = r"(?<![0-9])%s\s*[-–—−]\s*%s(?![0-9])" % (
            re.escape(numbers[0]), re.escape(numbers[1]))
        if re.search(span, folded):
            return True
    return bool(re.search(r"(?:pp?\.?\s*|pages?\s*)%s(?![0-9])" % re.escape(numbers[0]),
                          folded, re.I))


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

    # arXiv 侧栏编号：只在目标本身是 `10.48550/arXiv.<id>` 时才查，见 arxiv_sidebar_match。
    arxiv_sidebar = arxiv_sidebar_match(corpus, target_doi) if target_doi else None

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
    # V2.6.1：HAL / SSRN / 期刊封面页会把正标题挤到第 2 页，40 行不够，放宽到 80 行。
    head_lines = page_lines[:80]
    for size in (2, 3):
        for start in range(0, len(head_lines) - size + 1):
            window = " ".join(head_lines[start:start + size])
            if len(window) <= 400:
                candidates.append(window)

    # 逐词换行排版（Elsevier 首页常见：`Winners\n and\n losers\n in\n a\n long-term`）
    # 会让上面 2–3 行窗口只凑到 3 个词，标题分数被稀释成 0.17。这里按**词**而非
    # 按行滑窗：取首页前 3500 字符的词序列（上限 350 词），用目标标题的词数 n
    # 与 n+2（容忍连字符/上标把词拆开）做局部连续窗口，取最大相似度。
    # V2.6.1：1500 字符 / 220 词只能覆盖到封面页，第 2 页的正标题根本进不了窗口。
    target_word_count = len(_words(target.title or ""))
    if target_word_count >= 4:
        head_words = _words((text_sample or "")[:3500])[:350]
        if head_words:
            for size in (target_word_count, target_word_count + 2):
                if size > len(head_words):
                    continue
                for start in range(0, len(head_words) - size + 1):
                    candidates.append(" ".join(head_words[start:start + size]))

    title_score = max((title_similarity(target.title, c) for c in candidates), default=0.0)
    # 中文标题再按 2-gram 算一次并取较大值：期刊封面把标题折成两三行时，逐词分词
    # 只会得到两个互不相交的巨型 token，分数是 0；2-gram 重叠能把它算到 0.88 以上。
    cjk_score = None
    if has_cjk(target.title):
        scored = [cjk_title_similarity(target.title, c) for c in candidates]
        cjk_score = max((s for s in scored if s is not None), default=0.0)
        if cjk_score > title_score:
            title_score = cjk_score
    author_hit = bool(target.first_author_family) and \
        _fold(target.first_author_family) in _fold(corpus)
    # 中文姓名走专用比对：英文那条整串包含对单字姓毫无分辨力（"张" 在正文里
    # 到处都是），所以只要有汉字就换 :func:`cn_author_hit`，少于两个汉字直接 False。
    if has_cjk(target.first_author_family):
        author_hit = cn_author_hit(target.first_author_family, corpus)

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
    # 期刊/卷/页：只在目标真的带了这项书目信息时才可能命中（默认 None → False）。
    journal_hit = journal_hit_in(target.journal, corpus)
    volume_hit = volume_hit_in(target.volume, corpus)
    pages_hit = pages_hit_in(target.pages, corpus)
    # 学位论文没有刊名，授予单位是等价的 venue 证据（Wave 35A）。
    institution_hit = institution_hit_in(target.institution, corpus)
    venue_hit = bool(journal_hit or institution_hit)
    thesis_with_degree = is_thesis_with_degree(target, corpus)
    cjk_chars = _cjk_char_count(target.title)

    evidence = {
        "target": {"doi": target_doi, "title": target.title, "kind": target.kind,
                   "isbn": target_isbn, "edition": target_edition,
                   "year": target.year, "first_author_family": target.first_author_family,
                   "journal": target.journal, "volume": target.volume,
                   "pages": target.pages, "institution": target.institution},
        "extracted": {"dois": dois, "isbns": isbns, "editions": editions,
                      "chapter_marker": chapter, "page_count": page_count,
                      "has_text_layer": has_text_layer,
                      "arxiv_sidebar": arxiv_sidebar},
        "fields": {"title_similarity": round(title_score, 4),
                   "title_threshold": TITLE_MATCH_THRESHOLD,
                   "author_family_found": author_hit, "year_found": year_hit,
                   "year_exact": bool(year_exact),
                   "year_tolerance_used": bool(year_tolerance_used),
                   "isbn_matched": isbn_hit,
                   "journal_found": bool(journal_hit),
                   "institution_found": bool(institution_hit),
                   "volume_found": bool(volume_hit),
                   "pages_found": bool(pages_hit),
                   "thesis_with_degree": bool(thesis_with_degree),
                   "cn_author_name": extract_cn_first_author(target.first_author_family) or None,
                   "cjk_title_chars": cjk_chars,
                   "title_similarity_cjk": cjk_score},
    }

    if not has_text_layer:
        evidence["reason"] = "no_text_layer"
        return IdentityResult("INSUFFICIENT_EVIDENCE", evidence)

    # --- conflicts first: a conflict is never downgraded to "match" -----------
    # 但 arXiv 侧栏编号命中时不存在"冲突"：PDF 首页明确写着本目标的编号，
    # 其余抓到的 DOI 只可能是版后正式 DOI（同一篇）或页脚杂项。
    if target_doi and dois and target_doi not in dois and not arxiv_sidebar:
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

    if arxiv_sidebar:
        evidence["reason"] = "arxiv_sidebar_match"
        return IdentityResult("MATCHED_BY_DOI", evidence)

    title_ok = title_score >= TITLE_MATCH_THRESHOLD
    composite = (title_ok and author_hit and year_hit) or (isbn_hit and (title_ok or author_hit))
    if composite:
        evidence["reason"] = "composite_evidence"
        return IdentityResult("MATCHED_BY_COMPOSITE_EVIDENCE", evidence)

    # 老扫描件的 OCR 常漏掉年份（覆盖页脚的 `Fall, Vol. 31 No. 3, pp. 453-479`
    # 里就是没有 1994），只认 title+author+year 会把整篇真论文掐死。这里给一条
    # **严格等价**分支：≥4 词的高精度标题 + 第一作者 + 期刊名 + 卷号或页码，
    # 四项相互独立、且都不是从标题推出来的。绝不接受"只有标题+作者"放行。
    #
    # Wave 35A 的两处扩口子都只针对中文，且各自仍要求四项独立证据：
    # * 中文标题没有空格，`_words` 数出来是一条巨型 token，改用"≥6 个汉字"；
    # * 中文硕博论文没有刊名/卷号/页码，改用"授予单位 + 硕/博字样"顶替。
    long_title = len(_words(target.title or "")) >= 4 or cjk_chars >= 6
    fields_match = (title_ok and long_title and author_hit and venue_hit
                    and (volume_hit or pages_hit or thesis_with_degree))
    if fields_match:
        evidence["reason"] = "composite_fields_evidence"
        return IdentityResult("MATCHED_BY_COMPOSITE_EVIDENCE", evidence)

    evidence["reason"] = "insufficient_fields"
    return IdentityResult("INSUFFICIENT_EVIDENCE", evidence)
