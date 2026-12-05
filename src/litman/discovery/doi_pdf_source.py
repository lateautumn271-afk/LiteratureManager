"""PDF → 参考文献（后端 SDK，PDFIMPORT-01 冻结契约）。

职责边界：本模块只负责「一份 PDF → list[core.Reference]」，不碰 TUI、不碰检索、
不落任何临时文件。上层拿到结果后照旧调用 `Session.replace()/append()` 即可，
与「粘贴文本 → parse_references」那条路径完全同构。

三个约束（TASK.md LOCKED）：
- 只读：PDF 以只读方式打开，不在 PDF 所在目录写任何东西
- 页数上限：默认只读末尾 120 页（书的参考文献在末尾；全库实测避免大部头吃满时间）
- 可降级：GROBID 不可用就退回 DOFE 自己的解析器，并在返回值里标 `degraded=True`

pymupdf 是懒加载的：缺它时 import 本模块不会失败，所有接口返回 status='error'。
"""
from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass, field

from . import DOFE_v6 as core

DEFAULT_BASE = 'http://127.0.0.1:8070'
DEFAULT_MAX_PAGES = 120        # 末尾 120 页足够覆盖绝大多数期刊论文与书的参考文献
GROBID_BATCH = 20              # 一次请求 20 条：批量比单条快一个数量级
GROBID_TITLE_FLOOR = 0.7       # 与 pdf_title.pick_title 的阈值保持一致

INSTALL_HINT = '缺少 PDF 组件（pymupdf）。请先执行：pip install -r requirements_tui.txt'


@dataclass
class PdfRef:
    """一条从 PDF 里取出来的参考文献。"""

    ref: core.Reference      # number/raw/title/author/year/embedded_dois/journal/volume/pages/kind 均已填好
    raw: str                 # 切分出的原始串（与 ref.raw 相同，方便前端直接展示）
    tier: str                # 'A' 可直接检索 | 'B' 但题名来自备用解析 | 'C' 需人工
    title_source: str        # 'grobid' | 'grobid-weak' | 'dofe' | 'none'
    searchable: bool         # False = 不自动检索（只有 grobid 系题名才为 True）


@dataclass
class PdfImport:
    """一次导入的结果。status 的每种取值都配了可直接显示的 message。"""

    path: str
    pages: int               # 实际读取的页数（受 max_pages 约束）
    status: str              # 'ok' | 'no_text' | 'no_section' | 'heading_missing' | 'error'
    degraded: bool           # True = GROBID 不可用，字段来自 DOFE 解析器
    entries: list[PdfRef] = field(default_factory=list)
    message: str = ''


# --------------------------------------------------------------------------- #
# 懒加载
# --------------------------------------------------------------------------- #
def _primitives():
    """取四个 PDF 原语模块。缺 pymupdf 时抛 ImportError（由调用方转成 status='error'）。"""
    from . import pdf_grobid
    from . import pdf_refs
    from . import pdf_text
    from . import pdf_title
    return pdf_text, pdf_refs, pdf_grobid, pdf_title


# 水印/页眉行：带这些标记的行不算"正文"。
_WATERMARK_LINE = re.compile(
    r'(?:downloaded\s+from|all\s+rights\s+reserved|copyright|©|'
    r'licen[cs]e[ds]?\s+(?:to|by|under)|terms\s+and\s+conditions|'
    r'https?://|www\.|doi\.org/|purchase|subscribe|institutional\s+access|'
    r'author\s+manuscript|page\s+\d+\s+of\s+\d+)', re.I)


def _effective_line_count(lines) -> int:
    """真正像正文的行数：够长、有字母、不是水印/页眉/版权行。"""
    count = 0
    for line in lines or ():
        text = str(getattr(line, "text", "") or "").strip()
        if len(text) < 8:
            continue
        letters = sum(1 for char in text if char.isalpha())
        if letters < 6:
            continue
        if _WATERMARK_LINE.search(text):
            continue
        count += 1
    return count


def _page_count(pdf_text, path: pathlib.Path) -> int:
    """总页数。单独开一次是为了让扫描件也能报出真实页数（read_lines 对它返回空）。"""
    pymupdf = getattr(pdf_text, 'pymupdf', None)
    if pymupdf is None:                      # 理论上不会发生：pdf_text 顶层就 import 了
        import pymupdf as _m               # type: ignore[no-redef]
        pymupdf = _m
    with pymupdf.open(path) as doc:           # 只读
        return int(doc.page_count)


