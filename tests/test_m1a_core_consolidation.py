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
from litman.acquisition import oa_discovery, oa_transport  # noqa: E402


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


class StoreTransactions(unittest.TestCase):
    """Single transaction write entry: all-or-nothing, plus pragma and guard checks."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self._tmp.name) / "store.db")
        from litman.store import connect
        self.conn = connect(self.db)
        self.conn.execute("CREATE TABLE probe (k TEXT PRIMARY KEY, v TEXT NOT NULL)")

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def test_transaction_commits_atomically(self):
        from litman.store import tx
        with tx(self.conn):
            self.conn.execute("INSERT INTO probe VALUES ('a','1')")
            self.conn.execute("INSERT INTO probe VALUES ('b','2')")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM probe").fetchone()[0], 2)

    def test_transaction_rolls_back_on_error(self):
        from litman.store import tx
        with self.assertRaises(RuntimeError):
            with tx(self.conn):
                self.conn.execute("INSERT INTO probe VALUES ('a','1')")
                raise RuntimeError("boom")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM probe").fetchone()[0], 0)

    def test_pragmas_are_effective(self):
        from litman.store import read_pragmas
        pragmas = read_pragmas(self.conn)
        self.assertEqual(str(pragmas["journal_mode"]).lower(), "wal")
        self.assertEqual(pragmas["foreign_keys"], 1)
        self.assertEqual(pragmas["synchronous"], 2)  # FULL (honest boundary, not a C3 claim)

    def test_principal_guards(self):
        from litman.store import StoreError, check_actor, check_principal
        self.assertEqual(check_principal("human:owner"), "human:owner")
        with self.assertRaises(StoreError):
            check_principal("")
        with self.assertRaises(StoreError):
            check_actor("")


class IndexerIsReadOnly(unittest.TestCase):
    """A-24: scanning must not modify bytes, mtime, or directory contents."""

    def test_scan_leaves_library_untouched(self):
        from litman.indexer import Budget, scan_index

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "library"
            files = {"a.pdf": b"%PDF-1.7 alpha", "b/c.txt": b"notes", "d.md": b"# doc"}
            for name, body in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)
            before = {p: (_digest(p), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
            listing_before = sorted(str(p) for p in root.rglob("*"))

            run = scan_index(str(root), budget=Budget(), list_only=True)
            entries = [str(getattr(item, "path", item)) for item in run]

            after = {p: (_digest(p), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
            self.assertEqual(before, after, "scan must not change bytes or mtime")
            self.assertEqual(listing_before, sorted(str(p) for p in root.rglob("*")))
            self.assertGreaterEqual(len(entries), len(files))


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


class DispatchSingleUse(unittest.TestCase):
    """P3-01: the minted sender must refuse a second call before any DNS work."""

    def _root(self, tmp: Path) -> tuple:
        (tmp / "approval").mkdir(parents=True)
        (tmp / "var" / "dispatch").mkdir(parents=True)
        grant = {
            "schema": "lm.oa.live-grant.v1", "trial_id": "live-trial-001", "target": "A",
            "dois": list(oa_transport.LIVE_DOIS), "batch_id": "b1",
            "queue_sha256": "a" * 64, "preview_sha256": "b" * 64,
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        raw = json.dumps(grant, sort_keys=True).encode("utf-8")
        (tmp / "approval" / oa_transport.APPROVAL_NAME).write_bytes(raw)
        record = {
            "schema": oa_transport.DISPATCH_SCHEMA, "dispatch_id": "d" * 24,
            "nonce": "c" * 32, "doi": oa_transport.LIVE_DOIS[0], "ticket": 1,
            "grant_sha256": hashlib.sha256(raw).hexdigest(),
            "batch_id": "b1", "queue_sha256": "a" * 64, "preview_sha256": "b" * 64,
            "confirmation": {"at": datetime.now(timezone.utc).isoformat(),
                             "scope": "SINGLE_REQUEST"},
            "quota_remaining": 1,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        }
        (tmp / "var" / "dispatch" / (record["dispatch_id"] + ".json")).write_bytes(
            json.dumps(record, sort_keys=True).encode("utf-8"))
        return record["dispatch_id"] + " " + record["nonce"]

    def test_second_send_is_refused(self):
        touched = []
        original_route = oa_transport.select_route
        original_proxy = oa_transport.check_proxy
        original_alias = oa_transport.check_alias
        original_ctx = None

        class _Ctx:
            minimum_version = None

            def __init__(self, *args, **kwargs):
                pass

            def load_default_certs(self, *args, **kwargs):
                pass

        def spy(_iphlp):
            touched.append(1)
            raise AssertionError("NETWORK_REACHED")

        original_ctx = oa_transport.ssl.SSLContext
        oa_transport.ssl.SSLContext = _Ctx
        oa_transport.select_route = spy
        oa_transport.check_proxy = lambda: None
        oa_transport.check_alias = lambda: (None, 1)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                token = self._root(Path(tmp))
                send = oa_transport.authorize_dispatch(oa_transport.LIVE_DOIS[0], token, Path(tmp))
                start = time.monotonic()
                with contextlib.redirect_stdout(io.StringIO()):
                    send(start, start + 10)  # the transport swallows the probe failure
                self.assertEqual(len(touched), 1, "first call must reach the boundary probe")
                with self.assertRaises(oa_transport.DispatchDenied) as caught:
                    send(start, start + 10)
                self.assertEqual(caught.exception.code, "D_REPLAY")
                self.assertEqual(len(touched), 1, "second call must not touch the network path")
        finally:
            oa_transport.select_route = original_route
            oa_transport.check_proxy = original_proxy
            oa_transport.check_alias = original_alias
            oa_transport.ssl.SSLContext = original_ctx


class CliEndToEnd(unittest.TestCase):
    """init / status / intake / scan: deterministic JSON and exit codes."""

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

            library = Path(tmp) / "library"
            library.mkdir()
            (library / "one.pdf").write_bytes(b"%PDF-1.7 x")
            code, out = self._run(["scan", "--library-path", str(library), "--read-only", "--json"])
            self.assertEqual(code, 0, out)
            self.assertTrue(out["read_only"])

            code, out = self._run(["scan", "--library-path", str(library), "--json"])
            self.assertEqual(code, 2)
            self.assertEqual(out["error"], "E_READ_ONLY_REQUIRED")


if __name__ == "__main__":
    unittest.main()
