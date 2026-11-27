"""S2.5-A 只读索引器：枚举、Record、预算、启动期拒绝。

冻结自 ``S25A_CONTRACT/1`` §1–§4。此处**只**声明数据面；遍历/预算/防护在
``scan.py``，路径判定在 ``paths.py``，DOI 提取在 ``extract.py``，落盘在
``out.py``。

不变式（合同 §9）在此集中表达：
- I3：``REFUSED`` ⟺ 三拒绝码之一，且 doi_* 全 None、``doi_method == "NONE"``；
- I4：``doi_key is None ⟺ doi_method == "NONE"``，``failure_code is None ⟺
  doi_key is not None``；
- I6/I7：证据恒 ``LOW``，且**任何**枚举取值都不得携带成功语义。
"""

from __future__ import annotations

from dataclasses import dataclass, fields

# G9 的唯一置位点在 ``litman/__init__.py``（父包必先执行，早于任何
# ``litman.intake.*`` 导入）；此处不重复置位，避免"多处冗余"掩盖禁用效果。

# --- §3 枚举（冻结，不得增删） ---------------------------------------------------
KINDS = ("FILE", "REFUSED")
DOI_METHODS = ("CONTENT_NORMALIZED", "FILENAME_TOKEN", "NONE")
EVIDENCE_LEVELS = ("LOW",)
FAILURE_CODES = (
    "E_NO_DOI",
    "E_UNREADABLE",
    "E_UNDECODABLE",
    "E_VANISHED",
    "E_FILE_TOO_LARGE",
    "E_REPARSE_POINT",
    "E_FORBIDDEN_ROOT",
    "E_PATH_ESCAPE",
)
STOP_REASONS = (
    "MAX_FILES",
    "MAX_DIRS",
    "MAX_READ_BYTES",
    "FILE_SIZE_CAP",
    "TIMEOUT",
    "AUDIT_REPARSE",
)
REFUSAL_CODES = (
    "E_ROOT_FORBIDDEN",
    "E_ROOT_NOT_ABSOLUTE",
    "E_ROOT_MISSING",
    "E_ROOT_NOT_DIR",
    "E_ROOT_REPARSE",
    "E_OUT_INSIDE_ROOT",
)
REFUSED_FAILURE_CODES = ("E_FORBIDDEN_ROOT", "E_REPARSE_POINT", "E_PATH_ESCAPE")

# --- §4 预算 ---------------------------------------------------------------------
READ_HEAD_BYTES = 262144

_INT_FIELDS = ("max_files", "max_dirs", "max_read_bytes", "max_file_bytes")


class ScanRefused(Exception):
    """启动期拒绝：零记录、零遍历。``code`` 取 ``REFUSAL_CODES`` 之一。"""

    def __init__(self, code: str, detail: str = "") -> None:
        if code not in REFUSAL_CODES:
            raise ValueError("unknown refusal code: %r" % (code,))
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else "%s: %s" % (code, detail))


@dataclass(frozen=True, slots=True)
class Candidate:
    """§2 Record（字段名与顺序冻结）。"""

    seq: int
    rel_path: str
    kind: str
    byte_size: int | None
    doi_raw: str | None
    doi_key: str | None
    doi_method: str
    doi_source: str
    evidence_level: str
    failure_code: str | None
    partial_read: bool


@dataclass
class Counters:
    """§5 计数（仅整型，逐字可比对）。"""

    files_seen: int = 0
    files_emitted: int = 0
    dirs_visited: int = 0
    bytes_read: int = 0
    refusals: int = 0
    size_cap_hits: int = 0


@dataclass(frozen=True)
class Budget:
    """§4 五类预算；构造即校验，且早于任何文件系统调用。"""

    max_files: int = 20000
    max_dirs: int = 5000
    max_read_bytes: int = 268435456
    max_file_bytes: int = 33554432
    max_seconds: float = 120.0

    def __post_init__(self) -> None:
        for name in _INT_FIELDS:
            value = getattr(self, name)
            # bool 是 int 的子类，但 True/False 不是有意义的预算值。
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("%s must be int, got %r" % (name, value))
            if value < 0:
                raise ValueError("%s must be >= 0, got %r" % (name, value))
        seconds = self.max_seconds
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise ValueError("max_seconds must be float, got %r" % (seconds,))
        if seconds < 0:
            raise ValueError("max_seconds must be >= 0, got %r" % (seconds,))
        object.__setattr__(self, "max_seconds", float(seconds))

    def validate(self) -> "Budget":
        self.__post_init__()
        return self


RECORD_FIELDS = tuple(f.name for f in fields(Candidate))

# 延迟到数据面就绪后导入实现，避免 scan↔__init__ 的循环导入。
from litman.indexer.scan import ScanRun, scan_index  # noqa: E402
from litman.indexer.out import OutWriter  # noqa: E402

__all__ = [
    "Budget",
    "Candidate",
    "Counters",
    "DOI_METHODS",
    "EVIDENCE_LEVELS",
    "FAILURE_CODES",
    "KINDS",
    "OutWriter",
    "READ_HEAD_BYTES",
    "RECORD_FIELDS",
    "REFUSAL_CODES",
    "REFUSED_FAILURE_CODES",
    "STOP_REASONS",
    "ScanRefused",
    "ScanRun",
    "scan_index",
]
