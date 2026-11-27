"""Cleanup of stale ``.part`` files inside registered libraries (R5-32A / R6-34B).

Scope discipline:
    * only libraries registered in the product database, only if the root exists;
    * only names ending in ``.part`` (covers ``x.part`` and ``x.pdf.part``);
    * symlinks / junctions are never followed and never deleted;
    * a resolved path must stay inside the library root, otherwise it is skipped;
    * files younger than ``legacy_part_max_age_hours`` are left alone.
"""

from __future__ import annotations

import os
import stat
from datetime import datetime, timezone
from pathlib import Path

from ..portable import PortableConfig

PART_SUFFIX = ".part"
E_REPARSE = "E_SKIP_REPARSE_POINT"
E_ESCAPE = "E_SKIP_OUTSIDE_ROOT"
E_BUSY = "E_SKIP_SHARING_VIOLATION"
E_PERM = "E_SKIP_PERMISSION"
E_OTHER = "E_SKIP_OS_ERROR"


def is_reparse_point(path: Path) -> bool:
    """True for symlinks and NTFS junctions / other reparse points."""
    try:
        if path.is_symlink():
            return True
        info = path.stat(follow_symlinks=False)
    except OSError:
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _is_part(name: str) -> bool:
    return name.lower().endswith(PART_SUFFIX)


def cleanup_registered_parts(db, config: PortableConfig, *, now: float | None = None) -> dict:
    """Delete stale ``.part`` files in registered libraries and report precisely."""
    now = now if now is not None else datetime.now(timezone.utc).timestamp()
    cutoff = now - config.legacy_part_max_age_hours * 3600

    report = {
        "libraries_scanned": 0,
        "libraries_missing": [],
        "deleted": [],
        "skipped": [],
        "failed": [],
        "freed_bytes": 0,
        "cutoff_hours": config.legacy_part_max_age_hours,
    }

    for library in db.list_libraries():
        root = Path(library["root_path"])
        if not root.is_dir():
            report["libraries_missing"].append(str(root))
            continue
        report["libraries_scanned"] += 1
        try:
            resolved_root = root.resolve(strict=True)
        except OSError:
            report["libraries_missing"].append(str(root))
            continue

        for current, dirnames, filenames in os.walk(resolved_root, followlinks=False):
            current_path = Path(current)
            kept = []
            for name in dirnames:
                child = current_path / name
                if is_reparse_point(child):
                    report["skipped"].append({"path": str(child), "code": E_REPARSE})
                    continue
                kept.append(name)
            dirnames[:] = kept

            for name in filenames:
                if not _is_part(name):
                    continue
                candidate = current_path / name
                if is_reparse_point(candidate):
                    report["skipped"].append({"path": str(candidate), "code": E_REPARSE})
                    continue
                try:
                    resolved = candidate.resolve(strict=True)
                except OSError as exc:
                    report["skipped"].append({"path": str(candidate), "code": E_OTHER,
                                              "detail": type(exc).__name__})
                    continue
                if resolved_root not in resolved.parents:
                    report["skipped"].append({"path": str(candidate), "code": E_ESCAPE})
                    continue
                try:
                    info = resolved.stat()
                except OSError as exc:
                    report["failed"].append({"path": str(resolved), "code": E_OTHER,
                                             "detail": type(exc).__name__})
                    continue
                if info.st_mtime > cutoff:
                    report["skipped"].append({"path": str(resolved), "code": "KEEP_RECENT"})
                    continue
                try:
                    size = info.st_size
                    resolved.unlink()
                except PermissionError as exc:
                    code = E_BUSY if getattr(exc, "winerror", None) in (32, 33) else E_PERM
                    report["failed"].append({"path": str(resolved), "code": code,
                                             "detail": type(exc).__name__})
                    continue
                except OSError as exc:
                    report["failed"].append({"path": str(resolved), "code": E_OTHER,
                                             "detail": type(exc).__name__})
                    continue
                report["deleted"].append({"path": str(resolved), "bytes": size})
                report["freed_bytes"] += size

    return report
