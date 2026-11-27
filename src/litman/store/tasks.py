"""任务状态机（T4 task + T5 state_transition）。

写入顺序是合同 §1.4 的硬约束：
    INSERT artifact → INSERT evidence → INSERT state_transition(evidence_id) → UPDATE task.state

``trg_task_upd_logged`` 要求"先写日志再改态"：写反了**合法**迁移也会被拒
（``E_STATE_WRITE_UNLOGGED``）。``trg_trans_needs_evidence`` 使"先置 VERIFIED、
稍后补证据"永久不可行（J6 第 1、2 处代价）。
"""

from __future__ import annotations

import sqlite3

from . import (
    E_ABSORBING,
    E_BACKWARD,
    E_ACTOR_REQUIRED,
    E_NO_ARTIFACT,
    E_NO_EVIDENCE,
    E_REASON_REQUIRED,
    E_SELF_TRANSITION,
    E_SKIP,
    E_TASK_NOT_FOUND,
    E_TRANSITION_NOT_ALLOWED,
    StoreError,
    check_actor,
    check_principal,
    now_utc,
    tx,
)

STATES = ("QUEUED", "CLAIMED", "FETCHED", "VERIFIED", "REJECTED")
TERMINAL = frozenset({"VERIFIED"})  # 唯一终态（REJECTED 非终态，唯一出边 REJECTED→QUEUED）

# PS003_SCHEMA.md §4.1 穷举表 / PS003_EXPECTATIONS.json transitions.matrix 的逐格镜像。
# None = 允许（仍须过 §4.2 前置）；字符串 = 该格的拒绝码。
MATRIX: dict[tuple[str, str], str | None] = {
    ("QUEUED", "QUEUED"): E_SELF_TRANSITION,
    ("QUEUED", "CLAIMED"): None,
    ("QUEUED", "FETCHED"): E_TRANSITION_NOT_ALLOWED,
    ("QUEUED", "VERIFIED"): E_SKIP,
    ("QUEUED", "REJECTED"): None,
    ("CLAIMED", "QUEUED"): None,
    ("CLAIMED", "CLAIMED"): E_SELF_TRANSITION,
    ("CLAIMED", "FETCHED"): None,
    ("CLAIMED", "VERIFIED"): E_SKIP,
    ("CLAIMED", "REJECTED"): None,
    ("FETCHED", "QUEUED"): E_BACKWARD,
    ("FETCHED", "CLAIMED"): E_BACKWARD,
    ("FETCHED", "FETCHED"): E_SELF_TRANSITION,
    ("FETCHED", "VERIFIED"): None,
    ("FETCHED", "REJECTED"): None,
    ("VERIFIED", "QUEUED"): E_ABSORBING,
    ("VERIFIED", "CLAIMED"): E_ABSORBING,
    ("VERIFIED", "FETCHED"): E_ABSORBING,
    ("VERIFIED", "VERIFIED"): E_ABSORBING,
    ("VERIFIED", "REJECTED"): E_ABSORBING,
    ("REJECTED", "QUEUED"): None,
    ("REJECTED", "CLAIMED"): E_SKIP,
    ("REJECTED", "FETCHED"): E_SKIP,
    ("REJECTED", "VERIFIED"): E_SKIP,
    ("REJECTED", "REJECTED"): E_SELF_TRANSITION,
}
LEGAL_EDGES = frozenset(pair for pair, code in MATRIX.items() if code is None)


def explain(from_state: str, to_state: str) -> str | None:
    """返回 None 表示矩阵允许，否则返回该格的拒绝码。未知状态按 §4.1 兜底拒绝。"""
    if (from_state, to_state) in MATRIX:
        return MATRIX[(from_state, to_state)]
    return E_TRANSITION_NOT_ALLOWED


