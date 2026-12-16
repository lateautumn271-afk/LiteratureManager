"""发现会话的独立持久化存储（V4.0 Wave 33A）。

**为什么另起一个库。** ``data/litman.sqlite3`` 在 Stage-2 跑批期间被
``.litman.lock`` 独占，而「发现与导入」必须在同一段时间里逐文件落盘、被前端
分页查询、还要支持中断后续跑。把会话塞进主库就等于让两条链路抢同一把锁——
一次 2000 份 PDF 的发现会把整个界面读库能力一起冻结。所以会话落在
``<portable_root>/staging_discovery/sessions.sqlite3``：**物理隔离**，主库持有
排他锁时这里照样读写。

**三条纪律。**

1. **只写自己的文件。** 本模块只碰 ``staging_discovery/sessions.sqlite3``；
   永不 ``ATTACH`` 主库，永不写用户的 Zotero 数据，永不删用户文件
   （清理掉的只有自己库里过期的会话行）。
2. **短连接。** 每个方法开一个连接、``finally`` 里关掉；不在对象上留任何
   常驻句柄。测试跑完不该出现 ``ResourceWarning``，Windows 上也不留占用中的
   文件。
3. **合并规则不重写。** 行的形状与合并语义直接复用
   ``stage1_discovery.merge_discovery_records``：状态优先
   ``confirmed > review > not_found``、档位优先 ``DIRECT > A > B > C``、只补空位
   不覆盖、同一文件内重复的无 DOI 引文不折叠。规则写两遍就会漂移，所以这里
   导入的是同一批函数。

**行号稳定是硬要求。** ``row_id``（``r0001``…）一旦分配就跟着这一行走到底：
续跑合并新文件时只追加新行，``next_row_seq`` 单调递增，绝不重排——否则前端
已经选中的行会在续跑后指向另一条文献。
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from litman.discovery.bib_record import (BibRecord, EXTERNAL_ID_PRIORITY,
                                         normalize_doi, normalize_external_ids)
from litman.discovery.candidates import STAGING_DISCOVERY_DIRNAME

#: 会话库文件名。与主库 ``data/litman.sqlite3`` 完全分开，见模块文档。
DISCOVERY_DB_FILENAME = "sessions.sqlite3"

#: 保留最近的多少个会话（``running`` 的一般不参与清理）。
MAX_RETAINED_SESSIONS = 30

#: 多久没动过的 ``running`` 会话可以当作"进程已经没了"。没有这条，一次崩溃就会
#: 在库里留一个永远删不掉的会话，日积月累把 sessions.sqlite3 撑大。
STALE_SESSION_SECONDS = 3600

#: 行号格式：``r0001`` … ``r9999``，四位以上自然变长（``r10000``）。
ROW_ID_FORMAT = "r%04d"

SESSION_STATUSES = ("running", "completed", "cancelled", "paused", "failed")
FILE_STATUSES = ("pending", "done", "failed")

#: 行级筛选/分页的默认与上限。上限存在的理由很实在：一次 1000 行的 JSON
#: 已经够前端画一屏虚拟列表，再大就只是在浪费内存。
DEFAULT_QUERY_LIMIT = 200
MAX_QUERY_LIMIT = 1000

#: ``BibRecord`` 的字段名，用于把库里的 ``record_json`` 还原成"纯记录"。
#: 人工改行时只有这里列出的键会被写回（Wave 35A 补上中文侧的新字段）。
_BIB_FIELDS = ("doi", "title", "first_author_family", "authors", "year", "kind",
               "isbn", "edition", "journal", "volume", "pages",
               "confirmation_status", "decided_by", "source", "tier", "raw_citation",
               "external_ids", "source_url", "doc_type", "degree", "institution",
               "language", "work_key", "issue")

#: 人工改行时允许写回的额外字段（不属于 ``BibRecord``，但属于一条"行"）。
#: ``search_info`` 是 Wave 53 的检索元数据（立场 / 质量分 / 软过滤原因等），
#: 只随 ``record_json`` 透传，不新增表列，老库天然兼容。
_ROW_EXTRA_FIELDS = ("row_id", "sources", "source_count", "candidates", "script_note",
                     "adjudication_verdict", "adjudication_reason", "search_info")

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS discovery_sessions (
        session_id TEXT PRIMARY KEY,
        status TEXT NOT NULL DEFAULT 'running',
        source_name TEXT NOT NULL DEFAULT '',
        input_kind TEXT NOT NULL DEFAULT 'batch',
        resumable INTEGER NOT NULL DEFAULT 1,
        options_json TEXT NOT NULL DEFAULT '{}',
        total_files INTEGER NOT NULL DEFAULT 0,
        completed_files INTEGER NOT NULL DEFAULT 0,
        failed_files_count INTEGER NOT NULL DEFAULT 0,
        counts_json TEXT NOT NULL DEFAULT '{}',
        tier_counts_json TEXT NOT NULL DEFAULT '{}',
        sources_json TEXT NOT NULL DEFAULT '[]',
        warnings_json TEXT NOT NULL DEFAULT '[]',
        grobid_used INTEGER NOT NULL DEFAULT 0,
        next_row_seq INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovery_files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL REFERENCES discovery_sessions(session_id) ON DELETE CASCADE,
        file_index INTEGER NOT NULL,
        path TEXT NOT NULL DEFAULT '',
        display_name TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        error TEXT NOT NULL DEFAULT '',
        record_count INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovery_rows (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL REFERENCES discovery_sessions(session_id) ON DELETE CASCADE,
        row_seq INTEGER NOT NULL,
        row_id TEXT NOT NULL,
        merge_key TEXT NOT NULL,
        doi TEXT NOT NULL DEFAULT '',
        doi_key TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        confirmation_status TEXT NOT NULL DEFAULT 'review',
        tier TEXT NOT NULL DEFAULT 'C',
        source_count INTEGER NOT NULL DEFAULT 1,
        sources_json TEXT NOT NULL DEFAULT '[]',
        adjudication_verdict TEXT NOT NULL DEFAULT '',
        adjudication_reason TEXT NOT NULL DEFAULT '',
        record_json TEXT NOT NULL
    )
    """,
    # v5: idx_discovery_files_session 与紧邻的 ux_discovery_files_session_file
    # 同键重复；旧库在建表脚本之后显式 DROP 掉它。
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_discovery_files_session_file"
    " ON discovery_files(session_id, file_index)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_discovery_rows_session_row"
    " ON discovery_rows(session_id, row_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_discovery_rows_session_seq"
    " ON discovery_rows(session_id, row_seq)",
    "CREATE INDEX IF NOT EXISTS idx_discovery_rows_merge"
    " ON discovery_rows(session_id, merge_key)",
    "CREATE INDEX IF NOT EXISTS idx_discovery_rows_filters"
    " ON discovery_rows(session_id, confirmation_status, tier, row_seq)",
    "CREATE INDEX IF NOT EXISTS idx_discovery_rows_doi"
    " ON discovery_rows(session_id, doi_key)",
)

