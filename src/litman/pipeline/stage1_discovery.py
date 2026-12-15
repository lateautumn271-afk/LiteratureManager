"""阶段一发现：输入识别、串/并发检索、PDF 标题闸与统一结果（Wave 49B 拆出）。

完整保留两段式“阶段一不写目标库”与 ADR-0002 只补空位；元数据补全与批量合并
分别拆至 ``stage1_metadata`` / ``stage1_batch``，并在本模块底部完整 re-export，
旧导入路径与 monkeypatch 语义保持不变。
"""

from __future__ import annotations

import os
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

from ..discovery import cn_parser, doi_pdf_source, doi_storage
from ..discovery import dofe_facade as dofe
from ..discovery.bib_record import BibRecord, load_bib_batch, session_to_bib_records
from ..discovery.cn_sources import enrich_cn_record
from ..discovery.doi_service import Settings
from ..discovery.doi_session import Session
from ..portable import PortableConfig, PortableError
from .stage1_metadata import (
    METADATA_MAX_BODY,
    METADATA_TIMEOUT,
    _EMPTY_METADATA,
    _LLM_RETIRED_NOTE,
    _author_names,
    _enrich_bib_record,
    _enrich_doi_list_records,
    _http_json,
    _llm_retired,
    _metadata_from_candidate,
    _metadata_from_crossref,
    _metadata_from_openalex,
    _metadata_from_registry,
    _metadata_top_up_enabled,
    _top_up_metadata,
)

# --------------------------------------------------------------------------- #
# 批量发现（V3.5 Wave 23）
# --------------------------------------------------------------------------- #
#: 一次批量发现最多接受的文件数（V4.0 Wave 33A：50 → 2000）。
#: 这条上限现在只防"把整个盘拖进来"这种失控输入，不再充当"人眼看着累"的
#: 提示线——真正的可承担上限交给了持久化会话：每份文件解析完就落盘，前端用
#: ``GET /api/discover/sessions/{id}/rows`` 服务端分页翻，不需要一次看完。
MAX_BATCH_FILES = 2000

#: 后台任务最终返回值里内联多少行。超过这个数，``records`` 只带前 N 条并挂
#: ``records_truncated`` / ``total_records``；全量行走会话分页接口取回。
#: 这是"结果不进内存又不出 413"的分界线：1600 条记录约 2 MiB JSON，一次塞进
#: 任务 result 再经 SSE 推给前端，内存与带宽都要翻好几倍。
INLINE_RECORDS_LIMIT = 500

#: 批量目录扫描认的扩展名——与 ``DISCOVER_SUFFIXES`` 保持一致，同一份判定。
#: Wave 35A 补 ``.ris`` / ``.enw``：中文题录导出的两个标准后缀。
BATCH_SUFFIXES = (".pdf", ".txt", ".json", ".ris", ".enw")


# --------------------------------------------------------------------------- #
# 结果结构
# --------------------------------------------------------------------------- #
@dataclass
class DiscoveryResult:
    input_kind: str
    source_path: str
    records: list = field(default_factory=list)
    confirmed: list = field(default_factory=list)
    review: list = field(default_factory=list)
    not_found: list = field(default_factory=list)
    tier_counts: dict = field(default_factory=dict)
    pdf_tiers: dict = field(default_factory=dict)
    grobid_used: bool = False
    llm_summary: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    #: 用户在中途按了「中止」。已完成的条目仍然有效，所以这不是错误状态：
    #: 记录原样带出，只多一个"这不是完整结果"的标记。
    cancelled: bool = False
    #: ``collect_candidates=True`` 时才有值，下标与 ``session_to_bib_records``
    #: 一一对应（被 skip 的条目本来就不进 records，这里同样跳过）。
    candidates_list: list = field(default_factory=list)
    script_notes: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "input_kind": self.input_kind,
            "source_path": self.source_path,
            "records": [r.to_dict() for r in self.records],
            "confirmed": len(self.confirmed),
            "review": len(self.review),
            "not_found": len(self.not_found),
            "tier_counts": dict(self.tier_counts),
            "pdf_tiers": dict(self.pdf_tiers),
            "grobid_used": self.grobid_used,
            "llm_summary": dict(self.llm_summary),
            "warnings": list(self.warnings),
            "cancelled": bool(self.cancelled),
        }

