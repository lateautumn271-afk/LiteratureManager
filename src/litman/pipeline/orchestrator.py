"""v2.0 统一流水线编排：发现 → 全库短路 → 下载/双重校验/安全新增归档。

设计边界（不可协商）：

* **阶段一不写目标库**。`run_discovery` 只解析、检索、裁决，产出 `BibRecord`；
  两段式模式在这里停下等人工确认。
* **只有 `confirmed` 且 DOI 非空的条目才会进入下载链**。`review` / `not_found`
  原样归入结果，绝不"顺手试一下"——那正是把不确定条目变成错误 PDF 的入口。
* **全库短路优先于联网**（Q12）：本库已有完好文件就 `SUCCESS_EXISTING`，
  别的学科库有已验证文件就跨库复制 `SUCCESS_COPIED`，两者都不发网络请求。
* **破坏性动作一律停在一次性审批计划**（ADR-0003 / R6-40B / R7-48A）：目标库
  已有该 DOI 的登记文件但磁盘损坏/哈希漂移时，无论 two-stage 还是 unattended
  都不覆盖，只产出审批计划并把条目置为 `NEED_APPROVAL`。
* **单条失败不中断整批**：某条拿不到候选、下载失败、校验不过，只影响它自己。
* **可暂停**：传入 ``should_stop`` 时，每处理下一条之前问一次；为真就停在
  `PAUSED`，把未处理的条数记进 ``counts["remaining"]``，作业状态写 `PAUSED`。
  暂停只发生在**条目之间**——不会打断正在写入的归档，也不会留下半个文件。

`SUCCESS` 仍然只由 `litman.archive.archive_verified` 写出；本模块不自己写终态。
"""
from __future__ import annotations

import collections
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from ..acquisition.cn_oa import (
    CN_SOURCE_NAMES,
    cn_sources_available,
    collect_cn_candidates,
)
from ..acquisition.downloader import StreamDownloader
from ..acquisition.sources import (
    PUBLISHER_HOSTS,
    Candidate,
    SourceChain,
    _host_is,
    _url_host,
    extract_landing_pdf_urls,
    sanitize_url,
)
from ..acquisition.temp_workspace import TempBudgetExceeded, TempWorkspace
from ..archive import ArchiveError, archive_verified, copy_verified_across_libraries
from ..archive import planner as planner_mod
from ..discovery import dofe_facade as dofe
from ..discovery import cn_parser, doi_pdf_source, doi_storage
from ..discovery.cn_sources import enrich_cn_record
from ..discovery.bib_record import (
    BibRecord,
    EXTERNAL_ID_PRIORITY,
    compute_work_key,
    extract_first_author_family,
    load_bib_batch,
    map_dofe_kind,
    normalize_doi,
    normalize_external_ids,
    save_bib_batch,
    session_to_bib_records,
)
from ..discovery.doi_service import Settings
from ..discovery.doi_session import Session
from ..portable import (
    LAST_RESORT_SOURCES,
    PortableConfig,
    PortableError,
    init_portable_root,
    normalize_workflow_mode,
)
from ..runtime_log import write_runtime_log
from ..validation import validate_candidate
from ..validation.pdf_tech import sha256_of
from .metadata import resolve_work_target
from .stage1_discovery import (
    BATCH_SUFFIXES,
    DiscoveryResult,
    INLINE_RECORDS_LIMIT,
    MAX_BATCH_FILES,
    MAX_ROW_CANDIDATES,
    METADATA_MAX_BODY,
    METADATA_TIMEOUT,
    PDF_TITLE_GATE,
    _CANDIDATE_FLAG_FIELDS,
    _CANDIDATE_NUMBER_FIELDS,
    _CANDIDATE_TEXT_FIELDS,
    _DOI_PREFIXES,
    _EMPTY_METADATA,
    _FILL_FIELDS,
    _LLM_RETIRED_NOTE,
    _STATUS_RANK,
    _TIER_RANK,
    _absorb,
    _author_names,
    _candidate_whitelist,
    _coerce_record,
    _discovery_result,
    _emit_resolve_progress,
    _enrich_bib_record,
    _enrich_doi_list_records,
    _failed_result,
    _file_metas,
    _gate_pdf_entries,
    _http_json,
    _is_blank,
    _llm_retired,
    _make_client,
    _merge_key,
    _metadata_from_candidate,
    _metadata_from_crossref,
    _metadata_from_openalex,
    _metadata_from_registry,
    _metadata_top_up_enabled,
    _mixed_warnings,
    _notify,
    _pdf_entry_searchable,
    _persistent_tail,
    _refs_from_text,
    _resolve_concurrent,
    _resolve_mixed,
    _resolve_one,
    _sanitize_candidate,
    _search_session,
    _settled,
    _session_candidate_lists,
    _tier_of_pdf_entry,
    _title_score,
    _top_up_metadata,
    _wait_turn,
    batch_too_many_message,
    classify_input,
    collect_batch_files,
    doi_of_line,
    merge_discovery_records,
    read_text,
    run_discovery,
    run_discovery_batch,
)
from .stage2_fetch import (
    APPROVAL_STAGING,
    HEALTHY_TECH_STATES,
    _approval_path,
    _default_source_chain,
    _emit_progress,
    _enabled_adapter,
    _failure_breakdown,
    _fetch_and_validate,
    _fetch_and_validate_isolated,
    _finish_isolated_item,
    _log_job_summary,
    _mark_failed,
    _mark_review,
    _needs_network,
    _network_needed_dois,
    _partition_existing,
    _pick_donor,
    _record_key,
    _settle_downloaded,
    _stage_approval_candidate,
    _window_fetch,
    _work_of_key,
)
from .stage2_last_resort import (
    L2_MAX_MIRRORS,
    MAX_MIRRORS,
    _CN_INFORMATIVE_CODES,
    _FAILURE_INFORMATIVENESS,
    _L2_SOURCE_NAMES,
    _TRAIL_NON_FAILURE,
    _attempt_last_resort,
    _backfill_l1_trail,
    _call_download,
    _call_optional,
    _cn_failure_code,
    _cn_failure_detail,
    _collect_candidates,
    _collect_candidates_with_trail,
    _collect_last_resort,
    _expand_landing,
    _info_rank,
    _job_of,
    _l2_available,
    _l2_supports_only_sources,
    _landing_expansion_allowed,
    _library_of,
    _lookup_error,
    _new_mirror_state,
    _note_cooldown_skips,
    _pick_failure,
    _preview_only,
    _record_failure,
    _run_mirrors,
)

