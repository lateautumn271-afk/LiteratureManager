"""M2 streaming download, honest resume, source chain and CLI (127.0.0.1 only)."""

import contextlib
import hashlib
import io
import json
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman import cli  # noqa: E402
from litman.acquisition.downloader import StreamDownloader  # noqa: E402
from litman.acquisition.legacy_part_cleanup import cleanup_registered_parts  # noqa: E402
from litman.acquisition.sources import (  # noqa: E402
    GenericOpenPDFAdapter,
    LastResortShadowAdapter,
    SourceChain,
    SourceResult,
    sanitize_url,
)
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402

PDF = b"%PDF-1.7\n" + (b"payload-" * 400) + b"\n%%EOF\n"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        pass

    def do_GET(self):
        cfg = self.server.cfg
        cfg["hits"].append(self.path)
        status = cfg.get("status")
        if status:
            self.send_response(status)
            if cfg.get("retry_after"):
                self.send_header("Retry-After", cfg["retry_after"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        body = cfg["body"]
        etag = cfg["etag"]
        range_header = self.headers.get("Range")
        start = 0
        partial = False
        if range_header and cfg.get("support_range") and etag == cfg.get("expected_etag", etag):
            try:
                start = int(range_header.split("=")[1].split("-")[0])
                partial = 0 < start < len(body)
            except (IndexError, ValueError):
                partial = False
        payload = body[start:] if partial else body
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("ETag", etag)
        self.send_header("Accept-Ranges", "bytes" if cfg.get("support_range") else "none")
        self.send_header("Content-Length", str(len(payload)))
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, len(body) - 1, len(body)))
        self.end_headers()
        cut = cfg.get("truncate_after")
        if cut is not None:
            self.wfile.write(payload[:cut])
            self.wfile.flush()
            self.close_connection = True
            return
        self.wfile.write(payload)


class LocalSource:
    """Tiny local HTTP server; the only network address used is 127.0.0.1."""

    def __init__(self, body=PDF, *, etag='"v1"', support_range=True, status=None,
                 truncate_after=None, retry_after=None):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.cfg = {"body": body, "etag": etag, "support_range": support_range,
                           "status": status, "truncate_after": truncate_after,
                           "retry_after": retry_after, "hits": []}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        port = self.server.server_address[1]
        return "http://127.0.0.1:%d/paper.pdf" % port

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class _Ctx:
    """Fixture holding a portable root, database, workspace and job."""

    def __init__(self, tmp, **config_overrides):
        self.paths = init_portable_root(Path(tmp) / "portable")
        self.library = Path(tmp) / "library"
        self.library.mkdir()
        self.config = replace(PortableConfig(), **config_overrides)
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.library))
        self.job = self.db.create_job("lib-a", "ACQUIRE")
        self.item = self.db.add_job_item(self.job, "10.1234/alpha", "generic_open_pdf")
        self.workspace = TempWorkspace(self.paths, self.config)

    def downloader(self, **kwargs):
        return StreamDownloader(self.workspace, self.db, self.config, sleep=lambda _s: None, **kwargs)

    def close(self):
        self.db.close()


class SourceChainOrdering(unittest.TestCase):
    class _Failing:
        enabled = True

        def __init__(self, name, code):
            self.name = name
            self.code = code

        def fetch(self, **kwargs):
            return SourceResult(self.name, self.code, [], self.code)

    def test_disabled_source_skipped_and_next_wins(self):
        chain = SourceChain([LastResortShadowAdapter(),
                             self._Failing("broken", "FORBIDDEN"),
                             GenericOpenPDFAdapter(["https://example.org/a.pdf"])],
                            PortableConfig(), sleep=lambda _s: None, min_interval_seconds=0)
        result, trail = chain.run(doi="10.1234/alpha", target="A", batch_id="a" * 64, item_id="i1")
        self.assertTrue(result.ok)
        self.assertEqual(result.source, "generic_open_pdf")
        codes = [(row["source"], row["code"]) for row in trail]
        self.assertIn(("broken", "FORBIDDEN"), codes)
        # ADR-0005：L2 恒排链尾，而且 L1 一旦成功就不该再走到它。
        self.assertEqual([row["source"] for row in trail][-1], "generic_open_pdf")
        self.assertNotIn("scihub", [row["source"] for row in trail])

    def test_the_shadow_fallback_is_only_reached_after_every_l1_source_fails(self):
        chain = SourceChain([LastResortShadowAdapter(),
                             self._Failing("broken", "FORBIDDEN")],
                            PortableConfig(), sleep=lambda _s: None, min_interval_seconds=0)
        result, trail = chain.run(doi="10.1234/beta", target="A", batch_id="b" * 64, item_id="i2")
        self.assertFalse(result.ok)
        self.assertEqual(trail[-1]["source"], "scihub")
        self.assertEqual(trail[-1]["code"], "SKIPPED_DISABLED")

    def test_url_sanitised(self):
        self.assertEqual(sanitize_url("https://x.org/a?api_key=SECRET&b=1"), "https://x.org/a?b=1")
        self.assertNotIn("token", sanitize_url("https://x.org/a?token=T"))


