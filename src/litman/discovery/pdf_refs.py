"""参考文献区块定位 + 基于版面的条目切分。

切分只用三个几何信号：左边界缩进、行间垂直间距、条目编号/项目符号。
不依赖「句号后大写」这类字符启发式，双栏 PDF 也不会把两栏串行。
"""
from __future__ import annotations

import re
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
    r'^\s*(?:\d{1,2}[\.\)]?\s*)?'
    r'(?:references?(?:\s+and\s+notes?|\s+cited)?|notes\s+and\s+references?|'
    r'bibliography|literature\s+cited|works\s+cited|reference\s+list|cited\s+literature)'
    r'\s*[:.]?\s*$', re.I)

# 下一个章节标题（用于截断）
# 下一个章节标题（用于截断）。行尾必须是行尾空白或字符串结尾——旧版要求 `\s+`，
# 导致独立成行的 ACKNOWLEDGMENTS / Appendix / Supporting Online Material 不被截断，
# ICML 的 Appendix 数学证明与 Science 的致谢整段混进了参考文献。
NEXT_SECTION_RE = re.compile(
    r'^\s*(?:author\s+contributions?|funding|conflicts?\s+of\s+interest|'
    r'data\s+availability(?:\s+statement)?|acknowledg\w*|notes\s+and\s+acknowledg\w*|'
    r'institutional\s+review\s+board(?:\s+statement)?|informed\s+consent(?:\s+statement)?|'
    r'abbreviations|supplementary\s+materials?|supporting\s+online\s+material|'
    r'appendix|appendices|figure\s+legends?|tables?|'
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


def find_section(lines: list[Line]) -> list[Line]:
    """返回参考文献区块内的行；找不到就返回空列表。

    标题必须「后面确实跟着参考文献」才算数——Royal Society 这类 PDF 会在首页
    印一个 "References" 导航链接，只看文字会把整篇文章当文献表。
    """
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
            if _refish_count(lines, i + 1, 60) >= 15:
                i += 1
                while i < len(lines) and not (MARKER_RE.match(lines[i].text)
                                              or year.search(lines[i].text)):
                    i += 1
                continue
            break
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


def split_entries(body: list[Line], *, indent_tol: float | None = None) -> list[Entry]:
    """把区块内的行切成条目。返回的 text 已合并续行、去编号。

    缩进基准按「栏」分别计算：双栏 PDF 左右栏的左边距不同，
    用全局最小值会把右栏所有首行误判成续行。
    """
    if not body:
        return []

    margin: dict[int, float] = {}
    tol_map: dict[int, float] = {}
    for col in {ln.col for ln in body}:
        col_lines = [ln for ln in body if ln.col == col]
        margin[col], auto_tol = pdf_text.left_edge_and_tol(col_lines)
        tol_map[col] = indent_tol if indent_tol is not None else auto_tol

    widths = sorted(ln.width for ln in body)
    col_width = widths[int(len(widths) * 0.75)] if widths else 0.0
    gaps = [b.y0 - a.y1 for a, b in zip(body, body[1:])
            if b.page == a.page and b.col == a.col and 0 <= b.y0 - a.y1 < 60]
    pitch = _median([g for g in gaps if g > 0]) or 2.0

    # 版面风格判定：若相当一部分行的左端明显缩进，说明是「悬挂缩进」排版，
    # 此时首行贴边就是最可靠的条目边界；否则退回行距/短尾行规则。
    # V2.8.2：计数限定在「合理悬挂缩进带」``(margin+tol, margin+45pt]`` 内——更远的
    # 右移是右对齐页码/表格残片，不是续行。门槛同时从 0.35 降到 0.20 并加绝对下限
    # 4 行：8pt 标准悬挂缩进的真实占比常在 24–32%（Hong 1995 为 30/94=31.9%、
    # Doll Jr 2012 为 26/105=24.8%），旧门槛把它们全判成非缩进排版，于是单行引文
    # 被粘连成团（Hong 1995 只剩 18–23 条、Doll Jr 2012 只剩 29 条）。
    indented = sum(
        1 for ln in body
        if (margin.get(ln.col, 0.0) + tol_map.get(ln.col, 2.0)
            < ln.x0 <= margin.get(ln.col, 0.0) + 45.0)
    )
    use_indent_only = indented >= 4 and indented > len(body) * 0.20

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

    for idx, ln in enumerate(body):
        marker = MARKER_RE.match(ln.text)
        at_margin = ln.x0 <= margin.get(ln.col, 0.0) + tol_map.get(ln.col, 2.0)

        starts = False
        if marker and len(marker.group(0).strip()) <= 5:
            starts = True
        elif cur and at_margin:
            prev = cur[-1]
            same_col = prev.page == ln.page and prev.col == ln.col
            gap = (ln.y0 - prev.y1) if same_col else 999
            short_tail = col_width > 0 and prev.width < col_width * 0.55
            ends_punct = bool(re.search(r'[.)\]]$', prev.text.rstrip()))
            dangling = bool(re.search(r'(?:doi:?|https?:?|dx\.doi\.org|/|\b10\.?)$',
                                      prev.text.rstrip(), re.I))
            # 上一行停在 doi:/http:/10. 这类未完成片段上 → 一定是续行，跨栏跨页也不切
            if dangling:
                starts = False
            elif use_indent_only:
                starts = True
            # 行距明显变大，或上一行是「短尾行」——都说明上一条结束了
            elif gap > max(pitch * 1.6, 3.0) or (short_tail and ends_punct):
                starts = True

        if starts:
            flush()
        if marker:
            mark = (marker.group(1) or marker.group(2) or marker.group(3) or '').strip()
            rest = ln.text[marker.end():]
            if not rest.strip():      # 编号自己占一行，正文在下一行
                pending = mark
                continue
            cur_marker = mark
            ln = Line(page=ln.page, block=ln.block, x0=ln.x0, y0=ln.y0, x1=ln.x1,
                      y1=ln.y1, size=ln.size, text=rest, col=ln.col)
        elif pending:                 # 上一行只有编号，这一行才是条目正文
            cur_marker, pending = pending, ''
        cur.append(ln)
    flush()

    # 标题与正文接壤时，开头几行常是正文尾巴；只掐掉「第一个像条目」之前的部分
    first = 0
    while first < len(entries) and not looks_like_ref(entries[first].text):
        first += 1
    return entries[first:] if first < len(entries) else entries