# --------------------------------------------------------------------------- #
# 输入识别
# --------------------------------------------------------------------------- #
def read_text(path) -> str:
    target = Path(path)
    for encoding in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            return target.read_text(encoding=encoding)
        except UnicodeError:
            continue
    return target.read_text(encoding="utf-8", errors="replace")


_DOI_PREFIXES = ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/",
                 "http://dx.doi.org/", "doi:")


def doi_of_line(line: str) -> str | None:
    """一行文本若"就是一个 DOI"（可带 doi.org 链接前缀），返回规范化 DOI。"""
    text = str(line or "").strip()
    lowered = text.casefold()
    for prefix in _DOI_PREFIXES:
        if lowered.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    text = text.strip().strip("<>")
    candidate = dofe.tidy_doi(text)
    return candidate if dofe.is_doi(candidate) else None


def classify_input(path) -> str:
    """按内容而不是扩展名判断输入类型——用户手里常常是 .txt 包着 DOI 列表。

    Wave 35A 多了一档 ``bib_export``：RefWorks / RIS / EndNote / NoteExpress
    四种题录导出。它们**必须靠内容认**——知网导出的文件叫 ``.txt``，EndNote
    导出的叫 ``.enw``，而万方的 RIS 有时干脆没有后缀。认错的代价是把一份结构
    化题录当自由引文丢给 DOFE，换来一堆"待核实"，所以顺序是：先认题录，再认
    DOI 列表，剩下的才是自由引文。
    """
    target = Path(path)
    suffix = target.suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix == ".json":
        return "bib_batch"
    text = read_text(target)
    if cn_parser.detect_bib_format(text):
        return "bib_export"
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and all(doi_of_line(line) for line in lines):
        return "doi_list"
    return "text"


def batch_too_many_message(count: int, limit: int = MAX_BATCH_FILES) -> str:
    """超限时的中文提示：两个数字都在，且给出下一步怎么做。

    旧文案 ``"%d > %d"`` 只在开发日志里读得懂；用户看到的是一个裸不等式，既
    不知道上限是多少、也不知道该改什么。``E_BATCH_TOO_MANY`` 这个码不变——
    前端按码分支，按句读。
    """
    return "一次最多解析 %d 个文件（当前 %d 个），请分批或按子目录导入" % (
        int(limit), int(count))


def collect_batch_files(folder: Path | str, *, recursive: bool = False,
                        max_files: int = MAX_BATCH_FILES) -> list[Path]:
    """一个文件夹 → 批量发现真正会去读的那串文件（有序、有上限）。

    排序用相对路径（POSIX 分隔符、小写折叠），所以同一棵树在 Windows 与
    Linux 上给出同一个顺序，任务进度条不会因为盘符大小写而抖动。

    拒绝是明确的：空目录给 ``E_BATCH_EMPTY``，超限给 ``E_BATCH_TOO_MANY``，
    路径不存在给 ``E_BATCH_PATH``——前端据此说人话，而不是静默跑一个 0 条结果。
    """
    base = Path(folder).expanduser()
    try:
        base = base.resolve()
    except (OSError, ValueError):
        raise PortableError("E_BATCH_PATH", str(folder)) from None
    if not base.is_dir():
        raise PortableError("E_BATCH_PATH", str(folder))
    wanted = tuple(suffix.casefold() for suffix in BATCH_SUFFIXES)
    walker = base.rglob("*") if recursive else base.iterdir()
    found = [path for path in walker
             if path.is_file() and path.suffix.casefold() in wanted]
    found.sort(key=lambda path: path.relative_to(base).as_posix().casefold())
    if not found:
        raise PortableError("E_BATCH_EMPTY", str(base))
    limit = max(1, int(max_files))
    if len(found) > limit:
        raise PortableError("E_BATCH_TOO_MANY",
                            batch_too_many_message(len(found), limit))
    return found


