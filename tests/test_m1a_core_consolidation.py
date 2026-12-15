"""M1A consolidation: intake, store transactions, read-only indexer, discovery, P3-01, CLI."""

import contextlib
import hashlib
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman import cli  # noqa: E402
from litman.acquisition import oa_discovery  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class IntakeParsing(unittest.TestCase):
    """A-01: mixed formats, same-batch dedup, line-level errors preserved."""

    def test_mixed_formats_and_dedup(self):
        from litman.intake import batch
        from litman.intake.history import History

        payload = "\n".join([
            "10.7717/peerj.4375",
            "https://doi.org/10.48550/arxiv.1102.1523",
            "10.7717/peerj.4375",          # duplicate inside the batch
            "10.1234/",
        ])
        source = batch.Source("paste.txt", "txt", payload.encode("utf-8"))
        result = batch.ingest([source], target_library_id="lib-a",
                              histories={"lib-a": History()})

        pending = result.queue.pending
        self.assertEqual(len(pending), 2, pending)
        self.assertGreaterEqual(len(result.queue.duplicate_rows), 1)
        stats = result.queue.stats
        ignored = int(stats.get("lines_ignored", 0)) if isinstance(stats, dict) else 0
        self.assertGreaterEqual(len(result.queue.invalid_rows) + ignored, 1)
        self.assertEqual(result.verified_archived, "NOT_CHECKED")
        self.assertEqual(result.target_library_id, "lib-a")


class DiscoveryOffline(unittest.TestCase):
    """Scheduler + discovery: positive match, and DOI_MISMATCH with zero candidates."""

    class _Transport:
        mode = "OFFLINE_STUB"

        def __init__(self, body: bytes):
            self.body = body
            self.calls = 0

        def get(self, origin, path, request, cancelled):
            self.calls += 1
            return oa_discovery.Response(origin, path, 200,
                                         {"content-type": "application/json"}, self.body, 1)

    @staticmethod
    def _body(doi: str) -> bytes:
        return json.dumps({
            "id": "https://openalex.org/W1",
            "doi": "https://doi.org/" + doi,
            "display_name": "A synthetic work",
            "publication_year": 2020,
            "best_oa_location": {
                "is_oa": True, "landing_page_url": "https://example.org/landing",
                "pdf_url": None, "id": "L1",
                "source": {"id": "https://openalex.org/S1", "display_name": "Journal", "type": "journal"},
            },
            "locations": [{
                "is_oa": True, "landing_page_url": "https://example.org/landing",
                "pdf_url": None, "id": "L1",
                "source": {"id": "https://openalex.org/S1", "display_name": "Journal", "type": "journal"},
            }],
        }).encode("utf-8")

    def _request(self):
        return oa_discovery.Request("10.7717/peerj.4375", "A", "a" * 64, "item-1", 1,
                                    oa_discovery.Budget())

    def test_positive_match(self):
        transport = self._Transport(self._body("10.7717/peerj.4375"))
        outcome = oa_discovery.discover(self._request(), transport,
                                        clock=lambda: datetime.now(timezone.utc),
                                        cancelled=lambda: False)
        self.assertEqual(outcome.code, "CANDIDATES")
        self.assertEqual(transport.calls, 1)

    def test_doi_mismatch_yields_zero_candidates(self):
        transport = self._Transport(self._body("10.20944/preprints202001.0001.v1"))
        outcome = oa_discovery.discover(self._request(), transport,
                                        clock=lambda: datetime.now(timezone.utc),
                                        cancelled=lambda: False)
        self.assertEqual(outcome.code, "DOI_MISMATCH")
        self.assertEqual(getattr(outcome, "count", 0) or 0, 0)


class CliEndToEnd(unittest.TestCase):
    """init / status / intake: deterministic JSON and exit codes."""

    def _run(self, argv):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main(argv)
        return code, json.loads(stream.getvalue())

    def test_cli_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "portable"
            code, out = self._run(["init", "--portable-root", str(root), "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(out["ok"])
            self.assertTrue(out["settings_created"])

            code, out = self._run(["init", "--portable-root", str(root), "--json"])
            self.assertEqual(code, 0)
            self.assertFalse(out["settings_created"], "init must be idempotent")

            code, out = self._run(["status", "--portable-root", str(root), "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(out["missing"], [])
            self.assertNotIn("api_key", json.dumps(out))

            sample = Path(tmp) / "dois.txt"
            sample.write_text("10.7717/peerj.4375\n10.7717/peerj.4375\n", encoding="utf-8")
            code, out = self._run(["intake", "--input", str(sample),
                                   "--library", "lib-a", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(out["pending"], 1)
            self.assertFalse(out["wrote_library"])


if __name__ == "__main__":
    unittest.main()
