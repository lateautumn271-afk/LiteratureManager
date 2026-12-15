"""阶段一批量发现：候选白名单、合并去重、多文件跑批（Wave 49B 拆出）。

原样保留 Wave 23 / Wave 33A / Wave 35A 的合并与落盘纪律；核心发现逻辑在
``stage1_discovery``，本模块不反向导入它（只在调用时取运行期函数，保证
monkeypatch 透明）。
"""

from __future__ import annotations

from pathlib import Path

from ..discovery.bib_record import (
    BibRecord,
    EXTERNAL_ID_PRIORITY,
    normalize_doi,
    normalize_external_ids,
)
from ..portable import PortableConfig
from .stage1_metadata import _author_names

#: 每条待核实条目随结果带走的候选上限（Wave 24 的裁决白名单）。
MAX_ROW_CANDIDATES = 5

# --------------------------------------------------------------------------- #
# 批量发现：候选白名单、合并去重、多文件跑批（V3.5 Wave 23）
# --------------------------------------------------------------------------- #
#: 候选里值得越过线程/接口边界的字段。DOFE 的候选 dict 还带着 type_ok、
#: corporate_authors 之类内部判定，全量搬过去只会让载荷膨胀、让下游误以为
#: 那些结论有跨会话效力——裁决要的是"候选是什么"，不是"当时怎么算的"。
_CANDIDATE_TEXT_FIELDS = ("doi", "title", "venue", "journal", "volume", "page",
                          "pages", "kind", "source", "url", "first_author_family")
_CANDIDATE_NUMBER_FIELDS = ("score", "title_score")
_CANDIDATE_FLAG_FIELDS = ("author_ok", "confirmed", "type_ok", "verified")

_STATUS_RANK = {"confirmed": 3, "review": 2, "not_found": 1}
_TIER_RANK = {"DIRECT": 4, "A": 3, "B": 2, "C": 1}
#: 合并同一 DOI 时可以从"较弱的副本"里补的空位（ADR-0002：只补空，不覆盖）。
_FILL_FIELDS = ("title", "authors", "first_author_family", "year", "journal",
                "volume", "pages", "issue", "institution", "degree", "doc_type",
                "source_url", "language", "external_ids")


def _sanitize_candidate(candidate) -> dict:
    """一条候选 → 只含已知字段、JSON 安全的浅字典（去掉内部判定）。"""
    if not isinstance(candidate, dict):
        return {}
    clean: dict = {}
    for key in _CANDIDATE_TEXT_FIELDS:
        value = candidate.get(key)
        if isinstance(value, str) and value.strip():
            clean[key] = value.strip()[:400]
    authors = _author_names(candidate.get("authors") or candidate.get("author") or ())
    if authors:
        clean["authors"] = authors[:50]
    for key in _CANDIDATE_NUMBER_FIELDS:
        value = candidate.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            clean[key] = value
    for key in _CANDIDATE_FLAG_FIELDS:
        value = candidate.get(key)
        if isinstance(value, bool):
            clean[key] = value
    return clean


def _candidate_whitelist(entry, limit: int = MAX_ROW_CANDIDATES) -> list:
    """一个条目的前 ``limit`` 条候选（DOFE 已按分数排序，这里只做去重与截断）。"""
    out: list = []
    seen: set = set()
    for candidate in getattr(entry, "candidates", None) or []:
        clean = _sanitize_candidate(candidate)
        if not clean:
            continue
        doi = normalize_doi(clean.get("doi"))
        if doi:
            if doi in seen:
                continue
            seen.add(doi)
            clean["doi"] = doi
        elif not clean.get("title"):
            continue
        out.append(clean)
        if len(out) >= limit:
            break
    return out


def _session_candidate_lists(session, records) -> tuple[list, list]:
    """按 ``session_to_bib_records`` 的顺序取出候选白名单与脚本备注。

    对齐靠的是"同一份 entries（跳过 skip）"，不是 DOI 索引：两条引文可能指向
    同一个 DOI，只有下标能保证 Wave 24 拿到的是**这一行**的候选。
    """
    entries = [entry for entry in getattr(session, "entries", None) or []
               if not getattr(entry, "skip", False)]
    candidates_list: list = []
    script_notes: list = []
    for entry, record in zip(entries, records):
        if getattr(record, "confirmation_status", "") == "review":
            candidates_list.append(_candidate_whitelist(entry))
        else:
            candidates_list.append([])
        script_notes.append(str(getattr(entry, "decision_note", "") or ""))
    return candidates_list, script_notes


