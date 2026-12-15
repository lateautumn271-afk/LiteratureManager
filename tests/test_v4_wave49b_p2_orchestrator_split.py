"""Wave 49B (P2 架构重构第二波) — orchestrator 拆分、门面 monkeypatch 透明与环路解除。

全部离线：只用内存替身与临时目录；不联网、不写用户目录 / Zotero / ``ui/``。
覆盖：模块职责与行数上限、旧符号 re-export、对 ``orchestrator`` 的 patch 透明性、
``discovery_store`` 无反向导入、L1→L2 双门控 / 按源短路 / 归档后清 ``.part`` /
ADR-0003 审批门 / OpenAlex 滑窗预取回归。
"""

from __future__ import annotations

import ast
import inspect
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from litman.discovery import dofe_facade, doi_pdf_source  # noqa: E402
from litman.pipeline import discovery_store, orchestrator  # noqa: E402
from litman.pipeline import (  # noqa: E402
    stage1_batch,
    stage1_discovery,
    stage1_metadata,
    stage2_fetch,
    stage2_last_resort,
)


def _lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _top_defs(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {node.name for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}


# --------------------------------------------------------------------------- #
# 1. 模块边界与职责
# --------------------------------------------------------------------------- #
class OrchestratorSplitTests(unittest.TestCase):
    def test_module_sizes_are_within_budget(self):
        self.assertLessEqual(_lines(SRC / "litman/pipeline/orchestrator.py"), 900)
        for name in ("stage1_discovery.py", "stage1_metadata.py", "stage1_batch.py",
                     "stage2_last_resort.py", "stage2_fetch.py"):
            self.assertLessEqual(_lines(SRC / "litman/pipeline" / name), 950, name)

    def test_orchestrator_keeps_only_flow_control_business_code(self):
        self.assertEqual(
            _top_defs(SRC / "litman/pipeline/orchestrator.py"),
            {"PipelineResult", "_OrchestratorFacadeModule", "execute_bib_records",
             "_prefetch_openalex_batch", "_persist_work_metadata", "_execute_one",
             "run_pipeline"})

    def test_stage1_owns_discovery_and_reexports_metadata_batch(self):
        for name in ("run_discovery", "_make_client", "_search_session",
                     "_resolve_concurrent", "_gate_pdf_entries", "_discovery_result",
                     "DiscoveryResult", "classify_input", "collect_batch_files"):
            self.assertIn(name, vars(stage1_discovery), name)
            self.assertTrue(hasattr(orchestrator, name), name)
        for name in ("_http_json", "_metadata_from_crossref", "_metadata_from_openalex",
                     "_metadata_from_registry", "_enrich_bib_record",
                     "_enrich_doi_list_records", "_top_up_metadata", "_llm_retired"):
            self.assertIn(name, vars(stage1_metadata), name)
            self.assertTrue(hasattr(stage1_discovery, name), name)
        for name in ("_sanitize_candidate", "_coerce_record", "_absorb", "_merge_key",
                     "merge_discovery_records", "_persistent_tail", "run_discovery_batch"):
            self.assertIn(name, vars(stage1_batch), name)
            self.assertTrue(hasattr(stage1_discovery, name), name)
        self.assertIs(stage1_discovery.merge_discovery_records,
                      stage1_batch.merge_discovery_records)
        self.assertIs(stage1_discovery.run_discovery_batch,
                      stage1_batch.run_discovery_batch)

    def test_stage2_last_resort_owns_candidates_and_l2(self):
        for name in ("_collect_candidates_with_trail", "_collect_last_resort",
                     "_run_mirrors", "_attempt_last_resort", "_new_mirror_state",
                     "_call_download", "_landing_expansion_allowed",
                     "_l2_supports_only_sources", "_note_cooldown_skips",
                     "_record_failure", "_pick_failure"):
            function = getattr(stage2_last_resort, name)
            self.assertEqual(function.__module__,
                             "litman.pipeline.stage2_last_resort", name)
            self.assertIs(getattr(orchestrator, name), function, name)

    def test_stage2_fetch_owns_download_validation_archive_and_approval(self):
        for name in ("_fetch_and_validate", "_fetch_and_validate_isolated",
                     "_finish_isolated_item", "_approval_path",
                     "_stage_approval_candidate", "_settle_downloaded",
                     "_mark_review", "_mark_failed", "_partition_existing",
                     "_pick_donor", "_default_source_chain"):
            function = getattr(stage2_fetch, name)
            self.assertEqual(function.__module__,
                             "litman.pipeline.stage2_fetch", name)
            self.assertIs(getattr(orchestrator, name), function, name)

    def test_original_public_and_test_symbols_are_all_reexported(self):
        names = (
            "DiscoveryResult", "PipelineResult", "INPUT_KINDS", "MODES",
            "MAX_BATCH_FILES", "INLINE_RECORDS_LIMIT", "BATCH_SUFFIXES",
            "MAX_ROW_CANDIDATES", "MAX_MIRRORS", "L2_MAX_MIRRORS",
            "OPENALEX_PREFETCH_WINDOW", "HEALTHY_TECH_STATES", "APPROVAL_STAGING",
            "doi_of_line", "classify_input", "batch_too_many_message",
            "collect_batch_files", "run_discovery", "run_discovery_batch",
            "merge_discovery_records", "execute_bib_records", "run_pipeline",
            "_persist_work_metadata", "_prefetch_openalex_batch",
            "_metadata_from_registry", "_metadata_from_crossref", "_http_json",
            "_make_client", "_gate_pdf_entries", "_search_session",
            "_collect_candidates", "_collect_candidates_with_trail",
            "_collect_last_resort", "_run_mirrors", "_new_mirror_state",
            "_call_download", "_attempt_last_resort", "_settle_downloaded",
            "_note_cooldown_skips", "_fetch_and_validate",
            "_fetch_and_validate_isolated", "_finish_isolated_item",
            "_approval_path", "_landing_expansion_allowed", "_llm_retired",
            "dofe", "doi_pdf_source",
        )
        for name in names:
            self.assertTrue(hasattr(orchestrator, name), name)
        self.assertIs(orchestrator.dofe, dofe_facade)
        self.assertIs(orchestrator.doi_pdf_source, doi_pdf_source)

    def test_run_discovery_signature_and_source_truth_are_unchanged(self):
        signature = inspect.signature(orchestrator.run_discovery)
        self.assertIn("use_llm", signature.parameters)
        self.assertFalse(signature.parameters["use_llm"].default)
        source = inspect.getsource(orchestrator.run_discovery)
        self.assertIn("_llm_retired()", source)
        self.assertNotIn("doi_v7_confirm", source)
        self.assertFalse(hasattr(orchestrator, "doi_v7_confirm"))
        text = (SRC / "litman/pipeline/orchestrator.py").read_text(encoding="utf-8")
        self.assertIn("dofe_facade", text)
        self.assertNotIn("DOFE_v6", text)


# --------------------------------------------------------------------------- #
# 2. 门面 monkeypatch 透明性
# --------------------------------------------------------------------------- #
class FacadeMonkeypatchTests(unittest.TestCase):
    def test_patch_constant_on_orchestrator_reaches_stage1(self):
        with mock.patch.object(orchestrator, "MAX_BATCH_FILES", 3):
            self.assertEqual(stage1_discovery.MAX_BATCH_FILES, 3)
            self.assertEqual(orchestrator.MAX_BATCH_FILES, 3)
        self.assertEqual(stage1_discovery.MAX_BATCH_FILES, 2000)
        with mock.patch.object(orchestrator, "INLINE_RECORDS_LIMIT", 7):
            self.assertEqual(stage1_discovery.INLINE_RECORDS_LIMIT, 7)
        self.assertEqual(stage1_discovery.INLINE_RECORDS_LIMIT, 500)

    def test_patch_metadata_hooks_reaches_metadata_slice(self):
        original_http = stage1_metadata._http_json
        with mock.patch.object(orchestrator, "_http_json", return_value={"ok": 1}):
            self.assertIs(stage1_metadata._http_json, orchestrator._http_json)
            self.assertIs(stage1_discovery._http_json, orchestrator._http_json)
        self.assertIs(stage1_metadata._http_json, original_http)
        original_registry = stage1_metadata._metadata_from_registry
        sentinel = lambda *_a, **_k: {}  # noqa: E731
        with mock.patch.object(orchestrator, "_metadata_from_registry", sentinel):
            self.assertIs(stage1_metadata._metadata_from_registry, sentinel)
            self.assertIs(stage1_discovery._metadata_from_registry, sentinel)
        self.assertIs(stage1_metadata._metadata_from_registry, original_registry)

    def test_patch_client_factory_reaches_stage1_run_discovery(self):
        original = stage1_discovery._make_client
        sentinel = lambda *_a, **_k: object()  # noqa: E731
        with mock.patch.object(orchestrator, "_make_client", sentinel):
            self.assertIs(stage1_discovery._make_client, sentinel)
        self.assertIs(stage1_discovery._make_client, original)

    def test_patch_candidate_and_mirror_hooks_reach_both_stage2_slices(self):
        original = stage2_last_resort._collect_candidates_with_trail
        sentinel = lambda *_a, **_k: ([], None, [])  # noqa: E731
        with mock.patch.object(orchestrator, "_collect_candidates_with_trail", sentinel):
            self.assertIs(stage2_last_resort._collect_candidates_with_trail, sentinel)
            self.assertIs(stage2_fetch._collect_candidates_with_trail, sentinel)
        self.assertIs(stage2_last_resort._collect_candidates_with_trail, original)
        self.assertIs(stage2_fetch._collect_candidates_with_trail, original)

        original_validate = stage2_last_resort.validate_candidate
        with mock.patch.object(orchestrator, "validate_candidate", "replacement"):
            self.assertEqual(stage2_last_resort.validate_candidate, "replacement")
        self.assertIs(stage2_last_resort.validate_candidate, original_validate)

        original_run = stage2_last_resort._run_mirrors
        with mock.patch.object(orchestrator, "_run_mirrors", "mirror"):
            self.assertEqual(stage2_last_resort._run_mirrors, "mirror")
            self.assertEqual(stage2_fetch._run_mirrors, "mirror")
        self.assertIs(stage2_last_resort._run_mirrors, original_run)
        self.assertIs(stage2_fetch._run_mirrors, original_run)

    def test_patch_isolated_fetch_reaches_stage2_fetch(self):
        original = stage2_fetch._fetch_and_validate_isolated
        with mock.patch.object(orchestrator, "_fetch_and_validate_isolated", "iso"):
            self.assertEqual(stage2_fetch._fetch_and_validate_isolated, "iso")
        self.assertIs(stage2_fetch._fetch_and_validate_isolated, original)

    def test_patch_new_mirror_state_reaches_both_slices(self):
        original = stage2_last_resort._new_mirror_state
        sentinel = {"tried": set(), "expanded": set(), "worst": None, "budget": 1}
        with mock.patch.object(orchestrator, "_new_mirror_state", return_value=sentinel):
            self.assertIs(stage2_last_resort._new_mirror_state, orchestrator._new_mirror_state)
            self.assertIs(stage2_fetch._new_mirror_state, orchestrator._new_mirror_state)
        self.assertIs(stage2_last_resort._new_mirror_state, original)


# --------------------------------------------------------------------------- #
# 3. discovery_store 解除反向循环导入
# --------------------------------------------------------------------------- #
class DiscoveryStoreImportDirectionTests(unittest.TestCase):
    def test_discovery_store_has_no_orchestrator_import(self):
        text = (SRC / "litman/pipeline/discovery_store.py").read_text(encoding="utf-8")
        self.assertNotIn("orchestrator", text)
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertNotIn("orchestrator", node.module or "")
                for alias in node.names:
                    self.assertNotIn("orchestrator", alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn("orchestrator", alias.name)

    def test_helpers_import_from_stage1_discovery_directly(self):
        source = inspect.getsource(discovery_store._helpers)
        self.assertIn("from litman.pipeline.stage1_discovery import", source)
        helpers = discovery_store._helpers()
        self.assertIs(helpers["absorb"], stage1_batch._absorb)
        self.assertIs(helpers["coerce"], stage1_batch._coerce_record)
        self.assertIs(helpers["sanitize"], stage1_batch._sanitize_candidate)
        self.assertEqual(helpers["max_candidates"], stage1_batch.MAX_ROW_CANDIDATES)


# --------------------------------------------------------------------------- #
# 4. Stage-2 门控 / 隔离清理 / 审批门 / 滑窗回归
# --------------------------------------------------------------------------- #
class Stage2GateRegressionTests(unittest.TestCase):
    def test_l2_collector_always_marks_l1_exhausted(self):
        seen: list = []

        class _Chain:
            has_enabled_last_resort = True

            def collect_last_resort_candidates(self, doi, **kwargs):
                seen.append(dict(kwargs, doi=doi))
                return [object()], [{"source": "scihub", "code": "NO_CANDIDATE"}]

        rows, trail = stage2_last_resort._collect_last_resort(
            _Chain(), "10.1000/l1", 9, only_sources={"scihub"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(trail[0]["source"], "scihub")
        self.assertTrue(seen[0]["l1_exhausted"])
        self.assertEqual(seen[0]["only_sources"], {"scihub"})
        self.assertEqual(seen[0]["item_id"], "9")

    def test_l2_collector_falls_back_for_old_stub_without_only_sources(self):
        seen: list = []

        class _OldChain:
            has_enabled_last_resort = True

            def collect_last_resort_candidates(self, doi, item_id, l1_exhausted):
                seen.append((doi, item_id, l1_exhausted))
                return [object()], []

        rows, trail = stage2_last_resort._collect_last_resort(
            _OldChain(), "10.1000/old", 3, only_sources={"scihub"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(trail, [])
        self.assertEqual(seen, [("10.1000/old", "3", True)])

    def test_l2_disabled_makes_zero_requests(self):
        calls: list = []

        class _Chain:
            has_enabled_last_resort = False

            def collect_last_resort_candidates(self, doi, **kwargs):
                calls.append(doi)
                return [object()], []

        result = stage2_last_resort._attempt_last_resort(
            chain=_Chain(), record=SimpleNamespace(doi="10.1000/off"), item_id=1,
            state=stage2_last_resort._new_mirror_state(), l1_trail=[],
            target=None, record_attempt=lambda *_a, **_k: None,
            run_queue=lambda rows: {"ok": True, "path": "x"})
        self.assertIsNone(result)
        self.assertEqual(calls, [])

    def test_l1_trail_backfilled_before_per_source_l2_short_circuit(self):
        events: list = []

        class _Chain:
            has_enabled_last_resort = True
            last_resort_adapters = [SimpleNamespace(name="scihub"),
                                    SimpleNamespace(name="libgen")]

            def collect_last_resort_candidates(self, doi, **kwargs):
                only = kwargs.get("only_sources")
                events.append(("collect", sorted(only or [])))
                return [object()], []

        def record_attempt(source, url, status, code, detail=""):
            events.append(("attempt", source, code))

        hit = stage2_last_resort._attempt_last_resort(
            chain=_Chain(), record=SimpleNamespace(doi="10.1000/gate"), item_id=2,
            state=stage2_last_resort._new_mirror_state(),
            l1_trail=[{"source": "crossref", "code": "HTTP_401", "http_status": 401},
                      {"source": "scihub", "code": "CAPTCHA_REQUIRED"}],
            target=None, record_attempt=record_attempt,
            run_queue=lambda rows: {"ok": True, "path": "p.pdf"} if rows else None)
        self.assertEqual(hit, {"ok": True, "path": "p.pdf"})
        self.assertEqual(events[0], ("attempt", "crossref", "HTTP_401"))
        self.assertNotIn(("attempt", "scihub", "CAPTCHA_REQUIRED"), events)
        self.assertEqual([row for row in events if row[0] == "collect"],
                         [("collect", ["scihub"])],
                         "命中首个 L2 源后必须短路，后续 L2 源零请求")

    def test_l2_per_source_falls_through_when_first_source_empty(self):
        seen: list = []

        class _Chain:
            has_enabled_last_resort = True
            last_resort_adapters = [SimpleNamespace(name="scihub"),
                                    SimpleNamespace(name="libgen")]

            def collect_last_resort_candidates(self, doi, **kwargs):
                only = sorted(kwargs.get("only_sources") or [])
                seen.append(only)
                source = only[0] if only else ""
                if source == "libgen":
                    return [object()], []
                return [], []

        hit = stage2_last_resort._attempt_last_resort(
            chain=_Chain(), record=SimpleNamespace(doi="10.1000/fall"), item_id=4,
            state=stage2_last_resort._new_mirror_state(), l1_trail=[],
            target=None, record_attempt=lambda *_a, **_k: None,
            run_queue=lambda rows: {"ok": True} if rows else None)
        self.assertEqual(hit, {"ok": True})
        self.assertEqual(seen, [["scihub"], ["libgen"]])

    def test_settle_downloaded_discards_part_after_archive_and_holds_review(self):
        class _Workspace:
            def __init__(self):
                self.discarded: list = []
                self.held: list = []

            def discard_file(self, path):
                self.discarded.append(str(path))

            def hold_for_review(self, path):
                self.held.append(str(path))
                return "held/review-%s" % Path(path).name

        workspace = _Workspace()
        downloader = SimpleNamespace(workspace=workspace)
        self.assertEqual(
            stage2_fetch._settle_downloaded(downloader, "temp/job1/item1.part",
                                            keep=False),
            "temp/job1/item1.part")
        self.assertEqual(workspace.discarded, ["temp/job1/item1.part"])
        self.assertEqual(workspace.held, [])
        self.assertEqual(
            stage2_fetch._settle_downloaded(downloader, "temp/job1/item2.part",
                                            keep=True),
            "held/review-item2.part")
        self.assertEqual(workspace.held, ["temp/job1/item2.part"])

    def test_approval_path_stops_at_need_approval_and_keeps_old_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lib"
            root.mkdir()
            old = root / "old.pdf"
            old.write_bytes(b"%PDF-1.4\nold\n")

            class _FakeDb:
                def __init__(self):
                    self.stages: list = []

                def update_item_stage(self, item_id, stage, **kwargs):
                    self.stages.append((item_id, stage, kwargs))

            db = _FakeDb()
            record = SimpleNamespace(doi="10.1000/damaged")
            result = stage2_fetch._approval_path(
                db=db, root=root, library_id="lib-a", record=record,
                item_id=17, old_link={"rel_path": "old.pdf"}, chain=None,
                downloader=None, validator_backend=None, allow_network=False,
                base={"doi": record.doi, "work_key": "10.1000/damaged",
                      "title": "T", "rel_path": None, "detail": ""})
            self.assertEqual(result["status"], "need_approval")
            self.assertEqual(result["stage"], "NEED_APPROVAL")
            self.assertEqual(result["plan"]["reason"], "E_EXISTING_DAMAGED")
            self.assertEqual(db.stages[0][0], 17)
            self.assertEqual(db.stages[0][1], "NEED_APPROVAL")
            self.assertEqual(db.stages[0][2]["error_code"], "E_EXISTING_DAMAGED")
            self.assertTrue(old.is_file(), "审批门不得改动 / 删除目标库旧文件")

    def test_openalex_prefetch_window_and_skip_sources_regression(self):
        self.assertEqual(orchestrator.OPENALEX_PREFETCH_WINDOW, 100)
        source = inspect.getsource(orchestrator.execute_bib_records)
        self.assertIn("prefetch_offset + OPENALEX_PREFETCH_WINDOW", source)

        from litman.acquisition.builtin_sources import openalex_content

        calls: list = []
        marker = object()
        expected_cache = {"10.1/a": {"fast_candidates": [marker]}}

        def fake_batch(dois, transport, **kwargs):
            calls.append((list(dois), transport, kwargs))
            return expected_cache

        adapter = SimpleNamespace(name="openalex_content", enabled=True,
                                  transport="transport-x", api_key="key",
                                  base_url=None)
        chain = SimpleNamespace(order=[adapter])
        with mock.patch.object(openalex_content, "batch_prefetch_openalex",
                               side_effect=fake_batch):
            cache, skip = orchestrator._prefetch_openalex_batch(
                chain, ["10.1/a", "10.1/b"], explicit=False)
        self.assertIs(cache, expected_cache)
        self.assertEqual(skip, {"openalex_content"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ["10.1/a", "10.1/b"])
        self.assertEqual(calls[0][1], "transport-x")
        self.assertFalse(calls[0][2]["include_locations"])
        # 单条且非显式 → 直接跳过，不发请求。
        with mock.patch.object(openalex_content, "batch_prefetch_openalex",
                               side_effect=fake_batch):
            self.assertEqual(
                orchestrator._prefetch_openalex_batch(
                    chain, ["10.1/a"], explicit=False), ({}, None))
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
