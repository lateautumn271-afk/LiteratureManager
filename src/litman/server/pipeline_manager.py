"""Stage-1/2 pipeline orchestration for the desktop shell (V3.0-M2).

Three rules drive this module:

* **Discovery never touches the database.** ``/api/discover`` only turns an input
  (uploaded file, pasted text, or a local path) into ``BibRecord`` rows. Nothing
  is written to a library and ``.litman.lock`` is never taken.
* **Stage-2 holds the lock only while it runs.** A pipeline run genuinely needs
  the database for its whole duration (job rows, item states, file operations),
  so it opens ``Database`` in its own worker thread and closes it in ``finally``.
  The lock is gone the instant the run finishes, pauses or fails — that is what
  lets the embedded terminal call ``export`` / ``manual-import`` afterwards
  without ``E_DB_LOCKED``.
* **The worker thread never touches asyncio objects.** Progress is handed to the
  loop with ``call_soon_threadsafe`` and fanned out to ``/ws/pipeline``
  subscribers.

One run at a time: a second ``/api/pipeline/start`` while one is live returns
``409 E_PIPELINE_BUSY`` rather than queueing silently.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from litman.discovery.bib_record import BibRecord
from litman.acquisition.temp_workspace import TempWorkspace
from litman.acquisition.cnki_cdp import (
    CnkiEnrichManager,
    CnkiError,
    capture_cnki_tab,
)
from litman.portable import PortableConfig, PortableError, init_portable_root
from litman.pipeline.checkpoint import (
    PipelineCheckpointError,
    PipelineCheckpointStore,
)
from litman.pipeline.discovery_store import (
    DEFAULT_QUERY_LIMIT,
    MAX_QUERY_LIMIT,
    DiscoverySessionError,
    DiscoverySessionStore,
)

from . import db_access
from .http_utils import (
    BadJsonError,
    json_response as _json,
    read_json_dict,
    truthy as _truthy,
)
from .auth import AccessGuard
from .task_runner import TASKS

PIPELINE = web.AppKey("pipeline", object)

# ``app.py`` owns the AccessGuard; it is also stashed under this key so this
# module can check a websocket handshake without importing ``app`` (which would
# be a cycle).
GUARD_KEY = web.AppKey("guard", object)

#: 发现入口接受的扩展名。Wave 35A 补上中文题录的两个标准后缀：``.ris``
#: （RIS，知网/万方/维普都导出这个）与 ``.enw``（EndNote）。判定不靠后缀，
#: 靠内容（``classify_input``），后缀只决定"这个文件能不能进门"。
DISCOVER_SUFFIXES = (".pdf", ".txt", ".json", ".ris", ".enw")
DISCOVER_MAX_BYTES = 128 * 1024 * 1024
UPLOAD_CHUNK = 64 * 1024

IDLE = "IDLE"
RUNNING = "RUNNING"
STOPPING = "STOPPING"
DONE = "DONE"
PAUSED = "PAUSED"
ERROR = "ERROR"

TERMINAL_STATES = (DONE, PAUSED, ERROR)


class PipelineBusy(RuntimeError):
    """Raised when a second run is requested while one is still live."""

    code = "E_PIPELINE_BUSY"


class PipelineInputError(RuntimeError):
    """A bad request that must surface as a 400 with a stable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


async def _read_json(request: web.Request) -> dict:
    """请求体解析走 http_utils；错误类型仍是本模块的 ``PipelineInputError``。"""
    try:
        return await read_json_dict(request)
    except BadJsonError:
        raise PipelineInputError("E_BAD_JSON") from None


def _default_discover(input_path, *, paths, config, use_grobid, offline):
    from litman.pipeline.orchestrator import run_discovery

    return run_discovery(input_path, paths=paths, config=config,
                         use_grobid=use_grobid, offline=offline)


def _default_execute(db, paths, config, library_id, records, **kwargs):
    from litman.pipeline.orchestrator import execute_bib_records

    return execute_bib_records(db, paths, config, library_id, records, **kwargs)


def _default_lookup_doi(doi: str, *, config: PortableConfig | None = None) -> dict:
    """按 DOI 取权威书目：Crossref 优先、OpenAlex 兜底（与 Stage-1 同一条路）。"""
    from litman.pipeline.orchestrator import _metadata_from_registry

    proxy_url = getattr(config, "proxy_url", None) if config is not None else None
    return _metadata_from_registry(doi, proxy_url=proxy_url)


def _default_open_db(portable_root: Path):
    from litman.db import Database

    return Database(portable_root)


def _source_hits(database, job_id: int | None) -> dict:
    """Per-source successful attempt counts for one job (read-only, best effort)."""
    if job_id is None:
        return {}
    try:
        rows = database._conn.execute(
            "SELECT a.source AS source, COUNT(*) AS n FROM source_attempts a"
            " JOIN job_items i ON i.id = a.job_item_id"
            " WHERE i.job_id = ? AND a.error_type IS NULL"
            " GROUP BY a.source ORDER BY n DESC, a.source", (int(job_id),)).fetchall()
    except Exception:  # noqa: BLE001 - an older DB may lack the table
        return {}
    return {str(row["source"]): int(row["n"]) for row in rows}


def _unresolved_count(database, job_id: int | None) -> int | None:
    """Exact count of entries a Stage-3 browser run would still have to fetch."""
    if job_id is None:
        return None
    try:
        from litman.reporting.exporter import collect_unresolved

        return int(collect_unresolved(database, int(job_id))["unresolved_count"])
    except Exception:  # noqa: BLE001 - progress must not die on a reporting quirk
        return None


#: 单条 DOI 最多回传多少条尝试记录。够定位"谁都失败在哪一步"，又不至于把整个
#: 快照撑爆（一次镜像遍历最多也就十来条）。
MAX_ITEM_ATTEMPTS = 20


def _attempt_url(candidate_json) -> str:
    """从 ``source_attempts.candidate_json`` 里取脱敏 URL；坏 JSON 一律给空串。

    ``candidate_json`` 由 ``Database.record_source_attempt`` 在写入前脱敏过，但
    这里再脱一遍——旧库里的历史行不能假定干净。
    """
    try:
        payload = json.loads(candidate_json or "{}")
    except (TypeError, ValueError):
        return ""
    url = payload.get("url") if isinstance(payload, dict) else ""
    if not url:
        return ""
    from litman.acquisition.sources import sanitize_url

    return sanitize_url(str(url))


def _item_attempts(database, job_id: int | None) -> dict:
    """按 ``doi_key``（小写归一）聚合本作业每条 DOI 的脱敏尝试记录。

    返回 ``{doi_key: [{"source", "http_status", "error_type", "url"}, ...]}``，
    每条 DOI 最多 :data:`MAX_ITEM_ATTEMPTS` 条、按 ``id ASC``（跑的顺序）。
    只读、尽力而为：老库缺表或缺列时返回空字典，绝不让诊断信息把作业搞崩。
    """
    if job_id is None:
        return {}
    try:
        rows = database._conn.execute(
            "SELECT i.doi_key AS doi_key, a.source AS source,"
            " a.http_status AS http_status, a.error_type AS error_type,"
            " a.candidate_json AS candidate_json"
            " FROM source_attempts a JOIN job_items i ON i.id = a.job_item_id"
            " WHERE i.job_id = ? ORDER BY a.id ASC", (int(job_id),)).fetchall()
    except Exception:  # noqa: BLE001 - an older DB may lack the table
        return {}
    grouped: dict = {}
    for row in rows:
        key = str(row["doi_key"] or "").strip().casefold()
        if not key:
            continue
        bucket = grouped.setdefault(key, [])
        if len(bucket) >= MAX_ITEM_ATTEMPTS:
            continue
        bucket.append({
            "source": str(row["source"] or ""),
            "http_status": row["http_status"],
            "error_type": row["error_type"],
            "url": _attempt_url(row["candidate_json"]),
        })
    return grouped


def _attach_attempts(items, attempts_by_key) -> list:
    """把每条 DOI 的尝试记录挂到它对应的条目上（没有记录时给空列表）。"""
    grouped = attempts_by_key or {}
    rows = []
    for item in items or ():
        copy = dict(item)
        key = str(copy.get("doi") or copy.get("doi_key") or "").strip().casefold()
        copy["attempts"] = list(grouped.get(key) or ())
        rows.append(copy)
    return rows


def _failure_breakdown(items) -> dict:
    """按 ``error_code`` 聚合失败条目，如 ``{"FORBIDDEN": 4, "CAPTCHA_REQUIRED": 2}``。"""
    counts: dict = {}
    for item in items or ():
        code = str((item or {}).get("error_code") or "").strip()
        if not code:
            continue
        counts[code] = counts.get(code, 0) + 1
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


