"""PDF → 带版面坐标的文本行（只读，不落盘）。

用 PyMuPDF 取 dict 级结构（block → line → span），保留每行 bbox 和所属 block。
栏位判定放在 block 级做：同一栏里逐行的 x0 会连续铺开（单链聚类会被"链"起来），
而 block 的左端只落在少数几个栏边界上，峰值非常干净。
"""
from __future__ import annotations

import pathlib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

import pymupdf

# 库里不少 PDF 结构有损（zlib/ExtGState 报错），MuPDF 会往 stderr 刷几千行；
# 这些文件照样能抽出文字，噪声只是干扰日志
pymupdf.TOOLS.mupdf_display_errors(False)
pymupdf.TOOLS.mupdf_display_warnings(False)

# ACS 这类 PDF 把连字符画成私有区字符（``Chemistry\ue0d5Modeling``）：夹在两个
# 字母之间的 PUA 等价于连字符，其余位置（孤立装饰符）清成空格。
_PUA_BETWEEN_LETTERS = re.compile(
    r"(?<=[A-Za-z\u00c0-\u024f])([\ue000-\uf8ff]+)(?=[A-Za-z\u00c0-\u024f])")
_PUA_ANY = re.compile(r"[\ue000-\uf8ff]+")
# Cell 等字体把组合变音符号拆成独立 glyph：``Ba ̈ ckhed`` / ``Lunde ́ n``。
_SPLIT_DIACRITICS = re.compile(r"([A-Za-z])\s*([\u0300-\u036f]+)\s*([A-Za-z])")


def _join_split_diacritics(text: str) -> str:
    """把「字母 + 空格 + 组合音标 + 空格 + 字母」拼回一个 NFC 字符。"""
    previous = None
    while previous != text:
        previous = text
        text = _SPLIT_DIACRITICS.sub(
            lambda match: unicodedata.normalize("NFC", match.group(1) + match.group(2)
                                                + match.group(3)),
            text)
    return text


def normalise_text(text: str) -> str:
    """逐行清洗：NFKC + PUA 破折号 + 拆散的组合变音符号。

    顺序有讲究：先 NFKC 还原 ``ﬁ``/``ﬃ`` 等连字，再处理 PUA（NFKC 不碰私有区），
    最后拼合音标并再做一次 NFC——否则 ``Bäckhed`` 会留下游离的 ``\u0308``。
    """
    cleaned = unicodedata.normalize("NFKC", str(text or ""))
    cleaned = _PUA_BETWEEN_LETTERS.sub("-", cleaned)
    cleaned = _PUA_ANY.sub(" ", cleaned)
    cleaned = _join_split_diacritics(cleaned)
    return unicodedata.normalize("NFC", cleaned)


@dataclass
class Line:
    page: int
    block: int
    x0: float
    y0: float
    x1: float
    y1: float
    size: float
    text: str
    col: int = 0

    @property
    def width(self) -> float:
        return self.x1 - self.x0


def read_lines(pdf_path: str | pathlib.Path, *, max_pages: int | None = None,
               from_end: bool = False) -> list[Line]:
    """读取整篇 PDF 的文本行，并就地判定栏位。文件只读，不落任何临时文件。

    三步：
    1. 先按 block 收集原始行（保留 span）；
    2. 用 block 左端峰值算出本页栏分界（单栏为 None）；
    3. 再逐行落盘：横跨栏分界的行按 span 空档切成两段，各自带自己的栏号。
    """
    path = pathlib.Path(pdf_path)
    out: list[Line] = []
    with pymupdf.open(path) as doc:          # 只读
        total = doc.page_count
        if max_pages is None or total <= max_pages:
            first, last = 0, total
        elif from_end:                 # 大部头（书/年鉴）只读末尾，参考文献在那儿
            first, last = total - max_pages, total
        else:
            first, last = 0, max_pages
        for pno in range(first, last):
            page = doc[pno]
            width = page.rect.width
            raw: list[tuple[int, list[dict]]] = []
            block_x0: dict[int, float] = {}
            span_x0: list[float] = []
            for bi, block in enumerate(page.get_text("dict").get("blocks", [])):
                if block.get("type") != 0:
                    continue
                for ln in block.get("lines", []):
                    # 注意：只含空格 span 不能丢，否则词间空格会消失
                    spans = [s for s in ln.get("spans", []) if s.get("text", "")]
                    if not any(sp["text"].strip() for sp in spans):
                        continue
                    raw.append((bi, spans))
                    starts = [sp["bbox"][0] for sp in spans if sp["text"].strip()]
                    x0 = min(starts)
                    block_x0[bi] = min(block_x0.get(bi, x0), x0)
                    span_x0.extend(starts)
            # 分栏采样顺序见 _page_edges：**block 聚合优先**，碎词页才换同行连段样本。
            edges = _page_edges(raw, block_x0, span_x0, width)

            page_lines: list[Line] = []
            for bi, spans in raw:
                segments = _split_at_edges(spans, edges)
                for seg in segments:
                    text = "".join(sp["text"] for sp in seg)
                    # NFKC：把 ﬁ ﬂ ﬃ 等连字还原，否则题名对不上 Crossref；
                    # 同一趟顺手处理 PUA 破折号与拆散的组合音标。
                    text = normalise_text(text).strip()
                    if not text:
                        continue
                    x0 = min(sp["bbox"][0] for sp in seg)
                    y0 = min(sp["bbox"][1] for sp in seg)
                    x1 = max(sp["bbox"][2] for sp in seg)
                    y1 = max(sp["bbox"][3] for sp in seg)
                    col = _col_index(x0, edges)
                    page_lines.append(Line(
                        page=pno, block=bi, x0=x0, y0=y0, x1=x1, y1=y1,
                        size=max(float(sp.get("size", 0)) for sp in seg),
                        text=text, col=col))
            # 切栏之后再合并：碎词已被 col 钉死在同一栏内，物理上不可能跨栏误合并。
            out.extend(_merge_same_row_lines(page_lines))
    return out