# --------------------------------------------------------------------------- #
# 暂停 / 中止检查点（Wave 23）
# --------------------------------------------------------------------------- #
def _wait_turn(wait_if_paused, cancel_event) -> bool:
    """过一道检查点：暂停时阻塞，被中止时返回 ``False``。

    顺序是刻意的——先等（可能要等很久），再问取消。反过来的话，一个在暂停
    期间被中止的作业要等到下次恢复才会发现这件事。
    """
    if wait_if_paused is not None and not wait_if_paused():
        return False
    return not (cancel_event is not None and cancel_event.is_set())


def _notify(on_progress, payload: dict) -> None:
    """进度回调只允许"锦上添花"：它抛异常绝不能毁掉已经完成的检索结果。"""
    if on_progress is None:
        return
    try:
        on_progress(payload)
    except Exception:  # noqa: BLE001 - 见上
        pass


def run_discovery(input_path, *, paths, config: PortableConfig | None = None,
                  use_grobid: bool = True, use_llm: bool = False,
                  offline: bool = False, proxy_url: str | None = None,
                  api_client=None, settings: Settings | None = None,
                  grobid_base: str | None = None,
                  on_progress=None, cancel_event=None, wait_if_paused=None,
                  collect_candidates: bool = False, cn_clients=None) -> DiscoveryResult:
    """把一份输入变成 `BibRecord` 列表；两段式与无人值守共用这一段。

    Wave 23 起这里也负责"能不能停下来"：``wait_if_paused`` 阻塞式检查点 +
    ``cancel_event``。中止不是失败——已完成的条目照样带出，只把
    ``cancelled`` 标成真，调用方据此显示"这是部分结果"。

    ``cn_clients``（Wave 36A）是可注入的中文 L1 检索客户端清单：默认按需构造
    NCPSSD / PubScholar，测试可以塞假客户端从而 100% 离线。
    """
    config = config or PortableConfig()
    # 必须先绑定：Settings 的默认 output_dir / cache_path 在实例化时取值。
    doi_storage.bind_portable_paths(paths)
    settings = settings or Settings()

    source_path = str(Path(input_path))
    kind = classify_input(input_path)
    warnings: list = []
    pdf_tiers: dict = {}
    grobid_used = False

    if kind == "bib_batch":
        records = load_bib_batch(input_path)
        return _discovery_result(kind, source_path, records, pdf_tiers={}, grobid_used=False,
                                 llm_summary={"requested": False}, warnings=warnings)

    if kind == "bib_export":
        # 平台导出的题录文件：字段边界由平台保证，解析完即为可信记录。
        # 解析不出来时**不抛异常**——一份 2000 行的导出里偶尔有一块残片，
        # 记一条 warning 比让整批失败有用得多。
        records = cn_parser.parse_bib_export_text(read_text(input_path),
                                                  source=Path(input_path).name)
        if not records:
            warnings.append("%s：识别为题录导出但没有解析出任何条目"
                            % Path(input_path).name)
        return _discovery_result(kind, source_path, records, pdf_tiers={}, grobid_used=False,
                                 llm_summary={"requested": False}, warnings=warnings)

    if kind == "doi_list":
        doi_values = [doi_of_line(line) for line in read_text(input_path).splitlines()
                      if line.strip()]
        records, seen = [], set()
        for doi in doi_values:
            if not doi or doi.casefold() in seen:
                continue
            seen.add(doi.casefold())
            records.append(BibRecord(doi=doi, confirmation_status="confirmed",
                                     decided_by="direct_doi", source="direct_doi",
                                     tier="DIRECT", raw_citation=doi))
        if not offline:
            # 裸 DOI 只有一串编号：Stage-2 归档时 ``archive_verified`` 需要标题与
            # 第一作者才能落库（``E_AUTHOR_MISSING`` 就是这么来的）。这里一次性
            # 按 DOI 取权威注册信息回填，离线或查询失败时保留原样（绝不编造）。
            client = api_client or _make_client(settings, proxy_url or config.proxy_url)
            records = _enrich_doi_list_records(records, client)
        return _discovery_result(kind, source_path, records, pdf_tiers={}, grobid_used=False,
                                 llm_summary={"requested": False}, warnings=warnings)

    # PDF / 自由引文文本：先构造 Session。
    # 解析一份 PDF 可能要几十秒（GROBID），所以暂停/中止必须在动手之前就过一次。
    if not _wait_turn(wait_if_paused, cancel_event):
        return _discovery_result(kind, source_path, [], pdf_tiers={}, grobid_used=False,
                                 llm_summary=_llm_retired(),
                                 warnings=warnings, cancelled=True)

    session = Session()
    mixed_plan = None
    if kind == "pdf":
        # 显式参数 → 设置页里的回环地址 → load_pdf 自带默认值。以前只有显式
        # 参数一条路，用户在界面上改了端口等于没改。
        base = grobid_base or getattr(config, "grobid_base", None)
        import_result = doi_pdf_source.load_pdf(
            input_path, use_grobid=use_grobid,
            **({"base": base} if base else {}))
        if import_result.status != "ok":
            raise ValueError("%s: %s" % (import_result.status, import_result.message))
        grobid_used = use_grobid and not import_result.degraded
        if import_result.degraded:
            warnings.append("GROBID 不可用，PDF 字段退回内置解析器（已优雅降级）")
        pdf_tiers = doi_pdf_source.tier_counts(import_result)
        session.replace([entry.ref for entry in import_result.entries])
        _gate_pdf_entries(session, import_result)
    else:
        text = read_text(input_path)
        plan, notes = cn_parser.split_bilingual_citations(text)
        warnings.extend(_mixed_warnings(notes))
        if any(segment == "cn" for segment, _payload in plan):
            # 有中文引文：中英分流，中文那条不再进 DOFE（它读不懂），英文块原样
            # 走既有链路。纯英文文本的 plan 里只有 ("en", 全文) 一块，会走
            # 下面的老路径，逐字节不变。
            mixed_plan = plan
        else:
            session.replace(_refs_from_text(text, settings))

    if mixed_plan is not None:
        records, candidates_list, script_notes, cancelled = _resolve_mixed(
            mixed_plan, settings=settings,
            client_factory=lambda: _make_client(settings, proxy_url or config.proxy_url),
            offline=offline, collect_candidates=collect_candidates,
            on_progress=on_progress, cancel_event=cancel_event,
            wait_if_paused=wait_if_paused, warnings=warnings,
            proxy_url=proxy_url or config.proxy_url, cn_clients=cn_clients)
        return _discovery_result(kind, source_path, records, pdf_tiers=pdf_tiers,
                                 grobid_used=grobid_used, llm_summary=_llm_retired(),
                                 warnings=warnings, cancelled=cancelled,
                                 candidates_list=candidates_list if collect_candidates else [],
                                 script_notes=script_notes if collect_candidates else [])

    if offline:
        records = session_to_bib_records(session)
        return _discovery_result(kind, source_path, records, pdf_tiers=pdf_tiers,
                                 grobid_used=grobid_used,
                                 llm_summary=_llm_retired(),
                                 warnings=warnings)

    client = api_client or _make_client(settings, proxy_url or config.proxy_url)
    if hasattr(client, "source_flags"):
        client.source_flags = {"europepmc": settings.use_europepmc,
                               "openalex": settings.use_openalex,
                               "semantic_scholar": getattr(settings, "use_semantic_scholar", True)}
    try:
        cancelled = _search_session(session, client, settings,
                                    on_progress=on_progress, cancel_event=cancel_event,
                                    wait_if_paused=wait_if_paused)
    except Exception:
        # 检索阶段炸了就是整体失败：先把缓存尽力落盘，再把异常原样抛出——
        # 悄悄吞掉会让上游以为拿到的是"部分结果"而不是"出错了"。
        saver = getattr(client, "save", None)
        if callable(saver):
            try:
                saver()
            except Exception:  # noqa: BLE001 - 缓存落盘失败不影响异常本身
                pass
        raise
    else:
        saver = getattr(client, "save", None)
        if callable(saver):
            try:
                saver()
            except Exception:  # noqa: BLE001 - 缓存落盘失败不影响已得结果
                warnings.append("检索缓存保存失败（不影响本次结果）")

    # Wave 24：进程内 LLM 裁决整条退役。待核实条目改由侧栏 Agent 按
    # ``reference-adjudication`` 技能裁决，脚本只写请求、校验结果。
    llm_summary = _llm_retired()
    if use_llm:
        warnings.append(_LLM_RETIRED_NOTE)

    records = session_to_bib_records(session)
    candidates_list: list = []
    script_notes: list = []
    if collect_candidates:
        candidates_list, script_notes = _session_candidate_lists(session, records)
    return _discovery_result(kind, source_path, records, pdf_tiers=pdf_tiers,
                             grobid_used=grobid_used, llm_summary=llm_summary,
                             warnings=warnings, cancelled=cancelled,
                             candidates_list=candidates_list, script_notes=script_notes)


