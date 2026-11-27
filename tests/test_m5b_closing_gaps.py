"""M5B-1 closures: A-16 in-flight pause, A-25 recursive approval isolation, A-30 smoke."""

import contextlib
import importlib.util
import io
import json
import os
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

from litman.acquisition.downloader import StreamDownloader  # noqa: E402
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.archive import apply_plan  # noqa: E402
from litman.archive.planner import plan_organize  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.validation.pdf_tech import sha256_of  # noqa: E402

BODY = b"%PDF-1.7\n" + (b"x" * 200_000) + b"\n%%EOF\n"


class _SlowHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        for index in range(0, len(BODY), 8192):
            self.wfile.write(BODY[index:index + 8192])
            self.wfile.flush()
            self.server.started.set()
            time.sleep(self.server.delay)


class SlowSource:
    def __init__(self, delay=0.004):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
        self.server.delay = delay
        self.server.started = threading.Event()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        return "http://127.0.0.1:%d/paper.pdf" % self.server.server_address[1]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.library = self.base / "lib"
        self.library.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.library))
        self.job = self.db.create_job("lib-a", "ACQUIRE")
        self.config = PortableConfig()
        self.workspace = TempWorkspace(self.paths, self.config)

    def tearDown(self):
        if getattr(self, "db", None) is not None:
            self.db.close()
        self._tmp.cleanup()

    def item(self, doi="10.1234/alpha"):
        item_id = self.db.add_job_item(self.job, doi, "generic_open_pdf")
        return item_id


class InFlightPause(Base):
    """A-16: pause stops dispatching, never the transfer already running."""

    def _items(self, url, count=2):
        items = []
        for index in range(count):
            doi = "10.1234/item%d" % index
            items.append({"job_id": self.job, "item_id": self.item(doi),
                          "library_id": "lib-a", "doi": doi, "url": url,
                          "source": "generic_open_pdf"})
        return items

    def test_pause_lets_inflight_finish_and_skips_next(self):
        downloader = StreamDownloader(self.workspace, self.db, self.config,
                                      sleep=lambda _s: None)
        with SlowSource() as source:
            items = self._items(source.url)
            box = {}

            def run():
                box["result"] = downloader.download_batch(items)

            worker = threading.Thread(target=run)
            worker.start()
            self.assertTrue(source.server.started.wait(timeout=5), "server never sent bytes")
            downloader.pause()
            worker.join(timeout=60)
            self.assertFalse(worker.is_alive(), "batch did not stop dispatching")

        result = box["result"]
        self.assertTrue(result["paused"])
        self.assertEqual(len(result["completed"]), 1, "in-flight item must complete")
        self.assertEqual(len(result["outstanding"]), 1, "next item must not be dispatched")
        self.assertTrue(result["completed"][0]["outcome"].ok)

        states = [row["state"] for row in self.db.list_job_items(self.job)]
        self.assertEqual(states[0], "DOWNLOADED")
        self.assertEqual(states[1], "PENDING")

        downloader.resume()
        with SlowSource(delay=0) as source:
            remaining = [dict(item, url=source.url) for item in result["outstanding"]]
            tail = downloader.download_batch(remaining)
        self.assertEqual(len(tail["completed"]), 1)
        states = [row["state"] for row in self.db.list_job_items(self.job)]
        self.assertEqual(states, ["DOWNLOADED", "DOWNLOADED"])

    def test_stop_keeps_progress_and_resume_continues(self):
        downloader = StreamDownloader(self.workspace, self.db, self.config,
                                      sleep=lambda _s: None)
        with SlowSource() as source:
            items = self._items(source.url, count=3)
            box = {}

            def run():
                box["result"] = downloader.download_batch(items)

            worker = threading.Thread(target=run)
            worker.start()
            self.assertTrue(source.server.started.wait(timeout=5))
            downloader.stop()
            worker.join(timeout=60)

        result = box["result"]
        self.assertTrue(result["stopped"])
        self.assertEqual(len(result["completed"]), 1)
        self.assertEqual(len(result["outstanding"]), 2)

        downloader.resume()
        with SlowSource(delay=0) as source:
            remaining = [dict(item, url=source.url) for item in result["outstanding"]]
            tail = downloader.download_batch(remaining)
        self.assertEqual(len(tail["completed"]), 2)
        states = [row["state"] for row in self.db.list_job_items(self.job)]
        self.assertEqual(states, ["DOWNLOADED"] * 3)