# 同一视觉行上相邻片段的水平间隙阈值（pt）。同栏词间空格实测 5–10pt，
# 真实栏缝（Science 三栏）为 13.9–17.6pt，12pt 落在两者中间。
_ROW_MERGE_GAP = 12.0
# 基线分桶粒度：同一行的不同片段 y0 抖动远小于 2.5pt。
_ROW_BASELINE_BUCKET = 2.5


def _row_segment_starts(raw) -> list[float]:
    """把每页原始行按基线分桶，同桶内按 x0 排序后把「水平连段」的最左 x0 返回。

    连段判定用间隙 ``<= 12pt``：碎词之间是词距（5–10pt）会被连起来，真实栏缝
    （>13pt）保持断开。这样三栏页面的三个真实栏峰（如 48 / 234 / 414）才浮得出来。
    """
    rows: dict[int, list[tuple[float, float]]] = {}
    for _bi, spans in raw:
        marks = [sp for sp in spans if sp["text"].strip()]
        if not marks:
            continue
        y0 = min(sp["bbox"][1] for sp in marks)
        rows.setdefault(int(round(y0 / _ROW_BASELINE_BUCKET)), []).append(
            (min(sp["bbox"][0] for sp in marks), max(sp["bbox"][2] for sp in marks)))
    starts: list[float] = []
    for pieces in rows.values():
        pieces.sort()
        seg_start, seg_end = pieces[0]
        for x0, x1 in pieces[1:]:
            if x0 - seg_end <= _ROW_MERGE_GAP:
                seg_end = max(seg_end, x1)
                continue
            starts.append(seg_start)
            seg_start, seg_end = x0, x1
        starts.append(seg_start)
    return starts


# 同一视觉行被拆成多块的判据：原始行数超过「同行连段数」的这么多倍，才算碎词排版。
# 正常单/双栏页比例为 1.0（每行每栏恰好一个原始行）；旧 OCR 每词一块，比例能到 4–10。
_ROW_FRAGMENT_RATIO = 1.35


def _row_fragmented(raw, *, segments: list[float] | None = None,
                    ratio: float = _ROW_FRAGMENT_RATIO) -> bool:
    """本页是否存在「同一视觉行被拆成多个块」的碎词排版（旧 OCR / 部分 Science 末页）。

    分母取 ``_row_segment_starts`` 的长度：它把同一栏内词距 ``<=12pt`` 的碎片连成
    一段，长度 ≈ 行数 × 栏数。**不能用「基线桶数」当分母**——双栏页每个基线本来
    就有左右两条独立行，用桶数会把所有双栏页都判成碎词排版，从而把本修复变成
    空操作（``Hong 1995`` 就是这种正常双栏页）。
    """
    if segments is None:
        segments = _row_segment_starts(raw)
    if not segments:
        return False
    return len(raw) > len(segments) * ratio