def _mixed_warnings(notes) -> list:
    """把 cn_parser 的"跳过了第 N 行"提示变成批次 warnings 的一部分。"""
    return [str(note) for note in (notes or ()) if str(note or "").strip()]


def _resolve_mixed(plan, *, settings, client_factory, offline, collect_candidates,
                   on_progress, cancel_event, wait_if_paused, warnings,
                   proxy_url: str | None = None, cn_clients=None) -> tuple:
    """中英混合引文：中文逐条解析，连续的英文块仍交给 DOFE 检索。

    为什么按"块"而不是"整篇一次性检索"：DOFE 只认英文语法，把中文行一起喂进去
    会得到一堆与题无关的候选；而把整篇英文拆成多块则是为了**保持原序**——用户
    粘贴的次序就是他要的结果次序，任何重排都会让"第 3 条去哪了"变成悬案。

    代价说明：一份中英交替的文件会发起多轮检索，DOFE 的进度计数每块重新开始。
    这在真实语料里很少见（中文引文通常集中在一段），换来的确定性值得。

    返回 ``(records, candidates_list, script_notes, cancelled)``，四条列表严格等长。
    """
    records: list = []
    candidates_list: list = []
    script_notes: list = []
    cancelled = False
    client = None
    for segment, payload in plan or ():
        if segment == "cn":
            # Wave 36A：中文自由引文先是 ``review``，这里用 L1 合法中文源（NCPSSD /
            # PubScholar）补全；只有"题名 ≥0.90 + 完整中文首作者 + 年份一致"三条
            # 同时成立才升格 ``confirmed``，且只补空位（ADR-0002）。离线时零请求。
            enriched, cn_candidates, cn_note = enrich_cn_record(
                payload, clients=cn_clients, offline=offline, proxy_url=proxy_url)
            records.append(enriched)
            candidates_list.append(cn_candidates)
            script_notes.append(cn_note)
            continue
        session = Session()
        session.replace(_refs_from_text(payload, settings))
        if not offline:
            if client is None:
                client = client_factory()
                if hasattr(client, "source_flags"):
                    client.source_flags = {
                        "europepmc": settings.use_europepmc,
                        "openalex": settings.use_openalex,
                        "semantic_scholar": getattr(settings, "use_semantic_scholar", True)}
            if not _wait_turn(wait_if_paused, cancel_event):
                cancelled = True
                break
            cancelled = _search_session(session, client, settings, on_progress=on_progress,
                                        cancel_event=cancel_event,
                                        wait_if_paused=wait_if_paused)
        segment_records = session_to_bib_records(session)
        records.extend(segment_records)
        if collect_candidates and not offline:
            seg_candidates, seg_notes = _session_candidate_lists(session, segment_records)
            candidates_list.extend(seg_candidates)
            script_notes.extend(seg_notes)
        else:
            candidates_list.extend([[] for _ in segment_records])
            script_notes.extend(["" for _ in segment_records])
        if cancelled:
            warnings.append("中英混合引文在英文块检索时被中止，已完成的条目仍然有效")
            break
    return records, candidates_list, script_notes, cancelled