def _coerce_record(raw) -> BibRecord:
    """``BibRecord`` / dict → ``BibRecord``；枚举字段坏了就夹回合法值再试一次。

    一张合并表不该因为某一行的 ``tier`` 是 ``"B?"`` 就整体消失。
    """
    if isinstance(raw, BibRecord):
        return raw
    if not isinstance(raw, dict):
        raise TypeError("记录必须是 BibRecord 或 dict")
    try:
        return BibRecord.from_dict(raw)
    except ValueError:
        patched = dict(raw)
        if str(patched.get("confirmation_status")) not in ("confirmed", "review", "not_found"):
            patched["confirmation_status"] = "review"
        if str(patched.get("kind")) not in ("ARTICLE", "BOOK", "CHAPTER"):
            patched["kind"] = "ARTICLE"
        if str(patched.get("tier")) not in ("A", "B", "C", "DIRECT"):
            patched["tier"] = "C"
        if str(patched.get("decided_by")) not in ("auto", "human", "llm", "direct_doi", ""):
            patched["decided_by"] = ""
        return BibRecord.from_dict(patched)


def _is_blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return not value
    return False


def _absorb(entry: dict, incoming: dict) -> None:
    """把一条同键记录并进已有那条：状态更高者为准，空字段从另一份补。

    ``(confirmation_status, tier)`` 字典序比较是刻意的：一份"已确认但只到 C
    档"的记录仍然比"待核实 A 档"更可信——档位说的是怎么确认的，不是确没确认。
    """
    current = entry["record"]
    incoming_rank = (_STATUS_RANK.get(str(incoming.get("confirmation_status")), 0),
                     _TIER_RANK.get(str(incoming.get("tier")), 0))
    current_rank = (_STATUS_RANK.get(str(current.get("confirmation_status")), 0),
                    _TIER_RANK.get(str(current.get("tier")), 0))
    base, filler = (incoming, current) if incoming_rank > current_rank else (current, incoming)
    merged = dict(base)
    for key in _FILL_FIELDS:
        if _is_blank(merged.get(key)) and not _is_blank(filler.get(key)):
            merged[key] = filler[key]
    entry["record"] = merged


def _merge_key(payload: dict, source: str, index: int, merged: dict) -> tuple:
    """一条记录在合并表里的身份：DOI → 平台标识 → 只在跨文件同文时才合并。"""
    doi = normalize_doi(payload.get("doi"))
    if doi:
        return ("doi", doi)
    # Wave 35A：没有 DOI 但有平台标识（``cnki:…``）时按平台标识跨文件合并——
    # 同一份知网题录被两个文件各导一次，是同一篇文献，不是两条。
    ids = dict(normalize_external_ids(payload.get("external_ids")))
    for name in EXTERNAL_ID_PRIORITY:
        value = ids.get(name)
        if not value:
            continue
        key = ("ext", name, value)
        existing = merged.get(key)
        if existing is None or source not in existing["sources"]:
            return key
        break
    title = str(payload.get("title") or "").strip()
    raw = str(payload.get("raw_citation") or "").strip()
    if title and raw:
        key = ("text", title.casefold(), raw.casefold())
        existing = merged.get(key)
        # 同一份文件里两条一模一样的无 DOI 引文是两条独立条目，不该被折叠。
        if existing is None or source not in existing["sources"]:
            return key
    return ("row", source, index)


