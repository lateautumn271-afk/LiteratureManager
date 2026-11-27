"""DOI 身份记录（T3）：只增不改不删、幂等 upsert。

**为什么不用 ``INSERT OR REPLACE`` / 纯 ``ON CONFLICT DO NOTHING``**
-----------------------------------------------------------------
``trg_identity_ins_once`` 是 BEFORE INSERT 触发器，重复键时它 ``RAISE(ABORT)``；
实测 ``INSERT … ON CONFLICT DO NOTHING`` **不会**吞掉触发器抛出的 ABORT
（冲突解析发生在 BEFORE 触发器之后），因此单靠 ON CONFLICT 无法实现幂等。
所以这里在同一 ``BEGIN IMMEDIATE`` 事务内**先查后插**：写锁已持有，不存在竞态。
``ON CONFLICT DO NOTHING`` 仍然保留作为第二道腰带，但正常情况下走不到。

同理禁止 ``ON CONFLICT DO UPDATE``：它会改写 ``first_seen_item_id``，
使"这个 DOI 第一次在哪出现"永久失真（J1、N07）。
"""

from __future__ import annotations

import sqlite3

from . import now_utc


def identity_exists(conn: sqlite3.Connection, doi_key: str) -> bool:
    return conn.execute("SELECT 1 FROM doi_identity WHERE doi_key=?", (doi_key,)).fetchone() is not None


def get_identity(conn: sqlite3.Connection, doi_key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM doi_identity WHERE doi_key=?", (doi_key,)).fetchone()


def ensure_identity(
    conn: sqlite3.Connection,
    doi_key: str,
    first_seen_item_id: str,
    batch_id: str,
    created_at: str | None = None,
) -> bool:
    """返回 True 表示本次真的插入了身份行；False 表示已存在（幂等命中）。

    只能在调用方已开启的事务内调用。
    """
    if not conn.in_transaction:
        raise RuntimeError("ensure_identity 必须在事务内调用（BEGIN IMMEDIATE 后）")
    row = conn.execute(
        "SELECT first_seen_item_id FROM doi_identity WHERE doi_key=?", (doi_key,)
    ).fetchone()
    if row is not None:
        return False
    conn.execute(
        "INSERT INTO doi_identity(doi_key,first_seen_item_id,first_seen_batch_id,created_at)"
        " VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
        (doi_key, first_seen_item_id, batch_id, created_at or now_utc()),
    )
    return True