# B 档题名进入自动检索的门槛：这是"值不值得花一次接口"的**入口闸**，
# 与 DOFE 自身 assess() 的确认门槛无关——查回来不达标的仍然进 REVIEW。
PDF_TITLE_GATE = 0.70


def _tier_of_pdf_entry(import_result, number: str) -> str:
    for entry in import_result.entries:
        if str(entry.ref.number) == str(number):
            return entry.tier
    return "C"


def _title_score(title: str) -> float:
    """pdf_title 的题名质量分（延迟导入：没有 pymupdf 的环境也能用）。"""
    from ..discovery.pdf_title import title_score

    return title_score(title or "")


def _pdf_entry_searchable(ref, tier: str, degraded: bool) -> bool:
    """PDF 条目是否该进自动检索（A 档以外）。

    V2.5 的三条放行口径，都来自 8 学科真实 PDF 的实测漏检：

    * 原文里本来就带 DOI（含 arXiv 编号转出的 DOI）——直查最便宜，绝不跳过；
    * GROBID 降级时字段来自 DOFE 解析器，B 档题名只要非空就值得一试；
    * 未降级但题名落到 B 档时，用 ``title_score`` 卡 0.70，垃圾题名不占接口。
    """
    if tier == "A":
        return True
    if ref.embedded_dois:
        return True
    if dofe.has_bib_locator(ref):
        # 无标题体例（Science / ACS / EMBO J / PNAS 的 "Author, Journal Vol, page (Year)"）
        # 靠作者+刊名+卷+页+年这套书目坐标就能直查，不该因为没标题被挡在门外。
        return True
    if degraded:
        return tier == "B" and bool(ref.title)
    return tier == "B" and _title_score(ref.title) >= PDF_TITLE_GATE