#: ``text`` = 自由引文；``bib_export`` = 平台导出的题录文件（RefWorks / RIS /
#: EndNote / NoteExpress）。后者由 ``discovery.cn_parser`` 解析，不走 DOFE。
INPUT_KINDS = ("pdf", "bib_batch", "doi_list", "text", "bib_export")
MODES = ("two-stage", "unattended")

#: OpenAlex 批量预取的滑窗大小：每次最多预取 100 条 DOI（最多 2 次 API 请求），
#: 避免 1000+ 条的大批量在发出第一条进度前同步串行打完全部批次。
OPENALEX_PREFETCH_WINDOW = 100


@dataclass
class PipelineResult:
    ok: bool
    mode: str
    stage: str
    library_id: str | None = None
    job_id: int | None = None
    discovery: DiscoveryResult | None = None
    batch_path: str | None = None
    counts: dict = field(default_factory=dict)
    items: list = field(default_factory=list)
    pending_approval_plans: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    #: ``PAUSED`` 的原因（Wave 38A）：目前只有 ``E_TEMP_BUDGET``——临时空间不足
    #: 是可恢复的暂停，不是失败。空串表示这次不是被预算拦下来的。
    pause_reason: str = ""

    def as_dict(self) -> dict:
        payload = {
            "ok": self.ok,
            "mode": self.mode,
            "stage": self.stage,
            "library_id": self.library_id,
            "job_id": self.job_id,
            "batch_path": self.batch_path,
            "counts": dict(self.counts),
            "items": list(self.items),
            "pending_approval_plans": list(self.pending_approval_plans),
            "warnings": list(self.warnings),
            "pause_reason": self.pause_reason,
        }
        if self.discovery is not None:
            payload["discovery"] = self.discovery.as_dict()
        return payload

def _prefetch_openalex_batch(chain, dois, *, explicit: bool, should_stop=None,
                             on_chunk=None) -> tuple:
    """批量预取 OpenAlex（一次请求问 ≤50 条），返回 ``(cache, skip_sources)``。

    只在 ``openalex_content`` 真的启用（即配了 Key）时值得做；条数少于 2 且不是
    显式要求时直接跳过——单条的往返成本本来就不高。任何异常都安静退化成"没有
    预取"，由单条回退链兜底。``should_stop`` / ``on_chunk`` 透传给批量内核：
    前者让大批量可被用户暂停立刻打断，后者按批回报进度。
    """
    adapter = _enabled_adapter(chain, "openalex_content")
    if adapter is None or not dois:
        return {}, None
    if len(dois) < 2 and not explicit:
        return {}, None
    include_locations = _enabled_adapter(chain, "openalex") is not None
    try:
        from ..acquisition.builtin_sources.openalex_content import batch_prefetch_openalex

        try:
            cache = batch_prefetch_openalex(
                dois, getattr(adapter, "transport", None),
                api_key=getattr(adapter, "api_key", None),
                base_url=getattr(adapter, "base_url", None) or "https://api.openalex.org",
                include_locations=include_locations,
                should_stop=should_stop, on_chunk=on_chunk)
        except TypeError as exc:
            if "should_stop" not in str(exc) and "on_chunk" not in str(exc):
                raise
            cache = batch_prefetch_openalex(
                dois, getattr(adapter, "transport", None),
                api_key=getattr(adapter, "api_key", None),
                base_url=getattr(adapter, "base_url", None) or "https://api.openalex.org",
                include_locations=include_locations)
    except Exception:  # noqa: BLE001 - 预取失败绝不中断作业
        return {}, None
    if not cache:
        return {}, None
    skip = {"openalex_content"}
    if include_locations:
        skip.add("openalex")
    return cache, skip