def _clean(value) -> Any:
    """Best-effort JSON-safe copy: the snapshot crosses threads and processes."""
    if isinstance(value, dict):
        return {str(key): _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


# --------------------------------------------------------------------------- #
# the manager
# --------------------------------------------------------------------------- #


class PipelineManager:
    """Owns the single in-flight Stage-2 run and its live progress snapshot."""

    def __init__(self, portable_root: Path | str, *, config: PortableConfig | None = None,
                 discover_fn=None, execute_fn=None, open_db_fn=None,
                 lookup_doi_fn=None) -> None:
        self.root = Path(portable_root).expanduser().resolve()
        self.config = config or PortableConfig()
        self._discover_fn = discover_fn or _default_discover
        self._execute_fn = execute_fn or _default_execute
        self._open_db_fn = open_db_fn or _default_open_db
        self._lookup_doi_fn = lookup_doi_fn or (
            lambda doi: _default_lookup_doi(doi, config=self.config))

        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[asyncio.Queue] = set()

        self._state = IDLE
        self._job_id: int | None = None
        self._library_id: str | None = None
        self._allow_network = True
        self._progress: dict = {"index": 0, "total": 0, "doi": "", "stage": "", "percent": 0}
        self._counts: dict = {}
        self._items: list = []
        self._source_hits: dict = {}
        self._warnings: list = []
        self._pending_plans: list = []
        self._unresolved: int | None = None
        self._error: dict | None = None
        self._started_at: str | None = None
        self._finished_at: str | None = None
        # Wave 38A：跨重启断点。``_records`` 留着整批记录的字典形态，进度回调
        # 拿它算"还剩哪些"；``_resume_base`` / ``_total_override`` 是续跑时的偏移，
        # 让进度条接在"已完成 437 / 共 1600"上，而不是从 0 重数。
        self._checkpoint_store = PipelineCheckpointStore(self.root)
        self._records: list = []
        self._resume_base = 0
        self._total_override = 0
        self._pause_reason = ""
        self._ck_last_save = 0.0

    # -- discovery (no DB, no lock) ---------------------------------------

    def discover(self, input_path: Path | str, *, use_grobid: bool = True,
                 offline: bool = False):
        paths = init_portable_root(self.root)
        return self._discover_fn(input_path, paths=paths, config=self.config,
                                 use_grobid=bool(use_grobid),
                                 offline=bool(offline))

    # -- single-DOI lookup (no DB, no lock) --------------------------------

    def lookup_doi(self, doi: str) -> dict:
        """给一条人工核实用：只查注册接口，绝不写库、绝不下载。

        返回值只保留前端实际要显示的切片；``found`` 完全由"注册接口给没给标题
        或作者"决定，绝不编造任何字段（ADR-0002）。
        """
        metadata = self._lookup_doi_fn(doi) or {}
        if not isinstance(metadata, dict):
            metadata = {}
        title = str(metadata.get("title") or "").strip()
        authors = [str(name).strip() for name in (metadata.get("authors") or [])
                   if str(name).strip()]
        year = metadata.get("year")
        found = bool(title or authors)
        return {
            "ok": True,
            "doi": doi,
            "found": found,
            "metadata": {
                "title": title,
                "first_author_family": str(
                    metadata.get("first_author_family") or "").strip(),
                "authors": authors,
                "year": year if isinstance(year, int) else None,
                "journal": str(metadata.get("journal") or "").strip(),
                "volume": str(metadata.get("volume") or "").strip(),
                "pages": str(metadata.get("pages") or "").strip(),
                "kind": str(metadata.get("kind") or "").strip(),
            },
        }

    # -- lifecycle ---------------------------------------------------------

    @property
    def state(self) -> str:
        return self._state

    def is_running(self) -> bool:
        with self._state_lock:
            return self._state in (RUNNING, STOPPING)

    def start(self, library_id: str, records: list, *, allow_network: bool = True,
              loop: asyncio.AbstractEventLoop | None = None,
              checkpoint: dict | None = None) -> dict:
        with self._state_lock:
            if self._state in (RUNNING, STOPPING) or (
                    self._thread is not None and self._thread.is_alive()):
                raise PipelineBusy()
            # V3.1 Wave 9: an adoption scan holds the same portable lock. Refuse
            # here, before the thread starts, so the two never race for it — and
            # the caller gets an accurate code instead of a mid-run E_DB_LOCKED.
            if db_access.adopt_busy():
                raise PipelineBusy()
            self._state = RUNNING
            self._stop.clear()
            self._job_id = None
            self._library_id = library_id
            self._allow_network = bool(allow_network)
            # 续跑时把偏移接上：``completed`` 是上次已经跑掉的条数，``total`` 是
            # 整批的原始条数。进度条因此是连续的，而不是"从 0 跑到 437"。
            self._resume_base = int((checkpoint or {}).get("completed") or 0)
            self._total_override = int((checkpoint or {}).get("total") or 0)
            total = self._total_override or len(records)
            self._progress = {"index": self._resume_base, "total": total, "doi": "",
                              "stage": "QUEUED",
                              "percent": int(round(100.0 * self._resume_base / total))
                              if total else 0}
            self._counts = {}
            self._items = []
            self._source_hits = {}
            self._warnings = []
            self._pending_plans = []
            self._unresolved = None
            self._error = None
            self._pause_reason = ""
            self._started_at = _now()
            self._finished_at = None
            self._records = [dict(record) if isinstance(record, dict) else record.to_dict()
                             for record in records]
            self._loop = loop or asyncio.get_event_loop()
            # 先落一份"刚开始"的断点：进程如果在第一条之前就被杀掉，重启后仍然
            # 知道"有一批 1600 条一条都没跑"，而不是彻底失忆。
            self._write_checkpoint(state=RUNNING, completed=self._resume_base)
            self._thread = threading.Thread(
                target=self._run, args=(library_id, list(records), bool(allow_network)),
                name="lm-pipeline", daemon=True)
            self._thread.start()
        return self.snapshot()

    def request_stop(self) -> bool:
        with self._state_lock:
            if self._state != RUNNING:
                return False
            self._state = STOPPING
        self._stop.set()
        return True

    def shutdown(self, timeout: float = 3.0) -> None:
        """Best-effort stop for app teardown; never blocks longer than ``timeout``."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    # -- checkpoint（跨重启断点）------------------------------------------

    def checkpoint_summary(self) -> dict | None:
        """服务重启后也能读到的断点摘要（不含待跑记录本体）。"""
        return self._checkpoint_store.summary()

    def clear_checkpoint(self) -> bool:
        """放弃断点：删文件。**不做任何"顺手删记录"的动作**，记录仍在 SQLite 里。"""
        return self._checkpoint_store.clear()

    def resume_from_checkpoint(self, *, loop: asyncio.AbstractEventLoop | None = None) -> dict:
        """从断点把剩下的记录接着跑 Stage-2。

        三件事按顺序做：读断点 → 重建 ``BibRecord`` → 用原库、原偏移启动。
        任何一步不成立都抛一个带稳定码的 :class:`PipelineInputError` 由路由翻译。
        """
        data = self._checkpoint_store.load()
        if data is None:
            raise PipelineInputError("E_NO_CHECKPOINT", "没有可续跑的断点")
        if self.is_running():
            raise PipelineBusy()
        records = []
        for entry in data.get("remaining") or []:
            try:
                records.append(BibRecord.from_dict(entry))
            except (TypeError, ValueError):
                continue
        if not records:
            self._checkpoint_store.clear()
            raise PipelineInputError("E_CHECKPOINT_EMPTY", "断点里没有待跑条目")
        library_id = str(data.get("library") or "")
        try:
            with db_access.short_db(self.root) as database:
                if database.get_library(library_id) is None:
                    raise PipelineInputError("E_LIBRARY_MISSING", library_id)
        except db_access.DatabaseError as exc:
            raise PipelineInputError(exc.code, exc.detail) from None
        snapshot = self.start(library_id, records, allow_network=True,
                              loop=loop, checkpoint=data)
        return {"ok": True, "resumed": len(records),
                "completed_before": int(data.get("completed") or 0),
                "total": int(data.get("total") or len(records)),
                "library_id": library_id, "snapshot": snapshot}

    def _checkpoint_payload(self, *, state: str, completed: int) -> dict:
        """拼一份断点。调用方持有 ``_state_lock``，这里只读字段、不再加锁。

        ``completed`` 是**整批**的已完成数（含续跑前那一截），而 ``self._records``
        只保存"这一轮待跑的记录"。两者相差一个 ``_resume_base``：不减去它，续跑后
        写出来的断点会少算好几条（第二批跑完一条就被当成跑完两条）。
        """
        total = self._total_override or len(self._records)
        completed = max(0, min(int(completed or 0), total))
        local = max(0, completed - max(0, int(self._resume_base or 0)))
        remaining = list(self._records[local:]) if self._records else []
        return {
            "job_id": self._job_id,
            "library": str(self._library_id or ""),
            "total": total,
            "completed": completed,
            "remaining": remaining,
            "remaining_count": len(remaining),
            "state": state,
            "reason": self._pause_reason,
            "started_at": self._started_at,
        }

    def _write_checkpoint(self, *, state: str, completed: int) -> None:
        """落断点；写成败都不影响作业本身（断点是增强，不是前置条件）。"""
        try:
            self._checkpoint_store.save(self._checkpoint_payload(
                state=state, completed=completed))
            self._ck_last_save = time.monotonic()
        except (PipelineCheckpointError, OSError, ValueError):
            pass

    def _maybe_write_checkpoint(self, completed: int, *, force: bool = False) -> None:
        """节流：每 10 条或每 2 秒一次，收尾/暂停时强制写。"""
        now = time.monotonic()
        if not force and (completed % 10) and (now - self._ck_last_save) < 2.0:
            return
        self._write_checkpoint(state=RUNNING, completed=completed)

    # -- worker ------------------------------------------------------------

    def _run(self, library_id: str, records: list, allow_network: bool) -> None:
        result = None
        failure = None
        source_hits: dict = {}
        item_attempts: dict = {}
        unresolved = None
        database = None
        try:
            database = self._open_database()
            db_access.set_stage2_busy(True)
            try:
                result = self._execute_fn(
                    database, init_portable_root(self.root), self.config, library_id,
                    records, allow_network=allow_network,
                    should_stop=self._stop.is_set, on_progress=self._on_progress)
                job_id = getattr(result, "job_id", None)
                source_hits = _source_hits(database, job_id)
                item_attempts = _item_attempts(database, job_id)
                unresolved = _unresolved_count(database, job_id)
            finally:
                database.close()
                database = None
                db_access.set_stage2_busy(False)
        except BaseException as exc:  # noqa: BLE001 - a dead run must still report
            failure = {"code": getattr(exc, "code", type(exc).__name__),
                       "detail": str(exc)}
        finally:
            if database is not None:  # pragma: no cover - defensive
                try:
                    database.close()
                except Exception:  # noqa: BLE001
                    pass
                db_access.set_stage2_busy(False)
            self._settle(result, failure, source_hits, unresolved, item_attempts)

    def _open_database(self):
        """Open the DB, tolerating a *brief* UI request that got there first.

        A read-only request holds the lock for microseconds; losing the race to it
        must not kill a batch, so retry for up to ~2s. A real Stage-2 peer keeps
        the lock far longer than that and still fails fast.
        """
        from litman.db import DatabaseError

        deadline = time.monotonic() + 2.0
        while True:
            try:
                return self._open_db_fn(self.root)
            except DatabaseError as exc:
                if exc.code != "E_DB_LOCKED" or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def _settle(self, result, failure, source_hits: dict, unresolved: int | None,
                item_attempts: dict | None = None) -> None:
        with self._state_lock:
            if failure is not None:
                self._state = ERROR
                self._error = failure
                self._pause_reason = str(failure.get("code") or "") or "E_PIPELINE_FAILED"
                # **明细与统计一律保留。** 旧行为在异常路径上让 ``items`` 停在空列表
                # （它只在 ``_settle`` 成功分支里被赋值），界面上就成了"无条目"——
                # 一批 1600 条跑到 1200 条崩了，用户看到的是"什么都没发生"。
                # 现在进度回调早就把每条结果追加进来了，这里一个字段都不清空。
                if not self._counts:
                    self._counts = {"total": len(self._items),
                                    "remaining": max(0, len(self._records) - len(self._items))}
            else:
                stage = str(getattr(result, "stage", "") or "").upper()
                self._state = PAUSED if stage == "PAUSED" else DONE
                self._pause_reason = str(getattr(result, "pause_reason", "") or "")
                counts = dict(getattr(result, "counts", {}) or {})
                self._counts = counts
                # 每条条目都带一份自己的脱敏尝试记录：前端据此回答"为什么这条失败"，
                # 而不是只看到一个 FORBIDDEN。没有记录时是空列表，形状恒定。
                self._items = _attach_attempts(
                    [dict(item) for item in getattr(result, "items", []) or []],
                    item_attempts)
                self._warnings = list(getattr(result, "warnings", []) or [])
                self._pending_plans = list(
                    getattr(result, "pending_approval_plans", []) or [])
                self._job_id = getattr(result, "job_id", None)
                # 续跑时这条 run 的 counts 只统计"这一轮"，进度条要接在原偏移上：
                # 否则一批 1600 条跑到 437 条暂停、续跑又跑了 100 条，界面会显示
                # "100/1163"——看起来像退回了起点。
                run_total = int(counts.get("total") or len(self._items))
                overall_total = self._total_override or (self._resume_base + run_total)
                done = self._resume_base + len(self._items)
                if overall_total:
                    done = min(done, overall_total)
                self._progress = {"index": done, "total": overall_total, "doi": "",
                                  "stage": "PAUSED" if self._state == PAUSED else "COMPLETED",
                                  "percent": 100 if self._state == DONE and overall_total else
                                  (int(round(100.0 * done / overall_total))
                                   if overall_total else 0)}
                self._source_hits = dict(source_hits or {})
                self._unresolved = unresolved
            self._finished_at = _now()
            # 断点收尾：跑完就删（下次不该再"续跑"一次已经完成的批次），
            # 暂停/出错则落成当时的状态与剩余游标，重启后照样能接上。
            self._finalize_checkpoint()
            snapshot = self._snapshot_locked()

        if failure is not None:
            self._mark_db_job_failed()

        event_type = {"DONE": "done", "PAUSED": "done", "ERROR": "error"}.get(
            self._state, "done")
        self._emit({"type": event_type, "snapshot": snapshot})
        self._emit_final()

    def _finalize_checkpoint(self) -> None:
        """收尾时的断点动作（调用方持有 ``_state_lock``）。"""
        completed = int(self._progress.get("index") or 0)
        if self._state == DONE and not int(self._counts.get("remaining") or 0):
            try:
                self._checkpoint_store.clear()
                return
            except OSError:  # pragma: no cover - 删不掉就退化成"留着旧断点"
                pass
        self._write_checkpoint(state=self._state, completed=completed)

    def _mark_db_job_failed(self) -> None:
        """兜底：工作线程把异常抛穿时，别让库里留一条永远 RUNNING 的作业。

        正常路径由 ``execute_bib_records`` 自己在 ``finally`` 之后收尾（含
        ``TEMP_BUDGET_EXCEEDED`` 收成 PAUSED）；这里只处理"根本没走到收尾"的那种。
        """
        library_id = self._library_id
        if not library_id:
            return
        code = str((self._error or {}).get("code") or "E_PIPELINE_FAILED")
        try:
            with db_access.short_db(self.root) as database:
                row = database._conn.execute(
                    "SELECT id FROM jobs WHERE library_id = ? AND state = 'RUNNING'"
                    " ORDER BY id DESC LIMIT 1", (library_id,)).fetchone()
                if row is None:
                    return
                database.update_job_state(int(row["id"]), "FAILED", stage="FAILED",
                                          recovery_point=code)
                if self._job_id is None:
                    self._job_id = int(row["id"])
        except Exception:  # noqa: BLE001 - 兜底失败不影响已经发出的快照
            return

    def _on_progress(self, event) -> None:
        """Called from the worker thread on every item; never raises."""
        if not isinstance(event, dict):
            return
        with self._state_lock:
            base = self._resume_base
            total = self._total_override or int(event.get("total") or 0)
            index = min(total, base + int(event.get("index") or 0)) if total else \
                base + int(event.get("index") or 0)
            self._counts = dict(event.get("counts") or {})
            self._progress = {
                "index": index,
                "total": total,
                "doi": str(event.get("doi") or ""),
                "stage": str(event.get("stage") or ""),
                "percent": int(round(100.0 * index / total)) if total else 0,
            }
            # 增量明细：工作线程每条跑完就带一份结果进来，界面可以边跑边追加。
            item = event.get("item")
            if isinstance(item, dict):
                self._items.append(dict(item))
            self._maybe_write_checkpoint(index)
            payload = {"type": "progress", "progress": dict(self._progress),
                       "counts": dict(self._counts),
                       "detail": str(event.get("detail") or ""),
                       "state": self._state, "job_id": self._job_id}
            if isinstance(item, dict):
                payload["item"] = dict(item)
        self._emit(payload)

    # -- snapshot / subscribers -------------------------------------------

    def _snapshot_locked(self) -> dict:
        return {
            "ok": True,
            "state": self._state,
            "job_id": self._job_id,
            "library_id": self._library_id,
            "allow_network": self._allow_network,
            "progress": dict(self._progress),
            "counts": dict(self._counts),
            "source_hits": dict(self._source_hits),
            "items": [dict(item) for item in self._items],
            # 纯增量字段：失败按 error_code 聚合，前端一眼看到"4 条 403、2 条验证码"。
            "failure_breakdown": _failure_breakdown(self._items),
            "unresolved_count": self._unresolved,
            "pending_approval_plans": [dict(plan) for plan in self._pending_plans],
            "warnings": list(self._warnings),
            # PAUSED 的原因（Wave 38A）：``E_TEMP_BUDGET`` 表示"临时空间不足"，
            # 界面据此显示"释放空间后可从断点继续"，而不是一条吓人的错误。
            "pause_reason": self._pause_reason,
            "error": dict(self._error) if self._error else None,
            "started_at": self._started_at,
            "finished_at": self._finished_at,
        }

    def snapshot(self) -> dict:
        with self._state_lock:
            return _clean(self._snapshot_locked())

    def subscribe(self) -> tuple[dict, asyncio.Queue]:
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        with self._state_lock:
            self._subscribers.add(queue)
            snapshot = _clean(self._snapshot_locked())
        return snapshot, queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._state_lock:
            self._subscribers.discard(queue)

    def _emit(self, event: dict) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._broadcast, event)
        except RuntimeError:  # pragma: no cover - loop died mid-run
            pass

    def _broadcast(self, event: dict) -> None:
        with self._state_lock:
            queues = list(self._subscribers)
        for queue in queues:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    def _emit_final(self) -> None:
        """Close every live socket; a finished run has nothing else to say."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._broadcast_final)
        except RuntimeError:  # pragma: no cover
            pass

    def _broadcast_final(self) -> None:
        with self._state_lock:
            queues = list(self._subscribers)
        for queue in queues:
            # The sentinel must arrive *after* the final event. Draining the queue
            # would silently swallow that event, so only make room when it is full.
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:  # pragma: no cover - race with the pump
                    pass
                try:
                    queue.put_nowait(None)
                except asyncio.QueueFull:  # pragma: no cover
                    pass


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# --------------------------------------------------------------------------- #
# /api/discover input handling
# --------------------------------------------------------------------------- #


def _upload_dir(root: Path) -> Path:
    directory = root / "temp" / "ui_discover"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _drop(path: Path | None, root: Path) -> None:
    """Delete one staged upload and prune the (now possibly empty) staging dir."""
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass
    try:
        (root / "temp" / "ui_discover").rmdir()
    except OSError:
        pass


def _options(payload: dict) -> dict:
    return {
        "use_grobid": bool(payload.get("use_grobid", True)),
        "offline": bool(payload.get("offline", False)),
    }


async def _receive_upload(request: web.Request, root: Path) -> tuple[Path, str, dict]:
    """Stream one multipart file to ``<root>/temp/ui_discover/`` (size-capped)."""
    directory = _upload_dir(root)
    options = {"use_grobid": True, "offline": False}
    staged: Path | None = None
    source_name = ""
    try:
        reader = await request.multipart()
        async for field in reader:
            if field.name == "file":
                filename = Path(field.filename or "").name
                suffix = Path(filename).suffix.lower()
                if suffix not in DISCOVER_SUFFIXES:
                    raise PipelineInputError(
                        "E_DISCOVER_TYPE", "只接受 %s" % ", ".join(DISCOVER_SUFFIXES))
                staged = directory / ("%s%s" % (uuid.uuid4().hex[:12], suffix))
                written = 0
                with staged.open("wb") as stream:
                    while True:
                        chunk = await field.read_chunk(UPLOAD_CHUNK)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > DISCOVER_MAX_BYTES:
                            raise PipelineInputError("E_DISCOVER_TOO_LARGE")
                        stream.write(chunk)
                source_name = filename
            elif field.name in ("use_grobid", "offline"):
                raw = (await field.text()).strip().casefold()
                options[field.name] = raw in ("1", "true", "yes", "on")
            elif field.name == "file_path":
                # A path supplied alongside a file is ignored on purpose: the
                # uploaded bytes are the input the user just chose.
                await field.read()
        if staged is None:
            raise PipelineInputError("E_DISCOVER_NO_FILE")
    except BaseException:
        _drop(staged, root)
        raise
    return staged, source_name or staged.name, options


def _clean_path_input(raw) -> str:
    """Normalise what the shell hands us: "Copy as path" adds quotes, drag-drop
    adds trailing spaces, and neither is part of the filename."""
    text = str(raw or "").replace("\u200b", "").replace("\ufeff", "").strip()
    for _ in range(3):
        if len(text) >= 2 and text[0] == text[-1] and text[0] in ("\"", "'"):
            text = text[1:-1].strip()
        else:
            break
    if text.casefold().startswith("file://"):
        from urllib.parse import unquote, urlparse

        parsed = urlparse(text)
        text = unquote(parsed.path or "")
        if len(text) > 2 and text[0] == "/" and text[2] == ":":
            text = text[1:]
    return text.strip()


async def _receive_uploads(request: web.Request,
                           root: Path) -> tuple[list[tuple[Path, str]], dict]:
    """Stream **every** ``file`` field of one multipart body into the staging dir.

    Same per-file cap and suffix gate as the single-file endpoint, plus the batch
    count cap. On any failure every file staged so far is dropped: a half-received
    batch must not leave orphan blobs behind.
    """
    from litman.pipeline.orchestrator import MAX_BATCH_FILES, batch_too_many_message

    directory = _upload_dir(root)
    options = {"use_grobid": True, "offline": False}
    staged: list[tuple[Path, str]] = []
    try:
        reader = await request.multipart()
        async for field in reader:
            if field.name == "file":
                if len(staged) >= MAX_BATCH_FILES:
                    raise PipelineInputError(
                        "E_BATCH_TOO_MANY",
                        batch_too_many_message(len(staged) + 1, MAX_BATCH_FILES))
                filename = Path(field.filename or "").name
                suffix = Path(filename).suffix.lower()
                if suffix not in DISCOVER_SUFFIXES:
                    raise PipelineInputError(
                        "E_DISCOVER_TYPE", "只接受 %s" % ", ".join(DISCOVER_SUFFIXES))
                target = directory / ("%s%s" % (uuid.uuid4().hex[:12], suffix))
                written = 0
                with target.open("wb") as stream:
                    while True:
                        chunk = await field.read_chunk(UPLOAD_CHUNK)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > DISCOVER_MAX_BYTES:
                            raise PipelineInputError("E_DISCOVER_TOO_LARGE", filename)
                        stream.write(chunk)
                staged.append((target, filename or target.name))
            elif field.name in options:
                raw = (await field.text()).strip().casefold()
                options[field.name] = raw in ("1", "true", "yes", "on")
            else:
                # Anything else (notably ``file_path``) is deliberately ignored:
                # uploaded bytes are what the user just picked.
                await field.read()
        if not staged:
            raise PipelineInputError("E_DISCOVER_NO_FILE")
    except BaseException:
        for path, _name in staged:
            _drop(path, root)
        raise
    return staged, options


def _checked_local_file(raw: str) -> tuple[Path, str]:
    """One user-typed local path → (file, display name); never modified or copied.

    Deliberately no suffix check: a path the user typed is read and classified by
    *content* (a ``.txt`` full of DOIs is a DOI list), which is what the legacy
    single-file endpoint has always done. Folder scans do filter by suffix.
    """
    candidate = Path(raw).expanduser()
    try:
        candidate = candidate.resolve()
    except (OSError, ValueError):
        raise PipelineInputError("E_DISCOVER_PATH", raw) from None
    if not candidate.is_file():
        raise PipelineInputError("E_DISCOVER_PATH", raw)
    try:
        if candidate.stat().st_size > DISCOVER_MAX_BYTES:
            raise PipelineInputError("E_DISCOVER_TOO_LARGE", raw)
    except OSError:
        raise PipelineInputError("E_DISCOVER_PATH", raw) from None
    return candidate, candidate.name


def _prepare_batch_input(payload: dict,
                         root: Path) -> tuple[list[tuple[Path, str]], dict, bool]:
    """JSON body → ``([(文件, 展示名)], options, disposable)``.

    Four shapes, in priority order: pasted text, folder scan, explicit path list,
    and a ``file_path`` that may itself contain several newline-separated paths
    (what the desktop shell's drag-and-drop produces).
    """
    from litman.pipeline.orchestrator import (
        MAX_BATCH_FILES, batch_too_many_message, collect_batch_files,
    )

    options = {
        "use_grobid": bool(payload.get("use_grobid", True)),
        "offline": bool(payload.get("offline", False)),
    }

    text = payload.get("text")
    if isinstance(text, str) and text.strip():
        staged = _upload_dir(root) / ("%s.txt" % uuid.uuid4().hex[:12])
        staged.write_text(text, encoding="utf-8", newline="\n")
        return [(staged, "粘贴文本")], options, True

    folder = _clean_path_input(payload.get("folder_path"))
    if folder:
        found = collect_batch_files(folder, recursive=bool(payload.get("recursive", False)))
        return [(path, path.name) for path in found], options, False

    raw_list = payload.get("file_paths")
    if isinstance(raw_list, (list, tuple)) and raw_list:
        cleaned = [_clean_path_input(item) for item in raw_list]
        cleaned = [item for item in cleaned if item]
        if not cleaned:
            raise PipelineInputError("E_DISCOVER_NO_INPUT")
        if len(cleaned) > MAX_BATCH_FILES:
            raise PipelineInputError(
                "E_BATCH_TOO_MANY",
                batch_too_many_message(len(cleaned), MAX_BATCH_FILES))
        return [_checked_local_file(item) for item in cleaned], options, False

    raw_path = payload.get("file_path")
    if isinstance(raw_path, str) and raw_path.strip():
        lines = [_clean_path_input(line) for line in raw_path.splitlines()]
        lines = [line for line in lines if line]
        if len(lines) > MAX_BATCH_FILES:
            raise PipelineInputError(
                "E_BATCH_TOO_MANY", batch_too_many_message(len(lines), MAX_BATCH_FILES))
        return [_checked_local_file(item) for item in lines], options, False

    raise PipelineInputError("E_DISCOVER_NO_INPUT")


def _prepare_json_input(payload: dict, root: Path) -> tuple[Path, str, dict, bool]:
    """Materialise pasted text (disposable) or validate an existing local path."""
    options = _options(payload)
    text = payload.get("text")
    if isinstance(text, str) and text.strip():
        staged = _upload_dir(root) / ("%s.txt" % uuid.uuid4().hex[:12])
        staged.write_text(text, encoding="utf-8", newline="\n")
        return staged, "粘贴文本", options, True

    raw_path = _clean_path_input(payload.get("file_path"))
    if not raw_path:
        raise PipelineInputError("E_DISCOVER_NO_INPUT")
    candidate = Path(raw_path).expanduser()
    try:
        candidate = candidate.resolve()
    except (OSError, ValueError):
        raise PipelineInputError("E_DISCOVER_PATH", raw_path) from None
    if not candidate.is_file():
        raise PipelineInputError("E_DISCOVER_PATH", raw_path)
    try:
        if candidate.stat().st_size > DISCOVER_MAX_BYTES:
            raise PipelineInputError("E_DISCOVER_TOO_LARGE")
    except OSError:
        raise PipelineInputError("E_DISCOVER_PATH", raw_path) from None
    return candidate, candidate.name, options, False


def _discover_payload(result, source_name: str) -> dict:
    records = [record.to_dict() for record in getattr(result, "records", []) or []]
    return {
        "ok": True,
        "input_kind": str(getattr(result, "input_kind", "")),
        "source_name": source_name,
        "records": records,
        "counts": {
            "total": len(records),
            "confirmed": len(getattr(result, "confirmed", []) or []),
            "review": len(getattr(result, "review", []) or []),
            "not_found": len(getattr(result, "not_found", []) or []),
        },
        "tier_counts": dict(getattr(result, "tier_counts", {}) or {}),
        "grobid_used": bool(getattr(result, "grobid_used", False)),
        "llm_summary": dict(getattr(result, "llm_summary", {}) or {}),
        "warnings": list(getattr(result, "warnings", []) or []),
    }


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #


async def _discover(request: web.Request) -> web.Response:
    manager: PipelineManager = request.app[PIPELINE]
    ctype = (request.headers.get("Content-Type") or "").casefold()
    staged: Path | None = None
    disposable = False
    try:
        if ctype.startswith("multipart/"):
            staged, source_name, options = await _receive_upload(request, manager.root)
            disposable = True
        else:
            payload = await _read_json(request)
            staged, source_name, options, disposable = _prepare_json_input(
                payload, manager.root)
        try:
            result = await asyncio.to_thread(manager.discover, staged, **options)
        except PortableError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
        except Exception as exc:  # noqa: BLE001 -面向前端只给稳定码
            return _json({"ok": False, "error": "E_DISCOVER_FAILED",
                          "detail": "%s: %s" % (type(exc).__name__, exc)}, 500)
        return _json(_discover_payload(result, source_name))
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    finally:
        if staged is not None and (disposable or staged.is_relative_to(
                manager.root / "temp" / "ui_discover")):
            _drop(staged, manager.root)


def _session_store(manager: PipelineManager) -> DiscoverySessionStore:
    """会话库门面。它只是"便携根 + 路径"，没有常驻连接，所以缓存一个就够。"""
    store = getattr(manager, "session_store", None)
    if not isinstance(store, DiscoverySessionStore):
        store = DiscoverySessionStore(manager.root)
        try:
            manager.session_store = store
        except AttributeError:  # pragma: no cover - 被注入的假 manager
            pass
    return store


def _inline_records(payload: dict) -> dict:
    """超过 ``INLINE_RECORDS_LIMIT`` 就把内联记录截断，全量行走会话分页接口。

    任务 result 会经 SSE 一路推到浏览器：1600 条记录约 2 MiB，塞进去等于让
    "进度"这个通道背着结果跑。所以大结果只留前 N 条做"立即预览"，``total_records``
    与 ``records`` 的差异就是"还有多少条要去 /rows 翻"。
    """
    from litman.pipeline.orchestrator import INLINE_RECORDS_LIMIT

    if not isinstance(payload, dict):
        return payload
    records = payload.get("records")
    if not isinstance(records, list):
        return payload
    total = len(records)
    payload["total_records"] = total
    limit = max(0, int(INLINE_RECORDS_LIMIT))
    if total > limit:
        payload["records"] = records[:limit]
        payload["records_truncated"] = True
    else:
        payload["records_truncated"] = False
    return payload


async def _discover_start(request: web.Request) -> web.Response:
    """``POST /api/discover/start`` — batch discovery as a background task (Wave 23).

    Returns 202 immediately: 2000 PDFs take hours, and the browser must be able
    to show a progress bar (and a pause button) instead of a spinner on a request
    that will outlive the gateway timeout.

    Everything the user picked is resolved to a concrete ``[(path, name)]`` list
    here — before the task starts — so a bad path is still a clean 400 rather
    than a task that fails ten seconds later.

    **V4.0 Wave 33A**：每次批量发现都先建一个持久化会话（``sessions.sqlite3``），
    任务每完成一个文件就落一次盘。这让 202 的响应体同时带上 ``session_id``：
    前端可以立刻按会话分页读行，也可以在中断后按会话续跑。上传的临时文件跑完
    就删，所以那类会话标 ``resumable=False``——承诺不了的续跑不如明说做不到。
    """
    from litman.pipeline.orchestrator import MAX_BATCH_FILES, run_discovery_batch

    manager: PipelineManager = request.app[PIPELINE]
    runner = request.app[TASKS]
    ctype = (request.headers.get("Content-Type") or "").casefold()
    entries: list[tuple[Path, str]] = []
    disposable: list[Path] = []
    options: dict = {"use_grobid": True, "offline": False}
    try:
        if ctype.startswith("multipart/"):
            entries, options = await _receive_uploads(request, manager.root)
            disposable = [path for path, _name in entries]
        else:
            payload = await _read_json(request)
            entries, options, temporary = _prepare_batch_input(payload, manager.root)
            if temporary:
                disposable = [path for path, _name in entries]
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    except PortableError as exc:  # collect_batch_files: empty / too many / missing
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)

    paths = init_portable_root(manager.root)
    config = manager.config
    store = _session_store(manager)
    session_id = store.create_session(
        entries, input_kind="batch", resumable=not disposable, options=options)

    def worker(emit, cancel, wait_if_paused):
        # ``finally`` is the whole point: a cancelled or failed batch must not
        # leave the uploaded copies in ``temp/ui_discover`` for the next run to
        # trip over.
        try:
            payload = run_discovery_batch(
                entries, paths=paths, config=config,
                use_grobid=bool(options.get("use_grobid", True)),
                offline=bool(options.get("offline", False)),
                on_progress=emit, cancel_event=cancel, wait_if_paused=wait_if_paused,
                session_store=store, session_id=session_id)
            return _inline_records(payload)
        except BaseException as exc:  # noqa: BLE001 - 会话不能永远停在 running
            try:
                store.finalize_session(
                    session_id, status="failed",
                    warnings=["批量发现中断：%s" % exc])
            except Exception:  # noqa: BLE001 - 已经在异常路径上，别再抛
                pass
            raise
        finally:
            for path in disposable:
                _drop(path, manager.root)

    try:
        snapshot = runner.start("discover", worker, pausable=True, cancellable=True,
                                total=min(len(entries), MAX_BATCH_FILES),
                                message="discover")
    except Exception:  # pragma: no cover - the runner itself never raises today
        for path in disposable:
            _drop(path, manager.root)
        try:
            store.finalize_session(session_id, status="failed",
                                   warnings=["任务未能启动"])
        except Exception:  # noqa: BLE001
            pass
        raise
    # 会话号也挂进任务 meta：任务中心的每一行都能一眼认出"这是哪次会话"。
    task = runner.update(snapshot["task_id"], meta={"session_id": session_id}) or snapshot
    return _json({"ok": True, "task_id": snapshot["task_id"],
                  "session_id": session_id, "task": task}, 202)


