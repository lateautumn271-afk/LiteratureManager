"""Offline verifier for the recovered-source hash manifest.

Checks `research_imports/source_recovery_20261101/SHA256_MANIFEST.csv` against
the files actually present, and checks the recovered ZIPs that are available
locally against SOURCE_PROVENANCE.json. Read-only; writes nothing.

A ZIP whose local hash does not match the provenance record is a **failure**
(the earlier revision reported it as a note and still exited 0, so a tampered
archive passed). A ZIP that is simply absent locally is a gap, reported as
`not-present-locally` and counted, but not a hash failure.

Exit codes: 0 all listed files match and every present ZIP matches,
1 mismatch/missing/unsafe path, 2 recovery package absent.
"""
from __future__ import annotations

import csv
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RECOVERY = ROOT / "research_imports" / "source_recovery_20261101"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_member(relative: str) -> Path | None:
    """Map a manifest path to a file inside RECOVERY, or None if unsafe."""
    candidate = (RECOVERY / relative.replace("/", "\\")).resolve()
    try:
        candidate.relative_to(RECOVERY.resolve())
    except ValueError:
        return None
    return candidate


def verify_manifest() -> tuple[int, int, list[str]]:
    manifest = RECOVERY / "SHA256_MANIFEST.csv"
    rows = list(csv.DictReader(manifest.open(encoding="utf-8")))
    ok = 0
    problems: list[str] = []
    seen: set[str] = set()
    for row in rows:
        relative = row["path"]
        if relative in seen:
            problems.append(f"duplicate-row: {relative}")
            continue
        seen.add(relative)
        target = _resolve_member(relative)
        if target is None:
            problems.append(f"unsafe-path: {relative}")
            continue
        if not target.is_file():
            problems.append(f"missing: {relative}")
            continue
        if sha256_file(target) != row["sha256"]:
            problems.append(f"mismatch: {relative}")
            continue
        ok += 1
    return ok, len(rows), problems


def verify_zips() -> tuple[int, int, list[str], list[str]]:
    provenance = json.loads((RECOVERY / "SOURCE_PROVENANCE.json").read_text(encoding="utf-8"))
    present = {p.name: p for p in ROOT.glob("*.zip")}
    matched = 0
    notes: list[str] = []
    problems: list[str] = []
    claimed: set[str] = set()
    for entry in provenance:
        zip_name = Path(entry["original_zip"]).name
        claimed.add(zip_name)
        local = present.get(zip_name)
        if local is None:
            notes.append(f"not-present-locally: {zip_name}")
            continue
        actual = sha256_file(local)
        if actual == entry["sha256"]:
            matched += 1
        else:
            problems.append(
                f"archive-hash-mismatch: {zip_name} expected {entry['sha256']} actual {actual}"
            )
    for name in sorted(set(present) - claimed):
        notes.append(f"unlisted-local-archive: {name}")
    return matched, len(provenance), notes, problems


def main() -> int:
    if not RECOVERY.is_dir():
        print(f"recovery package absent: {RECOVERY}")
        return 2
    ok, total, problems = verify_manifest()
    zips_ok, zips_total, zip_notes, zip_problems = verify_zips()
    print(f"manifest: {ok}/{total} files match")
    print(f"source zips: {zips_ok}/{zips_total} present-and-matching")
    for note in zip_notes:
        print(f"  note: {note}")
    for problem in problems[:20]:
        print(f"  problem: {problem}")
    for problem in zip_problems:
        print(f"  problem: {problem}")
    failures = len(problems) + len(zip_problems)
    if failures:
        print(f"FAILED with {failures} problem(s)")
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