def _persist_work_metadata(db, record) -> int | None:
    """主线程：把已确认记录的**书目元数据**提前落进 ``works``（V2.10）。

    存在理由：Stage-3 兜底（外部浏览器下载）只拿到 PDF，不再回头问 Crossref，
    而 ``works`` 里若没有这条 DOI 的行，出口清单就带不出标题/作者/年份，入口
    归档也无法判定「同一著作」。所以在 ``add_job_item`` 之后立刻补一行。

    边界（故意收得很紧）：
        * **只写 ``works``**，绝不碰 ``files`` / ``work_files`` —— 没有字节就没有
          文件行，短路判定（``_needs_network`` / ``_execute_one`` 都只看 links）
          因此完全不受影响；
        * DOI 为空，或标题与第一作者同时缺失时**不写**，避免用空壳行污染库里
          的著作表；
        * 任何异常都吞掉并返回 ``None``：元数据补录是锦上添花，绝不能让一条记录
          因为写库失败而掉出下载链。
    """
    doi = (getattr(record, "doi", "") or "").strip()
    key = _record_key(record)
    if not doi and not key:
        return None
    try:
        target, bib = resolve_work_target(record)
        if not target.title and not target.first_author_family:
            return None
        external_ids = (record.db_external_ids()
                        if callable(getattr(record, "db_external_ids", None)) else None)
        return db.upsert_work(doi=target.doi, kind=target.kind, title=target.title,
                              first_author_family=target.first_author_family,
                              isbn=target.isbn, edition=target.edition,
                              year=target.year, bib=bib,
                              external_ids=external_ids or None,
                              abstract=(bib or {}).get("abstract") or None,
                              language=(bib or {}).get("language") or None,
                              # 无 DOI 的著作只能靠指纹被下一次导入认出来。
                              fingerprint=key if key.startswith("fp:") else None)
    except Exception:  # noqa: BLE001 - 补录失败不得中断作业
        return None