# --------------------------------------------------------------------------- #
# /api/discover/sessions —— 持久化发现会话（V4.0 Wave 33A）
# --------------------------------------------------------------------------- #


def _clamp_int(raw, default: int, *, low: int, high: int) -> int:
    """查询参数 → 夹到合法区间的整数；坏值一律退回默认，不报 400。

    分页参数是"刷列表"路径上的东西：一个手抖写坏的 ``limit=abc`` 不该让整页
    数据变成错误码，退回默认值反而是用户想要的。
    """
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _session_missing(session_id: str) -> web.Response:
    return _json({"ok": False, "error": "E_SESSION_NOT_FOUND",
                  "detail": session_id}, 404)


async def _sessions_list(request: web.Request) -> web.Response:
    """``GET /api/discover/sessions`` —— 最近多少次批量发现。"""
    store = _session_store(request.app[PIPELINE])
    limit = _clamp_int(request.query.get("limit"), 20, low=1, high=200)
    sessions = await asyncio.to_thread(store.list_sessions, limit)
    return _json({"ok": True, "count": len(sessions), "sessions": sessions})


async def _sessions_latest(request: web.Request) -> web.Response:
    """``GET /api/discover/sessions/latest`` —— 页面重开时"上次那批还在不在"。"""
    store = _session_store(request.app[PIPELINE])
    session = await asyncio.to_thread(store.get_latest_session)
    return _json({"ok": True, "found": session is not None, "session": session})


