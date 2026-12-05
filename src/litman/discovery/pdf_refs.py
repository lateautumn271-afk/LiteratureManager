"""参考文献区块定位 + 基于版面的条目切分。

切分只用三个几何信号：左边界缩进、行间垂直间距、条目编号/项目符号。
不依赖「句号后大写」这类字符启发式，双栏 PDF 也不会把两栏串行。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

try:                                    # 包内相对导入（v2.0 起唯一形态）
    from . import pdf_text
    from .pdf_text import Line
except ImportError:                     # 保底：模块被单独加载时的绝对导入
    import pdf_text                     # noqa: F401
    from pdf_text import Line

# 标题写法五花八门：References / References and Notes / Notes and References /
# 7. References / REFERENCES CITED / Bibliography ...（要求整行短且只在标题处成行）
HEADING_RE = re.compile(
    r'^\s*(?:[■●▪◆◾◼§❖•*\-–—]\s*)?'
    r'(?:\d{1,2}[\.\)]?\s*)?'
    r'(?:references?(?:\s+and\s+notes?|\s+cited)?|notes\s+and\s+references?|'
    r'bibliography|literature\s+cited|works\s+cited|reference\s+list|cited\s+literature)'
    r'\s*[:.]?\s*$', re.I)

# 下一个章节标题（用于截断）
# 下一个章节标题（用于截断）。行尾必须是行尾空白或字符串结尾——旧版要求 `\s+`，
# 导致独立成行的 ACKNOWLEDGMENTS / Appendix / Supporting Online Material 不被截断，
# ICML 的 Appendix 数学证明与 Science 的致谢整段混进了参考文献。
NEXT_SECTION_RE = re.compile(
    r'^\s*(?:author\s+contributions?|funding|conflicts?\s+of\s+interest|'
    r'competing\s+(?:financial\s+)?interests?|declaration\s+of\s+interests?|'
    r'data\s+availability(?:\s+statement)?|acknowledg\w*|notes\s+and\s+acknowledg\w*|'
    r'institutional\s+review\s+board(?:\s+statement)?|informed\s+consent(?:\s+statement)?|'
    r'abbreviations|supplementary\s+materials?|supporting\s+online\s+material|'
    r'appendix|appendices|figure\s+legends?|tables?|'
    r'author\s+affiliations?|affiliations?|'
    r'online\s+methods|materials?\s+and\s+methods|methods|experimental\s+procedures?|'
    r'accession\s+codes?|urls?|consortium|'
    r'errata|corrigend(?:um|a)|publisher\s+correction|'
    r'received\s+on\s+\w+\s+\d{1,2},\s*\d{4})\b'
    r'\s*[:.]?(?:\s+|$)|'
    r'^\s*(?:figure|table|fig\.)\s*\d+[.:)\s]', re.I)
MARKER_RE = re.compile(r'^\s*(?:\[(\d{1,3})\]|\((\d{1,3})\)|(\d{1,3})[.)])(?=\s|$)')
NOISE_RE = re.compile(
    r'^\s*(?:downloaded\s+from|https?://|www\.|page\s+\d+|\d{1,4}\s*$|'
    r'author\s+manuscript|all\s+rights\s+reserved|copyright\s+©|'
    r'at\s+\w[\w\s.]{2,60}on\s+\w+\s+\d{1,2},\s*\d{4}|'
    r'by\s+guest\s+on|'
    r'on\s+\d{1,2}\s+\w+\s+\d{4}\s*$|'
    r'journal\s+pre-?proof|to\s+subscribe\s+to|royalsocietypublishing|'
    r'\d+\s*of\s*\d+\s*$)', re.I)
# 下载水印经常粘在条目末尾（同一行），单独剥一次
TAIL_STAMP_RE = re.compile(
    r'\s*(?:downloaded\s+from\s+)?[a-z0-9.:/]*\s*at\s+[A-Z][\w\s.]{2,60}?\s+on\s+\w+\s+\d{1,2},\s*\d{4}\s*$', re.I)


@dataclass
class Entry:
    marker: str
    text: str
    page: int
    x0: float


def _is_noise(line: Line) -> bool:
    return bool(NOISE_RE.match(line.text))


def _numeric_heavy(text: str) -> bool:
    """整行几乎只有数字和符号（图表坐标轴/数据行）。"""
    core = [c for c in text if not c.isspace()]
    if len(core) < 6:
        return False
    digits = sum(1 for c in core if c.isdigit() or c in '.,()[]%±+−-/')
    return digits / len(core) > 0.6


def _refish_count(lines: list[Line], start: int, span: int = 12) -> int:
    year = re.compile(r'\b(?:19|20)\d{2}\b')
    chunk = lines[start:start + span]
    return sum(1 for ln in chunk
               if MARKER_RE.match(ln.text) or year.search(ln.text) or looks_like_ref(ln.text))


# ---- 跨页重复页眉/页脚 --------------------------------------------------- #
# 运行页眉（"BLUEPRINTS FOR COMPLEX LEARNING" / "AAH GRAPHICS"）会在每一页的
# 顶部或底部原样重复。它们夹在参考文献区里就成了伪条目，或被并进上一条引文，
# 跨页的长引文字表因此被撕成两半。
FURNITURE_MAX_LEN = 80
FURNITURE_MIN_PAGES = 2
_DOI_IN_LINE_RE = re.compile(r'\b10\.\d{4,9}/|doi\s*:', re.I)
_FOUR_DIGIT_RE = re.compile(r'\b\d{4}\b')


def _furniture_key(text: str) -> str:
    """页眉/页脚比对键：抹平大小写、连字、空白与标点。

    页码只在**不含四位年份**时才折叠成 ``#``——参考文献本身带年份，条目之间
    往往只差作者序号，若无脑折叠数字，结构相同的两条引文会被误判成页眉。
    """
    value = unicodedata.normalize('NFKC', str(text or '')).casefold()
    if not _FOUR_DIGIT_RE.search(value):
        value = re.sub(r'\d+', '#', value)
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9#]+', ' ', value)).strip()


def strip_repeated_furniture(lines: list[Line]) -> list[Line]:
    """丢掉在 ≥2 个不同页的顶部/底部重复出现的短文本（运行页眉/页脚）。

    只看每页每栏的**极值位置**（首 2 行 + 末 2 行），所以正文里偶合重复的短句
    不会被误删；含 DOI/``doi:`` 的行一律保留（那是真引文）；归一化后长度
    ``<= 80`` 才算页眉——长段落即使重复也是正文。
    """
    if not lines:
        return lines
    by_page: dict[int, list[Line]] = {}
    for line in lines:
        by_page.setdefault(line.page, []).append(line)
    if len(by_page) < FURNITURE_MIN_PAGES:
        return lines

    pages_hit: dict[str, set[int]] = {}
    for page, page_lines in by_page.items():
        columns: dict[int, list[Line]] = {}
        for line in sorted(page_lines, key=lambda item: item.y0):
            columns.setdefault(line.col, []).append(line)
        for column in columns.values():
            edge = column[:2] + (column[-2:] if len(column) > 2 else [])
            for line in edge:
                key = _furniture_key(line.text)
                if not key or len(key) > FURNITURE_MAX_LEN:
                    continue
                if _DOI_IN_LINE_RE.search(line.text):
                    continue
                pages_hit.setdefault(key, set()).add(page)

    repeated = {key for key, pages in pages_hit.items() if len(pages) >= FURNITURE_MIN_PAGES}
    if not repeated:
        return lines
    return [line for line in lines if _furniture_key(line.text) not in repeated]


def find_section(lines: list[Line]) -> list[Line]:
    """返回参考文献区块内的行；找不到就返回空列表。

    标题必须「后面确实跟着参考文献」才算数——Royal Society 这类 PDF 会在首页
    印一个 "References" 导航链接，只看文字会把整篇文章当文献表。
    """
    lines = strip_repeated_furniture(lines)
    start = None
    for idx, ln in enumerate(lines):
        if HEADING_RE.match(ln.text.strip()) and _refish_count(lines, idx + 1, 30) >= 6:
            start = idx                       # 取最后一个「可信」标题
    if start is None:
        start = _guess_section(lines)
        if start is None:
            return []

    year = re.compile(r'\b(?:19|20)\d{2}\b')
    body: list[Line] = []
    numeric_run = 0
    i = start + 1
    while i < len(lines):
        ln = lines[i]
        if NEXT_SECTION_RE.match(ln.text) and len(ln.text) < 120:
            # 后面的内容如果还有成片的参考文献，说明这只是夹在中间的章节（MDPI 常见），
            # 跳过它继续收；否则才认为参考文献区结束。
            # V3.0：只在「紧跟着就是文献流」时才允许跳过——旧版看 60 行内有没有 15 条，
            # Nature Genetics / Annual Reviews 的 Methods + Affiliations 大段里零星
            # 夹着的年份足以骗过它，于是后附内容整段混进参考文献。
            if _refish_count(lines, i + 1, 60) < 15:
                break
            look = i + 1
            skipped = 0
            while look < len(lines) and skipped < 4 and _is_noise(lines[look]):
                look += 1
                skipped += 1
            if look >= len(lines) or not (MARKER_RE.match(lines[look].text)
                                          or year.search(lines[look].text)
                                          or looks_like_ref(lines[look].text)):
                break
            i += 1
            while i < len(lines) and not (MARKER_RE.match(lines[i].text)
                                          or year.search(lines[i].text)):
                i += 1
            continue
        if _is_noise(ln):
            i += 1
            continue
        numeric_run = numeric_run + 1 if _numeric_heavy(ln.text) else 0
        if numeric_run >= 3:              # 连着 3 行都是数字/符号：多半进了图区
            break
        body.append(ln)
        i += 1
    return body


def _guess_section(lines: list[Line], min_run: int = 8) -> int | None:
    """标题缺失时的兜底：在文档后 70% 里找最长的一串「像参考文献」的行。

    不像旧版按年份密度取窗口——那种会把正文里年份密集的段落也当成参考文献。
    这里要求整串连续、且含年份或编号的行占比过半。
    """
    year = re.compile(r'\b(?:19|20)\d{2}\b')
    start_min = int(len(lines) * 0.3)

    def refish(text: str) -> bool:
        return bool(MARKER_RE.match(text)) or bool(year.search(text)) or looks_like_ref(text)

    best: tuple[int, int] | None = None
    i = start_min
    while i < len(lines):
        if not refish(lines[i].text):
            i += 1
            continue
        # 允许串内夹杂单行噪声（页眉、页码），否则跨页会断成两段
        j, hits, gap = i, 0, 0
        while j < len(lines):
            if refish(lines[j].text):
                gap = 0
                if year.search(lines[j].text) or MARKER_RE.match(lines[j].text):
                    hits += 1
                j += 1
            elif gap < 1:
                gap += 1
                j += 1
            else:
                break
        span = j - i
        if hits >= min_run and hits >= span * 0.5 and (best is None or span > best[1] - best[0]):
            best = (i, j)
        i = max(j, i + 1)
    if best is None:
        return None
    # 向前扩展：允许中间夹一两行页眉/空行，直到连续 3 行都不像文献
    k = best[0]
    misses = 0
    while k - 1 >= start_min:
        if refish(lines[k - 1].text) or MARKER_RE.match(lines[k - 1].text):
            misses = 0
            k -= 1
        elif misses < 2:
            misses += 1
            k -= 1
        else:
            break
    return k - 1


REF_START_RE = re.compile(
    r'^(?:'
    r'[A-Z][\w’\'\u2010\-]{1,30},?\s+[A-Z]'                 # Smith J / Smith, J / SMITH J
    r'|[A-Z][A-Z’\'\u2010\-]{1,30},?\s'                     # SMITH JA（全大写）
    r'|[A-Z][\w’\'\u2010\-]+\s+[A-Z][\w’\'\u2010\-]+\s*[,.]'  # John Smith,
    r'|(?:van|von|de|der|di|da|del|du|le|la)\s+[A-Z]'
    r'|[A-Z]\.(?:\s*[A-Z]\.)*\s*[A-Z][a-z]'                # E. Holmqvist / M.C. Lybecker
    r')')


def looks_like_ref(text: str) -> bool:
    """条目开头像不像一条参考文献：作者姓氏开头，或前 90 字符里有年份。"""
    head = text[:90]
    if REF_START_RE.match(head):
        return True
    if re.match(r'^\s*(?:\[\d{1,3}\]|\(\d{1,3}\)|\d{1,3}[.)])\s', head):
        return True          # 带编号的条目（编号可能还没被剥掉）
    return bool(re.search(r'\b(?:19|20)\d{2}\b', head)) and head[:1].isupper()


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2


_LINE_NUMBER_RE = re.compile(r'^\s*(\d{1,4})[ \t]+(?=\S)')


def _strip_manuscript_line_numbers(body: list[Line]) -> list[Line]:
    """剥掉投稿系统印在左缘的连续行号（bioRxiv / Nature 手稿的 ``417 418 …``）。

    只在「至少 60% 的行以整数开头、且这些整数基本连续递增」时才动手——参考
    文献表里以年份开头的行（``1990. Title``）既不是多数、也不递增，不会被误剥。
    四位数落在 1800–2100 的整段一律视为年份（与 :func:`_marker_number` 同一口径）。
    """
    found = [_LINE_NUMBER_RE.match(line.text) for line in body]
    numbers = [int(match.group(1)) for match in found if match]
    if len(numbers) < 10 or len(numbers) < len(body) * 0.6:
        return body
    if any(1800 <= number <= 2100 for number in numbers):
        return body                       # 这是一列年份，不是行号
    steps = [later - earlier for earlier, later in zip(numbers, numbers[1:])]
    if not steps or sum(1 for step in steps if 0 <= step <= 5) < len(steps) * 0.9:
        return body
    stripped: list[Line] = []
    for line, match in zip(body, found):
        if match is None:
            stripped.append(line)
            continue
        stripped.append(Line(page=line.page, block=line.block, x0=line.x0, y0=line.y0,
                             x1=line.x1, y1=line.y1, size=line.size,
                             text=line.text[match.end():], col=line.col))
    return stripped


def _marker_number(match) -> int | None:
    """取出编号本身；四位数的 ``1990.`` 是年份，不能当成条目序号。"""
    raw = match.group(1) or match.group(2) or match.group(3)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if not (match.group(1) or match.group(2)) and 1800 <= value <= 2100:
        return None
    return value


def _numbered_body(body: list[Line]) -> bool:
    """编号列表模式：``(1) (2) (3)`` / ``[1] [2]`` / ``1. 2. 3.`` 基本单调递增。"""
    numbers = []
    for line in body:
        match = MARKER_RE.match(line.text)
        if match is None:
            continue
        number = _marker_number(match)
        if number is not None:
            numbers.append(number)
    if len(numbers) < 5:
        return False
    steps = [later - earlier for earlier, later in zip(numbers, numbers[1:])]
    if not steps:
        return False
    return sum(1 for step in steps if 1 <= step <= 12) >= len(steps) * 0.8


def _baseline_dy(body: list[Line]) -> float:
    """同栏正常行距：``b.y0 - a.y0`` 落在 4–30pt 的低分位（不是会变负的尾距）。"""
    values = []
    for earlier, later in zip(body, body[1:]):
        if earlier.page != later.page or earlier.col != later.col:
            continue
        dy = later.y0 - earlier.y0
        if 4 <= dy <= 30:
            values.append(dy)
    if not values:
        return 0.0
    values.sort()
    return values[len(values) // 4]


_CONTINUATION_TAIL_RE = re.compile(r'(?:[-\u2010\u2013\u2014,;]|\b(?:and|&|of|the|in|for|with|von|van))\s*$', re.I)


def split_entries(body: list[Line], *, indent_tol: float | None = None) -> list[Entry]:
    """把区块内的行切成条目。返回的 text 已合并续行、去编号。

    V3.0 的三条硬改动，全部来自 35 篇真实 PDF 的实测：

    * **左边界按 ``(page, col)`` 计算**：Annual Reviews / 书籍的奇偶页镜像页边距
      会让全局基准整整错开一栏，整页引文被并成一条；
    * **编号列表模式**：ACS 的 ``(1) (2) …`` 一旦命中，就只在合法序号处开新条，
      无编号的行一律当续行——旧版靠缩进/短尾行切分把 1 条碎成 87 行；
    * **基线行距 ``dy = b.y0 - a.y0``**：用 ``b.y0 - a.y1`` 在行高变化时会得到
      负值，Cell Press 的 ``Liu 2005`` 因此每行都被判成新条目。
    """
    if not body:
        return []
    body = _strip_manuscript_line_numbers(body)
    if not body:
        return []

    by_key: dict[tuple[int, int], list[Line]] = {}
    for line in body:
        by_key.setdefault((line.page, line.col), []).append(line)
    col_edges = {col: pdf_text.left_edge_and_tol([ln for ln in body if ln.col == col])
                 for col in {ln.col for ln in body}}
    global_edges = pdf_text.left_edge_and_tol(body)
    edges: dict[tuple[int, int], tuple[float, float]] = {}
    for key, lines in by_key.items():
        # 某页某栏不足 4 行时无法自证边距，回退到该栏的全局边距。
        edges[key] = (pdf_text.left_edge_and_tol(lines) if len(lines) >= 4
                      else col_edges.get(key[1], global_edges))

    def _edge(line: Line) -> tuple[float, float]:
        margin, tol = edges.get((line.page, line.col), global_edges)
        return margin, (indent_tol if indent_tol is not None else tol)

    widths = sorted(line.width for line in body)
    col_width = widths[int(len(widths) * 0.75)] if widths else 0.0
    fallback_gaps = [b.y0 - a.y1 for a, b in zip(body, body[1:])
                     if b.page == a.page and b.col == a.col and 0 <= b.y0 - a.y1 < 60]
    pitch = _median([gap for gap in fallback_gaps if gap > 0]) or 2.0
    base_dy = _baseline_dy(body)
    numbered = _numbered_body(body)

    indented = sum(
        1 for line in body
        if _edge(line)[0] + _edge(line)[1] < line.x0 <= _edge(line)[0] + 45.0
    )
    near_margin = [line for line in body if line.x0 <= _edge(line)[0] + _edge(line)[1]]
    near_refish = sum(1 for line in near_margin if looks_like_ref(line.text))
    # 悬挂缩进只在「贴边的行大多真像条目」时才可信：首行缩进的续行也贴边，
    # 但它们不是条目开头。编号列表里这条规则一律不参与。
    use_indent_only = (not numbered and indented >= 4 and indented > len(body) * 0.20
                       and (not near_margin or near_refish >= len(near_margin) * 0.5))

    entries: list[Entry] = []
    cur: list[Line] = []
    cur_marker = ''
    pending = ''                      # 编号独占一行时的暂存（MDPI 风格）

    def flush():
        nonlocal cur, cur_marker
        if cur:
            text = cur[0].text
            for nxt in cur[1:]:
                # 行末连字符 + 下一行小写：还原被 PDF 拆开的单词（mei- / osis → meiosis）
                if text.endswith('-') and nxt.text[:1].islower():
                    text = text[:-1] + nxt.text
                else:
                    text = text + ' ' + nxt.text
            text = re.sub(r'\s+', ' ', text).strip()
            # 被换行拆开的 DOI：doi: 10. / 1126/xxx → doi: 10.1126/xxx
            text = re.sub(r'\b10\.\s+(\d{4}/)', r'10.\1', text)
            # 数据库标签（[PubMed] / [CrossRef] / [Google Scholar]）不是条目内容
            text = re.sub(r'\s*\[(?:PubMed|CrossRef|Google Scholar)[^\]]*\]', '', text, flags=re.I)
            text = TAIL_STAMP_RE.sub('', text).strip()
            if len(text) >= 12:
                entries.append(Entry(marker=cur_marker, text=text,
                                     page=cur[0].page, x0=cur[0].x0))
        cur, cur_marker = [], ''

    for line in body:
        marker = MARKER_RE.match(line.text)
        margin, tol = _edge(line)
        at_margin = line.x0 <= margin + tol

        starts = False
        if marker and len(marker.group(0).strip()) <= 5:
            starts = True
        elif cur and at_margin and not numbered:
            prev = cur[-1]
            same_col = prev.page == line.page and prev.col == line.col
            dy = (line.y0 - prev.y0) if same_col else None
            short_tail = col_width > 0 and prev.width < col_width * 0.55
            ends_punct = bool(re.search(r'[.)\]]$', prev.text.rstrip()))
            dangling = bool(re.search(r'(?:doi:?|https?:?|dx\.doi\.org|/|\b10\.?)$',
                                      prev.text.rstrip(), re.I))
            # 续行保护：下一行小写开头，或上一行停在连字符/逗号/分号/and 上。
            continuation = (line.text[:1].islower()
                            or bool(_CONTINUATION_TAIL_RE.search(prev.text.rstrip())))
            if dangling or continuation:
                starts = False
            elif not same_col:
                starts = True          # 换栏/换页的第一行一定是新条目（除非上面两条）
            elif use_indent_only:
                starts = True
            elif base_dy > 0:
                starts = bool(dy is not None and dy > base_dy * 1.16
                              and dy - base_dy >= 1.5)
                if not starts and short_tail and ends_punct:
                    starts = True
            else:
                gap = (line.y0 - prev.y1) if same_col else 999
                starts = gap > max(pitch * 1.6, 3.0) or (short_tail and ends_punct)

        if starts:
            flush()
        if marker:
            mark = (marker.group(1) or marker.group(2) or marker.group(3) or '').strip()
            rest = line.text[marker.end():]
            if not rest.strip():      # 编号自己占一行，正文在下一行
                pending = mark
                continue
            cur_marker = mark
            line = Line(page=line.page, block=line.block, x0=line.x0, y0=line.y0,
                        x1=line.x1, y1=line.y1, size=line.size, text=rest, col=line.col)
        elif pending:                 # 上一行只有编号，这一行才是条目正文
            cur_marker, pending = pending, ''
        cur.append(line)
    flush()

    # 标题与正文接壤时，开头几行常是正文尾巴；只掐掉「第一个像条目」之前的部分
    first = 0
    while first < len(entries) and not looks_like_ref(entries[first].text):
        first += 1
    return entries[first:] if first < len(entries) else entries
