"""A-32: bounded live OA end-to-end trial through the Mihomo channel.

Dry-run by default. Real network traffic happens only with ``--execute`` and is
capped hard: 2 metadata GETs (one per fixed DOI), at most 3 public PDF candidates
for the positive DOI, 20 MiB per file, 15 s metadata / 30 s download timeouts,
serial with a >=1 s gap. TLS verification is never disabled, no API key is used,
and nothing is written outside a TemporaryDirectory.

    python -B tools/verify_live_oa_a32.py --execute
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from litman.acquisition.downloader import StreamDownloader  # noqa: E402
from litman.acquisition.sources import (  # noqa: E402
    GenericOpenPDFAdapter, HttpTransport, OpenAlexSourceAdapter, SciHubPolicyStubAdapter,
    SourceChain, sanitize_url,
)
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.archive import archive_verified  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.reporting import export_doi_lists, export_job_report  # noqa: E402
from litman.validation import WorkTarget, validate_candidate  # noqa: E402

POSITIVE = "10.7717/peerj.4375"
NEGATIVE = "10.48550/arxiv.1102.1523"
DOI_MISMATCH_EXPECTED = "10.1109/mcse.2011.37"
MAX_CANDIDATES = 3
MAX_FILE_BYTES = 20 * 1024 * 1024
METADATA_TIMEOUT = 15
DOWNLOAD_TIMEOUT = 30
MIN_GAP_SECONDS = 1.0


def channel_precheck() -> dict:
    """Read-only inspection: never changes routing, proxy or firewall."""
    proxy = {name: os.environ.get(name) for name in
             ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY")}
    interface = None
    try:
        import ctypes
        from ctypes import wintypes
        iphlp = ctypes.WinDLL("iphlpapi", use_last_error=True)
        iphlp.ConvertInterfaceIndexToLuid.argtypes = [wintypes.ULONG,
                                                      ctypes.POINTER(ctypes.c_uint64)]
        luid = ctypes.c_uint64()
        rc = iphlp.ConvertInterfaceIndexToLuid(42, ctypes.byref(luid))
        interface = {"index": 42, "exists": rc == 0, "luid": int(luid.value) if rc == 0 else None}
    except Exception as exc:  # noqa: BLE001 - inspection must not abort the trial
        interface = {"index": 42, "error": type(exc).__name__}
    return {
        "proxy_environment": {k: v for k, v in proxy.items() if v},
        "interface_42": interface,
        "tls_verification": "ENABLED (urllib default context)",
        "api_key_used": False,
        "python": platform.python_version(),
        "platform": platform.platform(),
    }


def _family_from_author(value) -> str | None:
    """Derive a family name from a document's own author field. Never invents one."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip().split(";")[0].split(" and ")[0].strip()
    if not text:
        return None
    if "," in text:
        family = text.split(",")[0].strip()
    else:
        parts = text.split()
        family = parts[-1] if parts else ""
    family = "".join(ch for ch in family if ch.isalpha() or ch in " -'")
    return family.strip() or None


def _magic_is_pdf(path: Path) -> bool:
    try:
        with open(path, "rb") as stream:
            return b"%PDF-" in stream.read(1024)
    except OSError:
        return False