async def _session_detail(request: web.Request) -> web.Response:
    session_id = str(request.match_info.get("session_id") or "").strip()
    store = _session_store(request.app[PIPELINE])
    session = await asyncio.to_thread(store.get_session, session_id)
    if session is None:
        return _session_missing(session_id)
    return _json({"ok": True, "session": session})


async def _session_rows(request: web.Request) -> web.Response:
    """``GET /api/discover/sessions/{id}/rows`` —— 服务端筛选 + 搜索 + 分页。

    这是大结果的分发口：任务 result 里只内联前 ``INLINE_RECORDS_LIMIT`` 条，
    剩下的（以及筛选后的任意视图）都从这里按需取。
    """
    session_id = str(request.match_info.get("session_id") or "").strip()
    store = _session_store(request.app[PIPELINE])
    session = await asyncio.to_thread(store.get_session, session_id)
    if session is None:
        return _session_missing(session_id)
    query = request.query
    page = await asyncio.to_thread(
        store.query_rows, session_id,
        status=str(query.get("status") or ""),
        tier=str(query.get("tier") or ""),
        source=str(query.get("source") or ""),
        q=str(query.get("q") or ""),
        adjudication=str(query.get("adjudication") or ""),
        only_with_doi=_truthy(query.get("only_with_doi")),
        # Wave 35A：``only_queueable=1`` 只返回"能进 Stage-2 队列的行"，中文无 DOI
        # 条目不会被"必须有 DOI"这个旧漏斗漏掉。
        only_queueable=_truthy(query.get("only_queueable")),
        # V4.5 Wave 54：检索会话的立场（stance）与质量过滤（quality_filter）透传。
        stance=str(query.get("stance") or ""),
        quality_filter=str(query.get("quality_filter") or ""),
        offset=_clamp_int(query.get("offset"), 0, low=0, high=10 ** 7),
        limit=_clamp_int(query.get("limit"), DEFAULT_QUERY_LIMIT,
                         low=1, high=MAX_QUERY_LIMIT))
    return _json({"ok": True, "session_id": session_id,
                  "counts": session["counts"], "tier_counts": session["tier_counts"],
                  **page})