def _gate_pdf_entries(session, import_result) -> None:
    """把不该自动检索的 PDF 条目就地置为 REVIEW（其余保持 UNSEARCHED 待检索）。"""
    degraded = bool(getattr(import_result, "degraded", False))
    for entry in session.entries:
        tier = _tier_of_pdf_entry(import_result, entry.ref.number) or "C"
        if _pdf_entry_searchable(entry.ref, tier, degraded):
            continue
        entry.status = "REVIEW"
        entry.decision_note = "%s 档：不自动检索，需人工核对" % tier


def _refs_from_text(text: str, settings: Settings) -> list:
    """自由引文 → Reference 列表。

    `make_reference` 会把 "doi: 10.x" 这类标签当作行内杂物删掉（它服务于版面
    清理），但流水线不能因此丢掉用户明确写出的 DOI：这里从原文补回
    `embedded_dois`，让直查链路仍可用。
    """
    entries, _warnings, _strategy = dofe.split_reference_entries(text, settings.reference_style)
    refs = []
    for number, raw in entries:
        ref = dofe.make_reference(number, raw)
        found = ref.embedded_dois
        if not found:
            found = dofe.extract_dois(raw)
        # arXiv 编号（arXiv:xxxx / CoRR, abs/xxxx / arxiv.org/abs/xxxx / hep-th/xxxxxxx）
        # 转成官方 DataCite DOI 后一并作为直查入口，总数仍限 3 条。
        found = dofe.with_arxiv_dois(found, raw, limit=3)
        if found != ref.embedded_dois:
            ref = dofe.Reference(ref.number, ref.raw, ref.title, ref.author, ref.year,
                                 found, ref.journal, ref.volume, ref.pages, ref.kind)
        refs.append(ref)
    if settings.limit:
        refs = refs[:int(settings.limit)]
    return refs


def _make_client(settings: Settings, proxy_url: str | None):
    """构造 DOFE 客户端。

    ``settings.email`` 为空时，仅在**内存里**回退读 ``UNPAYWALL_EMAIL``：Crossref
    礼貌池能不能给 3 并发 + 0.38s 间隔，只看请求里带不带 mailto。这个值绝不
    写进配置文件 / DB / 日志 / 缓存键（``ApiClient.get`` 计算缓存键时还会再剥一层）。
    """
    email = (getattr(settings, 'email', '') or '').strip()
    if not email:
        email = os.environ.get('UNPAYWALL_EMAIL', '').strip()
    return dofe.client_for(email, settings.delay, settings.timeout,
                           Path(settings.cache_path).expanduser(), settings.cache_mib,
                           settings.cache_days, proxy_url=(proxy_url or None))