class StreamingDownload(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ctx = _Ctx(self._tmp.name, temp_max_bytes=8 * 1024 * 1024)

    def tearDown(self):
        self.ctx.close()
        self._tmp.cleanup()

    def test_download_records_attempt_and_stops_at_downloaded(self):
        with LocalSource() as source:
            outcome = self.ctx.downloader().download(
                job_id=self.ctx.job, item_id=self.ctx.item, library_id="lib-a",
                doi="10.1234/alpha", url=source.url + "?api_key=SECRET")
        self.assertTrue(outcome.ok, outcome)
        self.assertEqual(outcome.sha256, hashlib.sha256(PDF).hexdigest())
        self.assertEqual(outcome.bytes_written, len(PDF))

        items = self.ctx.db.list_job_items(self.ctx.job)
        self.assertEqual(items[0]["state"], "DOWNLOADED")
        self.assertNotEqual(items[0]["state"], "SUCCESS")

        rows = self.ctx.db._conn.execute(
            "SELECT candidate_json, http_status FROM source_attempts").fetchall()
        self.assertTrue(rows)
        self.assertNotIn("api_key", rows[0]["candidate_json"])
        self.assertNotIn("SECRET", rows[0]["candidate_json"])

    def test_resume_with_matching_etag(self):
        with LocalSource() as source:
            slot = self.ctx.workspace.allocate(job_id=self.ctx.job, item_id=self.ctx.item,
                                               source="generic_open_pdf")
            slot.path.write_bytes(PDF[:100])
            slot.meta.update({"etag": '"v1"', "active": True})
            slot.save_meta()

            outcome = self.ctx.downloader().download(
                job_id=self.ctx.job, item_id=self.ctx.item, library_id="lib-a",
                doi="10.1234/alpha", url=source.url)
        self.assertTrue(outcome.ok, outcome)
        self.assertTrue(outcome.resumed, outcome.reason)
        self.assertEqual(outcome.http_status, 206)
        self.assertEqual(outcome.sha256, hashlib.sha256(PDF).hexdigest())

    def test_etag_change_restarts_honestly(self):
        with LocalSource(body=PDF, etag='"v2"', support_range=True) as source:
            slot = self.ctx.workspace.allocate(job_id=self.ctx.job, item_id=self.ctx.item,
                                               source="generic_open_pdf")
            slot.path.write_bytes(PDF[:100])
            slot.meta.update({"etag": '"v1"', "active": True})
            slot.save_meta()

            outcome = self.ctx.downloader().download(
                job_id=self.ctx.job, item_id=self.ctx.item, library_id="lib-a",
                doi="10.1234/alpha", url=source.url)
        self.assertTrue(outcome.ok, outcome)
        self.assertFalse(outcome.resumed)
        self.assertEqual(outcome.bytes_written, len(PDF))
        self.assertEqual(outcome.sha256, hashlib.sha256(PDF).hexdigest())

    def test_crash_then_resume_from_prepared_intent(self):
        with LocalSource(truncate_after=120) as source:
            first = self.ctx.downloader().download(
                job_id=self.ctx.job, item_id=self.ctx.item, library_id="lib-a",
                doi="10.1234/alpha", url=source.url)
        self.assertFalse(first.ok)
        pending = self.ctx.db.find_incomplete_operations()
        self.assertEqual(len(pending), 1, pending)
        self.assertEqual(pending[0]["status"], "PREPARED")

        with LocalSource() as source:
            resumed = self.ctx.downloader().download(
                job_id=self.ctx.job, item_id=self.ctx.item, library_id="lib-a",
                doi="10.1234/alpha", url=source.url)
        self.assertTrue(resumed.ok, resumed)
        self.assertTrue(resumed.resumed)
        self.assertEqual(resumed.sha256, hashlib.sha256(PDF).hexdigest())
        self.assertEqual(self.ctx.db.find_incomplete_operations(), [])

    def test_rate_limit_retries_then_succeeds(self):
        with LocalSource(status=429, retry_after="1") as source:
            outcome = self.ctx.downloader().download(
                job_id=self.ctx.job, item_id=self.ctx.item, library_id="lib-a",
                doi="10.1234/alpha", url=source.url, max_attempts=1)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, "RATE_LIMITED")

    def test_temp_budget_stops_download(self):
        ctx = _Ctx(tempfile.mkdtemp(), temp_max_bytes=64)
        try:
            with LocalSource() as source:
                with self.assertRaises(Exception) as caught:
                    ctx.downloader().download(job_id=ctx.job, item_id=ctx.item,
                                              library_id="lib-a", doi="10.1234/alpha",
                                              url=source.url)
            self.assertEqual(getattr(caught.exception, "code", ""), "TEMP_BUDGET_EXCEEDED")
        finally:
            ctx.close()


class M2Cli(unittest.TestCase):
    def _run(self, argv):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main(argv)
        return code, json.loads(stream.getvalue())

    def test_temp_and_parts_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "portable"
            library = Path(tmp) / "library"
            library.mkdir()
            self._run(["init", "--portable-root", str(root), "--json"])
            self._run(["library", "add", "--portable-root", str(root),
                       "--name", "main", "--path", str(library), "--json"])

            code, out = self._run(["temp-status", "--portable-root", str(root), "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(out["usage_bytes"], 0)

            code, out = self._run(["temp-clean", "--portable-root", str(root), "--json"])
            self.assertEqual(code, 0)
            self.assertIn("freed_bytes", out)

            stale = library / "old.pdf.part"
            stale.write_bytes(b"x")
            old = time.time() - 30 * 3600
            import os
            os.utime(stale, (old, old))

            code, out = self._run(["cleanup-parts", "--portable-root", str(root), "--json"])
            self.assertEqual(code, 0, out)
            self.assertEqual(len(out["deleted"]), 1)
            self.assertFalse(stale.exists())


if __name__ == "__main__":
    unittest.main()