async def _session_row_patch(request: web.Request) -> web.Response:
    """``PATCH /api/discover/sessions/{id}/rows/{row_id}`` —— 人工确认/改行。

    以前人工确认只活在前端内存里：刷新一次就回到原样，导出时还得把整张表回传。
    现在这一步直接落库，``counts`` 随即刷新。
    """
    session_id = str(request.match_info.get("session_id") or "").strip()
    row_id = str(request.match_info.get("row_id") or "").strip()
    store = _session_store(request.app[PIPELINE])
    try:
        payload = await _read_json(request)
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    if not payload:
        return _json({"ok": False, "error": "E_BAD_JSON",
                      "detail": "patch 不能为空"}, 400)
    try:
        updated = await asyncio.to_thread(store.update_row, session_id, row_id, payload)
    except DiscoverySessionError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 404)
    except ValueError as exc:
        return _json({"ok": False, "error": "E_RECORD_INVALID",
                      "detail": str(exc)[:200]}, 400)
    except sqlite3.Error as exc:  # pragma: no cover - 库坏了要如实说
        return _json({"ok": False, "error": "E_SESSION_WRITE",
                      "detail": str(exc)[:200]}, 500)
    if updated is None:
        return _json({"ok": False, "error": "E_ROW_NOT_FOUND",
                      "detail": "%s/%s" % (session_id, row_id)}, 404)
    return _json({"ok": True, "session_id": session_id, **updated})


async def _session_resume(request: web.Request) -> web.Response:
    """``POST /api/discover/sessions/{id}/resume`` —— 只跑剩下的 ``pending`` 文件。

    续跑沿用原来的 ``file_index``：那是 ``row:<file_index>:<idx>`` 这类合并键的
    一部分，重排就等于把无 DOI 条目的身份换了一遍。
    """
    from litman.pipeline.orchestrator import run_discovery_batch

    manager: PipelineManager = request.app[PIPELINE]
    runner = request.app[TASKS]
    store = _session_store(manager)
    session_id = str(request.match_info.get("session_id") or "").strip()
    session = await asyncio.to_thread(store.get_session, session_id)
    if session is None:
        return _session_missing(session_id)
    try:
        payload = await _read_json(request)
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    include_failed = bool(payload.get("include_failed", False))

    pending = await asyncio.to_thread(store.get_pending_files, session_id,
                                      include_failed=include_failed)
    if not pending:
        return _json({"ok": False, "error": "E_SESSION_NOTHING_TO_RESUME",
                      "detail": "这次会话没有待解析的文件", "session_id": session_id}, 400)
    if not session["resumable"]:
        return _json({"ok": False, "error": "E_SESSION_NOT_RESUMABLE",
                      "detail": "这次发现用的是上传的临时文件，任务结束时已清理，"
                                "无法续跑；请重新选择原来的文件或目录",
                      "session_id": session_id}, 400)
    missing = [item for item in pending if not Path(item["path"]).is_file()]
    if missing:
        return _json({"ok": False, "error": "E_SESSION_NOT_RESUMABLE",
                      "detail": "有 %d 个文件已不在原位置（可能被移动或删除），"
                                "请重新导入。第一个：%s"
                                % (len(missing), missing[0]["display_name"] or
                                   missing[0]["path"]),
                      "session_id": session_id,
                      "missing_files": [item["display_name"] or item["path"]
                                        for item in missing[:20]]}, 400)
    busy = runner.busy(kind="discover")
    if busy is not None:
        return _json({"ok": False, "error": "E_DISCOVER_BUSY",
                      "detail": "已有一次批量发现在运行，请等它结束或先取消",
                      "task_id": busy.get("task_id")}, 409)

    entries = [(Path(item["path"]), item["display_name"]) for item in pending]
    metas = [{"file_index": int(item["file_index"]),
              "display_name": item["display_name"]} for item in pending]
    options = session.get("options") or {}
    paths = init_portable_root(manager.root)
    config = manager.config

    def worker(emit, cancel, wait_if_paused):
        try:
            result = run_discovery_batch(
                entries, paths=paths, config=config,
                use_grobid=bool(options.get("use_grobid", True)),
                offline=bool(options.get("offline", False)),
                on_progress=emit, cancel_event=cancel, wait_if_paused=wait_if_paused,
                session_store=store, session_id=session_id,
                file_entries_meta=metas)
            return _inline_records(result)
        except BaseException as exc:  # noqa: BLE001 - 会话不能永远停在 paused
            try:
                store.finalize_session(session_id, status="failed",
                                       warnings=["续跑中断：%s" % exc])
            except Exception:  # noqa: BLE001
                pass
            raise

    snapshot = runner.start("discover", worker, pausable=True, cancellable=True,
                            total=len(entries), message="resume")
    task = runner.update(snapshot["task_id"], meta={"session_id": session_id}) or snapshot
    return _json({"ok": True, "session_id": session_id, "task_id": snapshot["task_id"],
                  "resumed_files": len(entries), "task": task}, 202)


async def _session_export_dois(request: web.Request) -> web.Response:
    """``POST /api/discover/sessions/{id}/export-dois`` —— 去重保序的 DOI 列表。

    大队列里点「批量复制 DOI」时前端只有一张虚拟列表，没有全量记录；这条接口
    在库里筛、在库里排序，只回一列字符串。
    """
    store = _session_store(request.app[PIPELINE])
    session_id = str(request.match_info.get("session_id") or "").strip()
    session = await asyncio.to_thread(store.get_session, session_id)
    if session is None:
        return _session_missing(session_id)
    try:
        payload = await _read_json(request)
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    selection = payload.get("selection")
    try:
        dois = await asyncio.to_thread(store.export_selected_dois, session_id, selection)
    except ValueError as exc:
        return _json({"ok": False, "error": "E_BAD_SELECTION",
                      "detail": str(exc)[:200]}, 400)
    return _json({"ok": True, "session_id": session_id, "dois": dois, "count": len(dois)})


async def _lookup_doi(request: web.Request) -> web.Response:
    """``POST /api/discover/lookup-doi`` —— 人工核实时按 DOI 重查书目。

    只读注册接口：不写库、不下载、不排队，因此和 ``/api/discover`` 一样不受
    Stage-2 的 DB 锁影响。非法 DOI 一律 400 ``E_BAD_DOI``，前端不该靠猜。
    """
    manager: PipelineManager = request.app[PIPELINE]
    try:
        payload = await _read_json(request)
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)

    from litman.pipeline.orchestrator import doi_of_line

    raw = payload.get("doi")
    doi = doi_of_line(raw) if isinstance(raw, str) else None
    if not doi:
        return _json({"ok": False, "error": "E_BAD_DOI",
                      "detail": str(raw or "")[:160]}, 400)
    try:
        result = await asyncio.to_thread(manager.lookup_doi, doi)
    except Exception as exc:  # noqa: BLE001 - 网络异常不该拖垮整个 UI
        return _json({"ok": False, "error": "E_LOOKUP_FAILED",
                      "detail": "%s: %s" % (type(exc).__name__, exc)}, 502)
    return _json(result)


