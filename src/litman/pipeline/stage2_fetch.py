"""阶段二下载、双重校验、隔离执行、归档与审批门（Wave 49B 从 orchestrator 拆出）。

严守 Wave 48A 归档后立即清理临时 ``.part`` 与 ADR-0003 一次性审批门；工作线程只做
只读 HTTP + ``db=None`` 校验，全部 SQLite 写入回主线程完成。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from ..acquisition.cn_oa import collect_cn_candidates
from ..acquisition.sources import SourceChain, sanitize_url
from ..acquisition.temp_workspace import TempBudgetExceeded
from ..archive import ArchiveError, archive_verified
from ..archive import planner as planner_mod
from ..portable import PortableConfig
from ..runtime_log import write_runtime_log
from ..validation.pdf_tech import sha256_of
from .metadata import resolve_work_target
from .stage2_last_resort import (
    _TRAIL_NON_FAILURE,
    _attempt_last_resort,
    _cn_failure_code,
    _cn_failure_detail,
    _collect_candidates_with_trail,
    _l2_available,
    _new_mirror_state,
    _note_cooldown_skips,
    _record_failure,
    _run_mirrors,
)

#: ``files.tech_state`` values that mean "this copy is usable as-is".
#: ``OK`` comes from the Stage-2 technical gate; ``VERIFIED`` from ``litman adopt``
#: (Wave 5). Both describe the same fact, so a later pipeline run must not treat
#: an adopted file as broken and demand re-download approval.
HEALTHY_TECH_STATES = frozenset({"OK", "VERIFIED"})

# 审批计划里候选文件的落地目录（库内，plan 的路径校验要求 source 在库内）。
APPROVAL_STAGING = os.path.join(".staging", "approvals")

def _enabled_adapter(chain, name: str):
    for adapter in getattr(chain, "order", ()) or ():
        if getattr(adapter, "name", "") == name and getattr(adapter, "enabled", False):
            return adapter
    return None


def _record_key(record) -> str:
    """``job_items.doi_key`` 该写什么：有 DOI 就是 DOI，没有就是命名空间键。

    单独抽一个函数是因为这条规矩要在四处保持一致（入队、短路、去重、元数据
    补录）。``record.item_key`` 是唯一实现，这里只是把"记录可能是 dict"这件事
    挡在外面——``BibRecord`` 是常态，但 ``execute_bib_records`` 也接受鸭子类型。
    """
    item_key = getattr(record, "item_key", None)
    if isinstance(item_key, str) and item_key.strip():
        return item_key.strip()
    doi = str(getattr(record, "doi", None) or "").strip()
    if doi:
        return doi.casefold()
    return str(getattr(record, "work_key", "") or "").strip()


def _work_of_key(db, record, key: str):
    """按记录的身份去库里找已有著作：有 DOI 走老查询，无 DOI 走通用键查询。"""
    doi = str(getattr(record, "doi", None) or "").strip()
    if doi:
        return db.get_work_by_doi(doi)
    lookup = getattr(db, "get_work_by_key", None)
    return lookup(key) if callable(lookup) else None


def _network_needed_dois(db, records, library_id: str) -> list:
    """只读筛出真正要联网的 DOI（本库已有登记文件的条目会短路，无需查源）。

    只碰 DB 元数据、不读盘、不联网：这是主线程上的一次廉价预筛。
    """
    seen, rows = set(), []
    for record in records:
        if not getattr(record, "is_confirmed", False) or not record.doi:
            continue
        folded = record.doi.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        try:
            work = db.get_work_by_doi(record.doi)
            links = (db.list_work_files(work_id=work["id"], library_id=library_id)
                     if work else [])
        except Exception:  # noqa: BLE001 - 预筛失败只退化成"按需联网"
            links = []
        if links:
            continue
        rows.append(record.doi)
    return rows

def _window_fetch(chain, doi: str, skip_sources):
    """滑窗预取的工作线程体：**纯只读 HTTP**，绝不碰 SQLite / 文献库。"""
    collector = getattr(chain, "collect_candidates", None)
    if not callable(collector):
        return None
    kwargs = {"item_id": "0"}
    if skip_sources:
        kwargs["skip_sources"] = skip_sources
    try:
        candidates, _trail = collector(doi, **kwargs)
    except TypeError:
        try:
            candidates, _trail = collector(doi)
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001 - 单条预取失败退化成主线程同步收集
        return None
    return list(candidates or ())


def _needs_network(db, library_id: str, record) -> bool:
    """主线程预判：这条记录是否真的要走「下载 → 校验」。

    与 :func:`_execute_one` 的前三段短路条件逐一对应。返回 ``False`` 的条目仍由
    主线程按旧逻辑处理（已有完好文件 / 损坏待审批 / 跨库 donor / 未确认 / 离线），
    因此并发窗口里只有「确实需要联网」的条目。
    """
    key = _record_key(record)
    if not record.is_confirmed or not key:
        return False
    work = _work_of_key(db, record, key)
    links = db.list_work_files(work_id=work["id"], library_id=library_id) if work else []
    if links:
        return False
    if not record.doi:
        # 无 DOI 的中文条目（Wave 36A 起由 NCPSSD / PubScholar 供全文）**不进并发
        # 窗口**：它们的检索是"题名 + 作者 + 年份"的关键词查询，公益平台不该被
        # 3 个并发线程同时压着打；而且它们本来就没有可预取的 DOI，留在主线程
        # 串行执行既礼貌又不拖慢任何英文条目。主线程仍会正常走查源 → 下载 → 校验。
        return False
    return _pick_donor(db, record.doi, library_id) is None

def _emit_progress(on_progress, *, index: int, total: int, doi: str, stage: str,
                   counts: dict, detail: str = "", item: dict | None = None) -> None:
    """进度回调的安全包装：界面异常绝不回流到作业。

    ``item`` 是"这一条刚刚跑完"的条目字典（Wave 38A）：界面拿它做增量追加，
    这样工作线程万一抛错转 ERROR，已经跑出来的明细也还在，而不是整页变"无条目"。
    """
    if on_progress is None:
        return
    event = {"phase": "stage2", "index": index, "total": total, "doi": doi,
             "stage": stage, "counts": dict(counts or {}), "detail": detail}
    if isinstance(item, dict):
        event["item"] = dict(item)
    try:
        on_progress(event)
    except Exception:  # noqa: BLE001 - 回调失败不中断整批
        pass


def _failure_breakdown(items) -> dict:
    """按错误码统计失败条目（供日志一行看懂整批成败原因）。"""
    breakdown: dict = {}
    for item in items or ():
        code = str(item.get("error_code") or "").strip()
        if code:
            breakdown[code] = breakdown.get(code, 0) + 1
    return breakdown


def _log_job_summary(paths, job_id, library_id, counts, items) -> None:
    """把脱敏后的作业统计写进 ``<便携根>/logs/litman.log``。

    用户关掉窗口后最容易问的一句是"这批到底为什么成了 6 篇、败了 14 篇"，
    所以这里把错误码分组一起落盘。
    """
    breakdown = _failure_breakdown(items)
    detail = ("job=%s library=%s archived=%d existing=%d failed=%d"
              % (job_id, library_id,
                 counts.get("archived_new", 0),
                 counts.get("short_circuited_existing", 0)
                 + counts.get("short_circuited_copied", 0),
                 counts.get("failed", 0)))
    if breakdown:
        pairs = sorted(breakdown.items(), key=lambda kv: (-kv[1], kv[0]))
        detail += " breakdown=" + ",".join("%s:%d" % (code, n) for code, n in pairs)
    write_runtime_log(paths, "INFO", "pipeline_finished", detail)

def _approval_path(*, db, root, library_id, record, item_id, old_link, chain, downloader,
                   validator_backend, allow_network, base) -> dict:
    """ADR-0003 / R6-40B / R7-48A：损坏文件的替换必须停在一次性审批。"""
    old_path = root / old_link["rel_path"]
    old_sha = sha256_of(old_path) if old_path.is_file() else None
    if old_sha is None:
        return _mark_failed(db, item_id, base, "E_EXISTING_MISSING",
                            "登记文件已不在磁盘上，无法建立替换计划")

    candidate_pdf = None
    candidate_sha = None
    detail = "目标库已有该 DOI 的登记文件但已损坏，等待一次性人工审批"
    if allow_network:
        fetched = _fetch_and_validate(record=record, item_id=item_id, chain=chain,
                                      downloader=downloader, db=db,
                                      validator_backend=validator_backend)
        if fetched["ok"]:
            candidate_pdf = fetched["path"]
            candidate_sha = sha256_of(candidate_pdf)
        else:
            detail += "；替换件未能取得（%s）" % fetched["code"]

    plan = None
    staged = None
    if candidate_pdf is not None:
        staged = _stage_approval_candidate(root, candidate_pdf)
        actions = [{
            "op_type": "REPLACE",
            "source_path": str(staged),
            "target_path": str(old_path),
            "expected_source_sha256": sha256_of(staged),
            "expected_target_sha256": old_sha,
            "work_doi": (record.doi or "").lower() or None,
        }]
        try:
            plan = planner_mod.build_plan(db, library_id, "replace", actions)
        except Exception as exc:  # noqa: BLE001 - 计划建不起来也只是"没有可执行计划"
            detail += "；审批计划生成失败（%s）" % type(exc).__name__
            plan = None

    db.update_item_stage(item_id, "NEED_APPROVAL", error_code="E_EXISTING_DAMAGED")
    entry = {
        "doi": record.doi,
        "library_id": library_id,
        "old_rel_path": old_link["rel_path"],
        "expected_target_sha256": old_sha,
        "candidate_pdf": str(staged) if staged is not None else None,
        "candidate_sha256": candidate_sha,
        "plan_sha256": plan["plan_sha256"] if plan else None,
        "summary": plan["summary"] if plan else None,
        "plan": plan,
        "reason": "E_EXISTING_DAMAGED",
        "detail": detail,
    }
    return {**base, "status": "need_approval", "stage": "NEED_APPROVAL",
            "rel_path": old_link["rel_path"], "detail": detail, "plan": entry}


def _stage_approval_candidate(root: Path, candidate_pdf) -> Path:
    """把已校验的替换件放进库内 `.staging/approvals`，供审批计划引用。

    只新增这一个候选文件，目标库里原有的任何文件都不动。
    """
    directory = root / APPROVAL_STAGING
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / (sha256_of(candidate_pdf) + ".pdf")
    if not destination.is_file():
        shutil.copyfile(candidate_pdf, destination)
    return destination

def _settle_downloaded(downloader, path, *, keep: bool) -> str:
    """校验没过的那份临时文件的归宿：待核实 → 隔离区，其余 → 立即删。

    旧行为是"全都留在 ``temp/`` 顶层等它自然过期"：失败的那条没进 NEED_REVIEW
    也不归档，却在配额里占着位置；而待核实文件恰好是"空闲"槽位，会在下一次
    配额清理时被当成垃圾删掉。现在两条路分开走：

    * ``keep=True``（``NEED_REVIEW``）→ 移进 ``temp/review_hold/``，不计配额、不被清理；
    * ``keep=False``（HTML 冒充 PDF / 损坏 / 单页预览）→ 立刻删掉 ``.part`` 与元数据。

    返回"以后还找得到它"的路径：移走的给新位置，删掉的给原路径（说明里会写"已清理"）。
    """
    workspace = getattr(downloader, "workspace", None)
    original = str(path)
    if workspace is None:
        return original
    try:
        if keep:
            held = workspace.hold_for_review(path)
            return str(held or original)
        workspace.discard_file(path)
    except Exception:  # noqa: BLE001 - 收尾失败只影响这一条的可读性，不得中断批次
        return original
    return original

def _fetch_and_validate(*, record, item_id, chain, downloader, db, validator_backend,
                        prefetched=None, precollected=None, skip_sources=None) -> dict:
    """按候选顺序取第一个能下载且双重校验通过的 PDF。

    V2.4 的**快车道**：若批量预取给出 ``fast_candidates``（OpenAlex 官方托管
    全文），先只试它——命中就直接归档，其余源一个都不问（单篇 ~40s → ~1.5s）。
    快车道落空时才回退到 ``fallback_candidates`` + 其余源（``precollected`` 是
    滑窗预取已经取回的结果，省掉主线程的等待）。

    候选队列可被**一次**落地页展开追加（``citation_pdf_url`` 等），但总尝试数
    始终受 :data:`MAX_MIRRORS` 约束，且展开产物绝不会再被展开。
    """
    entry = prefetched if isinstance(prefetched, dict) else {}
    fast = list(entry.get("fast_candidates") or ())
    collected = None if precollected is None else list(precollected)
    if downloader is None or (chain is None and not fast and collected is None):
        return {"ok": False, "kind": "failed", "code": "E_NO_SOURCE_CHAIN",
                "detail": "未配置检索链或下载器"}

    target, _bib = resolve_work_target(record)
    state = _new_mirror_state()

    if fast:
        hit = _run_mirrors(fast, state=state, record=record, item_id=item_id,
                           downloader=downloader, db=db,
                           validator_backend=validator_backend, target=target)
        if hit is not None:
            return hit

    pending = list(entry.get("fallback_candidates") or ())
    fetch_error = None
    l1_trail: list = []
    # Wave 36A：无 DOI 的中文条目根本没有 DOI 可问，英文源链对它一个候选也给不出。
    # 这里改走中文 L1 源（NCPSSD / PubScholar）按题名检索；候选仍然进同一个镜像
    # 队列，由同一条"下载 → pdf_tech → identity → archive_verified"链路把关。
    cn_only = not str(getattr(record, "doi", None) or "").strip()
    if collected is not None:
        pending.extend(collected)
    elif cn_only:
        cn_rows, cn_trail = collect_cn_candidates(chain, target)
        pending = list(cn_rows) + pending
        # 中文 L1 的每一次尝试**当场**留痕（含 CAPTCHA_REQUIRED / LOGIN_REQUIRED）：
        # 开关关着时根本不会进 L2 阶段，等 ``_backfill_l1_trail`` 就太晚了。
        for row in cn_trail:
            if not isinstance(row, dict):
                continue
            if str(row.get("code") or "") in _TRAIL_NON_FAILURE:
                continue
            _record_failure(db, item_id, str(row.get("source") or ""), "",
                            str(row.get("code") or ""),
                            http_status=row.get("http_status"))
        if not cn_rows:
            fetch_error = {"ok": False, "kind": "failed", "code": _cn_failure_code(cn_trail),
                           "detail": _cn_failure_detail(cn_trail)}
    elif chain is not None:
        # 一律拿 trail：开启 L2 时它是 ``l1_exhausted`` 的证据；没开 L2 时它是
        # "哪些源在冷却期被跳过"的唯一留痕（Wave 38A）。两次调用走的是同一条
        # ``collect_candidates``，所以这样改不会多一个请求。
        others, fetch_error, l1_trail = _collect_candidates_with_trail(
            chain, record.doi, item_id, skip_sources=skip_sources)
        pending.extend(others)
    if fetch_error is not None and not pending and not _l2_available(chain):
        return fetch_error

    def _record_attempt(source, url, status, code, detail=""):
        _record_failure(db, item_id, source, url, code, http_status=status,
                        detail=detail)

    # 冷却跳过必须在**本条目**就落库：进了 L2 才由 ``_backfill_l1_trail`` 补写，
    # 而默认配置根本不进 L2，那时这一行永远写不进去。
    _note_cooldown_skips(l1_trail, _record_attempt)

    def _run_l2(rows):
        return _run_mirrors(rows, state=state, record=record, item_id=item_id,
                            downloader=downloader, db=db,
                            validator_backend=validator_backend, target=target)

    # 候选的顺序信任来源：链侧已经 ``rank_candidates(normalize_candidate_urls(...))``，
    # 预取的 fallback 也一样。这里**不再二次归一化**——落地页候选（纯 HTML）正是
    # 归一化会丢弃的形态，而落地页轻提取还需要它。
    if not pending:
        l2_hit = _attempt_last_resort(chain=chain, record=record, item_id=item_id,
                                      state=state, l1_trail=l1_trail, target=target,
                                      record_attempt=_record_attempt, run_queue=_run_l2)
        if l2_hit is not None:
            return l2_hit
        if state["worst"]:
            last = state["worst"]
            kind = "review" if last["code"] in ("NEED_REVIEW",) else "failed"
            return {"ok": False, "kind": kind, **last}
        if fetch_error is not None:
            return fetch_error
        return {"ok": False, "kind": "failed", "code": "NO_OA_CANDIDATE",
                "detail": "所有检索源都没有给出可下载的开放获取候选"}

    hit = _run_mirrors(pending, state=state, record=record, item_id=item_id,
                       downloader=downloader, db=db,
                       validator_backend=validator_backend, target=target)
    if hit is not None:
        return hit
    # 阶段 C：L1 全量候选都试完仍未通过双重校验，才轮到 L2（开关关着则完全跳过）。
    l2_hit = _attempt_last_resort(chain=chain, record=record, item_id=item_id,
                                  state=state, l1_trail=l1_trail, target=target,
                                  record_attempt=_record_attempt, run_queue=_run_l2)
    if l2_hit is not None:
        return l2_hit
    last = state["worst"] or {"code": "NO_CANDIDATE", "detail": "没有可用下载候选"}
    kind = "review" if last["code"] in ("NEED_REVIEW",) else "failed"
    return {"ok": False, "kind": kind, **last}


def _fetch_and_validate_isolated(*, record, job_id: int, slot_id: int, chain,
                                 downloader, prefetched=None, precollected=None,
                                 skip_sources=None) -> dict:
    """**工作线程专用**：下载 + 只读校验，绝不触碰 ``db``。

    与 :func:`_fetch_and_validate` 的分工：候选收集、镜像预算、落地页单跳展开全部
    复用，但下载走 ``StreamDownloader.download_isolated``（零 DB 依赖），校验走
    ``validate_candidate(..., db=None)``（不读不写校验缓存）。脱敏遥测原样带回，
    由主线程统一写 ``source_attempts``——SQLite 连接严禁跨线程访问。
    """
    attempts: list[dict] = []
    entry = prefetched if isinstance(prefetched, dict) else {}
    fast = list(entry.get("fast_candidates") or ())
    collected = None if precollected is None else list(precollected)
    if downloader is None or (chain is None and not fast and collected is None):
        return {"ok": False, "kind": "failed", "code": "E_NO_SOURCE_CHAIN",
                "detail": "未配置检索链或下载器", "attempts": attempts}

    target, _bib = resolve_work_target(record)
    state = _new_mirror_state()

    def _download(**kwargs):
        return downloader.download_isolated(job_id=job_id, item_id=slot_id,
                                            doi=record.doi, **kwargs)

    def _mirrors(queue):
        return _run_mirrors(queue, state=state, record=record, item_id=slot_id,
                            downloader=downloader, db=None, validator_backend=None,
                            target=target, library_id="", download_fn=_download,
                            attempt_sink=attempts)

    if fast:
        hit = _mirrors(fast)
        if hit is not None:
            return {**hit, "attempts": attempts}

    pending = list(entry.get("fallback_candidates") or ())
    fetch_error = None
    l1_trail: list = []
    if collected is not None:
        pending.extend(collected)
    elif chain is not None:
        # V2.8.1：必须把 ``skip_sources`` 透传下去。V2.8.0 这里写死 None，导致
        # 批量预取已经覆盖过的 ``openalex_content`` / ``openalex`` 在每条非快车道
        # DOI 上又被问了一遍，匀速浪费往返（也把"命中即短路"的遥测语义冲淡）。
        others, fetch_error, l1_trail = _collect_candidates_with_trail(
            chain, record.doi, slot_id, skip_sources=skip_sources)
        pending.extend(others)
    if fetch_error is not None and not pending and not _l2_available(chain):
        return {**fetch_error, "attempts": attempts}

    def _record_attempt(source, url, status, code, detail=""):
        # 只往本地列表追加：SQLite 连接严禁跨线程，由主线程统一落库。
        entry = {"source": source, "url": sanitize_url(url),
                 "http_status": status, "code": code}
        if detail:
            entry["detail"] = str(detail)[:200]
        attempts.append(entry)

    _note_cooldown_skips(l1_trail, _record_attempt)

    if not pending:
        l2_hit = _attempt_last_resort(chain=chain, record=record, item_id=slot_id,
                                      state=state, l1_trail=l1_trail, target=target,
                                      record_attempt=_record_attempt, run_queue=_mirrors)
        if l2_hit is not None:
            return {**l2_hit, "attempts": attempts}
        if state["worst"]:
            last = state["worst"]
            return {"ok": False, "kind": "review" if last["code"] == "NEED_REVIEW" else "failed",
                    **last, "attempts": attempts}
        if fetch_error is not None:
            return {**fetch_error, "attempts": attempts}
        return {"ok": False, "kind": "failed", "code": "NO_OA_CANDIDATE",
                "detail": "所有检索源都没有给出可下载的开放获取候选",
                "attempts": attempts}

    hit = _mirrors(pending)
    if hit is not None:
        return {**hit, "attempts": attempts}
    # 阶段 C：工作线程同样只解析 + 下载 + 只读校验；遥测回到主线程才落库。
    l2_hit = _attempt_last_resort(chain=chain, record=record, item_id=slot_id,
                                  state=state, l1_trail=l1_trail, target=target,
                                  record_attempt=_record_attempt, run_queue=_mirrors)
    if l2_hit is not None:
        return {**l2_hit, "attempts": attempts}
    last = state["worst"] or {"code": "NO_CANDIDATE", "detail": "没有可用下载候选"}
    return {"ok": False, "kind": "review" if last["code"] == "NEED_REVIEW" else "failed",
            **last, "attempts": attempts}


def _finish_isolated_item(*, db, library_id: str, record, item_id: int, future,
                          downloader=None) -> dict:
    """主线程收尾：重放遥测 → 归档 / 标记失败。所有 DB 写入都发生在这里。"""
    base = {"doi": record.doi, "title": record.title, "rel_path": None, "detail": ""}
    try:
        fetched = future.result()
    except TempBudgetExceeded:
        raise
    except Exception as exc:  # noqa: BLE001 - 工作线程异常按失败条目处理
        return _mark_failed(db, item_id, base, type(exc).__name__, str(exc))

    for attempt in fetched.get("attempts") or ():
        try:
            db.record_source_attempt(item_id, attempt.get("source", ""),
                                     attempt.get("url", ""), attempt.get("http_status"),
                                     attempt.get("code", ""),
                                     detail=str(attempt.get("detail") or ""))
        except Exception:  # noqa: BLE001 - 遥测不得中断作业
            pass

    if not fetched.get("ok"):
        if fetched.get("kind") == "review":
            return _mark_review(db, item_id, base, fetched.get("code"), fetched.get("detail"))
        return _mark_failed(db, item_id, base, fetched.get("code"), fetched.get("detail"))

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

def _partition_existing(root: Path, links) -> tuple:
    healthy, broken = [], []
    for link in links:
        path = root / link["rel_path"]
        if not path.is_file():
            broken.append({**link, "reason": "E_FILE_MISSING"})
            continue
        if link.get("tech_state") not in HEALTHY_TECH_STATES:
            broken.append({**link, "reason": "E_TECH_STATE_%s" % link.get("tech_state")})
            continue
        recorded = (link.get("sha256") or "").lower()
        if recorded and sha256_of(path) != recorded:
            broken.append({**link, "reason": "E_HASH_DRIFT"})
            continue
        healthy.append(link)
    return healthy, broken


def _pick_donor(db, doi: str, library_id: str):
    for row in db.find_verified_work_in_other_libraries(doi, library_id):
        donor_library = db.get_library(row["library_id"])
        if donor_library is None:
            continue
        path = Path(donor_library["root_path"]) / row["rel_path"]
        if not path.is_file() or row.get("tech_state") not in HEALTHY_TECH_STATES:
            continue
        recorded = (row.get("sha256") or "").lower()
        if recorded and sha256_of(path) != recorded:
            continue
        return row
    return None


def _default_source_chain(config: PortableConfig, proxy_url: str | None,
                          paths=None) -> SourceChain:
    """默认装配：委托给来源注册中心（V2.3-T1）。

    ``scihub`` 是 L2 最后备选（ADR-0005）：默认不参与，只有用户显式确认后才会登记，
    且它永远不抓取——偏好顺序与本机能力都不等于授权。各内置源是否参与由
    ``config.disabled_sources`` 决定；``unpaywall`` / ``core`` / ``bhl`` 没有配邮箱
    或 Key 时自身就是 ``enabled=False``，不会产生请求。自定义源仅在被显式启用后
    才会加载（见 :mod:`litman.acquisition.source_registry`）。
    """
    from ..acquisition.source_registry import build_source_chain

    if paths is None:
        # 没有便携根时仍要能装配内置源（自定义源目录无从谈起）。
        return build_source_chain(None, config, proxy_url=proxy_url)
    return build_source_chain(paths, config, proxy_url=proxy_url)

def _mark_review(db, item_id, base, code, detail) -> dict:
    db.update_item_stage(item_id, "NEED_REVIEW", error_code=(code or "")[:64] or None)
    return {**base, "status": "review", "stage": "NEED_REVIEW",
            "error_code": code, "detail": detail or code}


def _mark_failed(db, item_id, base, code, detail) -> dict:
    db.update_item_stage(item_id, "FAILED", state="FAILED", error_code=(code or "")[:64] or None)
    return {**base, "status": "failed", "stage": "FAILED",
            "error_code": code, "detail": detail or code}