def execute_bib_records(db, paths, config: PortableConfig, library_id: str, records,
                        *, source_chain=None, downloader=None, validator_backend=None,
                        allow_network: bool = True, mode: str = "two-stage",
                        proxy_url: str | None = None,
                        should_stop=None, on_progress=None) -> PipelineResult:
    """对已确认记录逐条执行「短路 → 下载 → 双重校验 → 安全新增归档」。

    ``should_stop`` 是可选的协作式暂停钩子（TUI 的「暂停」按钮用它）：每条记录
    开始前调用一次，返回真则停下并返回 ``stage="PAUSED"``，已处理的条目照常计入
    ``items``/``counts``，未处理的条数记在 ``counts["remaining"]``。不传时行为与
    之前完全一致。

    ``on_progress(event)`` 是可选进度回调（V2.1-T2 的实时进度条）：每处理一条前后
    各触发一次，事件字段固定为 ``phase/index/total/doi/stage/counts/detail``；
    每条跑完的那一次额外带一个**可选**的 ``item``（Wave 38A）——界面据此增量追加
    明细，工作线程万一抛错，已经跑出来的条目也不会变成"无条目"。
    回调抛异常会被吞掉——**界面出错绝不允许中断作业**。

    ``TempBudgetExceeded``（``temp/`` 放不下）不再是异常出口：它被就地收束成
    ``stage="PAUSED"`` + ``pause_reason="E_TEMP_BUDGET"``，游标停在触发的那一条，
    ``jobs`` 表落 ``PAUSED``（旧行为会残留 ``RUNNING``），已处理的条目与统计全保留。
    """
    library = db.get_library(library_id)
    if library is None:
        raise ValueError("E_LIBRARY_MISSING: %s" % library_id)
    root = Path(library["root_path"])
    if not root.is_dir():
        raise ValueError("E_LIBRARY_ROOT: %s" % root)

    job_id = db.create_job(library_id, "pipeline")
    db.update_job_state(job_id, "RUNNING", stage="RUNNING")

    counts = {"confirmed": 0, "short_circuited_existing": 0, "short_circuited_copied": 0,
              "archived_new": 0, "need_approval": 0, "queued_offline": 0,
              "failed": 0, "review": 0, "not_found": 0, "total": 0, "remaining": 0}
    items: list = []
    plans: list = []
    warnings: list = []

    workspace = None
    active_downloader = downloader
    if active_downloader is None and allow_network:
        workspace = TempWorkspace(paths, config)
        active_downloader = StreamDownloader(workspace, db, config, sleep=lambda _s: None)
    if allow_network:
        temp_holder = (workspace if workspace is not None
                       else getattr(active_downloader, "workspace", None))
        reclaim = getattr(temp_holder, "reclaim_stale_active", None)
        if callable(reclaim):
            try:
                # 回收上次进程中断遗留的僵尸 active=True 槽位（跨 job 或超龄）。
                reclaim(active_job_id=job_id)
            except Exception:  # noqa: BLE001 - 回收失败不得阻断新作业
                pass
    chain = (source_chain if source_chain is not None
             else _default_source_chain(config, proxy_url, paths))
    proxy_used = proxy_url or config.proxy_url
    # 只有「生产默认链 + 内部下载器」才允许为补元数据多打一次注册接口；注入
    # 自定义 source_chain / downloader 的必定是测试或离线场景 —— 零外网请求。
    metadata_top_up = _metadata_top_up_enabled(allow_network, source_chain, downloader)

    # ---- V2.4-T1 提速：批量预取 + 快车道 + 滑窗预取 ------------------------
    # 只读 HTTP 才能并发（工作线程绝不碰 SQLite）；配置与归档仍留在本线程。
    explicit_prefetch = bool(getattr(chain, "allow_prefetch", False))
    allow_parallel = allow_network and (
        source_chain is None or explicit_prefetch)
    prefetched: dict = {}
    skip_sources = None
    pending_dois: list = []
    prefetch_offset = 0
    prefetch_stop_requested = False
    prefetch_progress_index = 0
    pending = list(records)
    total = len(pending)

    def _emit_prefetch_progress(done, win_total) -> None:
        _emit_progress(on_progress, index=prefetch_progress_index, total=total, doi="",
                       stage="PREFETCH", counts=counts,
                       detail="正在预取 OpenAlex 元数据（%d/%d）…" % (done, win_total))

    def _prefetch_next_window() -> None:
        nonlocal skip_sources, prefetch_offset, prefetch_stop_requested
        if prefetch_offset >= len(pending_dois):
            return
        window = pending_dois[prefetch_offset:prefetch_offset + OPENALEX_PREFETCH_WINDOW]
        prefetch_offset += len(window)
        if not window:
            return
        stop_hit = {"value": False}

        def _stop_probe():
            if should_stop is None:
                return False
            hit = bool(should_stop())
            if hit:
                stop_hit["value"] = True
            return hit

        probe = _stop_probe if should_stop is not None else None
        try:
            chunk_cache, chunk_skip = _prefetch_openalex_batch(
                chain, window, explicit=explicit_prefetch,
                should_stop=probe, on_chunk=_emit_prefetch_progress)
        except TypeError as exc:
            if "should_stop" not in str(exc) and "on_chunk" not in str(exc):
                raise
            chunk_cache, chunk_skip = _prefetch_openalex_batch(
                chain, window, explicit=explicit_prefetch)
        if chunk_cache:
            prefetched.update(chunk_cache)
        if chunk_skip:
            merged_skip = set(chunk_skip)
            skip_sources = (merged_skip if skip_sources is None
                            else set(skip_sources) | merged_skip)
        if stop_hit["value"]:
            prefetch_stop_requested = True

    if allow_parallel:
        pending_dois = _network_needed_dois(db, records, library_id)
        if pending_dois:
            _prefetch_next_window()

    concurrency = max(1, min(8, int(getattr(config, "prefetch_concurrency", 4) or 4)))
    executor = None
    inflight: dict = {}
    window_queue = collections.deque()
    # ---- V2.8：Stage-2 有界 3 并发下载/校验 -------------------------------
    # 只在纯生产路径启用：注入自定义 downloader / validator_backend 的都是测试
    # 替身或特殊调用方，必须继续走既有同步路径（逐字节兼容）。
    # V4.3 Wave 39A：Stage-2 的执行线程数 = ``download_concurrency``（1..6，默认 3）。
    # 默认值刻意等于旧硬编码的 3 —— 升级后线程数与提交窗口逐字节不变；用户把它
    # 调大只是"允许更多不同域名同时在飞"，同域名仍由下载器里的 per-host 锁严格
    # 串行（礼貌间隔因此不需要重算）。
    stage2_workers = max(1, min(6, int(getattr(config, "download_concurrency", 3) or 3)))
    stage2_executor = None
    stage2_inflight: dict = {}
    stage2_targets: dict = {}
    submit_cursor = 0
    if allow_parallel and downloader is None and validator_backend is None:
        stage2_executor = ThreadPoolExecutor(max_workers=stage2_workers)

    if allow_parallel and concurrency > 1 and stage2_executor is None:
        # Stage-2 并发时不再开候选预取窗口：工作线程本来就各自收集候选，再预取一遍
        # 会让同一条 DOI 被查两次（既浪费往返，也破坏"命中即短路"的遥测语义）。
        window_queue = collections.deque(
            doi for doi in pending_dois
            if not (prefetched.get(doi.casefold(), {}) or {}).get("fast_candidates"))
        if window_queue:
            executor = ThreadPoolExecutor(max_workers=concurrency)

    def _skip_for(doi: str):
        """按条判断能否跳过预取源。

        V2.5 修复的漏条根因：批量预取只要**返回非空**，旧实现就给整批条目都传
        ``skip_sources={"openalex_content","openalex"}``。批次里没命中的 DOI
        （实测 ``10.1038/sj.bjc.6604199``）因此被跳过单条回退，错过
        ``content.openalex.org/W2039139796.pdf``。现在只对**确实在 prefetched 里**
        的 DOI 跳过，其余传 None 让单条查源兜底。
        """
        return (skip_sources
                if (skip_sources and str(doi or "").casefold() in prefetched) else None)

    def _pump_window() -> None:
        while executor is not None and len(inflight) < concurrency and window_queue:
            nxt = window_queue.popleft()
            key = nxt.casefold()
            if key in inflight:
                continue
            inflight[key] = executor.submit(_window_fetch, chain, nxt, _skip_for(nxt))

    seen = set()
    paused = False
    pause_reason = ""

    if stage2_executor is not None:
        # 主线程预判：已登记（含损坏待审批）/ 有跨库 donor / 未确认 / 重复 DOI
        # 的条目一律不下载，仍由主线程按旧逻辑短路处理。
        _seen_pre: set = set()
        for _idx, _rec in enumerate(pending):
            _key = _record_key(_rec).casefold()
            if _key and _key in _seen_pre:
                continue
            if _key:
                _seen_pre.add(_key)
            stage2_targets[_idx] = _needs_network(db, library_id, _rec)

    def _submit_stage2() -> None:
        """把窗口内下一条「真需要下载」的记录提交给线程池。

        提交窗口是 ``stage2_workers * 2``（而非 ``stage2_workers``）：**执行线程数
        仍然恒等于 ``stage2_workers``**（池大小不变，不会额外吃带宽），但队列里多压
        一到两条，队头阻塞就不会让整批停摆。V2.8.0 把窗口设成 3，实测 ``Amano 2013``
        首条闭源 403 卡住 55s 时，另外 2 个工作线程空转 45s，提速仅 19%。
        """
        nonlocal submit_cursor
        while (stage2_executor is not None
               and len(stage2_inflight) < stage2_workers * 2
               and submit_cursor < len(pending)):
            idx = submit_cursor
            submit_cursor += 1
            if not stage2_targets.get(idx):
                continue
            rec = pending[idx]
            stage2_inflight[idx] = stage2_executor.submit(
                _fetch_and_validate_isolated, record=rec, job_id=job_id,
                slot_id=idx + 1, chain=chain, downloader=active_downloader,
                prefetched=prefetched.get((rec.doi or "").casefold()),
                precollected=None, skip_sources=_skip_for(rec.doi))


    try:
        for index, record in enumerate(pending):
            if prefetch_stop_requested or (should_stop is not None and should_stop()):
                paused = True
                counts["remaining"] = len(pending) - index
                break
            if (allow_parallel and not prefetch_stop_requested
                    and prefetch_offset < len(pending_dois)
                    and str(record.doi or "").casefold()
                    == str(pending_dois[prefetch_offset] or "").casefold()):
                prefetch_progress_index = index
                _prefetch_next_window()
                if prefetch_stop_requested:
                    paused = True
                    counts["remaining"] = len(pending) - index
                    break
            _pump_window()
            _submit_stage2()
            _emit_progress(on_progress, index=index + 1, total=total, doi=record.doi or "",
                           stage="RUNNING", counts=counts)
            record_key = _record_key(record)
            if not record.is_confirmed or not record_key:
                status = "not_found" if record.confirmation_status == "not_found" else "review"
                counts[status] += 1
                counts["total"] += 1
                entry = {"doi": record.doi or "", "work_key": record_key or None,
                         "title": record.title,
                         "status": status, "stage": status.upper(),
                         "detail": "未确认条目：不进入下载链"}
                items.append(entry)
                _emit_progress(on_progress, index=index + 1, total=total, doi=record.doi or "",
                               stage=entry["stage"], counts=counts, detail=entry["detail"],
                               item=entry)
                continue
            if record_key.casefold() in seen:
                continue
            seen.add(record_key.casefold())
            counts["confirmed"] += 1
            counts["total"] += 1
            folded = (record.doi or "").casefold()
            entry_prefetch = prefetched.get(folded)
            if metadata_top_up:
                # 旧 bib_batch.json / 离线发现→在线执行：归档需要标题与第一作者，
                # 这里只补空位（ADR-0002），补不到就照旧走 E_AUTHOR_MISSING。
                record = _top_up_metadata(record, entry_prefetch, proxy_url=proxy_used)
            precollected = None
            future = inflight.pop(folded, None) if executor is not None else None
            if future is not None:
                try:
                    precollected = future.result()
                except Exception:  # noqa: BLE001 - 预取失败退回同步收集
                    precollected = None
            # job_items.doi_key 是 NOT NULL：无 DOI 条目写它的命名空间键。
            item_id = db.add_job_item(job_id, record_key, record.source or "discovery")
            # V2.10：书目元数据独立于字节持久化，Stage-3 兜底导出/归档才有依据。
            _persist_work_metadata(db, record)
            stage2_future = stage2_inflight.pop(index, None)
            try:
                if stage2_future is not None:
                    outcome = _finish_isolated_item(db=db, library_id=library_id,
                                                    record=record, item_id=item_id,
                                                    future=stage2_future,
                                                    downloader=active_downloader)
                else:
                    outcome = _execute_one(db=db, root=root, library_id=library_id, record=record,
                                           item_id=item_id, chain=chain,
                                           downloader=active_downloader,
                                           validator_backend=validator_backend,
                                           allow_network=allow_network, proxy_url=proxy_used,
                                           prefetched=entry_prefetch, precollected=precollected,
                                           skip_sources=_skip_for(record.doi))
            except TempBudgetExceeded as exc:
                # Wave 38A：``temp/`` 放不下**不是**数据损坏，也不该是一条 ERROR。
                # 旧行为让它一路抛穿整个函数，``finally`` 只关线程池，``jobs`` 表里
                # 这条作业永远停在 RUNNING，界面上"无条目"。现在收束成 PAUSED：
                # 游标停在"这一条"，已处理的条目与统计全部保留，界面能续跑。
                paused = True
                pause_reason = "E_TEMP_BUDGET"
                counts["remaining"] = total - index
                budget_note = (
                    "临时空间配额不足，批次已暂停（%s）。已处理 %d 条全部保留，"
                    "释放 temp/ 空间后可从这一条继续。"
                    % (getattr(exc, "detail", "") or str(exc), index))
                _emit_progress(on_progress, index=index, total=total,
                               doi=record.doi or "", stage="PAUSED", counts=counts,
                               detail=budget_note)
                break
            counts[outcome["status"]] += 1
            plan_entry = outcome.pop("plan", None)
            items.append(outcome)
            if plan_entry is not None:
                plans.append(plan_entry)
            _emit_progress(on_progress, index=index + 1, total=total, doi=record.doi or "",
                           stage=outcome.get("stage", ""), counts=counts,
                           detail=outcome.get("detail", ""), item=outcome)
    finally:
        if executor is not None:
            # 暂停/异常都不留悬挂线程：取消未开始的预取，已发出的自然超时收尾。
            executor.shutdown(wait=False, cancel_futures=True)
        if stage2_executor is not None:
            stage2_executor.shutdown(wait=False, cancel_futures=True)
        if downloader is None and active_downloader is not None:
            # 内部创建的 StreamDownloader 自带 Keep-Alive 连接池；不显式关闭会在
            # 解释器收尾时留下 ResourceWarning: unclosed socket（单测里直接污染输出）。
            # close() 只关空闲连接并停用回池，正在传输的连接不受影响。
            pool = getattr(active_downloader, "_keepalive", None)
            if pool is not None:
                try:
                    pool.close()
                except Exception:  # noqa: BLE001 - 收尾失败不得影响作业结果
                    pass

    final_stage = "PAUSED" if paused else "COMPLETED"
    # ``recovery_point`` 记一个稳定码而不是整句中文：库里的这个字段是给"下次从哪
    # 接着跑"和诊断面板用的，翻译层在界面上。
    db.update_job_state(job_id, "PAUSED" if paused else "DONE", stage=final_stage,
                        recovery_point=pause_reason or None)
    _emit_progress(on_progress, index=len(items), total=total, doi="",
                   stage=final_stage, counts=counts,
                   detail=pause_reason and "已暂停：%s" % pause_reason or "")
    _log_job_summary(paths, job_id, library_id, counts, items)
    return PipelineResult(ok=True, mode=mode, stage=final_stage,
                          library_id=library_id, job_id=job_id, counts=counts,
                          items=items, pending_approval_plans=plans, warnings=warnings,
                          pause_reason=pause_reason)