def merge_discovery_records(file_batches: list[dict]) -> tuple[list[dict], list[str]]:
    """多文件发现结果 → 一张去重合并表（Wave 23）。

    合并规则只有三条，都是为了"同一篇文献被两份 PDF 各引一次"这个真实场景：

    1. 有 DOI 就按规范化 DOI 合并（大小写折叠）；
    2. 没 DOI 的条目保持独立，只有 ``(title, raw_citation)`` 完全相同且来自
       不同文件时才折叠——那是同一份文献清单被重复提交，不是两篇同题文章；
    3. 合并时状态更高（``confirmed > review > not_found``）与档位更高
       （``DIRECT > A > B > C``）的那一份说了算，空字段从另一份补齐。

    每条输出既是 ``BibRecord.to_dict()`` 的完整形状（``BibRecord.from_dict``
    必定能读回），又带 ``row_id`` / ``sources`` / ``source_count`` /
    ``candidates`` / ``script_note`` 五个交付字段。
    """
    merged: dict[tuple, dict] = {}
    order: list[tuple] = []
    warnings: list[str] = []
    for batch in file_batches or []:
        batch = batch or {}
        source = str(batch.get("source_name") or "").strip()
        records = list(batch.get("records") or [])
        candidates_list = list(batch.get("candidates_list") or [])
        script_notes = list(batch.get("script_notes") or [])
        for index, raw in enumerate(records):
            try:
                payload = _coerce_record(raw).to_dict()
            except (TypeError, ValueError) as exc:
                warnings.append("%s: 第 %d 条无法归一化（%s）"
                                % (source or "?", index + 1, exc))
                continue
            key = _merge_key(payload, source, index, merged)
            entry = merged.get(key)
            if entry is None:
                entry = {"record": payload, "sources": [], "candidates": [],
                         "script_note": ""}
                merged[key] = entry
                order.append(key)
            else:
                _absorb(entry, payload)
            if source and source not in entry["sources"]:
                entry["sources"].append(source)
            if not entry["candidates"] and payload.get("confirmation_status") == "review":
                fresh = candidates_list[index] if index < len(candidates_list) else []
                entry["candidates"] = [clean for clean in
                                       (_sanitize_candidate(item) for item in (fresh or []))
                                       if clean][:MAX_ROW_CANDIDATES]
            note = script_notes[index] if index < len(script_notes) else ""
            if not entry["script_note"] and str(note or "").strip():
                entry["script_note"] = str(note).strip()

    rows: list[dict] = []
    for position, key in enumerate(order, start=1):
        entry = merged[key]
        try:
            payload = BibRecord.from_dict(entry["record"]).to_dict()
        except (TypeError, ValueError):  # pragma: no cover - _coerce_record 已兜过
            continue
        payload["row_id"] = "r%04d" % position
        payload["sources"] = list(entry["sources"])
        payload["source_count"] = len(payload["sources"])
        payload["candidates"] = (list(entry["candidates"])
                                  if payload.get("confirmation_status") == "review" else [])
        payload["script_note"] = entry["script_note"]
        rows.append(payload)
    return rows, warnings


def _file_metas(entries, file_entries_meta) -> list[dict]:
    """每个输入文件 → ``{"file_index", "name"}``。

    续跑时要沿用**原来的**文件序号：序号决定 ``row:<file_index>:<idx>`` 这类
    合并键，重排一次就等于把无 DOI 条目的身份换了一遍。``file_entries_meta``
    就是为这件事存在的，缺省时按 1..N 顺序编号。
    """
    metas: list[dict] = []
    for position, (path, display_name) in enumerate(entries):
        name = str(display_name or getattr(path, "name", "") or path)
        meta = {"file_index": position + 1, "name": name}
        given = None
        if file_entries_meta is not None and position < len(file_entries_meta):
            given = file_entries_meta[position]
        if isinstance(given, dict):
            if given.get("file_index") is not None:
                meta["file_index"] = int(given["file_index"])
            alias = given.get("display_name") or given.get("name")
            if alias:
                meta["name"] = str(alias)
        metas.append(meta)
    return metas