def _tier(title: str, source: str, raw: str) -> str:
    """口径与 library_scan 的 tier_of 对齐：A 有 GROBID 题名且原文够长，B 是备用解析补的，C 其余。"""
    if title and source in ('grobid', 'grobid-weak'):
        return 'A' if len(raw) >= 20 else 'C'
    if title and source == 'dofe':
        return 'B'
    return 'C'


# --------------------------------------------------------------------------- #
# 公开接口
# --------------------------------------------------------------------------- #
def inspect_pdf(path, *, max_pages: int = DEFAULT_MAX_PAGES) -> dict:
    """轻量预检：只读文本行，不做切分、不调用 GROBID。供 UI 先判断值不值得继续。

    返回 {'pages': int, 'has_text': bool, 'chars': int}。任何异常都折算成
    has_text=False，绝不把异常抛给界面。
    """
    try:
        pdf_text, _refs, _grobid, _title = _primitives()
        target = pathlib.Path(path)
        lines = pdf_text.read_lines(target, max_pages=max_pages, from_end=True)
        total = _page_count(pdf_text, target)
        return {'pages': min(total, max_pages),
                'has_text': bool(lines),
                'chars': sum(len(ln.text) for ln in lines)}
    except Exception:
        return {'pages': 0, 'has_text': False, 'chars': 0}


def load_pdf(path, *, use_grobid: bool = True, max_pages: int = DEFAULT_MAX_PAGES,
             base: str = DEFAULT_BASE) -> PdfImport:
    """把一份 PDF 解析成参考文献列表。任何失败都体现在 status/message 上，不抛异常。

    KeyboardInterrupt 等 BaseException 不在此吞掉（见 TASK 的 Failure path）。
    """
    target = pathlib.Path(path)
    shown = str(target)

    try:
        pdf_text, pdf_refs, pdf_grobid, pdf_title = _primitives()
    except ImportError:
        return PdfImport(shown, 0, 'error', False, [], INSTALL_HINT)

    if not target.is_file():
        return PdfImport(shown, 0, 'error', False, [], f'找不到文件：{target}')

    # 1) 读取文本行（只读、只读末尾 max_pages 页）
    try:
        lines = pdf_text.read_lines(target, max_pages=max_pages, from_end=True)
    except Exception as exc:                       # 损坏文件、加密 PDF 等
        return PdfImport(shown, 0, 'error', False, [], f'这个 PDF 打不开（{type(exc).__name__}）')

    try:
        total = _page_count(pdf_text, target)
    except Exception:
        total = len({ln.page for ln in lines})
    pages = min(total, max_pages) if total else len({ln.page for ln in lines})

    if not lines:
        return PdfImport(shown, pages, 'no_text', False, [],
                         '这份 PDF 没有文本层（可能是扫描件），无法提取参考文献')

    # 有些"扫描件"其实带一层水印文本（Downloaded from … / All rights reserved /
    # Copyright …），旧版会把它当成正文去切条目，产出 0 条或一堆垃圾。有效正文
    # 少于 5 行时直接按无文本处理，让上游提示"疑似扫描件"，别再假装解析过。
    if _effective_line_count(lines) < 5:
        return PdfImport(shown, pages, 'no_text', False, [],
                         '仅有页眉/水印文本（疑似扫描件），未找到可用的正文')

    # 2) 定位参考文献区并切条目
    ordered = pdf_text.column_split(lines)
    body = pdf_refs.find_section(ordered)
    if not body:
        return PdfImport(shown, pages, 'no_section', False, [],
                         '没有找到参考文献区，可以手动粘贴文本再试')

    entries = pdf_refs.split_entries(body)
    if not entries:
        return PdfImport(shown, pages, 'heading_missing', False, [],
                         '找到了参考文献区，但没能切出完整条目')

    # 3) 字段解析：GROBID 优先，整条链路可降级
    degraded = False
    parsed: list[dict] = [{} for _ in entries]
    if use_grobid:
        degraded = _fill_with_grobid(pdf_grobid, entries, parsed, base)
    else:
        degraded = True

    # 4) 组装 Reference
    refs = [ _build_ref(core, pdf_grobid, pdf_title, idx, entry, fields)
             for idx, (entry, fields) in enumerate(zip(entries, parsed), 1) ]

    if degraded:
        message = f'共 {len(refs)} 条参考文献（GROBID 未启动，字段质量较低）'
    else:
        message = f'共 {len(refs)} 条参考文献'
    return PdfImport(shown, pages, 'ok', degraded, refs, message)


