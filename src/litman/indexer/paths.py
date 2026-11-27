"""路径判定与防护 G1/G2/G3b/G4/G7 的字符串面。

**绝对禁令**：本模块对 ``E:\\_test\\_Literature`` 只做规范化字符串比较，
不调用 ``realpath/resolve/exists/stat/lstat/scandir``。所有系统调用都发生在
``scan.py`` 里，且只对已通过 G1 的路径。
"""

from __future__ import annotations

import ntpath
import os

from litman.indexer import ScanRefused

#: 合同 §6 的 reparse 位（``stat.FILE_ATTRIBUTE_REPARSE_POINT``）。
REPARSE_FLAG = 0x400
#: 库路径（只做字符串比较，绝不访问）。
FORBIDDEN_ROOT = r"E:\_test\_Literature"
FORBIDDEN_NAME = "_literature"


def is_reparse(st) -> bool:
    """唯一可靠的 reparse 判定：``st_file_attributes & 0x400``。

    ``os.path.islink`` / ``DirEntry.is_symlink()`` 对本机 junction 恒 ``False``，
    写成它们等于关掉守卫（见 NEGATIVE_MATRIX §G3a 第 2 种禁用）。
    """
    return bool(getattr(st, "st_file_attributes", 0) & REPARSE_FLAG)


def is_forbidden_component(name: str) -> bool:
    """G3b：条目名闸（不 stat）。尾点/尾空格按 Win32 打开语义剥掉。"""
    return ntpath.normcase(name.strip(" .")) == FORBIDDEN_NAME


def is_forbidden_root(path: str) -> bool:
    """G1：全等 / 前缀 + 分隔符 / 组件级比对，三条任一命中即禁区。"""
    folded = ntpath.normcase(path)
    forbidden = ntpath.normcase(FORBIDDEN_ROOT)
    if folded == forbidden or folded.startswith(forbidden + "\\"):
        return True
    for comp in path.split("\\"):
        if comp and ntpath.normcase(comp.strip(" .")) == FORBIDDEN_NAME:
            return True
    return False


def normalize_root(root: str, *, authorized_root: str | None = None) -> str:
    """G1 启动闸：纯字符串，零文件系统调用。

    - 非 ``str`` 或非绝对路径 → ``E_ROOT_NOT_ABSOLUTE``（不 ``abspath``，不读 cwd）；
    - 折叠后落在库路径 → ``E_ROOT_FORBIDDEN``，**除非**调用方以 ``authorized_root``
      给出了与之一字不差的路径（Gate B1 的显式授权）。比对是字符串全等，
      不做前缀/通配，因此授权一个路径不会顺带放开它的任何子目录或兄弟目录。
    """
    if not isinstance(root, str):
        raise ScanRefused("E_ROOT_NOT_ABSOLUTE", "root must be str")
    normalized = ntpath.normpath(root)
    if not ntpath.isabs(normalized):
        raise ScanRefused("E_ROOT_NOT_ABSOLUTE", root)
    if is_forbidden_root(normalized):
        if authorized_root is None or ntpath.normcase(ntpath.normpath(authorized_root)) != ntpath.normcase(
            normalized
        ):
            raise ScanRefused("E_ROOT_FORBIDDEN", normalized)
    return normalized


def slice_base(root_literal: str) -> str:
    """用于切 ``rel_path`` 的前缀：根若无尾分隔符则补一个（盘根原样）。"""
    return root_literal if root_literal.endswith("\\") else root_literal + "\\"


def relative(child_abs: str, root_literal: str) -> str | None:
    """G4：``rel = child[len(base):]`` → ``/`` 分隔，并断言干净。

    违反（越界 / 空 / 前导 ``/`` / 盘符 / ``..`` 段）返回 ``None``，调用方产
    ``REFUSED`` + ``E_PATH_ESCAPE``。**不用** ``realpath`` 校验——那会碰库路径。
    """
    base = slice_base(root_literal)
    if not ntpath.normcase(child_abs).startswith(ntpath.normcase(base)):
        return None
    rel = child_abs[len(base):]
    if "\\" in rel:
        rel = rel.replace("\\", "/")
    if not rel or rel.startswith("/") or ":" in rel:
        return None
    for comp in rel.split("/"):
        if comp in ("", ".", ".."):
            return None
    return rel


def root_attributes(path: str) -> os.stat_result:
    """G2：根属性（本模块唯一一次 lstat，且仅对已通过 G1 的路径）。"""
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise ScanRefused("E_ROOT_MISSING", path) from exc
    except OSError as exc:
        raise ScanRefused("E_ROOT_MISSING", "%s (%s)" % (path, exc)) from exc
    import stat as _stat

    if not _stat.S_ISDIR(st.st_mode):
        raise ScanRefused("E_ROOT_NOT_DIR", path)
    if is_reparse(st):
        raise ScanRefused("E_ROOT_REPARSE", path)
    return st


def is_nested(inner: str, outer: str) -> bool:
    """G7：``inner`` 是否等于 ``outer`` 或位于其下（前缀 + 分隔符）。"""
    a = ntpath.normcase(ntpath.normpath(inner))
    b = ntpath.normcase(ntpath.normpath(outer))
    if a == b:
        return True
    if not b.endswith("\\"):
        b = b + "\\"
    return a.startswith(b)