def _resolve_one(ref, client, settings: Settings) -> tuple:
    """单条检索（可在工作线程里跑）：只做 HTTP + 纯计算，不碰 Session。

    返回 ``(result, candidates)``；异常折算成与串行路径完全相同的 Result，
    所以并发与串行对同一条输入产出逐字段一致。
    """
    candidates: list = []

    def collect(_number, supplied, _sink=candidates):
        _sink[:] = list(supplied or [])

    try:
        result = dofe.resolve(ref, client, settings.use_datacite, collect)
    except Exception as exc:  # noqa: BLE001 - 单条异常不能中断整批
        result = dofe.Result(ref.number, "查询失败", "", None, "", ref.title, "",
                             "%s: %s" % (type(exc).__name__, exc), ref.raw)
    return result, candidates


def _search_session(session: Session, client, settings: Settings, *,
                    on_progress=None, cancel_event=None,
                    wait_if_paused=None) -> bool:
    """逐条检索。``workers > 1`` 且 ``delay == 0`` 时并发，结果仍严格按原序落库。

    V2.5：阶段一从串行改为并发（8 学科实测：44 条 PDF 引文的检索占了绝大部分
    等待时间）。两条安全边界：

    * ``delay > 0`` 或只有一条时走原串行路径——限流语义优先于速度；
    * 工作线程**只**调 ``dofe.resolve``（HTTP + 纯计算），``session.apply`` 全部
      回到主线程按 ``session.start()`` 的原始顺序执行，因此结果 100% 确定、
      且不会出现 Session 的并发写。

    V3.5-W23：并发改成"有界在途窗口"（最多 ``workers`` 个请求在飞），补位之前
    过一次暂停/中止检查点。这样暂停之后不会再发出任何新请求，而已经发出的
    请求会照常返回并计入结果——暂停不该丢掉在途成果。返回 ``True`` 表示被中止。
    """
    items = session.start()
    workers = max(1, min(8, int(getattr(settings, "workers", 4) or 4)))
    delay = float(getattr(settings, "delay", 0.0) or 0.0)
    if cancel_event is not None and hasattr(client, "cancel"):
        # DOFE 的 ApiClient 自己认这个事件：在途请求会立刻放弃，中止不必等超时。
        client.cancel = cancel_event

    total = len(items)
    cancelled = False
    if total > 1 and workers > 1 and delay <= 0:
        resolved, cancelled = _resolve_concurrent(
            items, client, settings, workers=workers, on_progress=on_progress,
            cancel_event=cancel_event, wait_if_paused=wait_if_paused)
        # 按原始下标落库：完成顺序不影响结果，重跑一次逐字段一致。
        for index in sorted(resolved):
            reference_id, revision, job_id, _ref = items[index]
            result, candidates = resolved[index]
            session.apply(reference_id, revision, job_id, result, candidates)
    else:
        for index, (reference_id, revision, job_id, ref) in enumerate(items):
            if not _wait_turn(wait_if_paused, cancel_event):
                cancelled = True
                break
            result, candidates = _resolve_one(ref, client, settings)
            session.apply(reference_id, revision, job_id, result, candidates)
            _emit_resolve_progress(on_progress, index + 1, total, ref)
    session.finish()
    return cancelled