async def _adjudicate_prepare(request: web.Request) -> web.Response:
    """``POST /api/discover/adjudicate/prepare`` — 写一批裁决请求（Wave 24）。

    只碰 ``staging_discovery/adjudicate_request.json``：不开库、不持锁、不联网
    （摘要富化是可选加速项，走公共只读接口）。返回的 ``prompt`` 由前端直接送进
    侧栏 Agent，Agent 通过 MCP 工具或 CLI 读同一份批次。

    V4.0 Wave 26：可选 ``exclude_row_ids``——前端已经裁决过的行号。批次里再出现
    它们就意味着"同一批被拒条目被无限重发"，所以这条参数是游标前进的显式契约；
    服务端同时按 ``adjudication_verdict`` 自查一遍，两道防线互不依赖。

    V4.0 Wave 33A：可选 ``session_id``——记录不再由前端回传，服务端直接按会话
    从库里取待裁决行与锚点。请求体因此从"整批记录"（几百 KB 到几 MB）缩成
    "一个会话号"（< 1 KB），0 条待裁决时会返回一个 ``total: 0`` 的空批次，
    前端据此认定游标已走完。
    """
    from litman.discovery.adjudication import (
        AdjudicationError, prepare_adjudication_batch,
    )

    manager: PipelineManager = request.app[PIPELINE]
    try:
        payload = await _read_json(request)
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)

    session_id = str(payload.get("session_id") or "").strip()
    records = payload.get("records")
    source_name = str(payload.get("source_name") or "")
    anchors = payload.get("anchors")
    if anchors is not None and not isinstance(anchors, list):
        anchors = None
    raw_excluded = payload.get("exclude_row_ids")
    exclude_row_ids = ([str(item) for item in raw_excluded if str(item or "").strip()]
                       if isinstance(raw_excluded, list) else None)
    if session_id:
        store = _session_store(manager)
        try:
            session = await asyncio.to_thread(store.get_session, session_id)
            if session is None:
                return _session_missing(session_id)
            records, anchor_items, source_name = await asyncio.to_thread(
                store.load_for_adjudication, session_id,
                exclude_row_ids=exclude_row_ids)
            if anchors is None:
                anchors = [str(item.get("title") or "") for item in anchor_items
                           if str(item.get("title") or "").strip()]
        except DiscoverySessionError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 404)
    elif not isinstance(records, list) or not records:
        return _json({"ok": False, "error": "E_BAD_RECORDS",
                      "detail": "records 必须是非空数组"}, 400)

    proxy_url = getattr(manager.config, "proxy_url", None) or None
    try:
        result = await asyncio.to_thread(
            prepare_adjudication_batch, manager.root, records,
            source_name=source_name,
            anchors=anchors,
            enrich_abstracts=bool(payload.get("enrich_abstracts", True)),
            proxy_url=proxy_url,
            abstract_budget=float(payload.get("abstract_budget", 8.0) or 0.0),
            exclude_row_ids=exclude_row_ids)
    except AdjudicationError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    except Exception as exc:  # noqa: BLE001 - 前端只要稳定码
        return _json({"ok": False, "error": "E_ADJUDICATE_PREPARE",
                      "detail": "%s: %s" % (type(exc).__name__, exc)}, 500)
    if session_id:
        result = dict(result, session_id=session_id)
    return _json(result)


async def _adjudicate_apply(request: web.Request) -> web.Response:
    """``POST /api/discover/adjudicate/apply`` —— 裁决结果直接写回会话库（Wave 33A）。

    以前 ``apply`` 只活在前端内存里：Agent 的结论要么靠人工再点一次导出，要么
    丢在一次刷新里。这里把它落成一条原子事务：``read_adjudication_result`` 先
    过 ADR-0002 的硬门，再按 ``row_id`` 写回对应行，``counts`` 当场重算。

    结果文件还没生成是**正常状态**（``found: false``）——Agent 还在读批次。
    """
    from litman.discovery.adjudication import AdjudicationError, read_adjudication_result

    manager: PipelineManager = request.app[PIPELINE]
    try:
        payload = await _read_json(request)
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)

    session_id = str(payload.get("session_id") or "").strip()
    if not session_id:
        return _json({"ok": False, "error": "E_SESSION_REQUIRED",
                      "detail": "session_id 不能为空"}, 400)
    store = _session_store(manager)
    session = await asyncio.to_thread(store.get_session, session_id)
    if session is None:
        return _session_missing(session_id)
    batch_id = str(payload.get("batch_id") or "").strip()
    proxy_url = getattr(manager.config, "proxy_url", None) or None
    try:
        result = await asyncio.to_thread(
            read_adjudication_result, manager.root, batch_id=batch_id or None,
            proxy_url=proxy_url)
    except AdjudicationError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    except Exception as exc:  # noqa: BLE001
        return _json({"ok": False, "error": "E_ADJUDICATE_READ",
                      "detail": "%s: %s" % (type(exc).__name__, exc)}, 500)
    if not result.get("found"):
        return _json({"ok": True, "found": False, "session_id": session_id,
                      "batch_id": batch_id, "applied": 0,
                      "counts": session["counts"],
                      "tier_counts": session["tier_counts"],
                      "summary": {}, "result": result})
    try:
        applied = await asyncio.to_thread(
            store.apply_adjudication_decisions, session_id, result)
    except DiscoverySessionError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 404)
    except ValueError as exc:
        return _json({"ok": False, "error": "E_ADJUDICATE_APPLY",
                      "detail": str(exc)[:200]}, 400)
    except sqlite3.Error as exc:  # pragma: no cover
        return _json({"ok": False, "error": "E_SESSION_WRITE",
                      "detail": str(exc)[:200]}, 500)
    return _json({
        "ok": True, "found": True, "session_id": session_id,
        "batch_id": str(result.get("batch_id") or batch_id),
        "applied": int(applied.get("applied") or 0),
        "confirmed": int(applied.get("confirmed") or 0),
        "recovered": int(applied.get("recovered") or 0),
        "rejected": int(applied.get("rejected") or 0),
        "blocked": int(applied.get("blocked") or 0),
        "counts": applied.get("counts") or session["counts"],
        "tier_counts": applied.get("tier_counts") or session["tier_counts"],
        "summary": dict(result.get("summary") or {}),
        "result": result,
    })


async def _adjudicate_result(request: web.Request) -> web.Response:
    """``GET /api/discover/adjudicate/result?batch_id=…`` — 轮询裁决结果。

    缺文件是正常状态（``found: false``）：Agent 还在读批次。未校验的裸 JSON 会
    在这里被自动重新过一遍 ADR-0002 硬门，再返回 ``validated: true`` 的结果。
    """
    from litman.discovery.adjudication import AdjudicationError, read_adjudication_result

    manager: PipelineManager = request.app[PIPELINE]
    batch_id = str(request.query.get("batch_id") or "").strip()
    proxy_url = getattr(manager.config, "proxy_url", None) or None
    try:
        result = await asyncio.to_thread(
            read_adjudication_result, manager.root, batch_id=batch_id or None,
            proxy_url=proxy_url)
    except AdjudicationError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    except Exception as exc:  # noqa: BLE001
        return _json({"ok": False, "error": "E_ADJUDICATE_READ",
                      "detail": "%s: %s" % (type(exc).__name__, exc)}, 500)
    return _json(result)


async def _adjudicate_submit(request: web.Request) -> web.Response:
    """``POST /api/discover/adjudicate/submit`` — 校验并落盘 Agent 的裁决。

    逐条过硬门后才写 ``adjudicate_result.json``；被拦截的条目原样回报原因，
    前端据此显示「拦截 W」。写入失败一律 400/500，绝不返回一个"看起来成功"的空结果。
    """
    from litman.discovery.adjudication import (
        AdjudicationError, validate_and_save_adjudication,
    )

    manager: PipelineManager = request.app[PIPELINE]
    try:
        payload = await _read_json(request)
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)

    batch_id = str(payload.get("batch_id") or "").strip()
    if not batch_id:
        return _json({"ok": False, "error": "E_ADJUDICATE_BATCH",
                      "detail": "batch_id 不能为空"}, 400)
    decisions = payload.get("decisions")
    if decisions is None:
        decisions = payload.get("items")
    proxy_url = getattr(manager.config, "proxy_url", None) or None
    try:
        result = await asyncio.to_thread(
            validate_and_save_adjudication, manager.root, batch_id, decisions or [],
            proxy_url=proxy_url)
    except AdjudicationError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    except Exception as exc:  # noqa: BLE001
        return _json({"ok": False, "error": "E_ADJUDICATE_SUBMIT",
                      "detail": "%s: %s" % (type(exc).__name__, exc)}, 500)
    return _json(result)


def _read_libraries(root) -> list:
    """短只读连接读库列表；只在工作线程里调，不占事件循环。"""
    with db_access.short_readonly_db(root) as database:
        return [dict(row) for row in database.list_libraries()]


async def _libraries(request: web.Request) -> web.Response:
    """Library list, released immediately; a busy DB degrades instead of hanging."""
    manager: PipelineManager = request.app[PIPELINE]
    try:
        # V3.1-W9: the library list is a pure read — an adopt scan must not
        # blank it (the old short_db path answered "stage-2 batch is running").
        # Wave 45A：同步 SQLite 读放线程里，主库持锁时不再卡死事件循环。
        rows = await asyncio.to_thread(_read_libraries, manager.root)
    except db_access.DatabaseError as exc:
        status = 409 if exc.code == "E_DB_LOCKED" else 503
        return _json({"ok": False, "error": exc.code, "detail": exc.detail,
                      "libraries": [], "busy": exc.code == "E_DB_LOCKED"}, status)
    return _json({"ok": True, "libraries": rows, "busy": False})


async def _pipeline_start(request: web.Request) -> web.Response:
    manager: PipelineManager = request.app[PIPELINE]
    if manager.is_running():
        return _json({"ok": False, "error": "E_PIPELINE_BUSY"}, 409)
    try:
        payload = await _read_json(request)
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code}, 400)

    library_id = str(payload.get("library_id") or "").strip()
    if not library_id:
        return _json({"ok": False, "error": "E_LIBRARY_REQUIRED"}, 400)

    # V4.0 Wave 33A：session_id + selection 是从"零 413"那条路进来的入口。
    # 只要没带 records（或 records 是空数组），就以会话里的行为准。
    session_id = str(payload.get("session_id") or "").strip()
    raw_records = payload.get("records")
    has_inline = isinstance(raw_records, list) and bool(raw_records)
    records: list = []
    if session_id and not has_inline:
        store = _session_store(manager)
        session = await asyncio.to_thread(store.get_session, session_id)
        if session is None:
            return _session_missing(session_id)
        try:
            selected = await asyncio.to_thread(
                store.export_selected_records, session_id, payload.get("selection"))
        except ValueError as exc:
            return _json({"ok": False, "error": "E_BAD_SELECTION",
                          "detail": str(exc)[:200]}, 400)
        except sqlite3.Error as exc:  # pragma: no cover
            return _json({"ok": False, "error": "E_SESSION_READ",
                          "detail": str(exc)[:200]}, 500)
        if not selected:
            return _json({"ok": False, "error": "E_BAD_RECORDS",
                          "detail": "会话里没有符合选择条件的记录"}, 400)
        for record in selected:
            if not record.is_queueable:
                return _json({"ok": False, "error": "E_RECORD_UNCONFIRMED",
                              "detail": record.item_key or record.doi or record.title}, 400)
            records.append(record)
    else:
        if not isinstance(raw_records, list) or not raw_records:
            return _json({"ok": False, "error": "E_BAD_RECORDS"}, 400)
        for entry in raw_records:
            try:
                record = BibRecord.from_dict(entry)
            except (TypeError, ValueError):
                return _json({"ok": False, "error": "E_RECORD_INVALID",
                              "detail": str(entry)[:160]}, 400)
            if not record.is_queueable:
                return _json({"ok": False, "error": "E_RECORD_UNCONFIRMED",
                              "detail": record.item_key or record.doi or record.title}, 400)
            records.append(record)

    try:
        with db_access.short_db(manager.root) as database:
            if database.get_library(library_id) is None:
                return _json({"ok": False, "error": "E_LIBRARY_MISSING",
                              "detail": library_id}, 400)
    except db_access.DatabaseError as exc:
        status = 409 if exc.code == "E_DB_LOCKED" else 503
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status)

    try:
        snapshot = manager.start(library_id, records,
                                 allow_network=bool(payload.get("allow_network", True)),
                                 loop=asyncio.get_running_loop())
    except PipelineBusy:
        return _json({"ok": False, "error": "E_PIPELINE_BUSY"}, 409)
    payload_out = {"ok": True, "state": snapshot["state"], "library_id": library_id,
                   "total": len(records), "snapshot": snapshot}
    if session_id and not has_inline:
        payload_out["session_id"] = session_id
        payload_out["selection"] = dict(payload.get("selection") or {}) \
            if isinstance(payload.get("selection"), dict) else {"mode": "all_confirmed"}
    return _json(payload_out, 202)