def _persistent_tail(session_store, session_id: str, payload: dict, *,
                     cancelled: bool, warnings, grobid_used: bool) -> dict:
    """有会话时收尾：定状态、并以**库里的行**替换内存里那份合并表。

    为什么以库为准：续跑只跑了一部分文件，内存里的 ``merge_discovery_records``
    会把 ``row_id`` 从 ``r0001`` 重新编号，而库里那批行号是上一次分配的。以库
    为准，前端选中的 ``r0003`` 续跑后还是同一篇文献。
    """
    try:
        summary = session_store.finalize_session(
            session_id, status="cancelled" if cancelled else "completed",
            warnings=warnings, grobid_used=grobid_used)
        payload["records"] = session_store.all_rows(session_id)
        payload["counts"] = dict(summary.get("counts") or payload.get("counts") or {})
        payload["tier_counts"] = dict(summary.get("tier_counts")
                                      or payload.get("tier_counts") or {})
        payload["sources"] = list(summary.get("sources") or payload.get("sources") or [])
        payload["source_name"] = str(summary.get("source_name")
                                     or payload.get("source_name") or "")
        payload["warnings"] = list(summary.get("warnings") or [])
        payload["session_id"] = session_id
        payload["session_status"] = summary.get("status")
        payload["pending_files"] = int(summary.get("pending_files") or 0)
        payload["resumable"] = bool(summary.get("resumable"))
    except Exception as exc:  # noqa: BLE001 - 收尾坏了也不能丢掉已解析的结果
        payload.setdefault("warnings", []).append("会话收尾失败：%s" % exc)
        payload["session_id"] = session_id
        payload["pending_files"] = 0
        payload["resumable"] = False
    payload["total_records"] = len(payload.get("records") or [])
    return payload