def _resolve_concurrent(items: list, client, settings: Settings, *, workers: int,
                        on_progress, cancel_event, wait_if_paused) -> tuple[dict, bool]:
    """有界在途窗口的并发检索（调度与 ``doi_v7_service.search_pending`` 同源）。

    返回 ``({原始下标: (result, candidates)}, cancelled)``。用下标而不是追加列表
    收集结果，正是为了让调用方能按原序 apply。
    """
    results: dict[int, tuple] = {}
    pending: dict = {}
    scheduled = 0
    completed = 0
    cancelled = not _wait_turn(wait_if_paused, cancel_event)
    pool = ThreadPoolExecutor(max_workers=workers)

    def submit() -> bool:
        nonlocal scheduled
        if scheduled >= len(items):
            return False
        index = scheduled
        scheduled += 1
        pending[pool.submit(_resolve_one, items[index][3], client, settings)] = index
        return True

    try:
        while not cancelled and len(pending) < workers and submit():
            pass
        while pending and not cancelled:
            done, _ = wait(pending, timeout=0.15, return_when=FIRST_COMPLETED)
            for future in done:
                index = pending.pop(future)
                results[index] = _settled(future)
                completed += 1
                _emit_resolve_progress(on_progress, completed, len(items), items[index][3])
            # 检查点只挡"新"工作：在途请求照常回来，回来就计入结果。
            if not _wait_turn(wait_if_paused, cancel_event):
                cancelled = True
                break
            while len(pending) < workers and submit():
                pass
    finally:
        for future in pending:
            future.cancel()
        pool.shutdown(wait=True)
    return results, cancelled


def _settled(future) -> tuple:
    """一个 future 的 ``(result, candidates)``；线程内异常折算成同形状的失败结果。"""
    try:
        return future.result()
    except Exception as exc:  # noqa: BLE001 - 线程内异常也绝不能中断整批
        return (_failed_result("%s: %s" % (type(exc).__name__, exc)), [])


def _failed_result(detail: str):
    return dofe.Result("", "查询失败", "", None, "", "", "", detail, "")


def _emit_resolve_progress(on_progress, done: int, total: int, ref) -> None:
    """``resolve`` 阶段的单条进度：计数 + 当前条目的题名（没有就取引文前 80 字）。"""
    title = str(getattr(ref, "title", "") or "").strip()
    raw = str(getattr(ref, "raw", "") or "")
    _notify(on_progress, {"phase": "resolve", "done": done, "total": total,
                          "current_item": title or raw[:80]})


def _discovery_result(kind, source_path, records, *, pdf_tiers, grobid_used, llm_summary,
                      warnings, cancelled: bool = False, candidates_list=None,
                      script_notes=None) -> DiscoveryResult:
    confirmed = [r for r in records if r.is_confirmed]
    review = [r for r in records if r.confirmation_status == "review"]
    not_found = [r for r in records if r.confirmation_status == "not_found"]
    if kind == "pdf" and pdf_tiers:
        tier_counts = dict(pdf_tiers)
    else:
        tier_counts = {name: 0 for name in ("A", "B", "C", "DIRECT")}
        for record in records:
            tier_counts[record.tier] = tier_counts.get(record.tier, 0) + 1
    return DiscoveryResult(input_kind=kind, source_path=source_path, records=records,
                           confirmed=confirmed, review=review, not_found=not_found,
                           tier_counts=tier_counts, pdf_tiers=dict(pdf_tiers),
                           grobid_used=grobid_used, llm_summary=dict(llm_summary),
                           warnings=list(warnings), cancelled=bool(cancelled),
                           candidates_list=list(candidates_list or []),
                           script_notes=list(script_notes or []))

# --------------------------------------------------------------------------- #
# 批量合并原语（Wave 49B 拆至 stage1_batch，这里完整 re-export）
# --------------------------------------------------------------------------- #
from .stage1_batch import (  # noqa: E402
    MAX_ROW_CANDIDATES,
    _CANDIDATE_FLAG_FIELDS,
    _CANDIDATE_NUMBER_FIELDS,
    _CANDIDATE_TEXT_FIELDS,
    _FILL_FIELDS,
    _STATUS_RANK,
    _TIER_RANK,
    _absorb,
    _candidate_whitelist,
    _coerce_record,
    _file_metas,
    _is_blank,
    _merge_key,
    _persistent_tail,
    _sanitize_candidate,
    _session_candidate_lists,
    merge_discovery_records,
    run_discovery_batch,
)
