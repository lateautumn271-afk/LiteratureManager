"""Tier 1 判定（SLICE_TICKET_V2 §6 V1–V6）。

判定只用**规范化后的路径元组前缀比较**，不用 ``in`` / ``startswith`` /
``fnmatch`` / 字符串版 ``commonpath``：``C:\\lib`` 不包含 ``C:\\library``。

无法验证（异常 / 缺 ``st_file_attributes`` / 权限不足 / ``resolve`` 失败）一律
``E_ISOLATION_UNDETERMINABLE``（退出码 78），且**不创建任何产物**。
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

FILE_ATTRIBUTE_REPARSE_POINT = 0x400

EXIT_CONTRACT = 2
EXIT_INPUT_MUTATED = 65
EXIT_UNDETERMINABLE = 78


class GuardError(Exception):
    """一次可判定的拒绝：携带 ``E_*`` 码与退出码。"""

    def __init__(self, code: str, detail: str, exit_code: int = EXIT_CONTRACT) -> None:
        super().__init__("%s: %s" % (code, detail))
        self.code = code
        self.detail = detail
        self.exit_code = exit_code


class IsolationUndeterminable(GuardError):
    """V4：无法验证 → 阻断（78），诊断走 stderr，不落任何产物。"""

    def __init__(self, detail: str) -> None:
        super().__init__("E_ISOLATION_UNDETERMINABLE", detail, EXIT_UNDETERMINABLE)


# --- V1 判定基元 ----------------------------------------------------------------
def norm_parts(path) -> tuple[str, ...]:
    """N(p) = tuple(normcase(x) for x in resolve(strict=True).parts)。"""
    try:
        resolved = Path(path).resolve(strict=True)
    except OSError as exc:
        raise IsolationUndeterminable("cannot canonicalise %r: %s" % (str(path), exc)) from exc
    return tuple(os.path.normcase(part) for part in resolved.parts)


def is_within(inner: tuple[str, ...], outer: tuple[str, ...]) -> bool:
    """元组前缀判定（``is_within(a, b) = a[:len(b)] == b``）。"""
    if not outer:
        return False
    return inner[: len(outer)] == outer


def _lexical_components(path) -> list[Path]:
    absolute = Path(os.path.abspath(str(path)))
    parts = absolute.parts
    chain = []
    current = Path(parts[0])
    chain.append(current)
    for part in parts[1:]:
        current = current / part
        chain.append(current)
    return chain


def _is_reparse_point(path: Path) -> bool:
    """V3：Windows 用 reparse 属性，POSIX 用 islink；拿不到属性即视为不可判定。"""
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise IsolationUndeterminable("lstat failed for %r: %s" % (str(path), exc)) from exc
    if os.name == "nt":
        attrs = getattr(st, "st_file_attributes", None)
        if attrs is None:
            raise IsolationUndeterminable("st_file_attributes missing for %r" % str(path))
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    return stat.S_ISLNK(st.st_mode)


def reparse_components(path) -> list[str]:
    """逐级组件列出 reparse point（junction / symlink 一律算）。"""
    hits = []
    for component in _lexical_components(path):
        if _is_reparse_point(component):
            hits.append(str(component))
    return hits


def _assert_no_reparse(path, code: str) -> None:
    hits = reparse_components(path)
    if hits:
        raise GuardError(code, "reparse point in path chain: %s" % ", ".join(hits))


# --- V1：--out 判定 -------------------------------------------------------------
def validate_output(out_dir, libraries) -> dict:
    """写盘前的全部输出侧判定；任何失败都在创建产物之前抛出。"""
    out_path = Path(str(out_dir))
    if not out_path.exists():
        raise GuardError("E_OUT_MISSING", "--out does not exist: %s" % out_dir)
    if not out_path.is_dir():
        raise GuardError("E_OUT_MISSING", "--out is not a directory: %s" % out_dir)

    # 库关系判定先于"空目录"判定：E_LIBRARY_INSIDE_OUT 的现场必然是 out 非空，
    # 若先判空目录就永远到不了③。
    out_parts = norm_parts(out_dir)
    library_parts = []
    for library in libraries:
        lib_parts = norm_parts(library)
        if out_parts == lib_parts:
            raise GuardError("E_OUT_IS_LIBRARY", "--out is a library root: %s" % library)
        if is_within(out_parts, lib_parts):
            raise GuardError("E_OUT_INSIDE_LIBRARY", "--out lies inside library %s" % library)
        if is_within(lib_parts, out_parts):
            raise GuardError("E_LIBRARY_INSIDE_OUT", "library %s lies inside --out" % library)
        library_parts.append(lib_parts)

    try:
        entries = os.listdir(out_path)
    except OSError as exc:
        raise IsolationUndeterminable("cannot list --out %r: %s" % (str(out_dir), exc)) from exc
    if entries:
        raise GuardError("E_OUT_NOT_EMPTY", "--out must be an empty directory: %s" % out_dir)

    _assert_no_reparse(out_dir, "E_OUT_REPARSE")
    return {"out_parts": out_parts, "library_parts": library_parts}


def validate_write_target(target, out_parts: tuple[str, ...]) -> None:
    """写盘前：目标目录必须是 --out 的后代，且链上不得有 reparse point。"""
    parent = Path(str(target)).parent
    # 先判 reparse：out\sub 是 junction 时父目录会被解析到别处，必须先按链接拒绝。
    _assert_no_reparse(parent, "E_OUT_REPARSE")
    parent_parts = norm_parts(parent)
    if not is_within(parent_parts, out_parts):
        raise GuardError(
            "E_WRITE_ESCAPES_OUT", "write target %r escapes --out" % str(target)
        )


# --- V3：输入侧 ----------------------------------------------------------------
def validate_input_root(in_dir) -> tuple[str, ...]:
    """--in 必须是存在的目录，且其路径链上不得有 reparse point/链接。"""
    in_path = Path(str(in_dir))
    if not in_path.exists():
        raise GuardError("E_INPUT_MISSING", "--in does not exist: %s" % in_dir)
    if not in_path.is_dir():
        raise GuardError("E_INPUT_MISSING", "--in is not a directory: %s" % in_dir)
    hits = reparse_components(in_dir)
    if hits:
        # in\alias → .. 这类链接会 realpath 逃出根，一律按逃逸拒绝。
        raise GuardError(
            "E_INPUT_ESCAPES_ROOT", "--in path chain contains reparse point: %s" % ", ".join(hits)
        )
    return norm_parts(in_dir)


def validate_input_entry(entry, in_parts: tuple[str, ...]) -> None:
    """语料中的单个文件：自身是链接 → E_INPUT_REPARSE；解析后逃出根 → E_INPUT_ESCAPES_ROOT。"""
    # 先判链接：符号链接指向 --out 时，越界判定会先命中，但契约要的是 E_INPUT_REPARSE。
    if _is_reparse_point(Path(str(entry))):
        raise GuardError("E_INPUT_REPARSE", "input file is a link: %r" % str(entry))
    entry_parts = norm_parts(entry)
    if not is_within(entry_parts, in_parts):
        raise GuardError(
            "E_INPUT_ESCAPES_ROOT", "input %r resolves outside --in" % str(entry)
        )


# --- V2：输入只读 ---------------------------------------------------------------
def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:  # 输入只许 open(..., "rb")
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot_inputs(paths) -> dict[str, dict]:
    """运行前快照：sha256 + st_size + st_mtime_ns。"""
    snap = {}
    for rel, path in paths:
        st = os.stat(path)
        snap[rel] = {
            "sha256": sha256_file(path),
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
        }
    return snap


def assert_inputs_unchanged(before: dict[str, dict], after: dict[str, dict]) -> None:
    """V2：sha256 不等 → 65；另断言 st_size / st_mtime_ns 不变。"""
    problems = []
    for rel, record in before.items():
        other = after.get(rel)
        if other is None:
            problems.append("%s: vanished" % rel)
            continue
        if record["sha256"] != other["sha256"]:
            problems.append("%s: sha256 changed" % rel)
        if record["size"] != other["size"]:
            problems.append("%s: size changed" % rel)
        if record["mtime_ns"] != other["mtime_ns"]:
            problems.append("%s: mtime_ns changed" % rel)
    if problems:
        raise GuardError("E_INPUT_MUTATED", "; ".join(problems), EXIT_INPUT_MUTATED)
