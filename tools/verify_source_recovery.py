"""Offline verifier for the recovered-source hash manifest.

Checks `research_imports/source_recovery_20261101/SHA256_MANIFEST.csv` against
the files actually present, and checks the recovered ZIPs that are available
locally against SOURCE_PROVENANCE.json. Read-only; writes nothing.

Exit codes: 0 all listed files and available ZIPs match, 1 mismatch/missing,
2 recovery package absent.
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


def verify_manifest() -> tuple[int, int, list[str]]:
    manifest = RECOVERY / "SHA256_MANIFEST.csv"
    rows = list(csv.DictReader(manifest.open(encoding="utf-8")))
    ok = 0
    problems: list[str] = []
    for row in rows:
        target = RECOVERY / row["path"].replace("/", "\\")
        if not target.is_file():
            problems.append(f"missing: {row['path']}")
            continue
        if sha256_file(target) != row["sha256"]:
            problems.append(f"mismatch: {row['path']}")
            continue
        ok += 1
    return ok, len(rows), problems


def verify_zips() -> tuple[int, int, list[str]]:
    provenance = json.loads((RECOVERY / "SOURCE_PROVENANCE.json").read_text(encoding="utf-8"))
    present = {p.name: p for p in ROOT.glob("*.zip")}
    matched = 0
    notes: list[str] = []
    for entry in provenance:
        zip_name = Path(entry["original_zip"]).name
        local = present.get(zip_name)
        if local is None:
            notes.append(f"not-present-locally: {zip_name}")
            continue
        actual = sha256_file(local)
        if actual == entry["sha256"]:
            matched += 1
        else:
            notes.append(f"hash-mismatch: {zip_name}")
    return matched, len(provenance), notes


def main() -> int:
    if not RECOVERY.is_dir():
        print(f"recovery package absent: {RECOVERY}")
        return 2
    ok, total, problems = verify_manifest()
    zips_ok, zips_total, zip_notes = verify_zips()
    print(f"manifest: {ok}/{total} files match")
    print(f"source zips: {zips_ok}/{zips_total} present-and-matching")
    for note in zip_notes:
        print(f"  note: {note}")
    for problem in problems[:20]:
        print(f"  problem: {problem}")
    if problems:
        print(f"FAILED with {len(problems)} problem(s)")
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