def references_of(imp: PdfImport, *, only_searchable: bool = False) -> list[core.Reference]:
    """取出可直接喂给 Session.replace()/append() 的 Reference 列表。"""
    return [e.ref for e in imp.entries if (not only_searchable or e.searchable)]


def tier_counts(imp: PdfImport) -> dict:
    """三档计数，供 UI 显示「可自动检索 N / 需人工 M / 无法识别 K」。"""
    out = {'A': 0, 'B': 0, 'C': 0}
    for entry in imp.entries:
        if entry.tier in out:
            out[entry.tier] += 1
    return out


# --------------------------------------------------------------------------- #
# 内部实现
# --------------------------------------------------------------------------- #
def _fill_with_grobid(pdf_grobid, entries, parsed: list[dict], base: str) -> bool:
    """逐批调用 GROBID，就地填充 parsed。返回 True 表示发生了降级。

    批内失败重试一次（偶发 500 / 超时），仍失败就只让这一批留空——那一批的题名
    会退回 DOFE 解析器，整篇仍然可用，不因为一批失败就全篇作废。
    """
    try:
        if not pdf_grobid.is_alive(base, timeout=2.0):
            return True
    except Exception:
        return True

    degraded = False
    for start in range(0, len(entries), GROBID_BATCH):
        chunk = entries[start:start + GROBID_BATCH]
        for attempt in (0, 1):
            try:
                got = pdf_grobid.parse_citations([e.text for e in chunk], base=base)
                parsed[start:start + len(chunk)] = got
                break
            except Exception:
                if attempt == 1:
                    degraded = True
    return degraded


def _build_ref(core_mod, pdf_grobid, pdf_title, idx: int, entry, fields: dict) -> PdfRef:
    """把一条切分结果 + GROBID 字段合成 PdfRef。"""
    raw = entry.text
    fields = fields or {}
    title, source = pdf_title.pick_title(raw, fields.get('title') or '')
    if not title:
        title, source = '', 'none'
    kind = pdf_grobid.classify_kind(raw, fields.get('kind') or 'other')
    authors = [str(a).strip() for a in (fields.get('authors') or []) if str(a).strip()]
    # 只留第一位作者会丢掉"作者前缀"，而 GROBID 的截断往往正好发生在第一位
    # （"Charles R Hargraves" → "Charles R"）。保留前 5 位，让下游能拿原文
    # 作者前缀去佐证；surname_tokens/extract_first_author_family 只取第一段，
    # 所以首作者姓氏的语义完全不变。
    author = ', '.join(authors[:5]) if authors else ''
    year, journal = fields.get('year'), fields.get('journal') or ''
    volume, pages = fields.get('volume') or '', fields.get('pages') or ''
    if not fields:
        # 无 GROBID（未启动 / use_grobid=False）时的降级：用 DOFE 自己的解析器回填
        # 作者/年份/刊名/卷/页。题名仍由 pick_title 决定、tier 口径不变，
        # 这里只补"检索需要但 pick_title 不管"的字段。
        try:
            fallback = core_mod.make_reference(str(idx), raw)
        except Exception:                      # noqa: BLE001 - 解析失败就保持空字段
            fallback = None
        if fallback is not None:
            author = author or fallback.author or ''
            year = year if year is not None else fallback.year
            journal = journal or fallback.journal or ''
            volume = volume or fallback.volume or ''
            pages = pages or fallback.pages or ''
    # 题名里的 arXiv 编号转官方 DOI：预印本条目因此能走 DOI 直查，而不是模糊检索。
    embedded = core_mod.with_arxiv_dois(core_mod.extract_dois(raw), raw, limit=3)
    ref = core_mod.Reference(
        number=str(idx),
        raw=raw,
        title=title,
        author=author,
        year=year,
        embedded_dois=embedded,
        journal=journal,
        volume=volume,
        pages=pages,
        kind=kind,
    )
    return PdfRef(ref=ref, raw=raw, tier=_tier(title, source, raw),
                  title_source=source,
                  searchable=bool(title) and source in ('grobid', 'grobid-weak'))
