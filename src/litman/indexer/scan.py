"""只读扫描器：DFS 前序、五类预算、G3/G4/G5/G6 防护、有序停止。

**零写入**：本模块只做 ``scandir`` / ``lstat`` / ``open(..., "rb")`` / ``fstat`` /
``read``。不 import ``tempfile/sqlite3/logging/shutil``，不建缓存、日志、锁。
持久化在 ``out.py``，且由 G7 强制落在扫描根之外。

停止语义（合同 §5）：检查点仅三处——``scandir`` 前、``stat`` 前、``read`` 前；
``TIMEOUT`` 先判，再判 files/dirs/bytes；``FILE_SIZE_CAP`` 先产记录再停。
停即不产后续、不抛异常、不静默截断。
"""

from __future__ import annotations

import os
import stat
import time
from typing import Iterator

from litman.indexer import (
    Budget,
    Candidate,
    Counters,
    EVIDENCE_LEVELS,
    READ_HEAD_BYTES,
)
from litman.indexer import extract, paths

#: 证据等级恒 LOW（§3/I6）；不提供任何"升级"入口。
_LEVEL = EVIDENCE_LEVELS[0]


class _Stop(Exception):
    """内部有序停止信号：只在本模块内传播，绝不外泄。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class ScanRun:
    """迭代器协议对象（JOINT J6）：调用写法与裸生成器一致，但可携带停止原因。

    ``stopped_reason`` / ``completed`` 只在迭代结束后有意义（此前 ``None`` /
    ``False``）。中途弃用 ⇒ ``completed is False``。
    """

    def __init__(
        self,
        root_literal: str,
        budget: Budget,
        list_only: bool = False,
        authorized_root: str | None = None,
        *,
        strict_list: bool = False,
    ) -> None:
        # list_only：只做目录清查，不读任何文件正文（bytes_read 恒 0）。
        self.list_only = list_only
        self.strict_list = strict_list
        self._directory_snapshots: dict[str, tuple[int, ...]] = {}
        # authorized_root：非 None 表示本次运行使用了用户逐项批准的禁区放行，
        # 必须原样写进产物，便于事后审计"这一跑是谁批的"。
        self.authorized_root = authorized_root
        self.root_literal = root_literal
        self.budget = budget
        self.counters = Counters()
        self.stopped_reason: str | None = None
        self.completed = False
        self.escape_audit: tuple[str, ...] = ()
        self.elapsed_seconds = 0.0
        self._seq = 0
        self._dirs: list[str] = []
        self._t0 = 0.0
        self._gen: Iterator[Candidate] | None = None

    # --- 迭代器协议 ---------------------------------------------------------
    def __iter__(self) -> "ScanRun":
        return self

    def __next__(self) -> Candidate:
        if self._gen is None:
            self._gen = self._drive()
        return next(self._gen)

    def _drive(self) -> Iterator[Candidate]:
        finished = False
        self._t0 = time.monotonic()
        try:
            yield from self._walk_root()
            finished = True
        except _Stop as stop:
            self.stopped_reason = stop.reason
            finished = True
        finally:
            if finished:
                self._audit()
            self.elapsed_seconds = time.monotonic() - self._t0
            self.completed = finished

    # --- 遍历 ---------------------------------------------------------------
    def _walk_root(self) -> Iterator[Candidate]:
        yield from self._walk_dir(self.root_literal, "")

    def _walk_dir(self, path: str, rel: str) -> Iterator[Candidate]:
        self._check_timeout()
        if self.counters.dirs_visited >= self.budget.max_dirs:
            raise _Stop("MAX_DIRS")
        try:
            if self.strict_list:
                st = os.lstat(path)
                if paths.is_reparse(st) or not stat.S_ISDIR(st.st_mode):
                    raise _Stop("AUDIT_REPARSE")
                self._directory_snapshots[rel] = _directory_identity(st)
            with os.scandir(path) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError:
            if self.strict_list:
                raise _Stop("DIRECTORY_UNREADABLE") from None
            # 目录不可列：本轮无该目录内容，不影响其它分支（不产记录）。
            return
        self.counters.dirs_visited += 1
        self._dirs.append(rel)
        for entry in entries:
            yield from self._handle_entry(entry, path)

    def _handle_entry(self, entry: os.DirEntry, parent_abs: str) -> Iterator[Candidate]:
        name = entry.name
        child_abs = os.path.join(parent_abs, name)
        # G3b：名字闸先于任何 stat —— 当合法根是 E:\_test 时这是唯一拦住
        # "走进去" 的东西；且此条目不 stat（N11 用插桩证明顺序）。
        if paths.is_forbidden_component(name):
            yield self._refuse(_safe_name(name), "E_FORBIDDEN_ROOT")
            return
        rel = paths.relative(child_abs, self.root_literal)
        if rel is None:
            yield self._refuse(_safe_name(name), "E_PATH_ESCAPE")
            return
        self._check_timeout()
        if self.counters.files_seen >= self.budget.max_files:
            raise _Stop("MAX_FILES")
        try:
            # 用 os.lstat 而非 DirEntry 缓存：Windows 的 scandir 缓存里
            # st_ino/st_dev 恒为 0，拿它做 G5 身份比对会 100% 误判 E_VANISHED。
            entry_stat = os.lstat(child_abs)
        except OSError:
            self.counters.files_seen += 1
            yield self._fail(rel, None, "E_VANISHED")
            return
        # G3a：唯一可靠的 junction 判定（islink 对本机 junction 恒 False）。
        if paths.is_reparse(entry_stat):
            yield self._refuse(rel, "E_REPARSE_POINT")
            return
        if stat.S_ISDIR(entry_stat.st_mode):
            yield from self._walk_dir(child_abs, rel)
            return
        self.counters.files_seen += 1
        yield from self._read_file(child_abs, rel, entry_stat, name)

    def _read_file(self, path: str, rel: str, st: os.stat_result, name: str) -> Iterator[Candidate]:
        self._check_timeout()
        size = st.st_size
        if self.list_only:
            # Gate B1：只记录目录项与属性，不 open、不读一个字节。
            yield self._emit(rel=rel, kind="FILE", size=size, raw=None, key=None,
                             method="NONE", source="list_only", failure=None)
            return
        if size > self.budget.max_file_bytes:
            self.counters.size_cap_hits += 1
            yield self._fail(rel, size, "E_FILE_TOO_LARGE")
            raise _Stop("FILE_SIZE_CAP")
        to_read = min(size, READ_HEAD_BYTES)
        if self.counters.bytes_read + to_read > self.budget.max_read_bytes:
            raise _Stop("MAX_READ_BYTES")
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        except FileNotFoundError:
            yield self._fail(rel, None, "E_VANISHED")
            return
        except OSError:
            yield self._fail(rel, size, "E_UNREADABLE")
            return
        head = b""
        try:
            handle_stat = os.fstat(fd)
            # G5：句柄绑定到 lstat 校验过的那个对象，否则关档不读。
            if (handle_stat.st_ino, handle_stat.st_dev, handle_stat.st_size) != (
                st.st_ino,
                st.st_dev,
                st.st_size,
            ) or paths.is_reparse(handle_stat):
                yield self._fail(rel, None, "E_VANISHED")
                return
            if to_read > 0:
                try:
                    head = os.read(fd, to_read)
                except OSError:
                    yield self._fail(rel, size, "E_UNREADABLE")
                    return
        finally:
            os.close(fd)
        self.counters.bytes_read += len(head)
        truncated = size > READ_HEAD_BYTES
        hit, failure = extract.extract(head, name, truncated)
        if hit is None:
            yield self._fail(rel, size, failure or "E_NO_DOI")
            return
        yield self._emit(
            rel=rel,
            kind="FILE",
            size=size,
            raw=hit.raw,
            key=hit.key,
            method=hit.method,
            source=hit.source,
            failure=None,
            partial=truncated,
        )

    # --- 终局复审（G6） -----------------------------------------------------
    def _audit(self) -> None:
        offending: list[str] = []
        for rel in tuple(self._dirs):
            absolute = os.path.join(self.root_literal, rel) if rel else self.root_literal
            try:
                st = os.lstat(absolute)
            except OSError:
                if self.strict_list:
                    self.stopped_reason = "AUDIT_CHANGED"
                continue
            if paths.is_reparse(st):
                offending.append(rel or ".")
            elif self.strict_list and (
                not stat.S_ISDIR(st.st_mode)
                or _directory_identity(st) != self._directory_snapshots[rel]
            ):
                self.stopped_reason = "AUDIT_CHANGED"
        self.escape_audit = tuple(sorted(offending))
        if self.escape_audit:
            # 结果按不可信处理（合同 §6 G6）。
            self.stopped_reason = "AUDIT_REPARSE"

    # --- 预算 -----------------------------------------------------------------
    def _check_timeout(self) -> None:
        if time.monotonic() - self._t0 >= self.budget.max_seconds:
            raise _Stop("TIMEOUT")

    # --- 记录构造 ---------------------------------------------------------------
    def _emit(self, *, rel, kind, size, raw, key, method, source, failure, partial=False) -> Candidate:
        self._seq += 1
        if kind == "FILE":
            self.counters.files_emitted += 1
        else:
            self.counters.refusals += 1
        return Candidate(
            seq=self._seq,
            rel_path=rel,
            kind=kind,
            byte_size=size,
            doi_raw=raw,
            doi_key=key,
            doi_method=method,
            doi_source=source,
            evidence_level=_LEVEL,
            failure_code=failure,
            partial_read=partial,
        )

    def _refuse(self, rel: str, code: str) -> Candidate:
        return self._emit(
            rel=rel,
            kind="REFUSED",
            size=None,
            raw=None,
            key=None,
            method="NONE",
            source="",
            failure=code,
        )

    def _fail(self, rel: str, size: int | None, code: str) -> Candidate:
        return self._emit(
            rel=rel,
            kind="FILE",
            size=size,
            raw=None,
            key=None,
            method="NONE",
            source="",
            failure=code,
        )


def _directory_identity(st: os.stat_result) -> tuple[int, ...]:
    return st.st_dev, st.st_ino, st.st_mtime_ns


def _safe_name(name: str) -> str:
    """拒绝记录里的 rel_path 仍须合 G4（无反斜杠、无前导斜杠）。"""
    return name.replace("\\", "/").lstrip("/") or "."


def scan_index(
    root: str,
    *,
    budget: Budget,
    list_only: bool = False,
    authorized_root: str | None = None,
    strict_list: bool = False,
) -> ScanRun:
    """启动期校验（零遍历）→ 返回惰性 ``ScanRun``。

    ``budget`` 为必需关键字参数（N10）；其校验早于任何文件系统调用（N09）。

    ``authorized_root`` 只用于 Gate B1 这类**已获用户逐项批准**的真实库清查：
    它必须与 ``root`` 归一化后完全相等，才会放行禁区路径；否则仍按
    ``E_ROOT_FORBIDDEN`` 拒绝。默认 ``None`` 时行为与 S2.5-A 完全一致。
    """
    if not isinstance(budget, Budget):
        raise TypeError("budget must be a litman.indexer.Budget instance")
    budget.validate()
    if strict_list and (not list_only or authorized_root is not None):
        raise ValueError("strict_list requires list_only and no authorized_root override")
    root_literal = paths.normalize_root(root, authorized_root=authorized_root)
    paths.root_attributes(root_literal)
    return ScanRun(root_literal, budget, list_only, authorized_root=authorized_root,
                   strict_list=strict_list)