def get_task(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        raise StoreError(E_TASK_NOT_FOUND, f"task_id={task_id} 不存在")
    return row


def ensure_task(
    conn: sqlite3.Connection, doi_key: str, batch_id: str, created_at: str | None = None
) -> bool:
    """幂等建任务（初始态必为 QUEUED）。返回 True 表示本次新建。"""
    if not conn.in_transaction:
        raise RuntimeError("ensure_task 必须在事务内调用")
    row = conn.execute("SELECT 1 FROM task WHERE doi_key=?", (doi_key,)).fetchone()
    if row is not None:
        return False
    stamp = created_at or now_utc()
    conn.execute(
        "INSERT INTO task(doi_key,state,origin_batch_id,created_at,updated_at)"
        " VALUES(?, 'QUEUED', ?, ?, ?)",
        (doi_key, batch_id, stamp, stamp),
    )
    return True


def _check_preconditions(
    conn: sqlite3.Connection,
    task: sqlite3.Row,
    to_state: str,
    reason_code: str | None,
    evidence_id: int | None,
) -> None:
    """§4.2 前置。DB 侧各有对应触发器；这里先给出同一个码（错误信息更可读）。"""
    if to_state == "REJECTED" and not reason_code:
        raise StoreError(E_REASON_REQUIRED, "to=REJECTED 必须给 reason_code")
    if to_state == "QUEUED" and task["state"] == "CLAIMED":
        if reason_code not in ("LEASE_RELEASED", "LEASE_EXPIRED"):
            raise StoreError(E_REASON_REQUIRED, "CLAIMED→QUEUED 需 LEASE_RELEASED/LEASE_EXPIRED")
    if to_state == "QUEUED" and task["state"] == "REJECTED":
        if reason_code != "REOPEN":
            raise StoreError(E_REASON_REQUIRED, "REJECTED→QUEUED 需 reason_code='REOPEN'")
    if to_state == "FETCHED":
        has = conn.execute("SELECT 1 FROM artifact WHERE task_id=?", (task["task_id"],)).fetchone()
        if has is None:
            raise StoreError(E_NO_ARTIFACT, "CLAIMED→FETCHED 前必须已有 artifact 行")
    if to_state == "VERIFIED":
        if evidence_id is None:
            raise StoreError(E_NO_EVIDENCE, "FETCHED→VERIFIED 必须带 evidence_id")
        row = conn.execute(
            "SELECT 1 FROM evidence WHERE evidence_id=? AND task_id=?",
            (evidence_id, task["task_id"]),
        ).fetchone()
        if row is None:
            raise StoreError(E_NO_EVIDENCE, f"evidence_id={evidence_id} 不属于该任务")


def write_transition(
    conn: sqlite3.Connection,
    task: sqlite3.Row,
    to_state: str,
    *,
    actor: str,
    reason_code: str | None = None,
    evidence_id: int | None = None,
    claim_actor: bool = False,
    at: str | None = None,
) -> dict:
    """在**调用方已开启的事务**内写日志再改态（合同 §1.4 的顺序）。"""
    if not conn.in_transaction:
        raise RuntimeError("write_transition 必须在事务内调用")
    check_actor(actor)
    stamp = at or now_utc()
    task_id = task["task_id"]
    from_state = task["state"]
    code = explain(from_state, to_state)
    if code is not None:
        raise StoreError(code, f"{from_state}→{to_state} 违反 §4.1")
    _check_preconditions(conn, task, to_state, reason_code, evidence_id)
    cur = conn.execute(
        "INSERT INTO state_transition(task_id,from_state,to_state,actor,reason_code,evidence_id,at)"
        " VALUES(?,?,?,?,?,?,?)",
        (task_id, from_state, to_state, actor, reason_code, evidence_id, stamp),
    )
    transition_id = cur.lastrowid
    if claim_actor:
        conn.execute(
            "UPDATE task SET state=?, claimed_by=?, updated_at=? WHERE task_id=?",
            (to_state, actor, stamp, task_id),
        )
    else:
        conn.execute(
            "UPDATE task SET state=?, updated_at=? WHERE task_id=?",
            (to_state, stamp, task_id),
        )
    return {
        "task_id": task_id,
        "from_state": from_state,
        "to_state": to_state,
        "transition_id": transition_id,
        "evidence_id": evidence_id,
        "at": stamp,
    }


def transition(
    conn: sqlite3.Connection,
    task_id: int,
    to_state: str,
    *,
    actor: str,
    reason_code: str | None = None,
    evidence_id: int | None = None,
    claim_actor: bool = False,
    at: str | None = None,
) -> dict:
    """执行一次迁移：矩阵校验 → §4.2 前置 → 写日志 → 改物化态（同一事务）。"""
    with tx(conn):
        task = get_task(conn, task_id)
        return write_transition(
            conn,
            task,
            to_state,
            actor=actor,
            reason_code=reason_code,
            evidence_id=evidence_id,
            claim_actor=claim_actor,
            at=at,
        )


# --- 8 条合法边的语义包装 --------------------------------------------------
def claim(conn, task_id: int, *, actor: str, at: str | None = None) -> dict:
    """a：QUEUED→CLAIMED，claimed_by := actor。"""
    return transition(conn, task_id, "CLAIMED", actor=actor, claim_actor=True, at=at)


def release(conn, task_id: int, *, actor: str, reason: str, at: str | None = None) -> dict:
    """c：CLAIMED→QUEUED，reason ∈ {LEASE_RELEASED, LEASE_EXPIRED}。"""
    if not reason:
        raise StoreError(E_REASON_REQUIRED, "release 必须给 reason")
    return transition(conn, task_id, "QUEUED", actor=actor, reason_code=reason, at=at)


def mark_fetched(conn, task_id: int, *, actor: str, at: str | None = None) -> dict:
    """d：CLAIMED→FETCHED，要求已有 artifact 行（产物先落盘、再提交 DB）。"""
    return transition(conn, task_id, "FETCHED", actor=actor, at=at)


def mark_verified(
    conn, task_id: int, *, actor: str, evidence_id: int, at: str | None = None
) -> dict:
    """e：FETCHED→VERIFIED。独立调用会被 trg_trans_needs_evidence 兜住；正常入口是 evidence.verify。"""
    return transition(
        conn, task_id, "VERIFIED", actor=actor, evidence_id=evidence_id, at=at
    )


def reject(conn, task_id: int, *, actor: str, reason: str, at: str | None = None) -> dict:
    """b：*→REJECTED，必须有 reason_code。

    v2（勘误 D5/D6）：**不写 claimed_by** —— 未领取的任务否决后 `claimed_by` 仍为 NULL。
    actor 先过 `check_principal`，形状不合时把 `E_BAD_PRINCIPAL` 归一为 `E_ACTOR_REQUIRED`，
    与 `trg_trans_actor` 同码（同一份坏输入不应在两个入口给出两个码，H3-N5）。
    """
    if not reason:
        raise StoreError(E_REASON_REQUIRED, "reject 必须给 reason")
    try:
        check_principal(actor, "actor")
    except StoreError as exc:
        raise StoreError(E_ACTOR_REQUIRED, exc.detail, exc) from exc
    return transition(conn, task_id, "REJECTED", actor=actor, reason_code=reason, at=at)


def reopen(conn, task_id: int, *, actor: str, at: str | None = None) -> dict:
    """f：REJECTED→QUEUED，reason 固定 REOPEN。"""
    if not actor or not actor.strip():
        raise StoreError(E_ACTOR_REQUIRED, "actor 不能为空")
    return transition(conn, task_id, "QUEUED", actor=actor, reason_code="REOPEN", at=at)