async def _pipeline_stop(request: web.Request) -> web.Response:
    manager: PipelineManager = request.app[PIPELINE]
    if not manager.request_stop():
        return _json({"ok": False, "error": "E_PIPELINE_IDLE"}, 409)
    return _json({"ok": True, "state": manager.state})


async def _pipeline_status(request: web.Request) -> web.Response:
    manager: PipelineManager = request.app[PIPELINE]
    return _json(manager.snapshot())


async def _pipeline_temp_status(request: web.Request) -> web.Response:
    """``GET /api/pipeline/temp/status`` —— 展示 ``temp/`` 用量/配额/待核实统计。"""
    manager: PipelineManager = request.app[PIPELINE]
    status = await asyncio.to_thread(
        lambda: TempWorkspace(init_portable_root(manager.root), manager.config).status())
    files = status.get("files") or []
    active_count = sum(1 for row in files if row.get("active"))
    return _json({
        "ok": True,
        "usage_bytes": status.get("usage_bytes", 0),
        "quota_bytes": status.get("quota_bytes", 0),
        "file_count": len(files),
        "active_count": active_count,
        "review_hold_bytes": status.get("review_hold_bytes", 0),
        "review_hold_count": status.get("review_hold_count", 0),
        "root": status.get("root", ""),
    })


async def _pipeline_temp_clean(request: web.Request) -> web.Response:
    """``POST /api/pipeline/temp/clean`` —— 一键清理空闲临时缓存（运行中拒绝）。"""
    manager: PipelineManager = request.app[PIPELINE]
    if manager.is_running():
        return _json({"ok": False, "error": "E_PIPELINE_BUSY",
                      "detail": "Stage-2 正在运行，请先暂停再清理临时缓存"}, 409)

    def _clean() -> tuple:
        workspace = TempWorkspace(init_portable_root(manager.root), manager.config)
        workspace.reclaim_stale_active(max_age_seconds=0)
        report = workspace.purge_idle()
        status = workspace.status()
        return report, status

    report, status = await asyncio.to_thread(_clean)
    return _json({
        "ok": True,
        "freed_bytes": report.get("freed_bytes", 0),
        "removed_count": report.get("removed_count", 0),
        "usage_bytes": report.get("usage_bytes", status.get("usage_bytes", 0)),
        "quota_bytes": report.get("quota_bytes", status.get("quota_bytes", 0)),
        "review_hold_bytes": status.get("review_hold_bytes", 0),
        "review_hold_count": status.get("review_hold_count", 0),
    })


async def _pipeline_checkpoint_get(request: web.Request) -> web.Response:
    """``GET /api/pipeline/checkpoint`` —— 服务重启后也能读到"上次跑到哪儿"。

    ``remaining`` 是**条数**：界面要显示的是"还剩 437 条"，把整份待跑记录塞进
    状态响应会让每次刷新都传近 1 MB。真正的记录留在断点文件里，续跑由服务端读。
    """
    manager: PipelineManager = request.app[PIPELINE]
    summary = await asyncio.to_thread(manager.checkpoint_summary)
    return _json({"ok": True,
                  "has_checkpoint": summary is not None,
                  "checkpoint": summary,
                  "state": manager.state})


async def _pipeline_resume(request: web.Request) -> web.Response:
    """``POST /api/pipeline/resume`` —— 从持久化断点继续跑 Stage-2。"""
    manager: PipelineManager = request.app[PIPELINE]
    if manager.is_running():
        return _json({"ok": False, "error": "E_PIPELINE_BUSY",
                      "detail": "已有一次 Stage-2 在运行"}, 409)
    loop = asyncio.get_running_loop()
    try:
        payload = await asyncio.to_thread(manager.resume_from_checkpoint, loop=loop)
    except PipelineBusy:
        return _json({"ok": False, "error": "E_PIPELINE_BUSY",
                      "detail": "已有一次 Stage-2 在运行"}, 409)
    except PipelineInputError as exc:
        status = 404 if exc.code in ("E_NO_CHECKPOINT", "E_CHECKPOINT_EMPTY") else 400
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status)
    return _json(payload, 202)


async def _pipeline_checkpoint_delete(request: web.Request) -> web.Response:
    """``DELETE /api/pipeline/checkpoint`` —— 放弃断点（只删文件，不删任何记录）。"""
    manager: PipelineManager = request.app[PIPELINE]
    cleared = await asyncio.to_thread(manager.clear_checkpoint)
    return _json({"ok": True, "cleared": bool(cleared)})


async def _ws_pipeline(request: web.Request) -> web.StreamResponse:
    guard: AccessGuard = request.app[GUARD_KEY]
    manager: PipelineManager = request.app[PIPELINE]
    # Both checks happen before prepare(): a rejected handshake must not upgrade.
    if not guard.token_ok(request.query.get("token")):
        return _json({"ok": False, "error": "E_ACCESS_DENIED", "detail": "bad token"}, 403)
    if not guard.origin_ok(request.headers.get("Origin")):
        return _json({"ok": False, "error": "E_ACCESS_DENIED", "detail": "bad origin"}, 403)

    ws = web.WebSocketResponse(heartbeat=30.0, max_msg_size=1 << 20)
    await ws.prepare(request)
    snapshot, queue = manager.subscribe()
    try:
        await ws.send_json({"type": "snapshot", "snapshot": snapshot})
        while True:
            event = await queue.get()
            if event is None:
                await ws.close()
                return ws
            await ws.send_json(event)
    except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
        return ws
    finally:
        manager.unsubscribe(queue)
    return ws


async def _discovery_candidates(request: web.Request) -> web.Response:
    """``GET /api/discovery/candidates`` — read the agent hand-off file (Wave 16).

    Read-only and DB-free: the file is the whole truth here, and a missing file is a
    normal state (200 with ``found: false``), not an error. Only a file that exists
    but cannot be parsed is a 400 — the UI then shows the error code instead of
    silently offering an import that will fail.
    """
    from litman.discovery.candidates import (
        STAGING_DISCOVERY_DIRNAME, CandidateError, find_latest_candidates,
        load_candidates_file, to_bib_records,
    )

    manager: PipelineManager = request.app[PIPELINE]
    staging = str(manager.root / STAGING_DISCOVERY_DIRNAME)
    requested = str(request.query.get("path") or "").strip()
    path = Path(requested).expanduser() if requested else find_latest_candidates(manager.root)
    if path is None or not Path(path).is_file():
        return _json({"ok": True, "found": False, "path": "", "staging_dir": staging,
                      "summary": None, "items": [], "records": []})
    try:
        parsed = await asyncio.to_thread(load_candidates_file, path)
    except CandidateError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    except Exception as exc:  # noqa: BLE001 - 前端只要稳定码
        return _json({"ok": False, "error": "E_CANDIDATES_READ", "detail": str(exc)}, 400)
    return _json({
        "ok": True,
        "found": True,
        "path": str(path),
        "staging_dir": staging,
        "summary": {
            "schema": parsed["schema"], "topic": parsed["topic"],
            "generated_at": parsed["generated_at"], "total": parsed["total"],
            "with_doi": parsed["with_doi"], "without_doi": parsed["without_doi"],
            "zh_count": parsed["zh_count"], "en_count": parsed["en_count"],
            "skipped": len(parsed["skipped"]),
        },
        "items": parsed["items"],
        "records": to_bib_records(parsed),
    })


async def _import_candidates(request: web.Request) -> web.Response:
    """``POST /api/discovery/import-candidates`` — one-click import (Wave 16).

    The DB is opened inside the worker thread and released before the response:
    an import of 50 candidates must not hold the lock while the browser paints.
    """
    from litman.discovery.candidates import (
        CandidateError, find_latest_candidates, import_candidates_into_db,
    )

    manager: PipelineManager = request.app[PIPELINE]
    try:
        payload = await _read_json(request)
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": "request body"}, 400)

    library_id = str(payload.get("library_id") or "").strip()
    if not library_id:
        return _json({"ok": False, "error": "E_LIBRARY_MISSING", "detail": ""}, 400)
    create_job = bool(payload.get("create_job", True))
    requested = str(payload.get("path") or "").strip()
    raw = payload.get("payload")
    if isinstance(raw, dict) and raw:
        source = raw
    else:
        path = Path(requested).expanduser() if requested else find_latest_candidates(manager.root)
        if path is None or not Path(path).is_file():
            return _json({"ok": False, "error": "E_CANDIDATES_FILE",
                          "detail": str(path or "")}, 400)
        source = Path(path)

    def _run():
        with db_access.short_db(manager.root) as database:
            return import_candidates_into_db(database, source, library_id,
                                             create_job=create_job)

    try:
        result = await asyncio.to_thread(_run)
    except CandidateError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    except db_access.DatabaseError as exc:
        status = 409 if exc.code == "E_DB_LOCKED" else 503
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status)
    except Exception as exc:  # noqa: BLE001 - 前端只要稳定码
        return _json({"ok": False, "error": "E_CANDIDATES_IMPORT",
                      "detail": str(exc)}, 500)
    return _json(result)


# --------------------------------------------------------------------------- #
# V4.0 Wave 37A：知网确定性 CDP（抓取 / 补查）
# --------------------------------------------------------------------------- #
#
# 三条路由约束：
# * 全部**只在用户显式点击时**跑，没有任何定时或自动触发；
# * 一遇到验证码 / 登录墙 / 限流就 409 ``E_CNKI_NEED_HUMAN`` 停下，绝不尝试通过；
# * 补查是串行单标签页的一个后台任务，第二个请求 409 ``E_CNKI_ENRICH_BUSY``。


