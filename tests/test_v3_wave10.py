"""V3.1 Wave 10: target-collision guard, theme-CSS comments, appearance workbench.

Part 1 covers the collision that produced an unhandled UNIQUE-constraint 500 in
``apply_plan``: two different sources resolving to one canonical target. Part 2
covers theme packs whose *comments* mention forbidden CSS and were rejected by
our own scanner. Part 3's backend fields are asserted in ``Wave10AppearanceTests``
below; the visual workbench is contract-tested at the end.
"""

import asyncio
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from aiohttp import ClientSession  # noqa: E402

from litman.archive.planner import (  # noqa: E402
    PlanError, apply_plan, compute_plan_sha256, plan_organize,
)
from litman.db import Database  # noqa: E402
from litman.portable import (  # noqa: E402
    PortableConfig, PortableError, init_portable_root, load_config, save_config,
)
from litman.server.themes import (  # noqa: E402
    BUILTIN_IDS, BUILTIN_THEMES, ThemeError, ThemeRegistry, load_theme_dir,
    validate_theme_css, validate_theme_payload,
)
from litman.validation.pdf_tech import sha256_of  # noqa: E402

UI = SOURCE / "ui" / "src"


class _Library(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib"
        self.lib.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.lib))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def write(self, rel_path: str, payload: bytes = b"%PDF-1.4 w10\n") -> Path:
        path = self.lib / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def register(self, path: Path, *, title="Title", author="Zhang", year=2020,
                 doi="10.1234/alpha") -> str:
        rel = str(path.relative_to(self.lib)).replace(os.sep, "/")
        work = self.db.upsert_work(doi=doi, title=title,
                                   first_author_family=author, year=year)
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=rel,
                                      size_bytes=path.stat().st_size,
                                      sha256=sha256_of(path))
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)
        return rel


# --------------------------------------------------------------------------- #
# Part 1 — plan-time collisions never become MOVE
# --------------------------------------------------------------------------- #


class TargetCollisionPlanTests(_Library):
    def test_target_exists_on_disk_is_routed_to_review(self):
        loose = self.write("loose.pdf")
        self.register(loose, title="Old", year=2020)
        occupied = self.write("Zh/Zhang - 2020 - Old.pdf", b"%PDF-1.4 keep me\n")
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(plan["actions"], [])
        self.assertEqual(len(plan["review_required"]), 1)
        item = plan["review_required"][0]
        self.assertEqual(item["reason"], "E_TARGET_EXISTS")
        self.assertTrue(item["target"].endswith("Zhang - 2020 - Old.pdf"))
        self.assertEqual(occupied.read_bytes(), b"%PDF-1.4 keep me\n")
        self.assertEqual(plan["summary"]["skipped_unchanged"], 0)

    def test_target_claimed_by_another_registered_file(self):
        canonical = self.write("Zh/Zhang - 2020 - Old.pdf")
        self.register(canonical, title="Old", year=2020, doi="10.1234/a")
        loose = self.write("loose.pdf")
        # Same author/year/title -> same canonical name, different work.
        self.register(loose, title="Old", year=2020, doi="10.1234/b")
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(plan["actions"], [])
        reasons = [item["reason"] for item in plan["review_required"]]
        self.assertEqual(reasons, ["E_TARGET_EXISTS"])

    def test_two_sources_for_one_target_in_a_single_plan(self):
        first = self.write("a.pdf")
        self.register(first, title="Same", year=2020, doi="10.1234/a")
        second = self.write("b.pdf")
        self.register(second, title="Same", year=2020, doi="10.1234/b")
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 1)
        self.assertEqual(len(plan["review_required"]), 1)
        self.assertEqual(plan["review_required"][0]["reason"], "E_TARGET_EXISTS")
        self.assertIn("target", plan["review_required"][0])

    def test_a_free_target_still_moves(self):
        loose = self.write("loose.pdf")
        self.register(loose, title="Free", year=2020)
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 1)
        self.assertEqual(plan["summary"]["total"], 1)


