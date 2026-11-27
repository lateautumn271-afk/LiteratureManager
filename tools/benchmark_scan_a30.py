"""A-30: large-scale synthetic scan benchmark for litman.indexer.

Everything is generated inside a TemporaryDirectory; no real library is touched.
Reports measured numbers only — no invented SLO. If the scan hits
``Budget.max_seconds`` the report says so instead of pretending it finished.

Usage:
    python tools/benchmark_scan_a30.py --files 2000 --out docs/benchmark.json
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from litman.indexer import Budget, ScanRefused, scan_index  # noqa: E402

MINIMAL_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
AUTHORS = ["Bo", "Ch", "Da", "Fe", "Ga", "He", "Ji", "Ka", "Li", "Ma",
           "Ni", "Ob", "Pa", "Qi", "Ro", "Su", "Ta", "Ur", "Wa", "Zh"]


def build_tree(root: Path, files: int) -> dict:
    per_author = max(1, (files - 100) // len(AUTHORS))
    made = 0
    for author in AUTHORS:
        target = root / author
        target.mkdir(parents=True, exist_ok=True)
        for index in range(per_author):
            (target / ("%s-%04d.pdf" % (author, index))).write_bytes(MINIMAL_PDF)
            made += 1
            if made >= files - 100:
                break
        if made >= files - 100:
            break
    for index in range(min(100, files - made)):
        suffix = ".txt" if index % 10 == 0 else ".pdf"
        (root / ("root-%04d%s" % (index, suffix))).write_bytes(
            b"notes\n" if suffix == ".txt" else MINIMAL_PDF)
        made += 1
    return {"files": made, "dirs": len(AUTHORS) + 1}


def run_once(root: Path) -> dict:
    tracemalloc.start()
    started = time.perf_counter()
    try:
        run = scan_index(str(root), budget=Budget(), list_only=False)
        rows = sum(1 for _ in run)
        stopped = getattr(run, "stopped_reason", None)
        error = None
    except ScanRefused as exc:
        rows, stopped, error = 0, "SCAN_REFUSED", str(exc)
    elapsed = time.perf_counter() - started
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {"seconds": round(elapsed, 4), "rows": rows, "stopped_reason": stopped,
            "error": error, "peak_bytes": peak}


def benchmark(files: int = 2000, *, keep: bool = False) -> dict:
    tmp = tempfile.mkdtemp(prefix="lm-a30-")
    root = Path(tmp) / "library"
    root.mkdir(parents=True)
    try:
        layout = build_tree(root, files)
        first = run_once(root)
        second = run_once(root)
    finally:
        if not keep:
            shutil.rmtree(tmp, ignore_errors=True)

    return {
        "generated_files": layout["files"],
        "directories": layout["dirs"],
        "first_scan": first,
        "second_scan": second,
        "slowdown_ratio": round(second["seconds"] / first["seconds"], 3) if first["seconds"] else None,
        "budget_truncated": bool(first["stopped_reason"]),
        "budget_max_seconds": Budget().max_seconds,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "note": "synthetic corpus in a temporary directory; no real library touched",
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--files", type=int, default=2000)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    report = benchmark(args.files)
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
