"""LM-PS-003 · 合成 SQLite 持久任务核心。

诚实边界（CONTRACT §0，用户点名）
--------------------------------
本包**只能**保证"通过本包 API 无法绕过状态机"。
**不得**、也**没有**宣称同账户恶意改写数据库文件已被 OS 级防护阻断：
能执行任意 SQL 或直接改写 .db 字节者，可用 ``PRAGMA writable_schema``、
伪造页、整文件替换绕过全部约束与触发器，均不在防护面内。
同理，本包也**不**宣称能阻止"同一进程内先自己抓产物、再换个 principal 自证"
（artifact 无 produced_by 列，见 JOINT J8）。

错误码分层
----------
* ``E_*``：冻结合同里点名的码（触发器 ``RAISE(ABORT,'E_*')`` 的文本即码）。
* ``SQLITE_CONSTRAINT_*``：冻结期望里点名的 SQLite 约束码（CHECK / FOREIGNKEY）。
* 其余 ``E_*``（本模块下方标注 API-ONLY）是合同留白处由实现补的 API 层码，
  不改变任何冻结期望，仅在 API 误用时出现。
"""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import contextmanager

SCHEMA_VERSION = 2
STORE_CONTRACT = "PS003_SCHEMA/2"

# ---------------------------------------------------------------------------
# 冻结码（触发器 / 约束）
# ---------------------------------------------------------------------------
E_INITIAL_STATE = "E_INITIAL_STATE"
E_TRANSITION_NOT_ALLOWED = "E_TRANSITION_NOT_ALLOWED"
E_FROM_MISMATCH = "E_FROM_MISMATCH"
E_NO_EVIDENCE = "E_NO_EVIDENCE"
E_REASON_REQUIRED = "E_REASON_REQUIRED"
E_STATE_WRITE_UNLOGGED = "E_STATE_WRITE_UNLOGGED"
E_IMMUTABLE = "E_IMMUTABLE"
E_DUP_IDENTITY = "E_DUP_IDENTITY"
E_HASH_MISMATCH = "E_HASH_MISMATCH"
E_SELF_VERIFY = "E_SELF_VERIFY"
E_DELETE_FORBIDDEN = "E_DELETE_FORBIDDEN"
E_SELF_TRANSITION = "E_SELF_TRANSITION"
E_SKIP = "E_SKIP"
E_BACKWARD = "E_BACKWARD"
E_ABSORBING = "E_ABSORBING"
# v2 新增触发器码（勘误 D1/D4/D6/D10）
E_SUPERSEDE_CONFLICT = "E_SUPERSEDE_CONFLICT"
E_CLAIMED_BY_FORGED = "E_CLAIMED_BY_FORGED"

# 合同 §2.1 / §5 点名的 API 码
E_QUEUE_SCHEMA = "E_QUEUE_SCHEMA"
E_QUEUE_AUTHORITATIVE = "E_QUEUE_AUTHORITATIVE"
E_PATH_ESCAPE = "E_PATH_ESCAPE"
E_PRODUCT_MISSING = "E_PRODUCT_MISSING"
E_RUNTIME_FACT_MISSING = "E_RUNTIME_FACT_MISSING"

# API-ONLY：合同留白处的守卫码（不改变任何冻结期望）
E_RUNTIME_FACT_MISMATCH = "E_RUNTIME_FACT_MISMATCH"
E_ACTOR_REQUIRED = "E_ACTOR_REQUIRED"
E_BAD_PRINCIPAL = "E_BAD_PRINCIPAL"
E_TASK_NOT_FOUND = "E_TASK_NOT_FOUND"
E_NO_ARTIFACT = "E_NO_ARTIFACT"
E_MIGRATION_FAILED = "E_MIGRATION_FAILED"
# v2 API/D6/D8/D9 新码（勘误 §0：API-ONLY）
E_FROZEN_DIR = "E_FROZEN_DIR"
E_SCHEMA_VERSION_UNSUPPORTED = "E_SCHEMA_VERSION_UNSUPPORTED"
E_MIGRATION_OP_INVALID = "E_MIGRATION_OP_INVALID"
E_MIGRATION_OP_FORBIDDEN = "E_MIGRATION_OP_FORBIDDEN"

TRIGGER_CODES = frozenset(
    {
        E_INITIAL_STATE,
        E_TRANSITION_NOT_ALLOWED,
        E_FROM_MISMATCH,
        E_NO_EVIDENCE,
        E_REASON_REQUIRED,
        E_STATE_WRITE_UNLOGGED,
        E_IMMUTABLE,
        E_DUP_IDENTITY,
        E_HASH_MISMATCH,
        E_SELF_VERIFY,
        E_DELETE_FORBIDDEN,
        E_SELF_TRANSITION,
        E_SKIP,
        E_BACKWARD,
        E_ABSORBING,
        E_SUPERSEDE_CONFLICT,
        E_ACTOR_REQUIRED,
        E_CLAIMED_BY_FORGED,
    }
)

_EXT_CODES = {
    sqlite3.SQLITE_CONSTRAINT_CHECK: "SQLITE_CONSTRAINT_CHECK",
    sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY: "SQLITE_CONSTRAINT_FOREIGNKEY",
    sqlite3.SQLITE_CONSTRAINT_UNIQUE: "SQLITE_CONSTRAINT_UNIQUE",
    sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY: "SQLITE_CONSTRAINT_PRIMARYKEY",
    sqlite3.SQLITE_CONSTRAINT_NOTNULL: "SQLITE_CONSTRAINT_NOTNULL",
    sqlite3.SQLITE_CONSTRAINT_TRIGGER: "SQLITE_CONSTRAINT_TRIGGER",
    3091: "SQLITE_CONSTRAINT_DATATYPE",  # SQLITE_CONSTRAINT_DATATYPE，Python 未导出该常量
    sqlite3.SQLITE_CONSTRAINT: "SQLITE_CONSTRAINT",
}

