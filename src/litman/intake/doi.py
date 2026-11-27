"""薄适配器：NORMALISATION_SPEC 的 S0–S7。

契约（SLICE_TICKET_V2 §2）：
- R01-2：本模块是全仓**唯一** import ``scihub_dl`` 的地方，且唯一合法写法是
  ``import scihub_dl.doi as _up``；
- R01-3：``sys.path`` 注入**单点**、只 append、不 ``insert(0)``；
- R01-4：导入后断言 ``scihub_dl.__file__`` 落在 ``litman/_vendor`` 下，否则
  ``E_VENDOR_IDENTITY``；
- R01-5：只做 S0–S7。``_FULL_DOI`` / ``_SCAN_DOI`` / ``_strip_trailing`` 一律
  **不复制**，规范化的判定权完全交给基准。

因此本模块只负责「行 → 文本变换 + 何时偏离基准扫描（SICI 护栏）+ 原因码」，
键的最终形态永远由 ``_up.normalize_doi`` / ``_up.extract_from_line`` 给出。
"""

from __future__ import annotations

import re
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

# --- R01-3：唯一的 sys.path 注入点，追加到末尾，绝不抢占已有导入路径 -------------
_VENDOR_ROOT = Path(__file__).resolve().parents[1] / "_vendor"
if str(_VENDOR_ROOT) not in sys.path:
    sys.path.append(str(_VENDOR_ROOT))

# --- R01-2：唯一合法写法 ---------------------------------------------------------
import scihub_dl  # noqa: E402
import scihub_dl.doi as _up  # noqa: E402


class VendorIdentityError(RuntimeError):
    """E_VENDOR_IDENTITY：解析到的 ``scihub_dl`` 不是 vendor 里那一份。"""

    code = "E_VENDOR_IDENTITY"
    exit_code = 70


class FileUndecodable(Exception):
    """E_FILE_UNDECODABLE：S0 三种编码全部失败（文件级，0 item）。"""

    code = "E_FILE_UNDECODABLE"


def assert_vendor_identity() -> tuple[str, ...]:
    """R01-4：断言顶层 ``scihub_dl`` 的解析前缀等于 vendor 前缀。"""
    got = Path(scihub_dl.__file__).resolve().parts
    want = _VENDOR_ROOT.resolve().parts
    if got[: len(want)] != want:
        raise VendorIdentityError(
            "scihub_dl resolved to %r, expected a path under %r"
            % (Path(scihub_dl.__file__), _VENDOR_ROOT)
        )
    return got


VENDOR_PARTS = assert_vendor_identity()


# --- SPEC 定义的形状常量（仅这些；基准正则不在此重写） ---------------------------
# S3：残留的百分号转义
_RESIDUAL_PERCENT = re.compile(r"%[0-9A-Fa-f]{2}")
# S3：空白判定
_WS = re.compile(r"\s")
# S4：与基准同序同式的前缀（DOI → URL → DOI，各去一次）
_PREFIX_DOI = re.compile(r"^doi\s*[:：]\s*", re.IGNORECASE)
_PREFIX_URL = re.compile(r"^(?:https?://)?(?:dx\.)?doi\.org/", re.IGNORECASE)
# S5：行首编号，必须后随空白（NUMBERING_STRICT_WS）
_NUMBERING = re.compile(r"^\s*(?:\[\d{1,3}\]|\(\d{1,3}\)|\d{1,3}[.)])\s+")
# S2 之后的极大 \S+ 段（尖括号护栏的切分单位）
_RUN = re.compile(r"\S+")
# §2 作用域：run **包含** 10.\d{4,9}/（R2-2；不再要求以它开头）
_DOI_IN_RUN = re.compile(r"10\.\d{4,9}/")
# §2 步 1：只要首尾是配对包裹就剥**恰好一层**，不递归
_WRAPPERS = {"(": ")", "[": "]", "{": "}", '"': '"', "'": "'", "<": ">", "«": "»"}
# §4 近失：行内出现 10.\d 却取出 0 键
_NEAR_MISS = re.compile(r"10\.\d")

_BOM = b"\xef\xbb\xbf"

# 原因码（SPEC §5）
R_SHAPE_REJECT = "SHAPE_REJECT"
R_RESIDUAL_PERCENT = "RESIDUAL_PERCENT"
R_WS_FROM_DECODE = "WS_FROM_DECODE"
R_SICI_REJECTED = "SICI_REJECTED"
R_AMBIGUOUS_ANGLE = "AMBIGUOUS_ANGLE"

_FLAG_ORDER = ("multi_doi_line", "numbering_stripped", "trimmed_angle", "url_decoded")


@dataclass(frozen=True)
class Item:
    """一行的产出单元：命中键，或被判非法的原文。"""

    key: str | None
    reason_code: str | None
    flags: tuple[str, ...]