def run_discovery_batch(inputs: list[tuple[Path, str]], *, paths,
                        config: PortableConfig | None = None, use_grobid: bool = True,
                        offline: bool = False, proxy_url: str | None = None,
                        on_progress=None, cancel_event=None, wait_if_paused=None,
                        discover_fn=None, session_store=None, session_id: str | None = None,
                        file_entries_meta: list | None = None) -> dict:
    """逐个文件跑发现，再把结果合并成一张表（Wave 23 / V4.0 Wave 33A）。

    四条纪律：

    * **顺序执行**。并发解析 2000 份 PDF 只会把 GROBID 打爆，也不会让人更早看到
      第一份结果；进度条本来就是一条一条往前走的。
    * **永不传 ``use_llm=True``**。进程内裁决已退役（Wave 24），这一位只是
      为了保持旧调用方签名不变；批量场景一律交给侧栏 Agent 裁决。
    * **单文件失败不终止整批**：记进 ``failed_files`` 与 warnings，接着跑下一个。
    * **有会话就逐文件落盘**（Wave 33A）：每完成/失败一个文件立刻写进
      ``DiscoverySessionStore``。这样"跑到第 1700 份崩了"不再是零，前 1699 份
      的结果已经在库里等着续跑。

    ``on_progress`` 收到的是双层进度：``done``/``total`` 是当前文件的引文条数，
    ``meta`` 里带文件序号、文件名、文件阶段与该文件内的细化计数（有会话时还有
    ``session_id``）。

    传了 ``session_store`` + ``session_id`` 时返回值**以库为准**：``records`` 是
    会话里的全部行（含续跑前那批），并额外带 ``session_id`` / ``pending_files``
    / ``resumable`` / ``session_status`` / ``total_records``。不传时行为与 Wave 23
    逐字一致。
    """
    from . import stage1_discovery as _stage1

    _notify = _stage1._notify
    _wait_turn = _stage1._wait_turn
    config = config or PortableConfig()
    run_one = discover_fn or _stage1.run_discovery
    entries = list(inputs or [])
    file_total = len(entries)
    metas = _file_metas(entries, file_entries_meta)
    persistent = session_store is not None and bool(session_id)
    warnings: list[str] = []
    failed_files: list[dict] = []
    batches: list[dict] = []
    completed_files = 0
    grobid_used = False
    cancelled = False
    tallies = {"confirmed": 0, "review": 0, "not_found": 0}

    def file_progress(payload: dict, *, index: int, name: str, phase: str) -> None:
        record = dict(payload or {})
        meta = dict(record.get("meta") or {})
        meta.update({
            "file_index": index,
            "file_total": file_total,
            "file_name": name,
            "file_phase": phase,
            "ref_done": int(record.get("done") or 0),
            "ref_total": int(record.get("total") or 0),
            "confirmed": tallies["confirmed"],
            "review": tallies["review"],
            "not_found": tallies["not_found"],
        })
        if persistent:
            # 进度里带上会话号：前端拿着它就能立刻开分页查询，不必等任务结束。
            meta["session_id"] = session_id
        record["meta"] = meta
        _notify(on_progress, record)

    for position, (path, display_name) in enumerate(entries):
        meta = metas[position]
        index = int(meta["file_index"])
        name = str(meta["name"] or display_name or Path(path).name)
        if not _wait_turn(wait_if_paused, cancel_event):
            cancelled = True
            break
        file_progress({"phase": "extract", "done": 0, "total": 0, "current_item": name},
                      index=index, name=name, phase="extract")
        try:
            result = run_one(
                path, paths=paths, config=config, use_grobid=use_grobid,
                use_llm=False, offline=offline, proxy_url=proxy_url,
                on_progress=lambda payload, _i=index, _n=name: file_progress(
                    payload, index=_i, name=_n, phase="resolve"),
                cancel_event=cancel_event, wait_if_paused=wait_if_paused,
                collect_candidates=True)
        except Exception as exc:  # noqa: BLE001 - 一份坏文件不该毁掉整批
            detail = "%s: %s" % (type(exc).__name__, exc)
            failed_files.append({"name": name, "error": detail})
            warnings.append("%s: %s" % (name, exc))
            if persistent:
                try:
                    session_store.record_file_error(
                        session_id, index, display_name=name, error_detail=detail,
                        warning_text="%s: %s" % (name, exc))
                except Exception as store_exc:  # noqa: BLE001 - 落盘失败不该终止整批
                    warnings.append("会话落盘失败（%s）：%s" % (name, store_exc))
            file_progress({"phase": "error", "done": 0, "total": 0, "current_item": name},
                          index=index, name=name, phase="done")
            continue

        records = list(getattr(result, "records", []) or [])
        candidates_list = list(getattr(result, "candidates_list", []) or [])
        script_notes = list(getattr(result, "script_notes", []) or [])
        batches.append({
            "source_name": name,
            "records": records,
            "candidates_list": candidates_list,
            "script_notes": script_notes,
        })
        completed_files += 1
        file_grobid = bool(getattr(result, "grobid_used", False))
        grobid_used = grobid_used or file_grobid
        for record in records:
            status = str(getattr(record, "confirmation_status", "review"))
            tallies[status] = tallies.get(status, 0) + 1
        file_warnings = [str(item) for item in (getattr(result, "warnings", []) or [])]
        warnings.extend(file_warnings)
        if persistent:
            try:
                session_store.record_file_result(
                    session_id, index, display_name=name, records=records,
                    candidates_list=candidates_list, script_notes=script_notes,
                    grobid_used=file_grobid, warnings=file_warnings)
            except Exception as store_exc:  # noqa: BLE001 - 见上
                warnings.append("会话落盘失败（%s）：%s" % (name, store_exc))
        file_progress({"phase": "done", "done": len(records), "total": len(records),
                       "current_item": name}, index=index, name=name, phase="done")
        if getattr(result, "cancelled", False):
            cancelled = True
            break

    rows, merge_warnings = merge_discovery_records(batches)
    warnings.extend(merge_warnings)
    sources: list[str] = []
    for row in rows:
        for source in row.get("sources") or []:
            if source not in sources:
                sources.append(source)
    if not sources:
        sources = [str(name or Path(path).name) for path, name in (inputs or [])]

    counts = {"total": len(rows), "confirmed": 0, "review": 0, "not_found": 0}
    tier_counts = {name: 0 for name in ("A", "B", "C", "DIRECT")}
    for row in rows:
        status = str(row.get("confirmation_status") or "review")
        counts[status] = counts.get(status, 0) + 1
        tier = str(row.get("tier") or "C")
        tier_counts[tier] = tier_counts.get(tier, 0) + 1

    payload = {
        "ok": True,
        "input_kind": "batch",
        "source_name": sources[0] if len(sources) == 1 else "",
        "records": rows,
        "counts": counts,
        "tier_counts": tier_counts,
        "grobid_used": grobid_used,
        "llm_summary": {"requested": False, "applied": False,
                        "reason": "batch：不做 LLM 裁决（由后续 Agent 统一裁决）"},
        "warnings": warnings,
        "sources": sources,
        "file_count": file_total,
        "completed_files": completed_files,
        "failed_files": failed_files,
        "cancelled": cancelled,
    }
    if persistent:
        payload = _persistent_tail(session_store, session_id, payload,
                                   cancelled=cancelled, warnings=warnings,
                                   grobid_used=grobid_used)
    return payload
