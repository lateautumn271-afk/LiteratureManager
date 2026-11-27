"""Read-only index for the approved Windows synthetic library fixture."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
from importlib.machinery import FileFinder
from itertools import combinations
import json
import os
from pathlib import Path
import stat
import sys
import time

ROOT = Path(__file__).absolute().parent
FIXTURES = ROOT / "fixtures"
REGISTRY = FIXTURES / "registry.json"
LIBRARIES = ("A", "B")
TEXT_PATHS = {
    "A/alpha.txt", "A/alpha-variant.txt", "A/topic/alpha-copy.txt",
    "B/alpha-copy.txt", "B/change.txt",
}
MODULE_NAMES = (
    "litman", "litman.indexer", "litman.indexer.scan", "litman.indexer.paths",
    "litman.intake.doi", "scihub_dl.doi",
)
LIMIT_BYTES = 1 << 20
STATE = {"read_only": True, "authoritative": False, "verified_archived": "NOT_CHECKED"}
CLI_OPENS = []

# This fixed source map is used only for CPython import observation.
CODE_FILES = frozenset(ROOT / rel for rel in (
    "library_index.py", "litman/__init__.py", "litman/indexer/__init__.py",
    "litman/indexer/scan.py", "litman/indexer/paths.py", "litman/indexer/extract.py",
    "litman/indexer/out.py", "litman/intake/__init__.py", "litman/intake/doi.py",
    "litman/_vendor/scihub_dl/__init__.py", "litman/_vendor/scihub_dl/doi.py",
))
CODE_DIRS = frozenset({ROOT / "litman" / "_vendor", *(p.parent for p in CODE_FILES)})
CACHE_PROBES = frozenset(
    p.parent / "__pycache__" / f"{p.stem}.{sys.implementation.cache_tag}.pyc"
    for p in CODE_FILES
)
FIXTURE_DIRS = frozenset(FIXTURES / rel for rel in ("A", "A/topic", "B"))
FIXTURE_ATTRIBUTES = FIXTURE_DIRS | {
    FIXTURES, REGISTRY, FIXTURES / "A/withheld.pdf", FIXTURES / "B/absent.txt",
    *(FIXTURES / rel for rel in TEXT_PATHS),
}
STDLIB_ROOT = Path(sys.base_prefix)
CLI_EVENTS = []
CLI_PHASE = "import"


class LibraryError(Exception):
    def __init__(self, code: str, detail: str, status: int = 3):
        super().__init__(detail)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Library:
    id: str
    declarations: tuple[tuple[str, str], ...]


def _directory(path: Path) -> None:
    st = os.lstat(path)
    if paths.is_reparse(st) or not stat.S_ISDIR(st.st_mode):
        raise LibraryError("E_ROOT_IDENTITY", str(path))


def _check_parents(path: Path) -> None:
    for parent in reversed(path.parents):
        _directory(parent)


def _file_identity(st: os.stat_result) -> tuple[int, ...]:
    if paths.is_reparse(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise LibraryError("E_FILE_IDENTITY", "expected a single-link regular file")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _consume_file(path: Path, before: os.stat_result, limit: int, consume) -> int:
    expected = _file_identity(before)
    if before.st_size > limit:
        raise LibraryError("E_READ_BUDGET", path.name)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        if _file_identity(os.fstat(fd)) != expected:
            raise LibraryError("E_FILE_CHANGED", path.name)
        remain = before.st_size
        while remain:
            chunk = os.read(fd, min(remain, 65536))
            if not chunk:
                raise LibraryError("E_FILE_CHANGED", path.name)
            consume(chunk)
            remain -= len(chunk)
        if _file_identity(os.fstat(fd)) != expected or _file_identity(os.lstat(path)) != expected:
            raise LibraryError("E_FILE_CHANGED", path.name)
    finally:
        os.close(fd)
    return before.st_size


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON member")
    return result


def read_registry_document() -> object:
    _check_parents(REGISTRY)
    data = bytearray()
    _consume_file(REGISTRY, os.lstat(REGISTRY), 16 * 1024, data.extend)
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)


def _doi(value: object) -> str:
    if not isinstance(value, str) or "\r" in value or "\n" in value:
        raise LibraryError("E_DOI", "expected one DOI", 2)
    items = normalize_line(value)
    if len(items) != 1 or items[0].key is None or items[0].reason_code is not None:
        raise LibraryError("E_DOI", "expected one DOI", 2)
    return items[0].key


def _valid_relative(value: str) -> bool:
    return bool(value) and not any(
        part in {"", ".", ".."} or part != part.rstrip(" .") or
        any(c in part for c in '\\:*?"<>|') or paths.is_forbidden_component(part)
        or any(ord(c) < 32 for c in part)
        for part in value.split("/")
    )


def load_registry() -> tuple[Library, ...]:
    try:
        document = read_registry_document()
    except (UnicodeError, ValueError) as exc:
        raise LibraryError("E_REGISTRY_STRUCTURE", str(exc), 2) from exc
    if not isinstance(document, dict) or set(document) != {"libraries"}:
        raise LibraryError("E_REGISTRY_STRUCTURE", "expected a libraries object", 2)
    records = document["libraries"]
    if not isinstance(records, list) or len(records) != len(LIBRARIES):
        raise LibraryError("E_REGISTRY_SCOPE", "expected the two approved libraries", 2)
    libraries = {}
    for record in records:
        if not isinstance(record, dict) or set(record) != {"id", "root", "doi"}:
            raise LibraryError("E_REGISTRY_STRUCTURE", "invalid library fields", 2)
        identifier = record["id"]
        if (identifier not in LIBRARIES or record["root"] != identifier
                or identifier in libraries):
            raise LibraryError("E_REGISTRY_SCOPE", "invalid or duplicate library binding", 2)
        declared = record["doi"]
        if not isinstance(declared, dict):
            raise LibraryError("E_REGISTRY_STRUCTURE", "invalid DOI declarations", 2)
        if len(declared) > 64:
            raise LibraryError("E_REGISTRY_STRUCTURE", "declaration budget exceeded", 2)
        declarations = {}
        seen = set()
        for rel, value in declared.items():
            if (not isinstance(rel, str) or not _valid_relative(rel)
                    or rel.casefold() in seen):
                raise LibraryError("E_REGISTRY_SCOPE", "invalid or duplicate relative path", 2)
            seen.add(rel.casefold())
            declarations[rel] = _doi(value)
        libraries[identifier] = Library(identifier, tuple(sorted(declarations.items())))
    return tuple(libraries[identifier] for identifier in LIBRARIES)


def _entry(library_id, rel, key, st=None, sha=None):
    return {
        "library_id": library_id, "relative_path": rel, "doi_key": key,
        "doi_source": "DECLARED_FIXTURE" if key is not None else None,
        "presence": "PRESENT" if st else "MISSING",
        "size": st.st_size if st else None,
        "mtime_ns": st.st_mtime_ns if st else None,
        "sha256": sha,
    }


def _observe(root, library, candidates, left):
    declared = dict(library.declarations)
    entries = []
    identities = {}
    observed = set()
    for candidate in candidates:
        rel = candidate.rel_path
        if not _valid_relative(rel) or rel.casefold() in observed:
            raise LibraryError("E_ENTRY_SCOPE", rel)
        observed.add(rel.casefold())
        target = root.joinpath(*rel.split("/"))
        _check_parents(target)
        st = os.lstat(target)
        identities[target] = _file_identity(st)
        if st.st_size != candidate.byte_size:
            raise LibraryError("E_FILE_CHANGED", rel)
        sha = None
        if f"{library.id}/{rel}" in TEXT_PATHS:
            digest = hashlib.sha256()
            left -= _consume_file(target, st, left, digest.update)
            sha = digest.hexdigest()
        entries.append(_entry(library.id, rel, declared.pop(rel, None), st, sha))
    for path, identity in identities.items():
        _check_parents(path)
        if _file_identity(os.lstat(path)) != identity:
            raise LibraryError("E_FILE_CHANGED", path.name)
    for rel, key in declared.items():
        if rel.casefold() in observed:
            raise LibraryError("E_ENTRY_SCOPE", "declaration case differs from observed path")
        entries.append(_entry(library.id, rel, key))
    return entries, left


def _known_equal(first, second, field):
    if first[field] is None or second[field] is None:
        return None
    return first[field] == second[field]


def _relationships(entries):
    present = (entry for entry in entries if entry["presence"] == "PRESENT")
    output = []
    for first, second in combinations(present, 2):
        same_bytes = _known_equal(first, second, "sha256")
        same_doi = _known_equal(first, second, "doi_key")
        if first["library_id"] != second["library_id"] and (same_bytes or same_doi):
            kind = "CROSS_LIBRARY_DUPLICATE"
        elif same_bytes:
            kind = "SAME_LIBRARY_SAME_BYTES"
        elif same_doi and same_bytes is False:
            kind = "SAME_DOI_DIFFERENT_BYTES"
        else:
            continue
        output.append({
            "kind": kind, "same_bytes": same_bytes, "same_declared_doi": same_doi,
            "paths": [f'{e["library_id"]}/{e["relative_path"]}' for e in (first, second)],
            "archive_granted": False, "delete_granted": False,
        })
    return output


def snapshot(registry: tuple[Library, ...]) -> dict:
    if tuple(library.id for library in registry) != LIBRARIES:
        raise LibraryError("E_REGISTRY_SCOPE", "unexpected library IDs", 2)
    entries = []
    files = dirs = 0
    bytes_left = LIMIT_BYTES
    deadline = time.monotonic() + 10
    for library in registry:
        root = FIXTURES / library.id
        _check_parents(root)
        seconds_left = deadline - time.monotonic()
        if seconds_left <= 0:
            raise LibraryError("E_SCAN_BUDGET", "TIMEOUT")
        run = scan_index(str(root), budget=Budget(max_dirs=32 - dirs, max_files=64 - files,
                                                  max_seconds=seconds_left),
                         list_only=True, strict_list=True)
        candidates = list(run)
        if run.stopped_reason:
            code = {
                "DIRECTORY_UNREADABLE": "E_SCAN_DIRECTORY",
                "AUDIT_CHANGED": "E_SCAN_CHANGED",
                "AUDIT_REPARSE": "E_REPARSE_POINT",
            }.get(run.stopped_reason, "E_SCAN_BUDGET")
            raise LibraryError(code, run.stopped_reason)
        for candidate in candidates:
            if candidate.failure_code or candidate.kind != "FILE":
                raise LibraryError(candidate.failure_code or "E_SCAN_INCOMPLETE", candidate.rel_path)
        if not run.completed or run.counters.bytes_read or run.counters.refusals:
            raise LibraryError("E_SCAN_INCOMPLETE", library.id)
        files += run.counters.files_seen
        dirs += run.counters.dirs_visited
        items, bytes_left = _observe(root, library, candidates, bytes_left)
        entries.extend(items)
    if time.monotonic() >= deadline:
        raise LibraryError("E_SCAN_BUDGET", "TIMEOUT")
    entries.sort(key=lambda e: (e["library_id"], e["relative_path"]))
    return {**STATE, "entries": entries, "relationships": _relationships(entries),
            "scan": {"directories": dirs, "files": files, "bytes_read": LIMIT_BYTES - bytes_left}}


def find_entries(index: dict, doi: str, library_id: str | None = None) -> list:
    key = _doi(doi)
    return [e for e in index["entries"] if e["presence"] == "PRESENT" and e["doi_key"] == key
            and (library_id is None or e["library_id"] == library_id)]


def recheck(registry: tuple[Library, ...], previous: dict) -> dict:
    current = snapshot(registry)
    old, new = ({(e["library_id"], e["relative_path"]): e for e in obj["entries"]}
                for obj in (previous, current))
    changed = [{"library_id": library, "relative_path": rel}
               for library, rel in sorted(old.keys() | new.keys())
               if old.get((library, rel)) != new.get((library, rel))]
    return {"snapshot": current, "changed": changed}


def _trace(kind, path=None, result="ok"):
    if len(CLI_EVENTS) >= 2048:
        raise LibraryError("E_IO_BOUNDARY", "observation budget")
    name = None
    if path is not None:
        name = path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path)
    CLI_EVENTS.append({"seq": len(CLI_EVENTS) + 1, "phase": CLI_PHASE,
                       "kind": kind, "path": name, "result": result})


def _cli_deny(event, path=None):
    _trace(event, path, "denied")
    raise LibraryError("E_IO_BOUNDARY", event)


def _audit_cli(event, args):
    if (event.startswith(("socket.", "sqlite3."))
            or event in {"subprocess.Popen", "os.system", "os.exec", "os.spawn",
                         "os.remove", "os.rmdir", "os.rename", "os.mkdir", "os.utime",
                         "os.link", "os.symlink", "os.truncate", "os.chmod"}):
        _cli_deny(event)
    if event == "open":
        name, _, flags = args
        if isinstance(name, int):
            _cli_deny(event)
        path = Path(os.path.abspath(os.fsdecode(name)))
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            _cli_deny(event, path)
        if path.suffix.casefold() == ".pdf":
            _cli_deny(event, path)
        if path.is_relative_to(STDLIB_ROOT):
            return
        if CLI_PHASE == "import" and path in CACHE_PROBES:
            _trace("cache_probe", path, "source_fallback")
            raise FileNotFoundError(str(path))
        if CLI_PHASE == "import" and path in CODE_FILES:
            _trace("code_open", path)
            return
        if not path.is_relative_to(FIXTURES):
            _cli_deny(event, path)
        rel = path.relative_to(FIXTURES).as_posix()
        if CLI_PHASE != "request" or (rel not in TEXT_PATHS and rel != "registry.json"):
            _cli_deny(event, path)
        _trace(event, path)
        CLI_OPENS.append(rel)
    if event == "os.listdir":
        path = Path(os.path.abspath(args[0]))
        if path.is_relative_to(STDLIB_ROOT):
            return
        if (path not in CODE_DIRS
                or sys._getframe(1).f_code is not FileFinder._fill_cache.__code__):
            _cli_deny(event, path)
        _trace("import_listdir", path)
    if event == "os.scandir":
        path = Path(os.path.abspath(args[0]))
        if CLI_PHASE != "request" or path not in FIXTURE_DIRS:
            _cli_deny(event, path)
        _trace("scandir", path)


def _cli_lstat(real_lstat, raw, *args, **kwargs):
    path = Path(os.path.abspath(raw))
    if not (path in ROOT.parents or path in CODE_DIRS or path in CODE_FILES
            or path in FIXTURE_ATTRIBUTES or path.is_relative_to(STDLIB_ROOT)):
        _cli_deny("lstat", path)
    try:
        state = real_lstat(raw, *args, **kwargs)
    except OSError:
        _trace("lstat", path, "error")
        raise
    _trace("lstat", path)
    return state


class _ObservedDirectory:
    def __init__(self, real_scandir, raw):
        self.path = Path(os.path.abspath(raw))
        self.iterator = real_scandir(raw)

    def __enter__(self):
        self.iterator.__enter__()
        return self

    def __exit__(self, *exc):
        return self.iterator.__exit__(*exc)

    def __iter__(self):
        for entry in self.iterator:
            _trace("dir_entry" if self.path / entry.name in FIXTURE_DIRS else "file_entry",
                   self.path / entry.name)
            yield entry


def _load_project():
    global Budget, ScanRefused, paths, scan_index, normalize_line
    from litman.indexer import Budget, ScanRefused, paths, scan_index
    from litman.intake.doi import normalize_line


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise LibraryError("E_ARGUMENT", message, 2)


def _arguments(argv):
    parser = Parser(prog="library_index")
    parser.add_argument("--io-evidence", action="store_true", help=argparse.SUPPRESS)
    modes = parser.add_subparsers(dest="command", required=True)
    modes.add_parser("libraries")
    for command in ("entries", "find"):
        mode = modes.add_parser(command)
        mode.add_argument("--library-id")
        if command == "find":
            mode.add_argument("doi")
    return parser.parse_args(argv)


def _json_line(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def _emit_error(exc, code, argv):
    diagnostic = {"error": code, "message": str(exc)}
    if argv is None and "--io-evidence" in sys.argv[1:]:
        diagnostic["io_evidence"] = CLI_EVENTS
    sys.stderr.write(_json_line(diagnostic))


def main(argv=None):
    try:
        arg = _arguments(argv)
        library_id = getattr(arg, "library_id", None)
        if library_id is not None and library_id not in LIBRARIES:
            raise LibraryError("E_LIBRARY_ID", "unknown library ID", 2)
        if arg.command == "find":
            _doi(arg.doi)
        registry = load_registry()
        if arg.command == "libraries":
            payload = {**STATE, "libraries": [library.id for library in registry]}
        else:
            payload = snapshot(registry)
            if arg.command == "find":
                hits = find_entries(payload, arg.doi, library_id)
                payload = {**STATE, "entries": hits, "scan": payload["scan"]}
            elif library_id is not None:
                payload["entries"] = [e for e in payload["entries"] if e["library_id"] == library_id]
                payload["relationships"] = [r for r in payload["relationships"]
                                            if all(p.startswith(library_id + "/") for p in r["paths"])]
        payload["modules"] = {name: sys.modules[name].__file__ for name in MODULE_NAMES}
        payload["observed_fixture_opens"] = list(CLI_OPENS)
        if arg.io_evidence:
            payload["io_evidence"] = list(CLI_EVENTS)
        sys.stdout.write(_json_line(payload))
        return 0
    except LibraryError as exc:
        _emit_error(exc, exc.code, argv)
        return exc.status
    except (OSError, ScanRefused) as exc:
        _emit_error(exc, getattr(exc, "code", "E_INDEX_IO"), argv)
        return 3


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    sys.stdout.reconfigure(newline="\n")
    sys.stderr.reconfigure(newline="\n")
    _real_lstat = os.lstat
    _real_scandir = os.scandir
    os.lstat = lambda raw, *a, **kw: _cli_lstat(_real_lstat, raw, *a, **kw)
    os.scandir = lambda raw: _ObservedDirectory(_real_scandir, raw)
    sys.addaudithook(_audit_cli)
    _trace("start")
    try:
        _load_project()
    except (LibraryError, ImportError, OSError) as exc:
        diagnostic = {"error": getattr(exc, "code", "E_IMPORT"), "message": str(exc)}
        if "--io-evidence" in sys.argv[1:]:
            diagnostic["io_evidence"] = CLI_EVENTS
        sys.stderr.write(_json_line(diagnostic))
        raise SystemExit(3)
    _trace("project_imported")
    CLI_PHASE = "request"
    raise SystemExit(main())

_load_project()