def run_trial(*, execute: bool) -> dict:
    started = time.monotonic()
    report = {"mode": "EXECUTE" if execute else "DRY_RUN",
              "channel": channel_precheck(), "dois": {}, "downloads": [],
              "validation": None, "archive": None, "export": None,
              "limits": {"metadata_gets": 2, "candidates": MAX_CANDIDATES,
                         "max_file_bytes": MAX_FILE_BYTES,
                         "metadata_timeout": METADATA_TIMEOUT,
                         "download_timeout": DOWNLOAD_TIMEOUT,
                         "min_gap_seconds": MIN_GAP_SECONDS}}

    if not execute:
        report["note"] = "dry run: no request issued; re-run with --execute"
        return report

    with tempfile.TemporaryDirectory(prefix="lm-a32-") as tmp:
        base = Path(tmp)
        paths = init_portable_root(base / "portable")
        library = base / "library"
        library.mkdir()
        config = PortableConfig(temp_max_bytes=64 * 1024 * 1024,
                                temp_single_file_max_bytes=MAX_FILE_BYTES)
        db = Database(paths.root)
        try:
            db.register_library("live-trial", "LiveTrialLib", str(library))
            job = db.create_job("live-trial", "ACQUIRE")
            transport = HttpTransport(timeout=METADATA_TIMEOUT)
            adapters = [SciHubPolicyStubAdapter(),
                        OpenAlexSourceAdapter(transport),
                        GenericOpenPDFAdapter([])]
            chain = SourceChain(adapters, config, sleep=time.sleep,
                                min_interval_seconds=MIN_GAP_SECONDS, max_attempts=1)

            results = {}
            for label, doi in (("positive", POSITIVE), ("negative", NEGATIVE)):
                item_id = db.add_job_item(job, doi, "openalex")
                began = time.monotonic()
                result, trail = chain.run(doi=doi, target="A", batch_id="a" * 64,
                                          item_id="item-%s" % label)
                elapsed = round(time.monotonic() - began, 3)
                entry = {"doi": doi, "code": result.code, "candidates": len(result.candidates),
                         "elapsed_seconds": elapsed, "trail": trail,
                         "candidate_urls": [sanitize_url(c.url) for c in result.candidates][:5],
                         "job_item_id": item_id}
                report["dois"][label] = entry
                results[label] = result
                if label == "positive":
                    time.sleep(MIN_GAP_SECONDS)

            negative = results["negative"]
            openalex_trail = [row for row in report["dois"]["negative"]["trail"]
                              if row.get("source") == "openalex"]
            report["dois"]["negative"]["openalex_code"] = (
                openalex_trail[0]["code"] if openalex_trail else None)
            report["dois"]["negative"]["mismatch_as_expected"] = (
                bool(openalex_trail) and openalex_trail[0]["code"] == "DOI_MISMATCH"
                and len(negative.candidates) == 0)

            positive = results["positive"]
            report["dois"]["positive"]["has_candidates"] = bool(positive.candidates)

            if positive.ok:
                workspace = TempWorkspace(paths, config)
                downloader = StreamDownloader(workspace, db, config,
                                              transport=HttpTransport(timeout=DOWNLOAD_TIMEOUT),
                                              sleep=time.sleep)
                item_id = report["dois"]["positive"]["job_item_id"]
                chosen = None
                ordered = sorted(positive.candidates,
                                 key=lambda c: 0 if (c.note or "") == "oa_pdf" else 1)
                for candidate in ordered[:MAX_CANDIDATES]:
                    url = candidate.url
                    attempt = {"url": sanitize_url(url), "note": candidate.note}
                    began = time.monotonic()
                    try:
                        outcome = downloader.download(
                            job_id=job, item_id=item_id, library_id="live-trial",
                            doi=POSITIVE, url=url, max_attempts=1)
                        attempt.update({"ok": outcome.ok, "code": outcome.code,
                                        "bytes": outcome.bytes_written,
                                        "http_status": outcome.http_status,
                                        "seconds": round(time.monotonic() - began, 3)})
                        if outcome.ok and outcome.path and _magic_is_pdf(Path(outcome.path)):
                            chosen = outcome
                            attempt["accepted"] = True
                            report["downloads"].append(attempt)
                            break
                        attempt["accepted"] = False
                    except Exception as exc:  # noqa: BLE001 - report, do not abort
                        attempt.update({"ok": False, "code": type(exc).__name__,
                                        "seconds": round(time.monotonic() - began, 3)})
                    report["downloads"].append(attempt)

                if chosen is not None:
                    pdf = Path(chosen.path)
                    target = WorkTarget(doi=POSITIVE, kind="ARTICLE")
                    began = time.monotonic()
                    outcome_v = validate_candidate(pdf, target)
                    report["validation"] = {
                        "decision": outcome_v.decision,
                        "tech_status": outcome_v.tech.status,
                        "pages": outcome_v.tech.page_count,
                        "identity": outcome_v.identity.method,
                        "sha256": outcome_v.tech.sha256,
                        "bytes": chosen.bytes_written,
                        "seconds": round(time.monotonic() - began, 3),
                    }
                    meta = outcome_v.tech.metadata or {}
                    author = _family_from_author(meta.get("author")) or \
                        _family_from_author(meta.get("creator"))
                    title = positive.title or (meta.get("title") or None)
                    year = positive.year
                    report["validation"]["metadata_provenance"] = {
                        "title": "openalex" if positive.title else ("pdf" if title else None),
                        "author": "pdf" if author else None,
                        "year": "openalex" if year else None,
                        "raw_author": (meta.get("author") or meta.get("creator") or None),
                    }
                    if outcome_v.decision == "VERIFIED" and author and title:
                        naming_target = WorkTarget(doi=POSITIVE, title=title,
                                                   first_author_family=author, year=year,
                                                   kind="ARTICLE")
                        archived = archive_verified(db, pdf, outcome_v, naming_target,
                                                    "live-trial", job_item_id=item_id)
                        report["archive"] = {
                            "rel_path": archived["rel_path"],
                            "library": archived["library_id"],
                            "old_backup_kept": archived["old_backup_kept"],
                            "author_used": author,
                        }
                    elif outcome_v.decision == "VERIFIED":
                        report["archive_skipped"] = (
                            "verified but no author/title observable in the PDF or metadata; "
                            "refusing to invent one")

                out_dir = base / "reports"
                export_doi_lists(db, job, out_dir)
                export_job_report(db, job, fmt="json", output_path=out_dir / "report.json")
                success_text = (out_dir / "success_dois.txt").read_text(encoding="utf-8").strip()
                failed_text = (out_dir / "failed_dois.txt").read_text(encoding="utf-8").strip()
                report["export"] = {
                    "success_dois": success_text.splitlines(),
                    "failed_dois": failed_text.splitlines(),
                    "negative_excluded_from_success": NEGATIVE not in success_text.splitlines(),
                    "states": [row["state"] for row in db.list_job_items(job)],
                }
        finally:
            db.close()

    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    report["retained_artifacts"] = "none (temporary directory removed)"
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true",
                        help="actually issue the bounded network requests")
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    report = run_trial(execute=args.execute)
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
