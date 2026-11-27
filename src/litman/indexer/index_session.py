"""Bind the accepted index API to one Textual session and fixed fixture scope."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from importlib.machinery import FileFinder
import os
from pathlib import Path
import sys

ROOT = Path(__file__).absolute().parent
FIXTURES = ROOT / "fixtures"
REGISTRY = FIXTURES / "registry.json"
TEXT_FILES = frozenset(FIXTURES / rel for rel in (
    "A/alpha.txt", "A/alpha-variant.txt", "A/topic/alpha-copy.txt",
    "B/alpha-copy.txt", "B/change.txt",
))
LONG_NAME = "中文长路径示例-同一会话重新核验和只读详情滚动定位-0001.txt"
SCAN_DIRS = frozenset(FIXTURES / rel for rel in ("A", "A/topic", "B"))
FILES = TEXT_FILES | {FIXTURES / "A/withheld.pdf", FIXTURES / "A" / "topic" / LONG_NAME}
CODE = frozenset(ROOT / rel for rel in (
    "library_index.py", "litman/__init__.py", "litman/indexer/__init__.py",
    "litman/indexer/scan.py", "litman/indexer/paths.py", "litman/indexer/extract.py",
    "litman/indexer/out.py", "litman/intake/__init__.py", "litman/intake/doi.py",
    "litman/_vendor/scihub_dl/__init__.py", "litman/_vendor/scihub_dl/doi.py",
))
MODULE_DIRS = frozenset({ROOT / "litman" / "_vendor", *(p.parent for p in CODE)})
CACHE = frozenset(p.parent / "__pycache__" / f"{p.stem}.{sys.implementation.cache_tag}.pyc"
                  for p in CODE)
ATTRIBUTES = SCAN_DIRS | FILES | CODE | MODULE_DIRS | {
    *ROOT.parents, FIXTURES, REGISTRY, FIXTURES / "B/absent.txt",
}
STDLIB = Path(sys.base_prefix)
ORIGINS = {
    "litman": "litman/__init__.py",
    "litman.indexer": "litman/indexer/__init__.py",
    "litman.indexer.scan": "litman/indexer/scan.py",
    "litman.indexer.paths": "litman/indexer/paths.py",
    "litman.intake.doi": "litman/intake/doi.py",
    "scihub_dl.doi": "litman/_vendor/scihub_dl/doi.py",
}
ACTIVE = ContextVar("index_io_scope", default=None)
RAW_LSTAT = os.lstat
RAW_SCANDIR = os.scandir


class ScopeError(RuntimeError):
    code = "E_INDEX_SCOPE"


class Scope:
    def __init__(self):
        self.events = []
        self.importing = True

    def record(self, event, path=None, **data):
        if len(self.events) >= 1400:
            raise ScopeError("观测事件超过本次扫描预算。")
        relative = (path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT)
                    else str(path)) if path is not None else None
        self.events.append({"event": event, "path": relative, **data})

    def reject(self, event, path=None):
        self.record(event, path, denied=True)
        raise ScopeError(f"受限路径或操作：{event}")


def absolute(value):
    return Path(os.path.abspath(os.fsdecode(value)))


def audit(event, args):
    scope = ACTIVE.get()
    if scope is None:
        return
    if event.startswith(("socket.", "sqlite3.")) or event in {
        "subprocess.Popen", "os.system", "os.exec", "os.spawn", "os.remove", "os.rename",
        "os.rmdir", "os.mkdir", "os.link", "os.symlink", "os.utime", "os.chmod", "os.truncate",
    }:
        scope.reject(event)
    if event == "open":
        name, _, flags = args
        if isinstance(name, int):
            scope.reject(event)
        path = absolute(name)
        if (flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
                or path.suffix.casefold() == ".pdf"):
            scope.reject(event, path)
        if path in CACHE and scope.importing:
            scope.record("cache_probe", path)
            raise FileNotFoundError(str(path))
        if path in CODE and scope.importing:
            scope.record("code_open", path)
        elif path in TEXT_FILES or path == REGISTRY:
            scope.record("open", path)
        elif not path.is_relative_to(STDLIB):
            scope.reject(event, path)
    if event == "os.listdir":
        path = absolute(args[0])
        if not path.is_relative_to(STDLIB):
            if not (scope.importing and path in MODULE_DIRS
                    and sys._getframe(1).f_code is FileFinder._fill_cache.__code__):
                scope.reject(event, path)
            scope.record("import_listdir", path)
    if event == "os.scandir":
        path = absolute(args[0])
        if path not in SCAN_DIRS:
            scope.reject(event, path)
        scope.record("scandir", path)


def lstat(path, *args, **kwargs):
    scope = ACTIVE.get()
    if scope is None:
        return RAW_LSTAT(path, *args, **kwargs)
    target = absolute(path)
    if target not in ATTRIBUTES and not target.is_relative_to(STDLIB):
        scope.reject("lstat", target)
    try:
        result = RAW_LSTAT(path, *args, **kwargs)
    except OSError:
        scope.record("lstat", target, result="error")
        raise
    scope.record("lstat", target, result="ok")
    return result


class ScopedDirectory:
    def __init__(self, raw, scope):
        self.scope = scope
        self.path = absolute(raw)
        if self.path not in SCAN_DIRS:
            self.scope.reject("scandir", self.path)
        self.iterator = RAW_SCANDIR(raw)

    def __enter__(self):
        self.iterator.__enter__()
        return self

    def __exit__(self, *exc):
        return self.iterator.__exit__(*exc)

    def __iter__(self):
        for entry in self.iterator:
            target = self.path / entry.name
            if target not in SCAN_DIRS and target not in FILES:
                self.scope.reject("dir_entry", target)
            self.scope.record("dir_entry" if target in SCAN_DIRS else "file_entry", target)
            yield entry


def scandir(path="."):
    scope = ACTIVE.get()
    return RAW_SCANDIR(path) if scope is None else ScopedDirectory(path, scope)


# Wrappers forward unmodified calls outside the dedicated index worker context.
os.lstat = lstat
os.scandir = scandir
sys.addaudithook(audit)


def key(entry):
    return f'{entry["library_id"]}/{entry["relative_path"]}'


class IndexSession:
    def __init__(self):
        self.latest = None
        self.revision = 0
        self.status = "empty"
        self.task = None
        self.cancelled = False
        self.error_code = None
        self.changes = set()
        self.previous_entries = {}
        self.origins = {}
        self.attempts = []
        self.registry = None
        self.module = None

    def _collect(self, previous, scope):
        token = ACTIVE.set(scope)
        try:
            scope.record("start")
            if self.module is None:
                from . import library_index
                if Path(library_index.__file__) != ROOT / "library_index.py":
                    raise ScopeError("索引入口来源不符。")
                self.origins = {name: sys.modules[name].__file__ for name in ORIGINS}
                if any(Path(self.origins[name]) != ROOT / rel for name, rel in ORIGINS.items()):
                    raise ScopeError("索引模块来源不符。")
                self.module = library_index
            scope.importing = False
            scope.record("index_ready")
            if self.registry is None:
                self.registry = self.module.load_registry()
            if previous is None:
                return {"snapshot": self.module.snapshot(self.registry), "changed": []}
            return self.module.recheck(self.registry, previous)
        finally:
            ACTIVE.reset(token)

    def start(self, update):
        if self.task is not None:
            return False
        self.status = "scanning"
        self.error_code = None
        self.cancelled = False
        scope = Scope()
        attempt = {"id": len(self.attempts) + 1, "baseline_revision": self.revision,
                   "events": scope.events, "outcome": "pending"}
        self.attempts.append(attempt)
        self.task = asyncio.create_task(self._run(self.latest, scope, attempt, update))
        update()
        return True

    async def _run(self, previous, scope, attempt, update):
        try:
            result = await asyncio.to_thread(self._collect, previous, scope)
            if self.cancelled or previous is not self.latest or attempt is not self.attempts[-1]:
                attempt["outcome"] = "cancelled"
                self.status = "historical" if self.latest is not None else "empty"
                return
            current = result["snapshot"]
            changes = {key(item) for item in result["changed"]}
            prior = {key(item): item for item in previous["entries"]} if previous else {}
            self.previous_entries = {k: old for k, old in prior.items() if k in changes}
            self.changes = changes
            self.latest = current
            self.revision += 1
            self.status = "current"
            attempt["outcome"] = "published"
            attempt["revision"] = self.revision
        except Exception as error:
            self.status = "historical" if self.latest is not None else "empty"
            attempt["outcome"] = "cancelled" if self.cancelled else "error"
            if not self.cancelled:
                self.error_code = getattr(error, "code", "E_INDEX_IO")
                attempt["error_code"] = self.error_code
        finally:
            self.task = None
            update()

    def cancel(self, update):
        if self.task is not None:
            self.cancelled = True
            self.status = "historical" if self.latest is not None else "empty"
            update()

    def search(self, doi):
        if self.status != "current":
            raise ScopeError("请先重新核验当前快照。")
        return self.module.find_entries(self.latest, doi)
