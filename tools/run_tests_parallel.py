#!/usr/bin/env python
"""Parallel unittest runner using only the Python standard library.

Each tests/test_*.py module runs in its own worker process through
ProcessPoolExecutor (max_tasks_per_child=1). Usage from repository root:

    python tools/run_tests_parallel.py
    python tools/run_tests_parallel.py --workers 6 -v
    python tools/run_tests_parallel.py --pattern "test_v4_wave45a_*.py"

Exit code 0 means all green; 1 means failures/errors/unexpected successes.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import multiprocessing
import os
import sys
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _worker_init(root_str: str) -> None:
    os.chdir(root_str)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)


def _format_items(items) -> list:
    rows = []
    for test, trace in items or []:
        try:
            test_id = test.id()
        except Exception:
            test_id = repr(test)
        rows.append({"test": test_id, "traceback": str(trace or "")})
    return rows


def _run_module(task: tuple) -> dict:
    module_name, verbosity = task
    started = time.monotonic()
    try:
        suite = unittest.defaultTestLoader.loadTestsFromName(module_name)
        stream = io.StringIO()
        runner = unittest.TextTestRunner(stream=stream, verbosity=verbosity)
        sink = io.StringIO()
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            result = runner.run(suite)
        return {
            "module": module_name,
            "tests": int(result.testsRun),
            "failures": len(result.failures),
            "errors": len(result.errors),
            "skipped": len(result.skipped),
            "unexpected": len(result.unexpectedSuccesses),
            "failure_items": _format_items(result.failures),
            "error_items": _format_items(result.errors),
            "elapsed": time.monotonic() - started,
        }
    except BaseException as exc:
        return {
            "module": module_name,
            "tests": 0,
            "failures": 0,
            "errors": 1,
            "skipped": 0,
            "unexpected": 0,
            "failure_items": [],
            "error_items": [{
                "test": module_name,
                "traceback": "%s: %s" % (type(exc).__name__, exc),
            }],
            "elapsed": time.monotonic() - started,
        }


def _discover(root: Path, pattern: str) -> list:
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return []
    modules = []
    for path in sorted(tests_dir.glob(pattern)):
        if not path.is_file() or path.suffix != ".py":
            continue
        if path.name == "__init__.py":
            continue
        rel = path.relative_to(root).with_suffix("")
        modules.append(".".join(rel.parts))
    return modules


def _print_failures(report: dict) -> None:
    for kind, key in (("ERROR", "error_items"), ("FAIL", "failure_items")):
        for item in report.get(key) or []:
            print("%s: %s" % (kind, item.get("test", "?")))
            trace = item.get("traceback", "")
            if trace:
                print(trace.rstrip())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Run tests/test_*.py in parallel with ProcessPoolExecutor + unittest.")
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1,
                        help="number of worker processes (default: CPU count)")
    parser.add_argument("--pattern", default="test_*.py",
                        help="glob under tests/ (default: test_*.py)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="print one progress line per module")
    parser.add_argument("--root", default=str(REPO_ROOT),
                        help="repository root (default: parent of tools/)")
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    root = Path(args.root).expanduser().resolve()
    modules = _discover(root, args.pattern)
    if not modules:
        print("no test modules matched: pattern=%r root=%s" % (args.pattern, root))
        return 1
    workers = max(1, int(args.workers or 1))
    print("parallel tests: %d modules, %d workers, pattern=%s"
          % (len(modules), workers, args.pattern), flush=True)

    started = time.monotonic()
    reports = []
    tasks = [(name, 2 if args.verbose else 0) for name in modules]
    pool_kwargs = {"initializer": _worker_init, "initargs": (str(root),)}
    if "spawn" in multiprocessing.get_all_start_methods():
        pool_kwargs["mp_context"] = multiprocessing.get_context("spawn")
        pool_kwargs["max_tasks_per_child"] = 1
    with ProcessPoolExecutor(max_workers=workers, **pool_kwargs) as pool:
        futures = {pool.submit(_run_module, task): task[0] for task in tasks}
        for future in as_completed(futures):
            name = futures[future]
            try:
                report = future.result()
            except BaseException as exc:
                report = {
                    "module": name,
                    "tests": 0,
                    "failures": 0,
                    "errors": 1,
                    "skipped": 0,
                    "unexpected": 0,
                    "failure_items": [],
                    "error_items": [{
                        "test": name,
                        "traceback": "%s: %s" % (type(exc).__name__, exc),
                    }],
                    "elapsed": 0.0,
                }
            reports.append(report)
            if args.verbose:
                status = "ok"
                if report.get("failures") or report.get("errors") or report.get("unexpected"):
                    status = "FAIL"
                print("[%s] %s tests=%d fail=%d err=%d skip=%d %.2fs"
                      % (status, name, report.get("tests", 0),
                         report.get("failures", 0), report.get("errors", 0),
                         report.get("skipped", 0), report.get("elapsed", 0.0)),
                      flush=True)
            if report.get("failures") or report.get("errors"):
                _print_failures(report)

    total_tests = sum(int(r.get("tests", 0)) for r in reports)
    total_failures = sum(int(r.get("failures", 0)) for r in reports)
    total_errors = sum(int(r.get("errors", 0)) for r in reports)
    total_skipped = sum(int(r.get("skipped", 0)) for r in reports)
    total_unexpected = sum(int(r.get("unexpected", 0)) for r in reports)
    elapsed = time.monotonic() - started
    print("-" * 64)
    print("modules=%d tests=%d failures=%d errors=%d skipped=%d unexpected=%d elapsed=%.2fs"
          % (len(reports), total_tests, total_failures, total_errors,
             total_skipped, total_unexpected, elapsed))
    return 0 if not (total_failures or total_errors or total_unexpected) else 1


if __name__ == "__main__":
    raise SystemExit(main())