def _execute_one(*, db, root: Path, library_id: str, record, item_id: int, chain,
                 downloader, validator_backend, allow_network: bool,
                 proxy_url: str | None, prefetched=None, precollected=None,
                 skip_sources=None) -> dict:
    """单条记录的完整判定链。返回的是"条目结果"，不是异常。"""
    doi = record.doi
    key = _record_key(record)
    base = {"doi": doi, "work_key": key or None, "title": record.title,
            "doc_type": getattr(record, "doc_type", "") or "",
            "rel_path": None, "detail": ""}

    work = _work_of_key(db, record, key)
    links = db.list_work_files(work_id=work["id"], library_id=library_id) if work else []

    if links:
        healthy, broken = _partition_existing(root, links)
        if healthy:
            db.update_item_stage(item_id, "SUCCESS_EXISTING", state="SUCCESS", verified=True)
            return {**base, "status": "short_circuited_existing", "stage": "SUCCESS_EXISTING",
                    "rel_path": healthy[0]["rel_path"], "verified": True,
                    "detail": "目标库已有完好文件（零网络请求）"}
        if not doi:
            # 无 DOI 条目没有"重新下载"这条路可走，损坏的登记文件只能交给人。
            return _mark_review(db, item_id, base, "E_EXISTING_BROKEN",
                                "已有登记文件损坏/哈希漂移；无 DOI 条目需人工替换")
        # 已有登记文件但损坏 / 哈希漂移 / tech_state != OK → 硬停审批。
        return _approval_path(db=db, root=root, library_id=library_id, record=record,
                              item_id=item_id, old_link=broken[0], chain=chain,
                              downloader=downloader, validator_backend=validator_backend,
                              allow_network=allow_network, base=base)

    if not doi:
        # 无 DOI 的中文条目（Wave 36A）：只要链上有**已启用的中文 L1 源**
        # （NCPSSD / PubScholar），就走正常的"查源 → 下载 → 双重校验 → 归档"
        # 流程——它们的检索入口不是 DOI，而是题名 + 作者 + 年份。
        if not allow_network:
            db.update_item_stage(item_id, "QUEUED_OFFLINE", state="PENDING")
            return {**base, "status": "queued_offline", "stage": "QUEUED_OFFLINE",
                    "detail": "离线模式：未发起任何网络请求"}
        if not cn_sources_available(chain):
            # 链上没有中文源（旧调用方、只跑英文源的桩链）：与 Wave 35A 完全一致，
            # 干净地记成"无可用源"，书目留在未完成清单里交给 Stage-3。
            return _mark_failed(db, item_id, base, "E_NO_DOI_SOURCE",
                                "无 DOI：链上没有可用的中文 OA 源，已列入未完成清单")
        # 有中文源：继续往下走。donor 只能按 DOI 找，这里没有 DOI 可找。
        donor = None
    else:
        donor = _pick_donor(db, doi, library_id)
    if donor is not None:
        target, _bib = resolve_work_target(record)
        try:
            copied = copy_verified_across_libraries(
                db, doi, donor["library_id"], library_id, target,
                job_item_id=item_id, validator_backend=validator_backend)
        except ArchiveError as exc:
            return _mark_review(db, item_id, base, exc.code, exc.detail)
        except Exception as exc:  # noqa: BLE001
            return _mark_failed(db, item_id, base, type(exc).__name__, str(exc))
        db.update_item_stage(item_id, "SUCCESS_COPIED", state="SUCCESS", verified=True)
        return {**base, "status": "short_circuited_copied", "stage": "SUCCESS_COPIED",
                "rel_path": copied["rel_path"], "verified": True,
                "detail": "从学科库 %s 跨库复制（源文件只读，零网络请求）"
                          % donor["library_id"]}

    if not allow_network:
        db.update_item_stage(item_id, "QUEUED_OFFLINE", state="PENDING")
        return {**base, "status": "queued_offline", "stage": "QUEUED_OFFLINE",
                "detail": "离线模式：未发起任何网络请求"}

    fetched = _fetch_and_validate(record=record, item_id=item_id, chain=chain,
                                  downloader=downloader, db=db,
                                  validator_backend=validator_backend,
                                  prefetched=prefetched, precollected=precollected,
                                  skip_sources=skip_sources)
    if not fetched["ok"]:
        if fetched["kind"] == "review":
            return _mark_review(db, item_id, base, fetched["code"], fetched["detail"])
        return _mark_failed(db, item_id, base, fetched["code"], fetched["detail"])

    target, bib = resolve_work_target(record, pdf_metadata=fetched["validation"].tech.metadata)
    try:
        archived = archive_verified(db, fetched["path"], fetched["validation"], target,
                                    library_id, job_item_id=item_id, bib=bib)
    except ArchiveError as exc:
        return _mark_review(db, item_id, base, exc.code, exc.detail or str(exc))
    except Exception as exc:  # noqa: BLE001
        return _mark_failed(db, item_id, base, type(exc).__name__, str(exc))
    # 归档成功即清掉 temp/ 顶层的原始 .part 与 .meta.json（archive_verified 是复制
    # 入库，临时文件已无用），避免每篇都残留一份把配额顶满。
    _settle_downloaded(downloader, fetched["path"], keep=False)
    return {**base, "status": "archived_new", "stage": "SUCCESS", "verified": True,
            "rel_path": archived["rel_path"], "detail": "下载 → 双重校验 → 安全新增归档"}

