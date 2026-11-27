"""`queue.json` 只读导入（T1 import_batch + T2 import_event [+ v3 的 Request / Attempt]）。

闸门（CONTRACT §2.1，N09/IMP-06/IMP-07）
--------------------------------------
只接受 ``schema_version == "lm.queue.v1"`` 且 ``authoritative`` 为 JSON 字面 ``false``；
任一不符 → ``E_QUEUE_SCHEMA`` / ``E_QUEUE_AUTHORITATIVE``，**整批零写入**（闸门在任何 INSERT 之前）。
本合同**不**为 ``"1.0.0"`` 提供别名或版本映射（J10：该冲突须 Owner 裁定，Executor 不得放宽）；
``"1.0.0"`` 必须先过 ``pregate.queue_adapter.convert()``，转换结果**仍然**要过本模块的完整校验。

两代 schema，一个入口
---------------------
``import_queue()`` 按**库结构**（不是 ``user_version``）分派，因为 v3 合成库的版本号是 3、
v2 是 2，但真正的判据是"这张库有没有 Request 层"：

===========================  =========================================  ============================
库结构                        写入                                       建 Attempt 的方式
===========================  =========================================  ============================
无 ``queue_demand`` 表（v2）  ``import_batch`` / ``import_event`` /        ``tasks.ensure_task``
                             ``doi_identity`` / ``task``（无 demand_id）
有 ``queue_demand`` 且 task  再加 ``queue_demand``，task 带                 ``open_attempt``
有 ``demand_id``/``attempt_seq``（v3）  ``demand_id`` + ``attempt_seq``          （demand 先落，再开 attempt）
===========================  =========================================  ============================

半 v3（有 ``queue_demand`` 但 ``task`` 缺列）→ ``E_SCHEMA_PROFILE_UNSUPPORTED``，**不猜、不降级**。

v3 逐项语义（与 v2 的 ``state_effect`` 完全一致，只是多了两级实体）
-----------------------------------------------------------------
1. 每个条目都写 ``import_event``（INVALID / DUP_IN_BATCH / DUP_IN_HISTORY 也写）；
2. 只有 ``state_effect == 'CREATED_QUEUED'`` 才建 ``doi_identity`` / ``queue_demand`` / ``task``；
3. ``INVALID`` / ``DUP_IN_BATCH``：**不建** identity / demand / task，**留** event；
4. ``DUP_IN_BATCH`` 的 ``state_effect`` 是 ``NO_IDENTITY``，且 ``validate_items`` 强制"同批更早
   有同 DOI 的 CREATED_QUEUED" —— 这正是不变式 I5 的前置条件，所以 I5 不是被 INVALID 冒充的；
5. 同一库同一 DOI 的新需求 → 新 ``queue_demand`` + 新 ``task``（``attempt_seq`` 按 doi 全局递增），
   旧行**一行不改**（旧 VERIFIED 仍是 VERIFIED，旧 demand 仍是 SATISFIED）；
6. ``supersedes_demand_id`` 恒为 NULL：ingest 不替调用方发明"取代关系"，
   该字段由显式 API 填写（见 ``INGEST_V3_CONTRACT.md`` §4）。

事务边界（§D1-C 硬规则 5 的同款要求）
-----------------------------------
一次 ``import_queue()`` = 一个 ``BEGIN IMMEDIATE``。批、事件、身份、需求、尝试**同事务**；
任一步抛错 → 全部回滚（含已经写下的 ``import_batch`` / ``import_event``）。调用方不得已在事务内。

幂等键（三条，缺一条就会重复建实体）
---------------------------------
* ``batch_id = sha256("lm.queue.v1\\0" + norm_path + "\\0" + queue_sha256)``
  → 同 ``(path, bytes)`` 重导：批不重建；
* ``import_event``：``UNIQUE(batch_id,item_id)`` + ``ON CONFLICT DO NOTHING``
  → 重导不重复留痕（``events_written`` 归零）；
* ``queue_demand``：``UNIQUE(batch_id,item_id)``（并由 ``demand_sha256`` 唯一索引二次约束）
  → **只有本次真的插入了 demand 才开 attempt**；重导不会产生第二次 attempt。
  同一 Request 的失败重试是**显式**的 ``open_attempt(demand_id)``，不是重导的副作用。

``queue.json`` **不是**权威：导入只建 ``QUEUED`` 任务，绝不写 artifact/evidence，
也绝不把任务置为非 ``QUEUED`` 态。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3

from . import (
    E_QUEUE_AUTHORITATIVE,
    E_QUEUE_SCHEMA,
    StoreError,
    now_utc,
    tx,
)
from .identity import ensure_identity
from .tasks import ensure_task

QUEUE_SCHEMA = "lm.queue.v1"
DISPOSITIONS = ("ACCEPTED", "DUP_IN_BATCH", "DUP_IN_HISTORY", "INVALID")
_IDENTITY_DISPOSITIONS = ("ACCEPTED", "DUP_IN_HISTORY")

#: 库结构分派结果。**不是** ``user_version`` 的别名：判据是"有没有 Request 层"。
V2_SCHEMA = "v2"
V3_SCHEMA = "v3"

#: API-ONLY：库结构与调用方期望不符 / 半 v3 库。不改变任何冻结合同码。
E_SCHEMA_PROFILE_UNSUPPORTED = "E_SCHEMA_PROFILE_UNSUPPORTED"
#: API-ONLY：``open_attempt`` 的 demand 不存在 / 已 SATISFIED。
E_DEMAND_NOT_FOUND = "E_DEMAND_NOT_FOUND"
E_DEMAND_NOT_OPEN = "E_DEMAND_NOT_OPEN"

_V3_TASK_COLUMNS = ("demand_id", "attempt_seq")


def _norm_path(path: str) -> str:
    return os.path.realpath(os.path.abspath(path)).replace("\\", "/").lower()


def batch_id_for(path: str, queue_sha256: str) -> str:
    material = f"{QUEUE_SCHEMA}\0{_norm_path(path)}\0{queue_sha256}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def demand_sha256(doi_key: str, batch_id: str, item_id: str) -> str:
    """Request 的稳定指纹。

    与 ``pregate.schema_v3.demand_sha256`` **逐字节相同**（同一材料、同一顺序）。
    生产代码不 import ``pregate``（那是验收件，不是依赖），因此两处各有一份；
    ``tests_ingest`` 有一条 parity 用例，公式漂移会立刻变红。
    """
    material = f"{QUEUE_SCHEMA}\0{doi_key}\0{batch_id}\0{item_id}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _bad(detail: str) -> StoreError:
    return StoreError(E_QUEUE_SCHEMA, detail)


def _check_doi(doi, item_id: str) -> str:
    if not isinstance(doi, str):
        raise _bad(f"item {item_id}: doi_key 必须是字符串")
    if len(doi) < 7 or len(doi) > 255:
        raise _bad(f"item {item_id}: doi_key 长度越界 {len(doi)}")
    if doi != doi.lower():
        raise _bad(f"item {item_id}: doi_key 必须小写（doi_identity.CHECK）")
    if " " in doi or "\t" in doi:
        raise _bad(f"item {item_id}: doi_key 不得含空白（doi_identity.CHECK）")
    return doi


def validate_items(items) -> list[dict]:
    """导入前的结构校验：只在**写入前**做，保证闸门失败时零写入。

    这些规则是被冻结 DDL 的 CHECK 逼出来的（doi 形状）与不变式 I5/I6 逼出来的
    （DUP_IN_BATCH 必须有同批更早的 CREATED_QUEUED）。违反 → ``E_QUEUE_SCHEMA``。
    """
    if not isinstance(items, list) or not items:
        raise _bad("items 必须是非空数组")
    seen_ids: set[str] = set()
    created_dois: set[str] = set()
    out: list[dict] = []
    for raw in items:
        if not isinstance(raw, dict):
            raise _bad("item 必须是对象")
        item_id = raw.get("item_id")
        if not isinstance(item_id, str) or not item_id:
            raise _bad("item_id 必须是非空字符串")
        if item_id in seen_ids:
            raise _bad(f"item_id 重复: {item_id}")
        seen_ids.add(item_id)

        disposition = raw.get("disposition")
        if disposition not in DISPOSITIONS:
            raise _bad(f"item {item_id}: disposition 非法 {disposition!r}")

        # 001/002 的产出把 DOI 放在 "key"；冻结夹具用 "doi_key"。两者语义相同，只做字段名适配。
        doi = raw.get("doi_key", raw.get("key"))
        first_seen = raw.get("first_seen_item_id")
        reason = raw.get("reason_code")

        if disposition == "INVALID":
            if doi not in (None, ""):
                raise _bad(f"item {item_id}: INVALID 的 doi_key 必须为 null（import_event.CHECK）")
            if not reason:
                raise _bad(f"item {item_id}: INVALID 必须有 reason_code")
            doi = None
            first_seen = None
            state_effect = "NO_IDENTITY"
        elif disposition == "DUP_IN_BATCH":
            doi = _check_doi(doi, item_id)
            if not first_seen:
                raise _bad(f"item {item_id}: DUP_IN_BATCH 必须有 first_seen_item_id")
            if doi not in created_dois:
                # 否则 I5 立刻失守：NO_IDENTITY 事件找不到同批更早的 CREATED_QUEUED
                raise _bad(f"item {item_id}: DUP_IN_BATCH 之前没有同 doi 的 CREATED_QUEUED")
            state_effect = "NO_IDENTITY"
        else:  # ACCEPTED / DUP_IN_HISTORY
            doi = _check_doi(doi, item_id)
            if doi in created_dois:
                raise _bad(f"item {item_id}: {disposition} 与批内更早的条目重复（应为 DUP_IN_BATCH）")
            if disposition == "DUP_IN_HISTORY":
                if not first_seen:
                    raise _bad(f"item {item_id}: DUP_IN_HISTORY 必须有 first_seen_item_id")
            else:
                first_seen = None  # import_event.CHECK：ACCEPTED 的 first_seen 必为 NULL
            created_dois.add(doi)
            state_effect = "CREATED_QUEUED"

        out.append(
            {
                "item_id": item_id,
                "doi_key": doi,
                "disposition": disposition,
                "first_seen_item_id": first_seen,
                "reason_code": reason if disposition != "ACCEPTED" else None,
                "state_effect": state_effect,
            }
        )
    return out


def load_queue(path: str) -> dict:
    """只读打开 + 闸门 + 结构校验。不产生任何写入。"""
    if not os.path.isfile(path):
        raise StoreError(E_QUEUE_SCHEMA, f"队列文件不存在: {path!r}")
    with open(path, "rb") as fh:
        raw = fh.read()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StoreError(E_QUEUE_SCHEMA, f"不是合法 UTF-8 JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise _bad("顶层必须是对象")

    schema_version = payload.get("schema_version")
    if schema_version != QUEUE_SCHEMA:
        raise StoreError(
            E_QUEUE_SCHEMA,
            f"schema_version 必须是 {QUEUE_SCHEMA!r}，实际 {schema_version!r}（不接受版本映射，J10）",
        )
    # JSON 字面 false 才通过；true / 0 / 缺省一律拒（0 在 Python 里也 is not False）
    if payload.get("authoritative") is not False:
        raise StoreError(
            E_QUEUE_AUTHORITATIVE,
            f"authoritative 必须是 JSON 字面 false，实际 {payload.get('authoritative')!r}",
        )

    items = validate_items(payload.get("items"))
    return {
        "path": os.path.abspath(path),
        "norm_path": _norm_path(path),
        "payload": payload,
        "items": items,
        "queue_sha256": hashlib.sha256(raw).hexdigest(),
        "byte_size": len(raw),
        "declared_stats": payload.get("stats") if isinstance(payload.get("stats"), dict) else None,
    }


# ---------------------------------------------------------------------------
# schema 分派
# ---------------------------------------------------------------------------
def schema_profile(conn: sqlite3.Connection) -> str:
    """读库结构判定 v2 / v3。**只读**，且拒绝"半 v3"而不是猜一个分支。"""
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
    except sqlite3.Error as exc:
        raise StoreError(E_SCHEMA_PROFILE_UNSUPPORTED, f"无法读取库结构: {exc}") from exc
    if "import_batch" not in tables or "task" not in tables:
        raise StoreError(E_SCHEMA_PROFILE_UNSUPPORTED, "不是 litman store 库（缺 import_batch/task）")
    if "queue_demand" not in tables:
        return V2_SCHEMA
    columns = {row[1] for row in conn.execute("PRAGMA table_info(task)")}
    missing = [name for name in _V3_TASK_COLUMNS if name not in columns]
    if missing:
        raise StoreError(
            E_SCHEMA_PROFILE_UNSUPPORTED,
            f"半 v3 库：有 queue_demand 但 task 缺 {missing}；拒绝猜分支",
        )
    return V3_SCHEMA


# ---------------------------------------------------------------------------
# v3：Request（queue_demand）/ Attempt（task）
# ---------------------------------------------------------------------------
def _ensure_demand(
    conn: sqlite3.Connection,
    *,
    doi_key: str,
    batch_id: str,
    item_id: str,
    at: str,
) -> tuple[dict, bool]:
    """幂等插入一条 Request；返回 ``(行, 本次是否真的插入)``。

    幂等键是 ``UNIQUE(batch_id,item_id)``（``demand_sha256`` 是同一事实的第二道唯一索引）。
    ``supersedes_demand_id`` 恒为 NULL —— ingest 不发明取代关系。
    """
    if not conn.in_transaction:
        raise RuntimeError("_ensure_demand 必须在事务内调用")
    sha = demand_sha256(doi_key, batch_id, item_id)
    cur = conn.execute(
        "INSERT INTO queue_demand(doi_key,batch_id,item_id,demand_sha256,state,"
        "satisfied_by_task,supersedes_demand_id,created_at)"
        " VALUES(?,?,?,?,'OPEN',NULL,NULL,?) ON CONFLICT DO NOTHING",
        (doi_key, batch_id, item_id, sha, at),
    )
    row = conn.execute(
        "SELECT * FROM queue_demand WHERE batch_id=? AND item_id=?", (batch_id, item_id)
    ).fetchone()
    if row is None:
        raise StoreError(E_DEMAND_NOT_FOUND, f"demand 写入后读不回: batch={batch_id} item={item_id}")
    return dict(row), bool(cur.rowcount)


def _open_attempt(conn: sqlite3.Connection, demand_id: int, *, at: str) -> dict:
    """在**调用方事务内**为 Request 开一次 Attempt（``attempt_seq`` 按 doi 全局递增）。"""
    if not conn.in_transaction:
        raise RuntimeError("_open_attempt 必须在事务内调用")
    demand = conn.execute("SELECT * FROM queue_demand WHERE demand_id=?", (demand_id,)).fetchone()
    if demand is None:
        raise StoreError(E_DEMAND_NOT_FOUND, f"demand_id={demand_id} 不存在")
    if demand["state"] != "OPEN":
        # 已 SATISFIED 的 Request 不应再被重取：新需求必须建新 demand（D0-A 规则 1/3）。
        raise StoreError(
            E_DEMAND_NOT_OPEN,
            f"demand_id={demand_id} 状态为 {demand['state']}，不能再开 Attempt",
        )
    seq = int(
        conn.execute(
            "SELECT COALESCE(max(attempt_seq),0)+1 FROM task WHERE doi_key=?", (demand["doi_key"],)
        ).fetchone()[0]
    )
    cur = conn.execute(
        "INSERT INTO task(doi_key,demand_id,attempt_seq,state,origin_batch_id,created_at,updated_at)"
        " VALUES(?,?,?,'QUEUED',?,?,?)",
        (demand["doi_key"], int(demand_id), seq, demand["batch_id"], at, at),
    )
    return {
        "task_id": int(cur.lastrowid),
        "demand_id": int(demand_id),
        "doi_key": demand["doi_key"],
        "attempt_seq": seq,
        "state": "QUEUED",
    }


def open_attempt(conn: sqlite3.Connection, demand_id: int, *, at: str | None = None) -> dict:
    """v3 业务入口：同一 Request 的**显式**重试（失败重试，``demand_id`` 不变、``attempt_seq+1``）。

    与 ``import_queue`` 的关系：导入只在"本次真的新建 demand"时开第一次 Attempt；
    之后的每一次重试都由本函数显式发起。二者都不允许跨 Request 复用 ``attempt_seq``。
    调用方若已在事务内则复用该事务（便于和 artifact/transition 一起提交）。
    """
    if schema_profile(conn) != V3_SCHEMA:
        raise StoreError(
            E_SCHEMA_PROFILE_UNSUPPORTED,
            "open_attempt 只适用于 v3 库：v2 没有 queue_demand / demand_id（一 DOI 一 task）",
        )
    if conn.in_transaction:
        return _open_attempt(conn, demand_id, at=at or now_utc())
    with tx(conn):
        return _open_attempt(conn, demand_id, at=at or now_utc())


# ---------------------------------------------------------------------------
# 逐项写入（两代 schema 的唯一分叉点）
# ---------------------------------------------------------------------------
def _write_event(conn: sqlite3.Connection, batch_id: str, item: dict, stamp: str) -> int:
    cur = conn.execute(
        "INSERT INTO import_event(batch_id,item_id,doi_key,reason_code,first_seen_item_id,"
        "disposition,state_effect,recorded_at) VALUES(?,?,?,?,?,?,?,?)"
        " ON CONFLICT(batch_id,item_id) DO NOTHING",
        (
            batch_id,
            item["item_id"],
            item["doi_key"],
            item["reason_code"],
            item["first_seen_item_id"],
            item["disposition"],
            item["state_effect"],
            stamp,
        ),
    )
    return int(cur.rowcount)


def _write_batch(conn: sqlite3.Connection, queue: dict, batch_id: str, stamp: str) -> bool:
    exists = conn.execute("SELECT 1 FROM import_batch WHERE batch_id=?", (batch_id,)).fetchone()
    if exists is not None:
        return False
    conn.execute(
        "INSERT INTO import_batch(batch_id,source_path,queue_sha256,queue_schema,"
        "authoritative,imported_at) VALUES(?,?,?,?,0,?)"
        " ON CONFLICT DO NOTHING",
        (batch_id, queue["norm_path"], queue["queue_sha256"], QUEUE_SCHEMA, stamp),
    )
    # 并发下 ON CONFLICT 可能吞掉插入；以"读得回"为准，不假装自己建了批。
    return conn.execute("SELECT 1 FROM import_batch WHERE batch_id=?", (batch_id,)).fetchone() is not None


def _import_items_v2(
    conn: sqlite3.Connection,
    items: list[dict],
    batch_id: str,
    stamp: str,
    stats: dict,
) -> None:
    """v2：一 DOI 一 task。逻辑与改造前逐字一致（v2 回归用例守着）。"""
    for item in items:
        if _write_event(conn, batch_id, item, stamp):
            stats["events_written"] += 1
        stats[item["disposition"].lower()] += 1

        if item["state_effect"] != "CREATED_QUEUED":
            stats["skipped"].append(
                {
                    "item_id": item["item_id"],
                    "doi_key": item["doi_key"],
                    "disposition": item["disposition"],
                    "state_effect": item["state_effect"],
                }
            )
            continue  # DUP_IN_BATCH / INVALID：不建身份、不建任务，但事件已留痕

        first_seen = item["first_seen_item_id"] or item["item_id"]
        if ensure_identity(conn, item["doi_key"], first_seen, batch_id, stamp):
            stats["identity_created"] += 1
            if ensure_task(conn, item["doi_key"], batch_id, stamp):
                stats["tasks_created"] += 1
                task_id = conn.execute(
                    "SELECT task_id FROM task WHERE doi_key=?", (item["doi_key"],)
                ).fetchone()[0]
                stats["created"].append(
                    {
                        "item_id": item["item_id"],
                        "doi_key": item["doi_key"],
                        "task_id": int(task_id),
                        "demand_id": None,
                        "attempt_seq": None,
                    }
                )


def _import_items_v3(
    conn: sqlite3.Connection,
    items: list[dict],
    batch_id: str,
    stamp: str,
    stats: dict,
) -> None:
    """v3：CREATED_QUEUED → identity + demand + attempt（三者同事务）。"""
    for item in items:
        if _write_event(conn, batch_id, item, stamp):
            stats["events_written"] += 1
        stats[item["disposition"].lower()] += 1

        if item["state_effect"] != "CREATED_QUEUED":
            # INVALID / DUP_IN_BATCH：只留 import_event。I5 的样本正是这里的 DUP_IN_BATCH。
            stats["skipped"].append(
                {
                    "item_id": item["item_id"],
                    "doi_key": item["doi_key"],
                    "disposition": item["disposition"],
                    "state_effect": item["state_effect"],
                }
            )
            continue

        first_seen = item["first_seen_item_id"] or item["item_id"]
        if ensure_identity(conn, item["doi_key"], first_seen, batch_id, stamp):
            stats["identity_created"] += 1

        demand, created = _ensure_demand(
            conn,
            doi_key=item["doi_key"],
            batch_id=batch_id,
            item_id=item["item_id"],
            at=stamp,
        )
        if not created:
            # 重导：demand 已在，**不再开 attempt**（否则同一次导入会凭空多出第 2 次尝试）。
            continue
        stats["demands_created"] += 1
        attempt = _open_attempt(conn, int(demand["demand_id"]), at=stamp)
        stats["tasks_created"] += 1
        stats["created"].append(
            {
                "item_id": item["item_id"],
                "doi_key": item["doi_key"],
                "task_id": attempt["task_id"],
                "demand_id": attempt["demand_id"],
                "attempt_seq": attempt["attempt_seq"],
            }
        )


def import_queue(
    conn: sqlite3.Connection,
    path: str,
    *,
    at: str | None = None,
    expect_schema: str | None = None,
) -> dict:
    """整批导入（单事务）。返回本次调用的计数、批次信息与逐项结果。

    ``expect_schema`` 可选 ``"v2"`` / ``"v3"``：调用方声明期望的库结构，不符即拒
    （``E_SCHEMA_PROFILE_UNSUPPORTED``，零写入）。默认 ``None`` = 按库结构自动分派。

    返回的 ``status`` 是给编排层的单一判据：
    ``IMPORTED``（至少建了一个 Attempt）/ ``REJECTED_NO_IDENTITY``（全批无 CREATED_QUEUED）。
    """
    queue = load_queue(path)  # 闸门在事务与任何写之前，且没有参数可以跳过它
    profile = schema_profile(conn)
    if expect_schema is not None and expect_schema != profile:
        raise StoreError(
            E_SCHEMA_PROFILE_UNSUPPORTED,
            f"库结构是 {profile!r}，调用方声明 {expect_schema!r}；拒绝在错误结构上写",
        )
    batch_id = batch_id_for(path, queue["queue_sha256"])
    stamp = at or now_utc()

    stats = {
        "ok": True,
        "batch_id": batch_id,
        "source_path": queue["path"],
        "norm_path": queue["norm_path"],
        "queue_sha256": queue["queue_sha256"],
        "schema_version": QUEUE_SCHEMA,
        "schema_profile": profile,
        "authoritative": queue["payload"].get("authoritative"),
        "batch_created": False,
        "items": len(queue["items"]),
        "events_written": 0,
        "identity_created": 0,
        "demands_created": 0,
        "tasks_created": 0,
        "accepted": 0,
        "dup_in_batch": 0,
        "dup_in_history": 0,
        "invalid": 0,
        "created": [],
        "skipped": [],
        "declared_stats": queue["declared_stats"],
    }

    with tx(conn):
        stats["batch_created"] = _write_batch(conn, queue, batch_id, stamp)
        writer = _import_items_v3 if profile == V3_SCHEMA else _import_items_v2
        writer(conn, queue["items"], batch_id, stamp, stats)

    # status 由**队列语义**决定，不由"本次调用新增了几行"决定：
    # 重导同一批时 created 为空，但这份队列里确实有可建任务项，语义仍是 IMPORTED。
    has_creatable = any(it["state_effect"] == "CREATED_QUEUED" for it in queue["items"])
    stats["status"] = "IMPORTED" if has_creatable else "REJECTED_NO_IDENTITY"
    stats["replayed"] = (not stats["batch_created"]) and stats["events_written"] == 0
    return stats


# ---------------------------------------------------------------------------
# v3 审计：import_event 与实体是否互相印证（只读，不修数据）
# ---------------------------------------------------------------------------
#: 四条检查，每条都是**单条 SELECT**（因此可以用 ``WITH <表> AS (…)`` 前缀做敏感性测试）。
AUDIT_SQL: dict[str, str] = {
    # 声明 CREATED_QUEUED 的事件必须有一条同批同 item 的 demand
    "created_event_without_demand": """
        SELECT count(*) FROM import_event e
         WHERE e.state_effect='CREATED_QUEUED'
           AND NOT EXISTS(SELECT 1 FROM queue_demand d
                           WHERE d.batch_id=e.batch_id AND d.item_id=e.item_id)
    """,
    # 且该 demand 必须至少有一个 attempt（同 doi）
    "created_event_without_attempt": """
        SELECT count(*) FROM import_event e
         WHERE e.state_effect='CREATED_QUEUED'
           AND NOT EXISTS(SELECT 1 FROM queue_demand d
                            JOIN task t ON t.demand_id=d.demand_id
                           WHERE d.batch_id=e.batch_id AND d.item_id=e.item_id
                             AND t.doi_key=e.doi_key)
    """,
    # NO_IDENTITY 的事件不得有 demand（否则"没建身份"就是谎报）
    "no_identity_event_with_demand": """
        SELECT count(*) FROM import_event e
         WHERE e.state_effect='NO_IDENTITY'
           AND EXISTS(SELECT 1 FROM queue_demand d
                       WHERE d.batch_id=e.batch_id AND d.item_id=e.item_id)
    """,
    # 反向：每条 demand 必须有一条与之对应的 CREATED_QUEUED 事件
    "demand_without_created_event": """
        SELECT count(*) FROM queue_demand d
         WHERE NOT EXISTS(SELECT 1 FROM import_event e
                           WHERE e.batch_id=d.batch_id AND e.item_id=d.item_id
                             AND e.state_effect='CREATED_QUEUED' AND e.doi_key=d.doi_key)
    """,
}


def audit_ingest(conn: sqlite3.Connection) -> dict:
    """v3 上核对"事件 ↔ 实体"是否一致。返回逐项违规数；``ok`` = 全为 0。"""
    if schema_profile(conn) != V3_SCHEMA:
        raise StoreError(E_SCHEMA_PROFILE_UNSUPPORTED, "audit_ingest 只适用于 v3 库")
    checks = {}
    for name, sql in AUDIT_SQL.items():
        violations = int(conn.execute(sql).fetchone()[0])
        checks[name] = {"violations": violations, "ok": violations == 0}
    return {"ok": all(c["ok"] for c in checks.values()), "checks": checks}


def dump_table_counts(conn: sqlite3.Connection) -> dict:
    tables = (
        "import_batch",
        "import_event",
        "doi_identity",
        "task",
        "artifact",
        "evidence",
        "state_transition",
        "runtime_fact",
    )
    return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}