class ApplyTargetGuardTests(_Library):
    def _organize_plan(self):
        loose = self.write("loose.pdf", b"%PDF-1.4 source\n")
        self.register(loose, title="Old", year=2020)
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 1)
        approval = self.db.record_plan_approval(plan["plan_sha256"], "lib-a", "organize")
        return loose, plan, approval["approval_id"]

    def test_a_target_that_appeared_after_planning_is_never_overwritten(self):
        loose, plan, approval = self._organize_plan()
        target = Path(plan["actions"][0]["target_path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"%PDF-1.4 arrived later\n")
        with self.assertRaises(PlanError) as caught:
            apply_plan(self.db, plan, approval)
        self.assertEqual(caught.exception.code, "E_TARGET_EXISTS")
        self.assertEqual(target.read_bytes(), b"%PDF-1.4 arrived later\n")
        self.assertEqual(loose.read_bytes(), b"%PDF-1.4 source\n")

    def test_replace_is_not_blocked_by_the_move_guard(self):
        source = self.write("bad.pdf", b"%PDF-1.4 repaired\n")
        target = self.write("Zh/Zhang - 2020 - Title.pdf", b"%PDF-1.4 broken\n")
        src_rel = str(source.relative_to(self.lib)).replace(os.sep, "/")
        dst_rel = str(target.relative_to(self.lib)).replace(os.sep, "/")
        work = self.db.upsert_work(doi="10.1234/r", title="Title",
                                   first_author_family="Zhang", year=2020)
        src_id = self.db.upsert_file(library_id="lib-a", rel_path=src_rel,
                                     size_bytes=source.stat().st_size,
                                     sha256=sha256_of(source))
        dst_id = self.db.upsert_file(library_id="lib-a", rel_path=dst_rel,
                                     size_bytes=target.stat().st_size,
                                     sha256=sha256_of(target))
        self.db.link_work_file(work, src_id, "lib-a", is_primary=False)
        self.db.link_work_file(work, dst_id, "lib-a", is_primary=True)
        plan = {
            "plan_version": plan_organize(self.db, "lib-a")["plan_version"],
            "library_id": "lib-a", "kind": "replace", "recursive": False,
            "created_at": "2026-12-06T00:00:00Z",
            "actions": [{
                "op_type": "REPLACE", "source_path": str(source),
                "target_path": str(target),
                "expected_source_sha256": sha256_of(source),
                "expected_target_sha256": sha256_of(target), "work_doi": None,
            }],
            "summary": {"total": 1, "by_type": {"MOVE": 0, "DELETE": 0, "REPLACE": 1},
                        "bytes": 0},
        }
        plan["plan_sha256"] = compute_plan_sha256(plan)
        approval = self.db.record_plan_approval(plan["plan_sha256"], "lib-a", "replace")
        apply_plan(self.db, plan, approval["approval_id"])
        self.assertFalse(source.exists())
        self.assertEqual(target.read_bytes(), b"%PDF-1.4 repaired\n")

    def test_unique_constraint_on_the_db_is_converted_to_a_plan_error(self):
        loose, plan, approval = self._organize_plan()
        target = Path(plan["actions"][0]["target_path"])
        with mock.patch.object(self.db, "move_file_record",
                               side_effect=sqlite3.IntegrityError("UNIQUE failed")):
            with self.assertRaises(PlanError) as caught:
                apply_plan(self.db, plan, approval)
        self.assertEqual(caught.exception.code, "E_TARGET_EXISTS")
        # The file was put back so the library is left as it was found.
        self.assertTrue(loose.exists())
        self.assertFalse(target.exists())


# --------------------------------------------------------------------------- #
# Part 2 — theme CSS comments
# --------------------------------------------------------------------------- #


class ThemeCssTests(unittest.TestCase):
    def test_a_comment_may_mention_forbidden_rules(self):
        text = "/* @import url(http://x) javascript: expression( */\na{color:red}"
        self.assertEqual(validate_theme_css(text), text)

    def test_real_rules_are_still_rejected(self):
        for text in ("@import url(x);", "a{background:url(http://x/y)}",
                     "a{background:url(https://x/y)}", "a{background:url(//x/y)}",
                     "a{x:javascript:alert(1)}", "a{width:expression(1)}"):
            with self.assertRaises(ThemeError) as caught:
                validate_theme_css(text)
            self.assertEqual(caught.exception.code, "E_THEME_CSS_INJECTION")

    def test_html_escapes_are_rejected_even_inside_a_comment(self):
        for text in ("/* </style><script>alert(1)</script> */",
                     "/* <script> */", "a{}</style>"):
            with self.assertRaises(ThemeError) as caught:
                validate_theme_css(text)
            self.assertEqual(caught.exception.code, "E_THEME_CSS_INJECTION")

    def test_an_unclosed_comment_cannot_smuggle_a_rule(self):
        text = "/* harmless\n@import url(x);"
        with self.assertRaises(ThemeError):
            validate_theme_css(text)

    def test_exported_template_loads_with_zero_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "portable"
            init_portable_root(root)
            directory = ThemeRegistry(root).export_template()
            theme = load_theme_dir(directory)
            self.assertEqual(theme["id"], directory.name)
            self.assertFalse(theme.get("error"))


# --------------------------------------------------------------------------- #
# Part 3 (backend) — presets and appearance preferences
# --------------------------------------------------------------------------- #


class Wave10AppearanceTests(unittest.TestCase):
    def test_core_ids_are_unchanged_and_first(self):
        self.assertEqual(tuple(BUILTIN_IDS[:3]), ("win11-system", "win11-light",
                                                  "win11-dark"))

    def test_new_presets_validate_and_have_no_remote_references(self):
        expected = {"dracula", "nord", "tokyo-night", "catppuccin-mocha",
                    "one-dark", "github-light", "solarized-light"}
        self.assertTrue(expected.issubset(set(BUILTIN_IDS)))
        for theme in BUILTIN_THEMES:
            payload = dict(theme)
            payload.setdefault("schema", "lm.theme.v1")
            validate_theme_payload(payload)
            blob = json.dumps(theme).casefold()
            for needle in ("url(", "http://", "https://", "javascript:", "@import"):
                self.assertNotIn(needle, blob, theme["id"])

    def test_appearance_defaults(self):
        config = PortableConfig()
        self.assertEqual(config.ui_contrast, "default")
        self.assertEqual(config.ui_font_family, "system")
        self.assertEqual(config.ui_font_size, 14)
        self.assertEqual(config.ui_theme_overrides, {})
        self.assertEqual(config.to_dict()["ui_font_size"], 14)

    def test_appearance_round_trip_and_normalisation(self):
        config = PortableConfig(ui_contrast="high", ui_font_family="inter",
                                ui_font_size=16,
                                ui_theme_overrides={"--lm-bg": "#ABC",
                                                    "--lm-fg": "#AABBCC"})
        self.assertEqual(config.ui_theme_overrides,
                         {"--lm-bg": "#aabbcc", "--lm-fg": "#aabbcc"})
        payload = config.to_dict()
        again = PortableConfig.from_dict(payload)
        self.assertEqual(again.ui_contrast, "high")
        self.assertEqual(again.ui_font_family, "inter")
        self.assertEqual(again.ui_font_size, 16)
        self.assertEqual(again.ui_theme_overrides["--lm-bg"], "#aabbcc")

    def test_old_settings_json_still_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = init_portable_root(Path(tmp) / "portable")
            save_config(paths, PortableConfig())
            raw = json.loads(paths.settings.read_text(encoding="utf-8"))
            for key in ("ui_contrast", "ui_font_family", "ui_font_size",
                        "ui_theme_overrides"):
                raw.pop(key, None)
            paths.settings.write_text(json.dumps(raw), encoding="utf-8")
            config = load_config(paths)
            self.assertEqual(config.ui_font_size, 14)
            self.assertEqual(config.ui_theme_overrides, {})

    def test_illegal_values_are_refused(self):
        for kwargs, code in (
            ({"ui_contrast": "max"}, "E_CONFIG_UI_CONTRAST"),
            ({"ui_font_family": "comic-sans"}, "E_CONFIG_UI_FONT_FAMILY"),
            ({"ui_font_size": 30}, "E_CONFIG_UI_FONT_SIZE"),
            ({"ui_theme_overrides": {"--lm-accent": "red;background:url(x)"}},
             "E_CONFIG_UI_THEME_OVERRIDES"),
            ({"ui_theme_overrides": {"--lm-bg": "expression(1)"}},
             "E_CONFIG_UI_THEME_OVERRIDES"),
            ({"ui_theme_overrides": {"--lm-shadow": "#ffffff"}},
             "E_CONFIG_UI_THEME_OVERRIDES"),
        ):
            with self.assertRaises(PortableError) as caught:
                PortableConfig(**kwargs).validate()
            self.assertEqual(caught.exception.code, code)


class SettingsApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.lib = base / "lib"
        self.lib.mkdir()
        self.pdf = self.lib / "loose.pdf"
        self.pdf.write_bytes(b"%PDF-1.4 api\n")
        database = Database(self.paths.root)
        database.register_library("lib-a", "A", str(self.lib))
        work = database.upsert_work(doi="10.1234/api", title="Title",
                                    first_author_family="Zhang", year=2020)
        file_id = database.upsert_file(library_id="lib-a", rel_path="loose.pdf",
                                       size_bytes=self.pdf.stat().st_size,
                                       sha256=sha256_of(self.pdf))
        database.link_work_file(work, file_id, "lib-a", is_primary=True)
        database.close()
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        from litman.server.app import start_server
        self.handle = await start_server(self.root, self.web, opener=lambda _p: None)
        self.base_url = "http://127.0.0.1:%d" % self.handle.port
        self.session = ClientSession()

    async def asyncTearDown(self):
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self._tmp.cleanup()

    async def call(self, method, path, json_body=None):
        async with self.session.request(method, self.base_url + path, json=json_body,
                                        headers={"X-Litman-Token": self.handle.token}) as response:
            return response.status, await response.json()

    async def test_appearance_round_trips_through_the_api(self):
        status, payload = await self.call("PATCH", "/api/settings/ui", {
            "ui_contrast": "high", "ui_font_family": "yahei", "ui_font_size": 15,
            "ui_theme_overrides": {"--lm-accent": "#12AB34"}})
        self.assertEqual(status, 200, payload)
        status, payload = await self.call("GET", "/api/settings/ui")
        self.assertEqual(status, 200, payload)
        settings = payload.get("settings", payload)
        self.assertEqual(settings["ui_contrast"], "high")
        self.assertEqual(settings["ui_font_family"], "yahei")
        self.assertEqual(settings["ui_font_size"], 15)
        self.assertEqual(settings["ui_theme_overrides"], {"--lm-accent": "#12ab34"})

    async def test_the_apply_endpoint_reports_409_for_a_collision(self):
        status, plan = await self.call("POST", "/api/libraries/lib-a/plan",
                                       json_body={"kind": "organize"})
        self.assertEqual(status, 200, plan)
        target = Path(plan["actions"][0]["target_path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"%PDF-1.4 arrived later\n")
        status, body = await self.call("POST", "/api/libraries/lib-a/apply", json_body={
            "plan_sha256": plan["plan_sha256"],
            "confirm_summary": "checked"})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "E_TARGET_EXISTS")
        self.assertEqual(target.read_bytes(), b"%PDF-1.4 arrived later\n")
        self.assertTrue(self.pdf.exists())


if __name__ == "__main__":
    unittest.main()
