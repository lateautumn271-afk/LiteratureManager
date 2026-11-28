"""PDF → 带版面坐标的文本行（只读，不落盘）。

用 PyMuPDF 取 dict 级结构（block → line → span），保留每行 bbox 和所属 block。
栏位判定放在 block 级做：同一栏里逐行的 x0 会连续铺开（单链聚类会被"链"起来），
而 block 的左端只落在少数几个栏边界上，峰值非常干净。
"""
from __future__ import annotations

import pathlib
import unicodedata
from collections import Counter
from dataclasses import dataclass

import pymupdf

# 库里不少 PDF 结构有损（zlib/ExtGState 报错），MuPDF 会往 stderr 刷几千行；
# 这些文件照样能抽出文字，噪声只是干扰日志
pymupdf.TOOLS.mupdf_display_errors(False)
pymupdf.TOOLS.mupdf_display_warnings(False)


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
            # block 左端最干净（缩进行不会自成 block）；只有当整页只有一个 block 峰时
            # 才退回 span 直方图（跨栏 block 会把两栏并成一个峰）
            edges = _column_edges(block_x0.values(), width)
            if not edges:
                edges = _edges_from_spans(span_x0, width)

            for bi, spans in raw:
                segments = _split_at_edges(spans, edges)
                for seg in segments:
                    text = "".join(sp["text"] for sp in seg)
                    # NFKC：把 ﬁ ﬂ ﬃ 等连字还原，否则题名对不上 Crossref
                    text = unicodedata.normalize("NFKC", text).strip()
                    if not text:
                        continue
                    x0 = min(sp["bbox"][0] for sp in seg)
                    y0 = min(sp["bbox"][1] for sp in seg)
                    x1 = max(sp["bbox"][2] for sp in seg)
                    y1 = max(sp["bbox"][3] for sp in seg)
                    col = _col_index(x0, edges)
                    out.append(Line(page=pno, block=bi, x0=x0, y0=y0, x1=x1, y1=y1,
                                    size=max(float(sp.get("size", 0)) for sp in seg),
                                    text=text, col=col))
    return out


def _split_at_edges(spans: list[dict], edges: list[float]) -> list[list[dict]]:
    """横跨栏边沿的行要在边沿处断开，否则左栏条目会和右栏正文粘成一句。"""
    if not edges:
        return [spans]
    segments: list[list[dict]] = [[spans[0]]]
    for prev, cur in zip(spans, spans[1:]):
        crosses = any(prev["bbox"][0] < e <= cur["bbox"][0] for e in edges)
        if crosses and cur["bbox"][0] - prev["bbox"][2] > 8:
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


def _split_at_edges(spans: list[dict], edges: list[float]) -> list[list[dict]]:
    """横跨栏边沿的行要在边沿处断开，否则左栏条目会和右栏正文粘成一句。"""
    if not edges:
        return [spans]
    segments: list[list[dict]] = [[spans[0]]]
    for prev, cur in zip(spans, spans[1:]):
        crosses = any(prev["bbox"][0] < e <= cur["bbox"][0] for e in edges)
        if crosses and cur["bbox"][0] - prev["bbox"][2] > 8:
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

    不能只取「两个峰」——三栏版面（部分 Nature/Science 排版）需要多个边沿，
    也不能用单链聚类（连续 x0 会被串成一类）。
    """
    xs = [x for x in block_x0 if x >= 15]          # <15pt 多是页码/水印
    if len(xs) < 6:
        return []
    peaks = Counter(round(x / 6) * 6 for x in xs)
    floor = max(3, int(len(xs) * 0.15))
    strong = sorted(x for x, n in peaks.items() if n >= floor)
    if not strong:
        return []
    edges = [strong[0]]
    for x in strong[1:]:
        # 相邻缩进（8pt 级）不能当成新栏；真实栏间距至少 0.25 页宽
        if x - edges[-1] > width * 0.25 and x - edges[0] > width * 0.3:
            edges.append(x)
        if len(edges) >= max_cols:
            break
    return edges if len(edges) >= 2 else []


def _edges_from_spans(xs: list[float], width: float) -> list[float]:
    """block 无法分栏时的兜底：直接在 span 左端直方图上找两个峰。"""
    xs = [x for x in xs if x >= 15]
    if len(xs) < 40:
        return []
    peaks = Counter(round(x / 6) * 6 for x in xs)
    floor = max(3, int(len(xs) * 0.02))
    strong = sorted(x for x, n in peaks.items() if n >= floor)
    if len(strong) < 2:
        return []
    left = strong[0]
    right = next((x for x in strong[1:] if x - left > width * 0.3), None)
    return [left, right] if right is not None else []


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