# --------------------------------------------------------------------------- #
# 总入口
# --------------------------------------------------------------------------- #
def run_pipeline(input_path, *, library_id: str, db, paths=None, config: PortableConfig | None = None,
                 mode: str | None = None, use_grobid: bool = True, use_llm: bool = False,
                 offline: bool = False, batch_output=None, execute_stage2: bool = False,
                 source_chain=None, downloader=None, validator_backend=None,
                 api_client=None, allow_network: bool | None = None,
                 proxy_url: str | None = None,
                 should_stop=None, on_progress=None) -> PipelineResult:
    """两段式 / 无人值守的统一入口（ADR-0003）。

    * ``two-stage``：发现后停在 ``AWAITING_CONFIRMATION``（不下载、不写目标库），
      或直接执行已确认批次（``input`` 是 ``lm.bib_batch.v1`` / ``execute_stage2``）。
    * ``unattended``：发现 → 只取 confirmed → 立即执行阶段二；破坏性动作仍硬停。
    """
    if paths is None:
        db_root = getattr(db, "root", None)
        if db_root is None:
            raise ValueError("E_PATHS_REQUIRED: 需要显式传入 PortablePaths")
        paths = init_portable_root(db_root)
    config = config or PortableConfig()
    effective_mode = normalize_workflow_mode(mode or config.workflow_mode)
    if effective_mode not in MODES:
        raise ValueError("E_PIPELINE_MODE: %s" % effective_mode)
    if allow_network is None:
        allow_network = not offline

    kind = classify_input(input_path)
    discovery = None
    batch_path = None

    if kind == "bib_batch" or execute_stage2:
        records = load_bib_batch(input_path)
        if batch_output:
            batch_path = str(save_bib_batch(records, batch_output))
    else:
        discovery = run_discovery(input_path, paths=paths, config=config,
                                  use_grobid=use_grobid, use_llm=use_llm,
                                  offline=offline, proxy_url=proxy_url,
                                  api_client=api_client)
        records = discovery.records
        if batch_output:
            batch_path = str(save_bib_batch(records, batch_output))
        if effective_mode == "two-stage":
            return PipelineResult(
                ok=True, mode=effective_mode, stage="AWAITING_CONFIRMATION",
                library_id=library_id, discovery=discovery, batch_path=batch_path,
                counts={"discovered": len(records),
                        "confirmed": len(discovery.confirmed),
                        "review": len(discovery.review),
                        "not_found": len(discovery.not_found),
                        "archived_new": 0, "queued_offline": 0},
                warnings=list(discovery.warnings))
        records = discovery.confirmed

    result = execute_bib_records(db, paths, config, library_id, records,
                                 source_chain=source_chain, downloader=downloader,
                                 validator_backend=validator_backend,
                                 allow_network=allow_network, mode=effective_mode,
                                 proxy_url=proxy_url, should_stop=should_stop,
                                 on_progress=on_progress)
    result.discovery = discovery
    result.batch_path = batch_path
    if discovery is not None:
        result.warnings = list(discovery.warnings) + list(result.warnings)
    return result