class RecursiveApprovalIsolation(Base):
    """A-25: a root-only approval cannot authorise a recursive plan."""

    def _pdf(self, path: Path, doi: str):
        doc = __import__("pymupdf").open()
        page = doc.new_page()
        page.insert_text((72, 72), "doi:%s" % doi)
        path.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(path))
        doc.close()
        return path

    def _register(self, path: Path, doi: str):
        rel = str(path.relative_to(self.library)).replace(os.sep, "/")
        work = self.db.upsert_work(doi=doi, title=path.stem, first_author_family="Zhang", year=2020)
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=rel,
                                      size_bytes=path.stat().st_size, sha256=sha256_of(path))
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)

    def test_root_approval_rejected_for_recursive_plan(self):
        root_pdf = self._pdf(self.library / "loose.pdf", "10.1234/alpha")
        deep_pdf = self._pdf(self.library / "Zh" / "deep.pdf", "10.1234/beta")
        self._register(root_pdf, "10.1234/alpha")
        self._register(deep_pdf, "10.1234/beta")

        shallow = plan_organize(self.db, "lib-a", recursive=False)
        deep = plan_organize(self.db, "lib-a", recursive=True)
        self.assertEqual(len(shallow["actions"]), 1)
        self.assertEqual(len(deep["actions"]), 2)
        self.assertNotEqual(shallow["plan_sha256"], deep["plan_sha256"])

        approval = self.db.record_plan_approval(shallow["plan_sha256"], "lib-a", "root only")
        with self.assertRaises(Exception) as caught:
            apply_plan(self.db, deep, approval["approval_id"])
        self.assertEqual(getattr(caught.exception, "code", ""), "E_APPROVAL_PLAN_MISMATCH")
        self.assertTrue(root_pdf.exists(), "rejected plan must not move anything")

        deep_approval = self.db.record_plan_approval(deep["plan_sha256"], "lib-a", "recursive")
        result = apply_plan(self.db, deep, deep_approval["approval_id"])
        self.assertEqual(result["count"], 2)


class BenchmarkSmoke(unittest.TestCase):
    """A-30: the benchmark script runs and returns the full metric set."""

    def test_benchmark_small_run(self):
        tools = SOURCE / "tools" / "benchmark_scan_a30.py"
        self.assertTrue(tools.is_file())
        spec = importlib.util.spec_from_file_location("bench_a30", tools)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        report = module.benchmark(100)
        for key in ("generated_files", "first_scan", "second_scan",
                    "budget_truncated", "budget_max_seconds", "python", "platform"):
            self.assertIn(key, report)
        self.assertGreaterEqual(report["generated_files"], 100)
        self.assertGreater(report["first_scan"]["seconds"], 0)
        self.assertIn("peak_bytes", report["first_scan"])
        self.assertFalse(report["first_scan"]["error"])


if __name__ == "__main__":
    unittest.main()


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self._offset = 0
        self.status = status
        self.headers = {"Content-Type": "application/json"}

    def read(self, size=None):
        chunk = self._body[self._offset:self._offset + (size or len(self._body))]
        self._offset += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class OpenAlexTicksRegression(unittest.TestCase):
    """Regression: elapsed_ticks is seconds (1..512), not milliseconds."""

    def _body(self, doi="10.7717/peerj.4375"):
        return json.dumps({
            "id": "https://openalex.org/W123",
            "doi": "https://doi.org/" + doi,
            "display_name": "A synthetic work",
            "publication_year": 2015,
            "best_oa_location": None,
            "locations": [{
                "is_oa": True, "landing_page_url": "https://example.org/landing",
                "pdf_url": "https://example.org/paper.pdf", "id": "L1",
                "source": {"id": "https://openalex.org/S1", "display_name": "J", "type": "journal"},
            }],
        }).encode("utf-8")

    def _transport(self, body):
        from litman.acquisition import sources as src

        class _Transport(src.HttpTransport):
            def open_stream(self, url, headers=None):
                return _FakeResponse(body)

        return _Transport()

    def test_ticks_are_seconds_not_milliseconds(self):
        from unittest import mock
        from litman.acquisition import sources as src
        from litman.acquisition import oa_discovery

        transport = self._transport(self._body())
        request = oa_discovery.Request("10.7717/peerj.4375", "A", "a" * 64, "i1", 1,
                                       oa_discovery.Budget())
        with mock.patch.object(src.time, "monotonic", side_effect=[100.0, 102.5]):
            response = transport.get(oa_discovery.ORIGIN, "/works/doi:x", request, lambda: False)
        self.assertEqual(response.elapsed_ticks, 3, "2.5s must become 3 ticks, not 2500")

        class _Stub(src.HttpTransport):
            mode = "OFFLINE_STUB"

            def get(self, origin, path, req, cancelled):
                return oa_discovery.Response(origin, path, 200,
                                             {"Content-Type": "application/json"},
                                             response.body, response.elapsed_ticks)

        adapter = src.OpenAlexSourceAdapter(_Stub())
        result = adapter.fetch(doi="10.7717/peerj.4375", target="A",
                               batch_id="a" * 64, item_id="i1")
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        self.assertEqual(result.candidates[0].note, "oa_pdf", "direct PDF links must come first")
        self.assertEqual(result.year, 2015)
        self.assertEqual(result.title, "A synthetic work")

    def test_mismatch_still_detected_with_legal_ticks(self):
        from litman.acquisition import sources as src
        from litman.acquisition import oa_discovery

        body = self._body("10.9999/other")
        transport = self._transport(body)
        from unittest import mock
        with mock.patch.object(src.time, "monotonic", side_effect=[10.0, 10.4]):
            response = transport.get("https://api.openalex.org", "/x", None, lambda: False)
        self.assertEqual(response.elapsed_ticks, 1)

        class _Stub(src.HttpTransport):
            mode = "OFFLINE_STUB"

            def get(self, origin, path, req, cancelled):
                return oa_discovery.Response(origin, path, 200,
                                             {"Content-Type": "application/json"},
                                             body, response.elapsed_ticks)

        adapter = src.OpenAlexSourceAdapter(_Stub())
        result = adapter.fetch(doi="10.7717/peerj.4375", target="A",
                               batch_id="a" * 64, item_id="i1")
        self.assertEqual(result.code, "DOI_MISMATCH")
        self.assertEqual(result.candidates, [])