def _page_edges(raw, block_x0, span_x0, width: float) -> list[float]:
    """本页栏边沿：**block 聚合优先**，只有碎词页才改用同行连段样本。

    ``block_x0`` 是物理排版最可信的分栏证据（缩进行不会自成 block），v2.7.0 及以前
    一直用它。v2.8.0 无条件换成 ``_row_segment_starts`` 造成实网回归：正常双栏页
    （如 ``Hong 1995`` 第 7 页，64 行、仅两栏）里少量右移的短行会让同行连段样本
    多出一个小峰，被 10% 阈值判成 3 栏，右栏正文被切成两半。
    碎词排版（``Grigliatti 1972`` / ``Blackwood 1998`` 末页）会淹没 block 峰，
    这时才必须换成同行连段样本——判据是 ``_row_fragmented`` 或 block 完全无峰。

    **按行加权**（V2.8.2）：早先按「每 block 1 票」统计，``Blackwood 1998`` 第 5 页
    第 3 栏整整 70 行被 PyMuPDF 合并成**单个 block**（全页仅 10 个 block），第 3 栏
    票数不足被漏检（只切出 ``[48, 222]``）。现在同一 block 内每行都给该 block 的
    最左端投 1 票，70 行的整栏与 70 个独立 block 的整栏等价。
    """
    # 按行加权：block 内每行投 1 票给该 block 的最左端（悬挂缩进不参与投票，
    # 因为 block_x0 取的是 block 内的 min x0）。
    weighted_blocks = [block_x0[bi] for bi, _ in raw if bi in block_x0]
    edges = _column_edges(weighted_blocks, width)
    segments = _row_segment_starts(raw)
    if not edges or _row_fragmented(raw, segments=segments):
        edges = _column_edges(segments, width)
    if not edges:
        edges = _edges_from_spans(span_x0, width)
    return edges


def _merge_same_row_lines(lines: list[Line]) -> list[Line]:
    """把「同一 (page, col) 内、同一基线、水平相接」的碎片合并回完整一行。

    旧 OCR 的 ``REFERENCES`` 区常出现每行拆成 4–5 个 text block 的情况，
    ``find_section`` 的 ``_refish_count`` 因此数不够 6 条而整段漏判。合并严格
    限定在同一 ``col`` 内——切栏已经完成，跨栏误合并在数学上不可能发生。
    输出顺序按「合并组最左成员的原始位置」排序，保证既有阅读顺序不变。
    """
    if not lines:
        return []
    groups: dict[tuple[int, int], list[tuple[int, Line]]] = {}
    order: list[tuple[int, int]] = []
    for position, line in enumerate(lines):
        key = (line.page, line.col)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append((position, line))

    merged: list[tuple[int, Line]] = []
    for key in order:
        members = sorted(groups[key], key=lambda item: (int(round(item[1].y0 / _ROW_BASELINE_BUCKET)),
                                                       item[1].x0, item[1].block))
        first_pos, current = members[0]
        for position, nxt in members[1:]:
            if abs(nxt.y0 - current.y0) <= _ROW_BASELINE_BUCKET and nxt.x0 >= current.x1 - 2.0:
                current = Line(page=current.page, block=current.block,
                               x0=min(current.x0, nxt.x0), y0=min(current.y0, nxt.y0),
                               x1=max(current.x1, nxt.x1), y1=max(current.y1, nxt.y1),
                               size=max(current.size, nxt.size),
                               text=(current.text + " " + nxt.text).strip(),
                               col=current.col)
                continue
            merged.append((first_pos, current))
            first_pos, current = position, nxt
        merged.append((first_pos, current))
    merged.sort(key=lambda item: item[0])
    return [line for _position, line in merged]


# 栏间距下限（占页宽比例）。三栏排版实测窄到 17%：
#   * Trends in Genetics：页宽 602.9pt、栏距 180.0pt（29.9%，刚好卡在旧的 30% 门槛外
#     0.87pt，整页判成单栏）；
#   * Science 三栏：页宽 593pt、栏距 114pt（19.2%，旧门槛 25%/30% 完全漏检）。
# 17% 仍然远大于 8–25pt 的悬挂缩进（595pt 页面上约 1.3%–4.2%），不会把缩进当栏。
_COL_GAP_RATIO = 0.17
# 首栏到次栏的最小距离略宽一点，避免把「首行缩进」形成的第一个小峰当成新栏。
_FIRST_GAP_RATIO = 0.18