_HELPERS: dict | None = None


def _helpers() -> dict:
    """惰性拿到 Stage-1 发现模块那套合并原语（导入一次，之后走缓存）。"""
    global _HELPERS
    if _HELPERS is None:
        from litman.pipeline.stage1_discovery import (
            MAX_ROW_CANDIDATES, _absorb, _coerce_record, _sanitize_candidate,
        )

        _HELPERS = {"absorb": _absorb, "coerce": _coerce_record,
                    "sanitize": _sanitize_candidate, "max_candidates": MAX_ROW_CANDIDATES}
    return _HELPERS


class DiscoverySessionError(RuntimeError):
    """会话层面的稳定错误码（缺失 / 不可续跑 / 参数不合法）。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _json_dump(value, default):
    try:
        return json.dumps(value if value is not None else default, ensure_ascii=False)
    except (TypeError, ValueError):
        return json.dumps(default, ensure_ascii=False)


def _json_load(text, default):
    try:
        value = json.loads(text) if text else default
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _text(value) -> str:
    return str(value or "").strip()


def _unique_append(target: list, items) -> list:
    """按出现顺序去重追加（``sources`` / ``warnings`` 都要求保序）。"""
    for item in items or ():
        text = str(item or "").strip()
        if text and text not in target:
            target.append(text)
    return target


class DiscoverySessionStore:
    """``staging_discovery/sessions.sqlite3`` 上的一个无状态门面。

    实例只记便携根与库路径；每次调用自己开连接、自己关。所以一个实例可以
    被 HTTP 事件循环、任务线程、测试三方同时使用，不需要加锁也不需要
    ``check_same_thread=False``。
    """

    def __init__(self, portable_root: Path | str) -> None:
        self.root = Path(portable_root).expanduser().resolve()
        self.directory = self.root / STAGING_DISCOVERY_DIRNAME
        self.path = self.directory / DISCOVERY_DB_FILENAME

    # -- 连接 ---------------------------------------------------------------

    @property
    def exists(self) -> bool:
        return self.path.is_file()

    @contextmanager
    def _connect(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            # WAL：读不挡写、写不挡读。synchronous=NORMAL 是 WAL 的常规搭档
            # （崩溃丢最后几个事务，但不坏库），发现会话重跑一次的成本远低于
            # 每次提交都 fsync。
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            for statement in _SCHEMA_STATEMENTS:
                conn.execute(statement)
            conn.execute("DROP INDEX IF EXISTS idx_discovery_files_session")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _transaction(self, conn):
        """显式事务：一次文件落盘要么全成、要么全不成。"""
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover - 回滚失败已无处可报
                pass
            raise
        else:
            conn.execute("COMMIT")

    # -- 会话 ---------------------------------------------------------------

    def create_session(self, entries, *, input_kind: str = "batch",
                       source_name: str = "", resumable: bool = True,
                       options: dict | None = None) -> str:
        """登记一次批量发现：``[(路径, 展示名), …]`` → ``session_id``。

        ``resumable`` 由调用方按"这份输入会不会在任务结束时消失"决定：上传的
        临时文件是 0（跑完就删，续不了），本地路径/目录是 1。

        ``source_name`` 留空时按"只有一个文件就用它的名字"推导，与
        ``run_discovery_batch`` 的产出保持一致。
        """
        pairs = [(str(Path(path)), _text(name) or Path(path).name)
                 for path, name in (entries or [])]
        names = [name for _path, name in pairs]
        session_id = "ds-%s-%s" % (time.strftime("%Y%m%dT%H%M%S", time.gmtime()),
                                   uuid.uuid4().hex[:8])
        if not _text(source_name) and len(names) == 1:
            source_name = names[0]
        stamp = _now()
        with self._connect() as conn:
            with self._transaction(conn):
                conn.execute(
                    "INSERT INTO discovery_sessions (session_id, status, source_name,"
                    " input_kind, resumable, options_json, total_files, completed_files,"
                    " failed_files_count, counts_json, tier_counts_json, sources_json,"
                    " warnings_json, grobid_used, next_row_seq, created_at, updated_at)"
                    " VALUES (?, 'running', ?, ?, ?, ?, ?, 0, 0, ?, ?, '[]', '[]', 0, 1, ?, ?)",
                    (session_id, _text(source_name), _text(input_kind) or "batch",
                     1 if resumable else 0,
                     _json_dump(dict(options or {}), {}),
                     len(pairs),
                     json.dumps({"total": 0, "confirmed": 0, "review": 0, "not_found": 0}),
                     json.dumps({"A": 0, "B": 0, "C": 0, "DIRECT": 0}),
                     stamp, stamp))
                for position, (path, name) in enumerate(pairs, start=1):
                    conn.execute(
                        "INSERT INTO discovery_files (session_id, file_index, path,"
                        " display_name, status, error, record_count, updated_at)"
                        " VALUES (?, ?, ?, ?, 'pending', '', 0, ?)",
                        (session_id, position, path, name, stamp))
                self._prune_sessions(conn)
        return session_id

    def _prune_sessions(self, conn) -> None:
        """只保留最近 ``MAX_RETAINED_SESSIONS`` 个会话。

        正在被写的会话（``running`` 且一分钟内动过）一个都不删——那可能是另一条
        线程手里的活。但"很久没动的 running"是在进程崩溃后留下的孤儿，按 ``updated_at``
        判定后照删：否则一次崩溃就在库里留一个永远清不掉的会话。

        删除靠 ``ON DELETE CASCADE`` 连文件行与结果行一起走，不做手工三连表删除。
        """
        stale_before = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ",
            time.gmtime(time.time() - STALE_SESSION_SECONDS))
        rows = conn.execute(
            "SELECT session_id, status, updated_at FROM discovery_sessions"
            " ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?",
            (MAX_RETAINED_SESSIONS,)).fetchall()
        for row in rows:
            if row["status"] == "running" and str(row["updated_at"] or "") > stale_before:
                continue
            conn.execute("DELETE FROM discovery_sessions WHERE session_id = ?",
                         (row["session_id"],))

    # -- 文件结果 -----------------------------------------------------------

    def record_file_result(self, session_id: str, file_index: int, *,
                           display_name: str, records,
                           candidates_list=None, script_notes=None,
                           search_infos=None,
                           grobid_used: bool = False, warnings=None) -> dict:
        """把一个文件的发现结果**立刻**并进会话（单事务）。

        合并规则与 ``merge_discovery_records`` 同源：有 DOI 按 DOI 折叠；无 DOI
        只在 ``(title, raw_citation)`` 跨文件完全相同时折叠（同一文件里的两条
        同文引文是两条独立条目）；状态与档位高者说了算，空字段从另一份补齐；
        已有 ``row_id`` 与已有裁决结论一律不动。

        返回该会话的即时摘要，方便调用方在进度里带上"到现在为止"的计数。
        """
        helpers = _helpers()
        name = _text(display_name)
        rows_in = list(records or [])
        candidates_list = list(candidates_list or [])
        script_notes = list(script_notes or [])
        search_infos = list(search_infos or [])
        stamp = _now()

        with self._connect() as conn:
            with self._transaction(conn):
                session = conn.execute(
                    "SELECT * FROM discovery_sessions WHERE session_id = ?",
                    (session_id,)).fetchone()
                if session is None:
                    raise DiscoverySessionError("E_SESSION_NOT_FOUND", session_id)
                next_seq = int(session["next_row_seq"] or 1)
                sources = _json_load(session["sources_json"], [])

                for index, raw in enumerate(rows_in):
                    try:
                        payload = helpers["coerce"](raw).to_dict()
                    except (TypeError, ValueError):
                        # 单条坏记录不该让整份文件消失，更不该让会话半写：
                        # 与 Stage-1 发现模块一致，只跳过这一条。
                        continue
                    fresh = candidates_list[index] if index < len(candidates_list) else []
                    note = script_notes[index] if index < len(script_notes) else ""
                    info = search_infos[index] if index < len(search_infos) else None
                    key = self._merge_key_of(payload, file_index, index, name, conn,
                                             session_id)
                    stored = conn.execute(
                        "SELECT row_id, row_seq, merge_key, record_json, sources_json,"
                        " adjudication_verdict, adjudication_reason FROM discovery_rows"
                        " WHERE session_id = ? AND merge_key = ?",
                        (session_id, key)).fetchone()

                    if stored is None:
                        entry = {"record": payload, "sources": [], "candidates": [],
                                 "script_note": "", "row_seq": next_seq,
                                 "row_id": ROW_ID_FORMAT % next_seq,
                                 "merge_key": key, "adjudication_verdict": "",
                                 "adjudication_reason": "",
                                 "search_info": dict(info) if isinstance(info, dict) else {}}
                        next_seq += 1
                        if name:
                            entry["sources"].append(name)
                        entry["candidates"] = self._candidate_slice(
                            payload, fresh, helpers)
                        entry["script_note"] = _text(note)[:3000]
                        self._insert_row(conn, session_id, entry, helpers)
                    else:
                        entry = self._entry_of(stored, helpers)
                        helpers["absorb"](entry, payload)
                        if name and name not in entry["sources"]:
                            entry["sources"].append(name)
                        if not entry["candidates"]:
                            entry["candidates"] = self._candidate_slice(
                                entry["record"], fresh, helpers)
                        if not entry["script_note"] and _text(note):
                            entry["script_note"] = _text(note)[:3000]
                        if isinstance(info, dict) and info:
                            merged_info = dict(entry.get("search_info") or {})
                            merged_info.update(info)
                            entry["search_info"] = merged_info
                        self._update_row(conn, session_id, entry, helpers)
                    if name:
                        _unique_append(sources, [name])

                # 序号只写一次：一万一行的批里逐行 UPDATE 会话行是纯浪费。
                conn.execute(
                    "UPDATE discovery_sessions SET next_row_seq = ? WHERE session_id = ?",
                    (next_seq, session_id))
                self._mark_file(conn, session_id, file_index, display_name=name or None,
                                status="done", error="", record_count=len(rows_in),
                                stamp=stamp)
                counts, tier_counts = self._recount(conn, session_id)
                if grobid_used:
                    conn.execute(
                        "UPDATE discovery_sessions SET grobid_used = 1 WHERE session_id = ?",
                        (session_id,))
                new_warnings = _unique_append(
                    _json_load(session["warnings_json"], []), warnings)
                self._store_counts(conn, session_id, counts, tier_counts, sources,
                                   new_warnings, stamp)
                return self._summary(session_id, conn)

    def append_file_records(self, session_id: str, records, *, search_infos=None,
                            display_name: str = "", file_index: int = 1,
                            candidates_list=None, script_notes=None,
                            warnings=None) -> dict:
        """检索类会话的落盘入口（Wave 53）：追加一批记录并返回即时摘要。

        与 :meth:`record_file_result` 共用同一套合并规则，只是把
        ``display_name`` / ``file_index`` 收成可选参数；``search_infos`` 与
        ``records`` 逐条对齐，非空字典原样透传进 ``search_info``（非检索行
        不写这个键，老库读出来也没有这个键）。
        """
        return self.record_file_result(
            session_id, int(file_index), display_name=display_name, records=records,
            candidates_list=candidates_list, script_notes=script_notes,
            search_infos=search_infos, warnings=warnings)

    def record_file_error(self, session_id: str, file_index: int, *,
                          display_name: str, error_detail: str,
                          warning_text: str = "") -> None:
        """标记一个文件失败：状态、错误原文与一条给人看的 warning。"""
        stamp = _now()
        with self._connect() as conn:
            with self._transaction(conn):
                session = conn.execute(
                    "SELECT warnings_json FROM discovery_sessions WHERE session_id = ?",
                    (session_id,)).fetchone()
                if session is None:
                    raise DiscoverySessionError("E_SESSION_NOT_FOUND", session_id)
                self._mark_file(conn, session_id, file_index,
                                display_name=_text(display_name) or None,
                                status="failed", error=_text(error_detail)[:2000],
                                record_count=0, stamp=stamp)
                warnings = _json_load(session["warnings_json"], [])
                _unique_append(warnings, [warning_text or _text(error_detail)])
                counts, tier_counts = self._recount(conn, session_id)
                sources = _json_load(conn.execute(
                    "SELECT sources_json FROM discovery_sessions WHERE session_id = ?",
                    (session_id,)).fetchone()["sources_json"], [])
                self._store_counts(conn, session_id, counts, tier_counts, sources,
                                   warnings, stamp)
                failed = conn.execute(
                    "SELECT COUNT(*) AS n FROM discovery_files"
                    " WHERE session_id = ? AND status = 'failed'",
                    (session_id,)).fetchone()["n"]
                conn.execute(
                    "UPDATE discovery_sessions SET failed_files_count = ?"
                    " WHERE session_id = ?", (int(failed), session_id))

    def finalize_session(self, session_id: str, *, status: str = "completed",
                         warnings=None, grobid_used: bool | None = None) -> dict:
        """收尾：定状态、并 warnings、回一份完整摘要（含待跑文件数）。"""
        final = status if status in SESSION_STATUSES else "completed"
        if final == "completed" and self._count_files(session_id, ("pending",)):
            # 还有没跑的文件就不叫"完成"，也不叫"取消"：这是"停下来但可以接着跑"
            # ——原本就是 ``paused`` 的语义。真正的取消由调用方显式传 cancelled。
            final = "paused"
        stamp = _now()
        with self._connect() as conn:
            with self._transaction(conn):
                session = conn.execute(
                    "SELECT * FROM discovery_sessions WHERE session_id = ?",
                    (session_id,)).fetchone()
                if session is None:
                    raise DiscoverySessionError("E_SESSION_NOT_FOUND", session_id)
                merged = _unique_append(
                    _json_load(session["warnings_json"], []), warnings)
                sources = _json_load(session["sources_json"], [])
                if not sources:
                    # Stage-1 发现模块的兜底：一条记录都没产出时，源名就是输入文件表。
                    names = [row["display_name"] for row in conn.execute(
                        "SELECT display_name FROM discovery_files"
                        " WHERE session_id = ? ORDER BY file_index", (session_id,))]
                    _unique_append(sources, names)
                counts, tier_counts = self._recount(conn, session_id)
                flag = "grobid_used = ?" if grobid_used is not None else ""
                params: list = []
                if grobid_used is not None:
                    params.append(1 if (grobid_used or session["grobid_used"]) else 0)
                conn.execute(
                    "UPDATE discovery_sessions SET status = ?, warnings_json = ?,"
                    " sources_json = ?, counts_json = ?, tier_counts_json = ?, updated_at = ?,"
                    " completed_files = (SELECT COUNT(*) FROM discovery_files"
                    "   WHERE session_id = ? AND status = 'done'),"
                    " failed_files_count = (SELECT COUNT(*) FROM discovery_files"
                    "   WHERE session_id = ? AND status = 'failed')"
                    + (", " + flag if flag else "")
                    + " WHERE session_id = ?",
                    [_text(final), json.dumps(merged, ensure_ascii=False),
                     json.dumps(sources, ensure_ascii=False),
                     json.dumps(counts), json.dumps(tier_counts), stamp,
                     session_id, session_id] + params + [session_id])
                return self._summary(session_id, conn)

    # -- 读取 ---------------------------------------------------------------

    def get_session(self, session_id: str) -> dict | None:
        """会话详情：计数、来源、warning、失败文件与待跑文件数。"""
        if not self.exists:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM discovery_sessions WHERE session_id = ?",
                               (_text(session_id),)).fetchone()
            return self._summary(row["session_id"], conn) if row else None

    def get_latest_session(self) -> dict | None:
        """最近创建的一次会话（不是最近被改过的那次）。"""
        if not self.exists:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT session_id FROM discovery_sessions"
                " ORDER BY created_at DESC, rowid DESC LIMIT 1").fetchone()
            return self._summary(row["session_id"], conn) if row else None

    def list_sessions(self, limit: int = 20) -> list:
        if not self.exists:
            return []
        capped = max(1, min(200, int(limit or 20)))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT session_id FROM discovery_sessions"
                " ORDER BY created_at DESC, rowid DESC LIMIT ?", (capped,)).fetchall()
            return [self._summary(row["session_id"], conn, detail=False) for row in rows]

    def get_pending_files(self, session_id: str, *,
                          include_failed: bool = False) -> list:
        """还没跑完的文件（断点续跑的输入）。

        ``include_failed=False`` 只回 ``pending``：失败过的文件重跑会盖掉它的
        错误记录，所以默认不碰，由调用方显式要求。
        """
        if not self.exists:
            return []
        wanted = ("pending", "failed") if include_failed else ("pending",)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT file_index, path, display_name, status, error, record_count"
                " FROM discovery_files WHERE session_id = ? AND status IN (%s)"
                " ORDER BY file_index" % ",".join("?" * len(wanted)),
                (session_id, *wanted)).fetchall()
            return [dict(row) for row in rows]

    def all_rows(self, session_id: str) -> list:
        """会话内全部行（按 ``row_seq``）。导出与"续跑后以库为准"的内部入口。"""
        if not self.exists:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT record_json FROM discovery_rows WHERE session_id = ?"
                " ORDER BY row_seq", (session_id,)).fetchall()
            return [_json_load(row["record_json"], {}) for row in rows]

    def query_rows(self, session_id: str, *, status: str = "", tier: str = "",
                   source: str = "", q: str = "", adjudication: str = "",
                   only_with_doi: bool = False, only_queueable: bool = False,
                   stance: str = "", quality_filter: str = "",
                   offset: int = 0, limit: int = DEFAULT_QUERY_LIMIT) -> dict:
        """服务端筛选 + 搜索 + 分页。

        搜索覆盖 ``doi`` / 题名 / 原引文 / 作者 / **平台键**（``work_key``）/
        **平台标识**（``external_ids``）/ **学位授予单位**：前三者用列，其余在
        ``record_json`` 里用 ``json_extract`` 取出来一起比——前端不必把 2000 行
        全下载到浏览器里再过滤。

        ``only_queueable`` 是 Wave 35A 的新筛选项（"只显示能进队列的"）：
        ``is_queueable`` 是 ``BibRecord`` 上的判定，SQL 表达不了，所以这里先用
        SQL 粗筛掉明显不合格的行（未确认），再在 Python 侧精确过滤，分页按过滤
        后的总数算。

        Wave 53 新增（均按 ``search_info`` 过滤，老行没有该字段时视为不命中）：
        ``stance`` 非空时按 ``search_info.stance`` 精确筛选；``quality_filter``
        支持 ``""`` / ``"all"``（不筛）、``"passed"``（仅软过滤通过）、
        ``"filtered"``（仅被软过滤标记的低质条目）。
        """
        start = max(0, int(offset or 0))
        capped = max(1, min(MAX_QUERY_LIMIT, int(limit or DEFAULT_QUERY_LIMIT)))
        empty = {"total": 0, "offset": start, "limit": capped, "rows": []}
        quality_mode = _text(quality_filter).casefold() or "all"
        if quality_mode not in ("all", "passed", "filtered"):
            raise ValueError("未知的 quality_filter：%s" % quality_filter)
        if not self.exists:
            return empty
        where = ["session_id = ?"]
        params: list = [_text(session_id)]
        if _text(status):
            where.append("confirmation_status = ?")
            params.append(_text(status))
        if _text(tier):
            where.append("tier = ?")
            params.append(_text(tier))
        if _text(adjudication):
            where.append("adjudication_verdict = ?")
            params.append(_text(adjudication))
        if only_with_doi:
            where.append("doi <> ''")
        if only_queueable:
            where.append("confirmation_status = 'confirmed'")
        if _text(stance) and _text(stance).casefold() != "all":
            where.append("COALESCE(json_extract(record_json, '$.search_info.stance'), '') = ?")
            params.append(_text(stance))
        if quality_mode == "passed":
            where.append("COALESCE(json_extract(record_json,"
                         " '$.search_info.quality_filtered'), 0) = 0")
        elif quality_mode == "filtered":
            where.append("COALESCE(json_extract(record_json,"
                         " '$.search_info.quality_filtered'), 0) <> 0")
        if _text(source):
            # json_each 比 LIKE '"name"' 可靠：源名里带 % 或 _ 不会变成通配符。
            where.append("EXISTS (SELECT 1 FROM json_each(discovery_rows.sources_json)"
                         " WHERE json_each.value = ?)")
            params.append(_text(source))
        needle = _text(q)
        if needle:
            pattern = "%" + needle.casefold() + "%"
            where.append("(LOWER(doi) LIKE ? OR LOWER(title) LIKE ?"
                         " OR LOWER(doi_key) LIKE ?"
                         " OR LOWER(COALESCE(json_extract(record_json, '$.raw_citation'), ''))"
                         " LIKE ?"
                         " OR LOWER(COALESCE(json_extract(record_json, '$.authors'), ''))"
                         " LIKE ?"
                         " OR LOWER(COALESCE(json_extract(record_json, '$.work_key'), ''))"
                         " LIKE ?"
                         " OR LOWER(COALESCE(json_extract(record_json, '$.external_ids'), ''))"
                         " LIKE ?"
                         " OR LOWER(COALESCE(json_extract(record_json, '$.institution'), ''))"
                         " LIKE ?)")
            params.extend([pattern] * 8)
        clause = " AND ".join(where)
        with self._connect() as conn:
            if only_queueable:
                # SQL 粗筛之后再由 is_queueable 精确判定，所以"总数"必须是过滤之后
                # 的数——否则前端会看到一个永远翻不到底的页码。
                fetched = conn.execute(
                    "SELECT record_json, row_seq, adjudication_verdict FROM discovery_rows"
                    " WHERE " + clause + " ORDER BY row_seq", params).fetchall()
                keep = [row for row in fetched if _row_is_queueable(row["record_json"])]
                window = keep[start:start + capped]
                rows = []
                for row in window:
                    payload = _json_load(row["record_json"], {})
                    payload["row_seq"] = int(row["row_seq"] or 0)
                    rows.append(payload)
                return {"total": len(keep), "offset": start, "limit": capped, "rows": rows}
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM discovery_rows WHERE " + clause,
                params).fetchone()["n"]
            fetched = conn.execute(
                "SELECT record_json, row_seq, adjudication_verdict FROM discovery_rows"
                " WHERE " + clause + " ORDER BY row_seq LIMIT ? OFFSET ?",
                (*params, capped, start)).fetchall()
            rows = []
            for row in fetched:
                payload = _json_load(row["record_json"], {})
                payload["row_seq"] = int(row["row_seq"] or 0)
                rows.append(payload)
            return {"total": int(total), "offset": start, "limit": capped, "rows": rows}

    def get_row(self, session_id: str, row_id: str) -> dict | None:
        """单行（含 ``row_seq``）。"""
        if not self.exists:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT record_json, row_seq FROM discovery_rows"
                " WHERE session_id = ? AND row_id = ?",
                (_text(session_id), _text(row_id))).fetchone()
            if row is None:
                return None
            payload = _json_load(row["record_json"], {})
            payload["row_seq"] = int(row["row_seq"] or 0)
            return payload

    # -- 人工改行 -----------------------------------------------------------

    def update_row(self, session_id: str, row_id: str, patch: dict) -> dict | None:
        """把人工确认 / DOI 修改 / 书目字段编辑写回库里。

        书目字段统一过 ``BibRecord.from_dict`` 归一化校验：``confirmation_status``
        写个 ``"done"`` 这种值会直接 ``ValueError``，由调用方转 400——绝不让一条
        非法状态悄悄进库（它会让之后每一次统计都失真）。
        """
        if not isinstance(patch, dict) or not patch:
            raise ValueError("patch 必须是非空对象")
        helpers = _helpers()
        stamp = _now()
        with self._connect() as conn:
            with self._transaction(conn):
                stored = conn.execute(
                    "SELECT * FROM discovery_rows WHERE session_id = ? AND row_id = ?",
                    (session_id, _text(row_id))).fetchone()
                if stored is None:
                    return None
                entry = self._entry_of(stored, helpers)
                merged = dict(entry["record"])
                for key in _BIB_FIELDS:
                    if key in patch:
                        merged[key] = patch[key]
                record = BibRecord.from_dict(merged).to_dict()
                if "candidates" in patch and isinstance(patch["candidates"], list):
                    entry["candidates"] = [helpers["sanitize"](item)
                                           for item in patch["candidates"]
                                           if helpers["sanitize"](item)
                                           ][:helpers["max_candidates"]]
                if isinstance(patch.get("script_note"), str):
                    entry["script_note"] = patch["script_note"][:3000]
                if isinstance(patch.get("adjudication_verdict"), str):
                    entry["adjudication_verdict"] = patch["adjudication_verdict"].strip()
                if isinstance(patch.get("adjudication_reason"), str):
                    entry["adjudication_reason"] = patch["adjudication_reason"].strip()
                if isinstance(patch.get("search_info"), dict):
                    merged_info = dict(entry.get("search_info") or {})
                    merged_info.update(patch["search_info"])
                    entry["search_info"] = merged_info
                entry["record"] = record
                doi = _text(record.get("doi"))
                if doi:
                    # 手工补上的 DOI 就是这一行新的身份，键跟着走。
                    entry["merge_key"] = "doi:" + doi
                self._update_row(conn, session_id, entry, helpers)
                counts, tier_counts = self._recount(conn, session_id)
                session = conn.execute(
                    "SELECT sources_json, warnings_json FROM discovery_sessions"
                    " WHERE session_id = ?", (session_id,)).fetchone()
                self._store_counts(conn, session_id, counts, tier_counts,
                                   _json_load(session["sources_json"], []),
                                   _json_load(session["warnings_json"], []), stamp)
                return {"row": self._materialize(entry),
                        "counts": counts, "tier_counts": tier_counts}

    # -- 裁决落盘 -----------------------------------------------------------

    def load_for_adjudication(self, session_id: str, *, exclude_row_ids=None,
                              max_anchors: int = 8):
        """给 ``prepare_adjudication_batch`` 备料：待裁决行、锚点、来源名。

        前端不必再回传 2000 行数组：请求体从"整批记录"缩成"一个 session_id"，
        这是零 413 的另一半。``anchors`` 是 ``[{"row_id", "title"}]``——送进
        ``prepare_adjudication_batch`` 前取 ``title`` 列表即可。
        """
        session = self.get_session(session_id)
        if session is None:
            raise DiscoverySessionError("E_SESSION_NOT_FOUND", session_id)
        excluded = {_text(item) for item in (exclude_row_ids or []) if _text(item)}
        with self._connect() as conn:
            pending = conn.execute(
                "SELECT record_json FROM discovery_rows WHERE session_id = ?"
                " AND confirmation_status IN ('review', 'not_found')"
                " AND adjudication_verdict = '' ORDER BY row_seq",
                (session_id,)).fetchall()
            records = []
            for row in pending:
                payload = _json_load(row["record_json"], {})
                if excluded and _text(payload.get("row_id")) in excluded:
                    continue
                records.append(payload)
            anchors = []
            for row in conn.execute(
                    "SELECT record_json FROM discovery_rows WHERE session_id = ?"
                    " AND confirmation_status = 'confirmed' ORDER BY row_seq"
                    " LIMIT ?", (session_id, max(0, int(max_anchors or 0)))):
                payload = _json_load(row["record_json"], {})
                anchors.append({"row_id": _text(payload.get("row_id")),
                                "title": _text(payload.get("title"))})
        return records, anchors, session["source_name"]

    def apply_adjudication_decisions(self, session_id: str, result_payload) -> dict:
        """把已校验的裁决结论原子写回，并推进游标。

        与前端 ``applyAdjudication`` 完全同一套语义（``decided_by="llm"``、
        ``tier="B"``、元数据非空即覆盖），区别只是这次落的是库：**三种结论都
        记 verdict**——``rejected`` / ``blocked`` 也是结论，只记理由不记 verdict
        会让下一批把它们重新算进待裁决，游标就卡死了。
        """
        decisions = (result_payload or {}).get("decisions") \
            if isinstance(result_payload, dict) else result_payload
        if not isinstance(decisions, list):
            raise ValueError("decisions 必须是列表")
        helpers = _helpers()
        stamp = _now()
        applied = {"confirmed": 0, "recovered": 0, "rejected": 0, "blocked": 0,
                   "approved": 0}
        with self._connect() as conn:
            with self._transaction(conn):
                session = conn.execute(
                    "SELECT sources_json, warnings_json FROM discovery_sessions"
                    " WHERE session_id = ?", (session_id,)).fetchone()
                if session is None:
                    raise DiscoverySessionError("E_SESSION_NOT_FOUND", session_id)
                for decision in decisions:
                    if not isinstance(decision, dict):
                        continue
                    row_id = _text(decision.get("row_id"))
                    if not row_id:
                        continue
                    stored = conn.execute(
                        "SELECT * FROM discovery_rows WHERE session_id = ? AND row_id = ?",
                        (session_id, row_id)).fetchone()
                    if stored is None:
                        continue
                    verdict = _text(decision.get("verdict")).casefold()
                    reason = _text(decision.get("reason"))[:300]
                    entry = self._entry_of(stored, helpers)
                    entry["adjudication_verdict"] = verdict or _text(
                        stored["adjudication_verdict"])
                    entry["adjudication_reason"] = reason or entry["adjudication_reason"]
                    if verdict == "confirmed" and _text(decision.get("doi")):
                        entry["record"] = self._confirmed_record(entry["record"],
                                                                 decision)
                        entry["merge_key"] = "doi:" + _text(entry["record"].get("doi"))
                        applied["confirmed"] += 1
                        if decision.get("recovered"):
                            applied["recovered"] += 1
                    elif verdict == "rejected":
                        applied["rejected"] += 1
                    elif verdict == "blocked":
                        applied["blocked"] += 1
                    else:
                        continue
                    self._update_row(conn, session_id, entry, helpers)
                    applied["approved"] += 1
                counts, tier_counts = self._recount(conn, session_id)
                self._store_counts(conn, session_id, counts, tier_counts,
                                   _json_load(session["sources_json"], []),
                                   _json_load(session["warnings_json"], []), stamp)
                applied.pop("approved", None)
                applied["applied"] = applied["confirmed"] + applied["rejected"] \
                    + applied["blocked"]
                applied["counts"] = counts
                applied["tier_counts"] = tier_counts
                return applied

    @staticmethod
    def _confirmed_record(record: dict, decision: dict) -> dict:
        """采纳一条裁决：DOI + 状态 + ``decided_by`` + 元数据非空覆盖。"""
        patched = dict(record)
        patched["doi"] = _text(decision.get("doi"))
        patched["confirmation_status"] = "confirmed"
        patched["decided_by"] = "llm"
        patched["tier"] = "B"
        meta = decision.get("metadata") if isinstance(decision.get("metadata"), dict) else {}
        for key in ("title", "first_author_family", "journal", "volume", "pages", "kind"):
            value = meta.get(key)
            if isinstance(value, str) and value.strip():
                patched[key] = value.strip()
        authors = meta.get("authors")
        if isinstance(authors, (list, tuple)) and authors:
            patched["authors"] = [str(item) for item in authors if str(item or "").strip()]
        year = meta.get("year")
        if isinstance(year, int) and not isinstance(year, bool):
            patched["year"] = year
        return BibRecord.from_dict(patched).to_dict()

    # -- 导出 ---------------------------------------------------------------

    def export_selected_records(self, session_id: str, selection=None) -> list:
        """按 ``selection`` 取要进 Stage-2 的 ``BibRecord`` 列表。

        三种模式：

        * ``None`` / ``{"mode": "all_confirmed"}`` —— 全部**可入队**的已确认行；
        * ``{"mode": "include_row_ids", "row_ids": [...]}`` —— 只取这些行
          （确认与否由调用方校验，以便沿用既有的 ``E_RECORD_UNCONFIRMED``）；
        * ``{"mode": "exclude_row_ids", "row_ids": [...]}`` —— 可入队的已确认行，
          去掉这些行。

        **Wave 35A：不再硬筛"必须有 DOI"。** 判定改用
        :attr:`BibRecord.is_queueable`——有 DOI、或有平台标识（``cnki:…``）、
        或题名+作者+年份齐全，三者任一即可。中文文献在 M2 接入开放平台之前没有
        DOI，旧口径会把它们整批挡在队列外面，而它们恰恰是最需要归档的那批。

        ``include_row_ids`` 模式**不**在这里过滤：用户点名了就是点名了，
        该不该收由 ``_pipeline_start`` 的 ``E_RECORD_UNCONFIRMED`` 说了算。

        这是"零 413"的主通道：前端只发一个 session_id + 一个 selection，不再把
        1600 条记录塞进请求体。
        """
        mode, wanted = _selection_of(selection)
        if not self.exists:
            return []
        sql = "SELECT record_json FROM discovery_rows WHERE session_id = ?"
        params: list = [session_id]
        if mode == "include_row_ids":
            if not wanted:
                return []
            sql += " AND row_id IN (%s)" % ",".join("?" * len(wanted))
            params.extend(wanted)
        else:
            sql += " AND confirmation_status = 'confirmed'"
            if mode == "exclude_row_ids" and wanted:
                sql += " AND row_id NOT IN (%s)" % ",".join("?" * len(wanted))
                params.extend(wanted)
        sql += " ORDER BY row_seq"
        out: list = []
        with self._connect() as conn:
            for row in conn.execute(sql, params).fetchall():
                try:
                    record = BibRecord.from_dict(_json_load(row["record_json"], {}))
                except (TypeError, ValueError):  # pragma: no cover - 库里只会是合法行
                    continue
                if mode != "include_row_ids" and not record.is_queueable:
                    continue
                out.append(record)
        return out

    def export_selected_dois(self, session_id: str, selection=None) -> list:
        """去重保序的 DOI 列表（大队列「复制 DOI」用，不构造任何记录对象）。

        显式点名（``include_row_ids``）时按点名来、不看确认状态——用户选中的就是
        他要的；其余两种模式只给"已确认且有 DOI"的行，与导出记录同一条口径。
        """
        mode, wanted = _selection_of(selection)
        if not self.exists:
            return []
        sql = "SELECT doi FROM discovery_rows WHERE session_id = ? AND doi <> ''"
        params: list = [session_id]
        if mode == "include_row_ids":
            if not wanted:
                return []
            sql += " AND row_id IN (%s)" % ",".join("?" * len(wanted))
            params.extend(wanted)
        else:
            sql += " AND confirmation_status = 'confirmed'"
            if mode == "exclude_row_ids" and wanted:
                sql += " AND row_id NOT IN (%s)" % ",".join("?" * len(wanted))
                params.extend(wanted)
        sql += " ORDER BY row_seq"
        dois: list = []
        seen: set = set()
        with self._connect() as conn:
            for row in conn.execute(sql, params).fetchall():
                doi = _text(row["doi"])
                if doi and doi.casefold() not in seen:
                    seen.add(doi.casefold())
                    dois.append(doi)
        return dois

    # -- 内部：行读写 -------------------------------------------------------

    def _merge_key_of(self, payload: dict, file_index: int, index: int, source: str,
                      conn, session_id: str) -> str:
        """与 Stage-1 ``_merge_key`` 同一套身份规则，只是序列化成文本。

        ``row:<file_index>:<idx>`` 用文件序号而不是文件名：文件名可能重复
        （两个目录各有一份 ``refs.txt``），序号不会。
        """
        doi = normalize_doi(payload.get("doi"))
        if doi:
            return "doi:" + doi
        # Wave 35A：没有 DOI 但有平台标识时，按 ``ext:<平台>:<id>`` 跨文件合并。
        # 同一份文件里出现两遍同一个 cnki 号仍是两条独立条目（和下面的 title/raw
        # 规则同一条口径：同一来源的重复引用不是合并理由）。
        ids = dict(normalize_external_ids(payload.get("external_ids")))
        for name in EXTERNAL_ID_PRIORITY:
            value = ids.get(name)
            if not value:
                continue
            key = "ext:%s:%s" % (name, value)
            existing = conn.execute(
                "SELECT sources_json FROM discovery_rows WHERE session_id = ?"
                " AND merge_key = ?", (session_id, key)).fetchone()
            if existing is None or source not in _json_load(existing["sources_json"], []):
                return key
            break
        title = _text(payload.get("title"))
        raw = _text(payload.get("raw_citation"))
        if title and raw:
            key = "text:%s\x1f%s" % (title.casefold(), raw.casefold())
            existing = conn.execute(
                "SELECT sources_json FROM discovery_rows WHERE session_id = ?"
                " AND merge_key = ?", (session_id, key)).fetchone()
            # 同一份文件里两条一模一样的无 DOI 引文是两条独立条目。
            if existing is None or source not in _json_load(existing["sources_json"], []):
                return key
        return "row:%d:%d" % (int(file_index), int(index))

    def _candidate_slice(self, record: dict, candidates, helpers) -> list:
        """只有待核实行才留候选（与 ``merge_discovery_records`` 一致）。"""
        if _text(record.get("confirmation_status")) != "review":
            return []
        clean = []
        for item in candidates or ():
            candidate = helpers["sanitize"](item)
            if candidate:
                clean.append(candidate)
            if len(clean) >= helpers["max_candidates"]:
                break
        return clean

    def _entry_of(self, stored, helpers) -> dict:
        """库里一行 → 内存里的合并单元（``record`` 是纯 ``BibRecord`` 字段）。"""
        payload = _json_load(stored["record_json"], {})
        try:
            record = helpers["coerce"](payload).to_dict()
        except (TypeError, ValueError):  # pragma: no cover - 库里只会是合法行
            record = payload
        info = payload.get("search_info")
        return {
            "record": record,
            "sources": _json_load(stored["sources_json"], []),
            "candidates": list(payload.get("candidates") or []),
            "script_note": _text(payload.get("script_note")),
            "row_id": _text(stored["row_id"]),
            "row_seq": int(stored["row_seq"] or 0),
            "merge_key": _text(stored["merge_key"]),
            "adjudication_verdict": _text(stored["adjudication_verdict"]),
            "adjudication_reason": _text(stored["adjudication_reason"]),
            "search_info": dict(info) if isinstance(info, dict) else {},
        }

    def _materialize(self, entry: dict) -> dict:
        """合并单元 → 落到 ``record_json`` 的完整行形状（前端直接吃这个）。"""
        payload = dict(entry["record"])
        status = _text(payload.get("confirmation_status")) or "review"
        payload["row_id"] = entry["row_id"]
        payload["sources"] = list(entry["sources"])
        payload["source_count"] = len(payload["sources"])
        payload["candidates"] = list(entry["candidates"]) if status == "review" else []
        payload["script_note"] = entry["script_note"]
        payload["adjudication_verdict"] = entry["adjudication_verdict"]
        payload["adjudication_reason"] = entry["adjudication_reason"]
        info = entry.get("search_info")
        if isinstance(info, dict) and info:
            payload["search_info"] = dict(info)
        return payload

    def _insert_row(self, conn, session_id: str, entry: dict, helpers) -> None:
        payload = self._materialize(entry)
        conn.execute(
            "INSERT INTO discovery_rows (session_id, row_seq, row_id, merge_key, doi,"
            " doi_key, title, confirmation_status, tier, source_count, sources_json,"
            " adjudication_verdict, adjudication_reason, record_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (session_id, entry["row_seq"], entry["row_id"], entry["merge_key"],
             _text(payload.get("doi")),
             # doi_key：有 DOI 就是 DOI，否则是命名空间键（``cnki:…`` / ``fp:…``），
             # 与 ``BibRecord.item_key`` 同一个口径，搜索与去重都靠它。
             (_text(payload.get("doi")) or "").casefold()
             or _text(payload.get("work_key")),
             _text(payload.get("title")),
             _text(payload.get("confirmation_status")) or "review",
             _text(payload.get("tier")) or "C",
             len(payload["sources"]),
             json.dumps(payload["sources"], ensure_ascii=False),
             entry["adjudication_verdict"], entry["adjudication_reason"],
             json.dumps(payload, ensure_ascii=False)))

    def _update_row(self, conn, session_id: str, entry: dict, helpers) -> None:
        payload = self._materialize(entry)
        conn.execute(
            "UPDATE discovery_rows SET merge_key = ?, doi = ?, doi_key = ?, title = ?,"
            " confirmation_status = ?, tier = ?, source_count = ?, sources_json = ?,"
            " adjudication_verdict = ?, adjudication_reason = ?, record_json = ?"
            " WHERE session_id = ? AND row_id = ?",
            (entry["merge_key"], _text(payload.get("doi")),
             (_text(payload.get("doi")) or "").casefold()
             or _text(payload.get("work_key")),
             _text(payload.get("title")),
             _text(payload.get("confirmation_status")) or "review",
             _text(payload.get("tier")) or "C",
             len(payload["sources"]),
             json.dumps(payload["sources"], ensure_ascii=False),
             entry["adjudication_verdict"], entry["adjudication_reason"],
             json.dumps(payload, ensure_ascii=False),
             session_id, entry["row_id"]))

    # -- 内部：计数与摘要 ---------------------------------------------------

    def _mark_file(self, conn, session_id: str, file_index: int, *,
                   display_name: str | None, status: str, error: str,
                   record_count: int, stamp: str) -> None:
        """文件行 upsert（``UNIQUE(session_id, file_index)`` 是这里的锚）。"""
        name = display_name if display_name is not None else ""
        existing = conn.execute(
            "SELECT id FROM discovery_files WHERE session_id = ? AND file_index = ?",
            (session_id, int(file_index))).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO discovery_files (session_id, file_index, path, display_name,"
                " status, error, record_count, updated_at)"
                " VALUES (?, ?, '', ?, ?, ?, ?, ?)",
                (session_id, int(file_index), name, status, error, int(record_count), stamp))
        else:
            if name:
                conn.execute(
                    "UPDATE discovery_files SET display_name = ?, status = ?, error = ?,"
                    " record_count = ?, updated_at = ? WHERE id = ?",
                    (name, status, error, int(record_count), stamp, existing["id"]))
            else:
                conn.execute(
                    "UPDATE discovery_files SET status = ?, error = ?, record_count = ?,"
                    " updated_at = ? WHERE id = ?",
                    (status, error, int(record_count), stamp, existing["id"]))

    def _recount(self, conn, session_id: str) -> tuple:
        counts = {"total": 0, "confirmed": 0, "review": 0, "not_found": 0}
        tier_counts = {name: 0 for name in ("A", "B", "C", "DIRECT")}
        rows = conn.execute(
            "SELECT confirmation_status AS s, tier AS t, COUNT(*) AS n"
            " FROM discovery_rows WHERE session_id = ? GROUP BY s, t",
            (session_id,)).fetchall()
        for row in rows:
            amount = int(row["n"] or 0)
            counts["total"] += amount
            status = _text(row["s"]) or "review"
            counts[status] = counts.get(status, 0) + amount
            tier = _text(row["t"]) or "C"
            tier_counts[tier] = tier_counts.get(tier, 0) + amount
        return counts, tier_counts

    def _store_counts(self, conn, session_id: str, counts: dict, tier_counts: dict,
                      sources: list, warnings: list, stamp: str) -> None:
        conn.execute(
            "UPDATE discovery_sessions SET counts_json = ?, tier_counts_json = ?,"
            " sources_json = ?, warnings_json = ?,"
            " completed_files = (SELECT COUNT(*) FROM discovery_files"
            "   WHERE session_id = ? AND status = 'done'),"
            " failed_files_count = (SELECT COUNT(*) FROM discovery_files"
            "   WHERE session_id = ? AND status = 'failed'),"
            " updated_at = ? WHERE session_id = ?",
            (json.dumps(counts), json.dumps(tier_counts),
             json.dumps(list(sources), ensure_ascii=False),
             json.dumps(list(warnings), ensure_ascii=False),
             session_id, session_id, stamp, session_id))

    def _count_files(self, session_id: str, statuses) -> int:
        if not self.exists:
            return 0
        with self._connect() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) AS n FROM discovery_files WHERE session_id = ?"
                " AND status IN (%s)" % ",".join("?" * len(statuses)),
                (session_id, *statuses)).fetchone()["n"])

    def _summary(self, session_id: str, conn, *, detail: bool = True) -> dict:
        """会话的对外形状。``detail=False`` 省掉失败文件列表（列表页用）。"""
        row = conn.execute("SELECT * FROM discovery_sessions WHERE session_id = ?",
                           (session_id,)).fetchone()
        if row is None:  # pragma: no cover - 调用方都先取过
            return {}
        counts = _json_load(row["counts_json"],
                            {"total": 0, "confirmed": 0, "review": 0, "not_found": 0})
        tier_counts = _json_load(row["tier_counts_json"],
                                 {"A": 0, "B": 0, "C": 0, "DIRECT": 0})
        files = conn.execute(
            "SELECT file_index, path, display_name, status, error, record_count"
            " FROM discovery_files WHERE session_id = ? ORDER BY file_index",
            (session_id,)).fetchall()
        pending = sum(1 for item in files if item["status"] == "pending")
        options = _json_load(row["options_json"], {})
        search_meta = options.get("search_meta") if isinstance(options, dict) else None
        payload = {
            "session_id": row["session_id"],
            "status": row["status"],
            "source_name": row["source_name"],
            "input_kind": row["input_kind"],
            "resumable": bool(row["resumable"]),
            "options": options,
            "search_meta": search_meta if isinstance(search_meta, dict) else None,
            "total_files": int(row["total_files"] or 0),
            "completed_files": int(row["completed_files"] or 0),
            "failed_files_count": int(row["failed_files_count"] or 0),
            "pending_files": int(pending),
            "counts": counts,
            "tier_counts": tier_counts,
            "sources": _json_load(row["sources_json"], []),
            "warnings": _json_load(row["warnings_json"], []),
            "grobid_used": bool(row["grobid_used"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if detail:
            payload["failed_files"] = [
                {"file_index": int(item["file_index"]), "path": item["path"],
                 "display_name": item["display_name"], "error": item["error"]}
                for item in files if item["status"] == "failed"]
        return payload


def _row_is_queueable(record_json) -> bool:
    """库里一行 → :attr:`BibRecord.is_queueable`（坏行一律当"不可入队"）。"""
    try:
        return BibRecord.from_dict(_json_load(record_json, {})).is_queueable
    except (TypeError, ValueError):  # pragma: no cover - 库里只会是合法行
        return False


def _selection_of(selection) -> tuple[str, list]:
    """``selection`` → ``(mode, row_ids)``；不认识的模式直接报错不猜。"""
    if selection is None:
        return "all_confirmed", []
    if not isinstance(selection, dict):
        raise ValueError("selection 必须是对象")
    mode = _text(selection.get("mode")) or "all_confirmed"
    raw = selection.get("row_ids")
    row_ids = [str(item).strip() for item in (raw or []) if str(item or "").strip()] \
        if isinstance(raw, (list, tuple)) else []
    if mode not in ("all_confirmed", "include_row_ids", "exclude_row_ids"):
        raise ValueError("未知的 selection.mode：%s" % mode)
    if mode != "all_confirmed" and not row_ids:
        raise ValueError("selection.row_ids 不能为空")
    return mode, row_ids


__all__ = [
    "DEFAULT_QUERY_LIMIT",
    "DISCOVERY_DB_FILENAME",
    "DiscoverySessionError",
    "DiscoverySessionStore",
    "FILE_STATUSES",
    "MAX_QUERY_LIMIT",
    "MAX_RETAINED_SESSIONS",
    "ROW_ID_FORMAT",
    "SESSION_STATUSES",
]