def _make_flags(flags) -> tuple[str, ...]:
    """S7：flags 升序、去重（升序 = 码点序，见 QUEUE_SCHEMA §1）。"""
    return tuple(sorted({f for f in flags if f in _FLAG_ORDER}))


# --- S0 字节 → 文本 --------------------------------------------------------------
def decode_bytes(data: bytes) -> tuple[str, str]:
    """S0：BOM → utf-8-sig；否则 utf-8 strict；否则 gb18030 strict。

    禁止 chardet / latin-1 / cp1252 兜底（会静默造字）。
    """
    if data.startswith(_BOM):
        try:
            return data.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError as exc:  # BOM 之后不是合法 UTF-8
            raise FileUndecodable("utf-8-sig decode failed") from exc
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("gb18030"), "gb18030"
    except UnicodeDecodeError as exc:
        raise FileUndecodable("utf-8 and gb18030 both failed") from exc


# --- S1 行切分 -------------------------------------------------------------------
def split_lines(text: str) -> list[str]:
    """S1：``\\r\\n`` / ``\\r`` → ``\\n``，按 ``\\n`` 切，1-based。

    末尾换行不算一行；空文件 0 行。空白行由调用方跳过（不产 item）。
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized == "":
        return []
    if normalized.endswith("\n"):
        normalized = normalized[:-1]
    return normalized.split("\n")


# --- S4 / S5 ---------------------------------------------------------------------
def strip_prefixes(text: str) -> str:
    """S4：DOI 前缀 → URL 前缀 → DOI 前缀，各去一次（与基准同序同式）。"""
    out = text.strip()
    out = _PREFIX_DOI.sub("", out).strip()
    out = _PREFIX_URL.sub("", out).strip()
    out = _PREFIX_DOI.sub("", out).strip()
    return out


def _unwrap_once(token: str) -> str:
    """§2 步 1：剥掉**恰好一层**首尾配对包裹（不递归）。

    配对表：``()`` ``[]`` ``{}`` ``""`` ``''`` ``<>`` ``«»``。只认首尾，
    不碰内部（``10.1002/a<b>c`` 原样返回）。
    """
    if len(token) >= 2 and _WRAPPERS.get(token[0]) == token[-1]:
        return token[1:-1]
    return token


def _candidate_runs(text: str) -> list[tuple[int, int, str]]:
    """S6 的判定集合：**包含** ``10.\\d{4,9}/`` 且含 ``<`` 或 ``>`` 的 run。

    R2-2：旧选择器要求 run **以** ``10.\\d{4,9}/`` 开头，任何粘连前缀
    （``(`` ``[`` ``"`` ``<`` ``«`` ``doi:`` …）都会让 run 出界、退回基准扫描，
    从而在第一个尖括号处静默截断。作用域改为「包含」，判定前先剥一层包裹。
    无尖括号的 run 不入候选，仍原样交基准扫描（A 支，与旧路径逐字节一致）。
    """
    hits = []
    for match in _RUN.finditer(text):
        token = match.group(0)
        if _DOI_IN_RUN.search(token) and ("<" in token or ">" in token):
            hits.append((match.start(), match.end(), token))
    return hits


def _judge_run(token: str) -> tuple[str | None, str | None]:
    """按 **C → B → D → E → SICI_REJECTED** 判定单个 DOI 片段。

    片段 = 剥一层包裹后、从首个 ``10.\\d{4,9}/`` 起到 inner 末尾的子串，故
    必以 ``10.`` 开头（首部 ``<`` 不可能在片段内）。传入的是 run 原文，
    本函数负责剥包裹与切片（R2-2 步 1–2）。

    返回 ``(key, reason)``，二者恰一为 None。判决依据只用交付键（``normalize_doi``
    的返回值），不复制基准的任何正则，也不重算键的形态（R01-5）。

    - C：只含尾部 ``>``，且剥完交付键不再含尖括号 → 提交（``trimmed_angle`` 由
      ``_trimmed_angle_keys`` 记）。
    - B：含两者、``<`` 在 ``>`` 之前，且交付键仍同时含两者（内部成对，未被剥）→ 整体保留。
    - 兜：交付键为 None（如 ``10.1234/<>``）→ 维持 ``SICI_REJECTED``。
    - D（只含一个且剥离后仍在内部）/ E（含两者但不是 B）→ ``AMBIGUOUS_ANGLE``：
      该片段记 INVALID，**禁**退回扫描，否则会在单边尖括号处静默换成前缀键。
    """
    inner = _unwrap_once(token)
    hit = _DOI_IN_RUN.search(inner)
    if hit is None:  # 剥完包裹后已无 DOI，交回基准扫描，不臆断
        return None, R_SHAPE_REJECT
    fragment = inner[hit.start():]

    has_lt = "<" in fragment
    has_gt = ">" in fragment
    key = _up.normalize_doi(fragment)

    if key is None:
        return None, R_SICI_REJECTED

    # A：剥掉一层包裹后已无尖括号（如 ``<10.1002/abc.def>``）→ 正常提交。
    if not has_lt and not has_gt:
        return key, None

    # C 必须最先：同是单边 «>»，在尾部是包裹、在内部是歧义。
    if not has_lt and has_gt and "<" not in key and ">" not in key:
        return key, None

    if has_lt and has_gt and fragment.index("<") < fragment.index(">") and "<" in key and ">" in key:
        return key, None

    return None, R_AMBIGUOUS_ANGLE


def _scan_segment(segment: str) -> list[tuple[str | None, str | None]]:
    """基准扫描（整行路径 + 行内扫描），键的形态完全由基准决定。"""
    return [(key, None) for key in _up.extract_from_line(segment)]


def _extract(text: str) -> list[tuple[str | None, str | None]]:
    """S6：先按 A–E 判定候选 run，再基准扫描；两段结果按出现顺序合并。"""
    runs = _candidate_runs(text)
    if not runs:
        # 无候选 run 时与基准 ``extract_from_line`` 完全一致。
        return _scan_segment(text)

    merged: list[tuple[str | None, str | None]] = []
    cursor = 0
    for start, end, token in runs:
        if start > cursor:
            merged.extend(_scan_segment(text[cursor:start]))
        merged.append(_judge_run(token))  # 被拒的 run 不扫、不切，只拒这一个 run
        cursor = end
    if cursor < len(text):
        merged.extend(_scan_segment(text[cursor:]))
    return merged


def _has_key(text: str) -> bool:
    """S5 回退判定用：该文本能否取出至少一个**交付**键（被拒的 run 不算）。"""
    return any(key is not None for key, _ in _extract(text))


def strip_numbering(text: str) -> tuple[str, bool]:
    """S5：只剥一次行首编号；剥后取不出 DOI 则回退原行（不猜）。"""
    match = _NUMBERING.match(text)
    if match is None:
        return text, False
    rest = text[match.end():]
    if _has_key(rest):
        return rest, True
    return text, False


def _trimmed_angle_keys(text: str) -> set[str]:
    """S7：``trimmed_angle`` 只可能来自基准 ``strip("<>")`` 剥掉的首尾包裹。"""
    keys: set[str] = set()
    for match in _RUN.finditer(text):
        token = match.group(0).strip()
        bare = token.strip("<>")
        if bare == token:
            continue
        key = _up.normalize_doi(bare)
        if key is not None:
            keys.add(key)
    return keys


# --- S2–S7 主干 ------------------------------------------------------------------
def normalize_line(line: str) -> tuple[Item, ...]:
    """把一行原文跑完 S2–S7，返回该行产出的 item（按出现顺序）。"""
    nfkc = unicodedata.normalize("NFKC", line)  # S2，恰一次
    decoded = unquote(nfkc)  # S3，恰一次（禁二次解码 / 禁循环到稳定）

    line_flags: set[str] = set()
    if decoded != nfkc:
        line_flags.add("url_decoded")

    if _RESIDUAL_PERCENT.search(decoded):
        return (Item(None, R_RESIDUAL_PERCENT, _make_flags(line_flags)),)

    if not _WS.search(nfkc) and _WS.search(decoded.strip()):
        # 单 token 行解码后在中部出现空白：不猜哪一段是真键。
        return (Item(None, R_WS_FROM_DECODE, _make_flags(line_flags)),)

    text = strip_prefixes(decoded)  # S4
    text, numbered = strip_numbering(text)  # S5
    if numbered:
        line_flags.add("numbering_stripped")

    merged = _extract(text)  # S6

    keys: list[str] = []
    ordered: list[tuple[str | None, str | None]] = []
    for key, reason in merged:
        if key is None:
            ordered.append((None, reason))
            continue
        if key in keys:
            continue
        keys.append(key)
        ordered.append((key, None))

    if not ordered:
        # §4 近失：行内出现 10.\d 却取出 0 键。
        if _NEAR_MISS.search(text):
            return (Item(None, R_SHAPE_REJECT, _make_flags(line_flags)),)
        return ()

    if len(keys) >= 2:
        line_flags.add("multi_doi_line")
    angle_keys = _trimmed_angle_keys(text)  # S7

    items: list[Item] = []
    for key, reason in ordered:
        flags = set(line_flags)
        if key is not None and key in angle_keys:
            flags.add("trimmed_angle")
        items.append(Item(key, reason, _make_flags(flags)))
    return tuple(items)


def extract_line_keys(line: str) -> list[str]:
    """S0–S7 之后该行的键序列（只给 history / 质检用，不产 item）。"""
    return [item.key for item in normalize_line(line) if item.key is not None]


__all__ = [
    "FileUndecodable",
    "Item",
    "VENDOR_PARTS",
    "VendorIdentityError",
    "assert_vendor_identity",
    "decode_bytes",
    "extract_line_keys",
    "normalize_line",
    "split_lines",
    "strip_numbering",
    "strip_prefixes",
]