def _cnki_enrich(manager: PipelineManager) -> CnkiEnrichManager:
    """惰性挂一个补查管理器在 PipelineManager 上（与 session_store 同一种缓存法）。"""
    current = getattr(manager, "cnki_enrich", None)
    if isinstance(current, CnkiEnrichManager):
        return current
    created = CnkiEnrichManager(
        manager.root, config=getattr(manager, "config", None),
        cdp_factory=getattr(manager, "cnki_cdp_factory", None),
        sleep_fn=getattr(manager, "cnki_sleep_fn", None))
    try:
        manager.cnki_enrich = created
    except AttributeError:  # pragma: no cover - 被注入的假 manager
        pass
    return created


def _cnki_error_response(exc: CnkiError) -> web.Response:
    """知网错误 → HTTP。``E_CNKI_NEED_HUMAN`` 是 409（要人来处理，不是坏请求）。"""
    code = exc.code
    if code == "E_CNKI_NEED_HUMAN":
        return _json({"ok": False, "error": code,
                      "pause_reason": getattr(exc, "pause_reason", "") or "login",
                      "detail": exc.detail}, 409)
    if code in ("E_CNKI_ENRICH_BUSY", "E_DB_LOCKED"):
        return _json({"ok": False, "error": code, "detail": exc.detail}, 409)
    if code == "E_CNKI_NOT_PAUSED":
        return _json({"ok": False, "error": code, "detail": exc.detail}, 409)
    if code == "E_CNKI_SESSION_NOT_FOUND":
        return _json({"ok": False, "error": code, "detail": exc.detail}, 404)
    return _json({"ok": False, "error": code, "detail": exc.detail}, 400)


async def _cnki_capture(request: web.Request) -> web.Response:
    """``POST /api/discover/cnki/capture`` —— 读当前 Chrome 上的知网页（能力 A）。

    这不是"去知网抓数据"：它只是把用户**已经**在校园网里打开的那一页读成书目
    记录。所以没有任何检索词入参——检索是人做的，机器只负责抄。
    """
    manager: PipelineManager = request.app[PIPELINE]
    try:
        payload = await _read_json(request)
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": "request body"}, 400)
    raw_pages = payload.get("max_pages", 1)
    if isinstance(raw_pages, bool) or not isinstance(raw_pages, (int, float, str)):
        return _json({"ok": False, "error": "E_CNKI_MAX_PAGES",
                      "detail": "max_pages 必须是 1..10"}, 400)
    try:
        max_pages = int(raw_pages)
    except (TypeError, ValueError):
        return _json({"ok": False, "error": "E_CNKI_MAX_PAGES",
                      "detail": "max_pages 必须是 1..10"}, 400)
    if not 1 <= max_pages <= 10:
        return _json({"ok": False, "error": "E_CNKI_MAX_PAGES",
                      "detail": "max_pages 必须是 1..10"}, 400)
    port = payload.get("port")
    if port is not None:
        if isinstance(port, bool) or not isinstance(port, (int, str)):
            return _json({"ok": False, "error": "E_CNKI_PORT"}, 400)
        try:
            port = int(port)
        except (TypeError, ValueError):
            return _json({"ok": False, "error": "E_CNKI_PORT"}, 400)
        if not 1 <= port <= 65535:
            return _json({"ok": False, "error": "E_CNKI_PORT"}, 400)

    store = _session_store(manager)
    try:
        captured = await capture_cnki_tab(
            manager.root, config=getattr(manager, "config", None),
            max_pages=max_pages, port=port,
            cdp_factory=getattr(manager, "cnki_cdp_factory", None),
            sleep_fn=getattr(manager, "cnki_sleep_fn", None))
    except CnkiError as exc:
        return _cnki_error_response(exc)
    except Exception as exc:  # noqa: BLE001 - CDP 层的意外也必须有稳定码
        return _json({"ok": False, "error": getattr(exc, "code", "E_CNKI_CAPTURE"),
                      "detail": getattr(exc, "detail", "") or str(exc)}, 400)

    records = captured["records"]
    source_name = "Chrome :%d 知网抓取" % int(captured["port"])
    session_id = store.create_session(
        [], input_kind="cnki_cdp", source_name=source_name, resumable=False,
        options={"max_pages": max_pages, "page_url": captured["page_url"],
                 "page_title": captured["page_title"]})

    def _write() -> dict:
        store.record_file_result(session_id, 1, display_name=source_name,
                                 records=records, warnings=captured["warnings"])
        return store.finalize_session(session_id)

    try:
        session = await asyncio.to_thread(_write)
    except DiscoverySessionError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    return _json({"ok": True, "session_id": session_id, "session": session,
                  "captured_count": len(records),
                  "pages_captured": int(captured["pages_captured"]),
                  "page_url": captured["page_url"],
                  "page_title": captured["page_title"]})


def _cnki_delay_payload(payload: dict) -> dict:
    """只挑出 ``row_ids`` / ``delay_min`` / ``delay_max``，其余一律忽略。"""
    out: dict = {}
    row_ids = payload.get("row_ids")
    if isinstance(row_ids, list):
        out["row_ids"] = [str(item) for item in row_ids if str(item or "").strip()]
    for key in ("delay_min", "delay_max"):
        value = payload.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            out[key] = float(value)
        except (TypeError, ValueError):
            continue
    return out


async def _cnki_enrich_start(request: web.Request) -> web.Response:
    """``POST /api/discover/sessions/{session_id}/enrich-cnki`` —— 按需补查（能力 B）。"""
    manager: PipelineManager = request.app[PIPELINE]
    try:
        payload = await _read_json(request)
    except PipelineInputError as exc:
        return _json({"ok": False, "error": exc.code, "detail": "request body"}, 400)
    enrich = _cnki_enrich(manager)
    try:
        snapshot = await enrich.start(request.match_info["session_id"],
                                      **_cnki_delay_payload(payload))
    except CnkiError as exc:
        return _cnki_error_response(exc)
    return _json({"ok": True, "status": snapshot})


async def _cnki_enrich_resume(request: web.Request) -> web.Response:
    manager: PipelineManager = request.app[PIPELINE]
    enrich = _cnki_enrich(manager)
    try:
        snapshot = await enrich.resume()
    except CnkiError as exc:
        return _cnki_error_response(exc)
    return _json({"ok": True, "status": snapshot})


async def _cnki_enrich_stop(request: web.Request) -> web.Response:
    manager: PipelineManager = request.app[PIPELINE]
    enrich = _cnki_enrich(manager)
    return _json({"ok": True, "status": await enrich.stop()})


def _idle_enrich(session_id: str = "") -> dict:
    return {"ok": True, "state": "IDLE", "run_id": "", "session_id": session_id,
            "total": 0, "completed": 0, "enriched": 0, "skipped": 0, "failed": 0,
            "current_index": 0, "current_row_id": "", "current_title": "",
            "pause_reason": "", "pause_detail": "", "delay_min": 0.0, "delay_max": 0.0,
            "notes": [], "error": ""}


async def _cnki_enrich_status(request: web.Request) -> web.Response:
    """``GET .../enrich-cnki/status`` —— 只报会话匹配的那一次任务。"""
    manager: PipelineManager = request.app[PIPELINE]
    session_id = request.match_info["session_id"]
    enrich = _cnki_enrich(manager)
    snapshot = enrich.snapshot()
    if snapshot.get("session_id") and snapshot["session_id"] != session_id:
        return _json(_idle_enrich(session_id))
    return _json(dict(snapshot, session_id=session_id))


async def _cnki_enrich_global_status(_request: web.Request) -> web.Response:
    """``GET /api/discover/cnki/enrich/status`` —— 全局那一个后台任务的状态。"""
    manager: PipelineManager = _request.app[PIPELINE]
    return _json(dict(_cnki_enrich(manager).snapshot()))


def add_routes(app: web.Application, manager: PipelineManager,
               guard: AccessGuard) -> None:
    """Mount the Stage-1/2 endpoints. ``guard`` is only needed by the websocket."""
    app[PIPELINE] = manager
    app[GUARD_KEY] = guard
    router = app.router
    router.add_post("/api/discover", _discover)
    router.add_post("/api/discover/start", _discover_start)
    router.add_post("/api/discover/lookup-doi", _lookup_doi)
    # V4.0-W33A：持久化会话。注册顺序是契约的一部分——aiohttp 按注册顺序匹配，
    # 静态的 ``/latest`` 必须排在 ``/{session_id}`` 之前，否则会被当成会话号。
    router.add_get("/api/discover/sessions", _sessions_list)
    router.add_get("/api/discover/sessions/latest", _sessions_latest)
    router.add_get("/api/discover/sessions/{session_id}", _session_detail)
    router.add_get("/api/discover/sessions/{session_id}/rows", _session_rows)
    router.add_patch("/api/discover/sessions/{session_id}/rows/{row_id}",
                     _session_row_patch)
    router.add_post("/api/discover/sessions/{session_id}/resume", _session_resume)
    router.add_post("/api/discover/sessions/{session_id}/export-dois",
                    _session_export_dois)
    # V4.0-W37A：知网 CDP。静态段 ``cnki`` 必须排在 ``{session_id}`` 之前——
    # aiohttp 按注册顺序匹配，否则 ``/api/discover/cnki/capture`` 会被当成
    # "会话号 cnki 的 capture 子路径"，永远落到 404。
    router.add_post("/api/discover/cnki/capture", _cnki_capture)
    router.add_get("/api/discover/cnki/enrich/status", _cnki_enrich_global_status)
    router.add_post("/api/discover/sessions/{session_id}/enrich-cnki",
                    _cnki_enrich_start)
    router.add_post("/api/discover/sessions/{session_id}/enrich-cnki/resume",
                    _cnki_enrich_resume)
    router.add_post("/api/discover/sessions/{session_id}/enrich-cnki/stop",
                    _cnki_enrich_stop)
    router.add_get("/api/discover/sessions/{session_id}/enrich-cnki/status",
                   _cnki_enrich_status)

    # V3.5-W24：侧栏 Agent 裁决 —— 写批次 / 读结果 / 校验并落盘。
    router.add_post("/api/discover/adjudicate/prepare", _adjudicate_prepare)
    router.add_get("/api/discover/adjudicate/result", _adjudicate_result)
    router.add_post("/api/discover/adjudicate/submit", _adjudicate_submit)
    # V4.0-W33A：裁决结论直接写回会话库（不再只活在前端内存里）。
    router.add_post("/api/discover/adjudicate/apply", _adjudicate_apply)
    router.add_get("/api/discovery/candidates", _discovery_candidates)
    router.add_post("/api/discovery/import-candidates", _import_candidates)
    router.add_get("/api/libraries", _libraries)
    router.add_post("/api/pipeline/start", _pipeline_start)
    router.add_post("/api/pipeline/stop", _pipeline_stop)
    router.add_get("/api/pipeline/status", _pipeline_status)
    router.add_get("/api/pipeline/temp/status", _pipeline_temp_status)
    router.add_post("/api/pipeline/temp/clean", _pipeline_temp_clean)
    # V4.3-W38A：跨重启断点。三个动词各司其职——读、续跑、放弃。
    router.add_get("/api/pipeline/checkpoint", _pipeline_checkpoint_get)
    router.add_post("/api/pipeline/resume", _pipeline_resume)
    router.add_delete("/api/pipeline/checkpoint", _pipeline_checkpoint_delete)
    router.add_get("/ws/pipeline", _ws_pipeline)