_BASE_CODES = {
    sqlite3.SQLITE_ERROR: "SQLITE_ERROR",
    sqlite3.SQLITE_BUSY: "SQLITE_BUSY",
    sqlite3.SQLITE_LOCKED: "SQLITE_LOCKED",
    sqlite3.SQLITE_CORRUPT: "SQLITE_CORRUPT",
    sqlite3.SQLITE_READONLY: "SQLITE_READONLY",
    sqlite3.SQLITE_MISUSE: "SQLITE_MISUSE",
    sqlite3.SQLITE_IOERR: "SQLITE_IOERR",
}

_E_RE = re.compile(r"\bE_[A-Z][A-Z_]+\b")


class StoreError(Exception):
    """统一的失败面：``code`` 是契约码，``detail`` 给人看。"""

    def __init__(self, code: str, detail: str = "", cause: BaseException | None = None):
        self.code = code
        self.detail = detail
        self.cause = cause
        super().__init__(f"{code}: {detail}" if detail else code)

    def as_dict(self) -> dict:
        return {"ok": False, "code": self.code, "detail": self.detail}


def error_code(exc: BaseException) -> str:
    """把任意 sqlite3 异常归一成契约码 / SQLite 约束码。

    触发器码优先（``RAISE(ABORT,'E_X')`` 的文本就是码）；否则按 extended result code 映射。
    """
    if isinstance(exc, StoreError):
        return exc.code
    msg = str(exc)
    match = _E_RE.search(msg)
    if match:
        return match.group(0)
    ext = getattr(exc, "sqlite_errorcode", None)
    if ext in _EXT_CODES:
        return _EXT_CODES[ext]
    if ext is not None:
        base = ext & 0xFF
        if base in _BASE_CODES:
            return _BASE_CODES[base]
        return f"SQLITE_{base}"
    return type(exc).__name__


def is_code(exc: BaseException, code: str) -> bool:
    return error_code(exc) == code


def fail(code: str, detail: str = "") -> "StoreError":
    return StoreError(code, detail)


# ---------------------------------------------------------------------------
# 时间 / principal
# ---------------------------------------------------------------------------
TIME_FMT = "%Y-%m-%dT%H:%M:%SZ"


def now_utc() -> str:
    return time.strftime(TIME_FMT, time.gmtime())


PRINCIPAL_KINDS = ("worker", "human", "import")
_PRINCIPAL_RE = re.compile(r"^(worker|human|import):[^\s:]+$")


def check_principal(value: str, field: str = "principal") -> str:
    """CONTRACT §1.3：``<kind>:<id>``，kind ∈ {worker, human, import}，全等比较、无别名。"""
    if not isinstance(value, str) or not _PRINCIPAL_RE.match(value) or len(value) > 96:
        raise StoreError(E_BAD_PRINCIPAL, f"{field} 不是合法 principal: {value!r}")
    return value


def check_actor(value: str) -> str:
    """§4.2 通用：actor 非空。返回剥空白后的值（不改 DB 中写入的原值）。"""
    if not isinstance(value, str) or not value.strip():
        raise StoreError(E_ACTOR_REQUIRED, "actor 不能为空")
    return value


# ---------------------------------------------------------------------------
# 连接与 PRAGMA（CONTRACT §3.1）
# ---------------------------------------------------------------------------
PRAGMA_SPEC = (
    ("journal_mode", "WAL"),
    ("synchronous", "FULL"),
    ("foreign_keys", "ON"),
    ("busy_timeout", 5000),
)
RUNTIME_FACT_KEYS = ("journal_mode", "synchronous", "foreign_keys", "sqlite_version", "user_version")


def connect(path: str, *, timeout: float = 30.0) -> sqlite3.Connection:
    """打开连接并显式设置 4 个 PRAGMA；返回可读回的连接。

    ``foreign_keys`` 必须在事务外设置（每次连接都要设）；``journal_mode`` 是持久属性，
    但对新库/回滚后的库仍需设一次。
    """
    conn = sqlite3.connect(path, isolation_level=None, timeout=timeout, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = %d" % int(PRAGMA_SPEC[3][1]))
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def read_pragmas(conn: sqlite3.Connection) -> dict:
    """读回实际生效值（证据 PRAGMA.log 用的就是这里的值，不是"我们设的值"）。"""
    def one(sql: str):
        row = conn.execute(sql).fetchone()
        return row[0] if row is not None else None

    return {
        "journal_mode": one("PRAGMA journal_mode"),
        "synchronous": one("PRAGMA synchronous"),
        "foreign_keys": one("PRAGMA foreign_keys"),
        "busy_timeout": one("PRAGMA busy_timeout"),
        "sqlite_version": one("SELECT sqlite_version()"),
        "user_version": one("PRAGMA user_version"),
    }


@contextmanager
def tx(conn: sqlite3.Connection, *, immediate: bool = True):
    """显式事务。``BEGIN IMMEDIATE`` 保证写锁在第一条语句前就拿到（幂等检查依赖它）。"""
    if conn.in_transaction:
        raise RuntimeError("嵌套事务：调用方已在事务内")
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT")


def schema_sql() -> str:
    """Embedded schema (PS003_SCHEMA/2) read through importlib.resources."""
    from importlib import resources
    return resources.files(__package__).joinpath("schema.sql").read_text(encoding="utf-8")


def create_schema(conn: sqlite3.Connection) -> dict:
    """Apply the embedded schema to an empty database and return effective pragmas."""
    conn.executescript(schema_sql())
    return read_pragmas(conn)