# --------------------------------------------------------------------------- #
# 模块门面：保持 ``litman.pipeline.orchestrator`` 旧属性路径与 monkeypatch 透明
# --------------------------------------------------------------------------- #
import sys as _sys
import types as _types


class _OrchestratorFacadeModule(_types.ModuleType):
    """把对门面属性的赋值同步到真正持有该符号的实现子模块。

    Wave 49A ``cnki_cdp`` 同款方案：测试里 ``patch.object(orchestrator, ...)`` 或
    ``patch("litman.pipeline.orchestrator.MAX_BATCH_FILES", ...)`` 修改门面属性时，
    子模块调用链任一处同名符号同时更新，因此拆分后 monkeypatch 语义 100% 不变。
    """

    _MIRROR_TARGETS = (
        "litman.pipeline.stage1_discovery",
        "litman.pipeline.stage1_metadata",
        "litman.pipeline.stage1_batch",
        "litman.pipeline.stage2_last_resort",
        "litman.pipeline.stage2_fetch",
    )

    def __setattr__(self, name, value):
        self.__dict__[name] = value
        if name == "__class__" or (name.startswith("__") and name.endswith("__")):
            return
        for module_name in self._MIRROR_TARGETS:
            module = _sys.modules.get(module_name)
            if module is not None and name in vars(module):
                setattr(module, name, value)


_sys.modules[__name__].__class__ = _OrchestratorFacadeModule