def _split_at_edges(spans: list[dict], edges: list[float]) -> list[list[dict]]:
    """横跨栏边沿的行要在边沿处断开，否则左栏条目会和右栏正文粘成一句。"""
    if not edges:
        return [spans]
    segments: list[list[dict]] = [[spans[0]]]
    for prev, cur in zip(spans, spans[1:]):
        crosses = any(prev["bbox"][0] < e <= cur["bbox"][0] for e in edges)
        # 缝宽阈值 4.0pt：Trends in Genetics 的栏缝只有 7.8pt，旧的 8pt 门槛
        # 会把跨栏的两段粘成一句；而同一行内的词间空格远小于 4pt。
        if crosses and cur["bbox"][0] - prev["bbox"][2] > 4.0:
            segments.append([cur])
        else:
            segments[-1].append(cur)
    return segments


def _col_index(x0: float, edges: list[float]) -> int:
    """按栏边沿判栏号：取最后一个「不超过 x0 一点」的边沿。"""
    idx = 0
    for i, edge in enumerate(edges):
        if x0 + 6 >= edge:
            idx = i
    return idx


def _column_edges(block_x0, width: float, max_cols: int = 4) -> list[float]:
    """用 block 左端峰值求各栏起笔位置；单栏返回空列表。

    不能只取「两个峰」——三栏版面（部分 Nature/Science/Trends 排版）需要多个边沿，
    也不能用单链聚类（连续 x0 会被串成一类）。
    """
    xs = [x for x in block_x0 if x >= 15]          # <15pt 多是页码/水印
    if len(xs) < 6:
        return []
    peaks = Counter(round(x / 6) * 6 for x in xs)
    floor = max(2, int(len(xs) * 0.10))
    strong = sorted(x for x, n in peaks.items() if n >= floor)
    if not strong:
        return []
    edges = [strong[0]]
    for x in strong[1:]:
        # 相邻缩进（8–25pt 级）不能当成新栏；真实栏间距至少 17% 页宽
        if x - edges[-1] > width * _COL_GAP_RATIO and x - edges[0] > width * _FIRST_GAP_RATIO:
            edges.append(x)
        if len(edges) >= max_cols:
            break
    return edges if len(edges) >= 2 else []


def _edges_from_spans(xs: list[float], width: float, max_cols: int = 4) -> list[float]:
    """block 无法分栏时的兜底：直接在 span 左端直方图上找最多 ``max_cols`` 个峰。

    原实现只找 ``[left, right]`` 两栏，三栏页面上跨栏 block 会退化成"只有两栏"，
    兜底等于失效；这里按同一 17% 步进找齐多栏。
    """
    xs = [x for x in xs if x >= 15]
    if len(xs) < 40:
        return []
    peaks = Counter(round(x / 6) * 6 for x in xs)
    floor = max(3, int(len(xs) * 0.02))
    strong = sorted(x for x, n in peaks.items() if n >= floor)
    if len(strong) < 2:
        return []
    edges = [strong[0]]
    for x in strong[1:]:
        if x - edges[-1] > width * _COL_GAP_RATIO:
            edges.append(x)
        if len(edges) >= max_cols:
            break
    return edges if len(edges) >= 2 else []


def column_split(lines: list[Line]) -> list[Line]:
    """按「页 → 栏 → 纵坐标 → 横坐标」排序，得到正确阅读顺序（栏号已在 read_lines 里定好）。

    y 先按 3pt 分档再比较：像 MDPI 那种把条目编号单独放一个文本块、
    基线差 0.05pt 的排版，不分档会让「1.」排到条目正文后面去。
    """
    return sorted(lines, key=lambda l: (l.page, l.col, int(l.y0 / 3), l.x0))


def left_edge_and_tol(lines: list[Line]) -> tuple[float, float]:
    """返回（条目首行左端基准, 容差）：基准取最左簇，容差取到下一簇距离的一半。"""
    counts = Counter(round(ln.x0, 1) for ln in lines)
    floor = max(2, int(len(lines) * 0.08))       # 少量贴边页码/水印不参与定基准
    edges = sorted(x for x, n in counts.items() if n >= floor)
    if not edges:
        return (min(ln.x0 for ln in lines) if lines else 0.0), 2.0
    groups: list[list[float]] = [[edges[0]]]
    for x in edges[1:]:
        if x - groups[-1][-1] <= 3.0:
            groups[-1].append(x)
        else:
            groups.append([x])
    centers = [sum(g) / len(g) for g in groups]
    tol = (centers[1] - centers[0]) / 2.0 if len(centers) > 1 else 4.0
    return centers[0], min(6.0, max(0.8, tol))
