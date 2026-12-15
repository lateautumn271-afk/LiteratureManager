"""V3.0 Wave 4 验收：双语界面、只读环境自检、建议路径、复制 DOI 与新手引导。

守四件事：

1. **界面语言是受约束的枚举**：`auto` / `zh-CN` / `en` 三种取值 + 一堆别名
   归一化，非法值必须抛 ``E_CONFIG_UI_LANGUAGE``；旧 ``settings.json`` 没有这个
   字段时平滑回退 ``auto``，已有配置里的路径原样保留；
2. **发布版不带任何开发机路径**：三个 CodeBuddy 相关默认值为空，GROBID 报错
   文案里也不再出现个人盘符；
3. **``GET /api/diagnostics`` 只读、不联网、不泄密**：GROBID / which 全靠注入，
   建议路径要么来自真实 ``which`` 命中，要么是便携结构，**绝不出现个人盘符**；
   数据源只回数量，环境变量的值一个字都不回；也没有任何密钥进响应体；
4. **Stage-3 提醒双语**：`en` 走英文标题与按钮，`zh-CN`/`auto` 保持原文案。

全部离线：没有任何真实网络请求，探针与 PATH 都是替身。
"""

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))
from tests.ui_source import read_page_source  # noqa: E402

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman.portable import (  # noqa: E402
    DEFAULT_CAMPUS_LIT_DIR,
    DEFAULT_CODEBUDDY_CLI,
    DEFAULT_CODEBUDDY_CONFIG_DIR,
    PortableConfig,
    PortableError,
    UI_LANGUAGE_DEFAULT,
    UI_LANGUAGES,
    init_portable_root,
    load_config,
    normalize_ui_language,
    save_config,
)
from litman.server.app import create_app  # noqa: E402
from litman.server.auth import AccessGuard  # noqa: E402
from litman.server.stage3_bridge import (  # noqa: E402
    TOAST_LABELS_EN,
    TOAST_LABELS_ZH,
    attention_toast_text,
)

TOKEN_HEADER = "X-Litman-Token"


# --------------------------------------------------------------------------- #
# 1. 界面语言：枚举、归一化、持久化、旧配置兼容
# --------------------------------------------------------------------------- #
class LanguageConfigTests(unittest.TestCase):
    def test_the_three_languages_are_the_whole_supported_set(self):
        self.assertEqual(UI_LANGUAGES, ("auto", "zh-CN", "en"))
        self.assertEqual(UI_LANGUAGE_DEFAULT, "auto")
        self.assertEqual(PortableConfig().ui_language, "auto")

    def test_aliases_normalise_to_the_canonical_value(self):
        for raw, expected in (
            ("", "auto"), (None, "auto"), ("  ", "auto"), ("AUTO", "auto"),
            ("zh", "zh-CN"), ("ZH_CN", "zh-CN"), ("zh-cn", "zh-CN"),
            ("zh-Hans", "zh-CN"), ("zh-TW", "zh-CN"), ("cn", "zh-CN"),
            ("en", "en"), ("EN-US", "en"), ("en_GB", "en"), ("English", "en"),
        ):
            self.assertEqual(normalize_ui_language(raw), expected, raw)

    def test_unknown_language_is_a_stable_error_code(self):
        with self.assertRaises(PortableError) as caught:
            normalize_ui_language("fr")
        self.assertEqual(caught.exception.code, "E_CONFIG_UI_LANGUAGE")

    def test_validate_rejects_a_bad_language_before_it_is_written(self):
        config = PortableConfig()
        config.ui_language = "fr"  # 绕过构造期归一化，模拟"直接改字段"的调用方
        with self.assertRaises(PortableError) as caught:
            config.validate()
        self.assertEqual(caught.exception.code, "E_CONFIG_UI_LANGUAGE")

    def test_a_bad_language_in_an_old_settings_file_falls_back_to_auto(self):
        # 读配置要容错：写坏了不该让整个程序起不来，保存时才报错。
        self.assertEqual(PortableConfig.from_dict({"ui_language": "fr"}).ui_language, "auto")

    def test_roundtrip_persists_the_choice(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "portable"
            root.mkdir()
            paths = init_portable_root(root)
            save_config(paths, PortableConfig(ui_language="en"))
            self.assertEqual(load_config(paths).ui_language, "en")
            save_config(paths, PortableConfig(ui_language="zh-CN"))
            self.assertEqual(load_config(paths).ui_language, "zh-CN")

    def test_old_settings_without_the_field_fall_back_to_auto(self):
        payload = PortableConfig().to_dict()
        payload.pop("ui_language")
        self.assertNotIn("ui_language", payload)
        self.assertEqual(PortableConfig.from_dict(payload).ui_language, "auto")

    def test_lowercase_alias_in_settings_is_normalised_on_load(self):
        config = PortableConfig.from_dict({"ui_language": "zh_cn"})
        self.assertEqual(config.ui_language, "zh-CN")


# --------------------------------------------------------------------------- #
# 2. 发布版不带开发机路径
# --------------------------------------------------------------------------- #
class NoPersonalPathsTests(unittest.TestCase):
    def test_codebuddy_defaults_are_empty_on_purpose(self):
        self.assertEqual(DEFAULT_CODEBUDDY_CLI, "")
        self.assertEqual(DEFAULT_CODEBUDDY_CONFIG_DIR, "")
        self.assertEqual(DEFAULT_CAMPUS_LIT_DIR, "")
        config = PortableConfig()
        self.assertEqual(config.codebuddy_cli_path, "")
        self.assertEqual(config.codebuddy_config_dir, "")
        self.assertEqual(config.campus_lit_dir, "")

    def test_an_existing_settings_file_keeps_its_paths(self):
        config = PortableConfig.from_dict({
            "codebuddy_cli_path": r"D:\Tools\CodeBuddyCLI\bin\codebuddy.ps1",
            "campus_lit_dir": r"D:\Tools\CodeBuddyCLI\campus-lit",
        })
        self.assertEqual(config.codebuddy_cli_path, r"D:\Tools\CodeBuddyCLI\bin\codebuddy.ps1")
        self.assertEqual(config.campus_lit_dir, r"D:\Tools\CodeBuddyCLI\campus-lit")

    def test_grobid_error_message_carries_no_personal_path(self):
        source = (SOURCE / "src" / "litman" / "discovery" / "pdf_grobid.py").read_text(
            encoding="utf-8")
        self.assertNotIn("E:/Softwares", source)
        self.assertNotIn("E:\\Softwares", source)
        self.assertIn("设置→帮助与关于", source)

    def test_the_shipped_source_tree_holds_no_dev_machine_paths(self):
        offenders = []
        for path in (SOURCE / "src" / "litman").rglob("*.py"):
            text = path.read_text(encoding="utf-8", errors="ignore")
            if "E:/Softwares" in text or "E:\\Softwares" in text:
                offenders.append(str(path.relative_to(SOURCE)))
        self.assertEqual(offenders, [], "发布版源码里不该再有开发机路径")


# --------------------------------------------------------------------------- #
# 3. GET /api/diagnostics：只读、离线、不泄密
# --------------------------------------------------------------------------- #
class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.root.mkdir()
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        self.paths = init_portable_root(self.root)
        self.guard = AccessGuard()
        self.which_calls: list[str] = []

    async def _start(self, *, config: PortableConfig | None = None,
                     which_map: dict | None = None, grobid: dict | None = None) -> None:
        save_config(self.paths, config or PortableConfig())

        def fake_which(name: str):
            self.which_calls.append(name)
            return (which_map or {}).get(name)

        app = create_app(
            self.root, self.web,
            guard=self.guard,
            grobid_probe=lambda: (grobid or {"available": False,
                                             "base": "http://127.0.0.1:8070"}),
            which_fn=fake_which,
        )
        self.server = TestServer(app)
        self.client = TestClient(self.server)
        await self.client.start_server()
        self.guard.bind(self.server.port)

    async def asyncTearDown(self) -> None:
        if getattr(self, "client", None) is not None:
            await self.client.close()
        self._tmp.cleanup()

    async def _diag(self) -> tuple[int, dict]:
        response = await self.client.get(
            "/api/diagnostics", headers={TOKEN_HEADER: self.guard.token})
        return response.status, await response.json()

    async def test_zero_config_stays_ready_for_the_first_two_stages(self):
        await self._start()
        status, payload = await self._diag()
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["portable_root"], str(self.root.resolve()))
        # GROBID 与 Stage-3 都是可选增强，没配置不算错。
        self.assertFalse(payload["grobid"]["available"])
        self.assertTrue(payload["grobid"]["optional"])
        self.assertEqual(payload["grobid"]["base"], "http://127.0.0.1:8070")
        self.assertEqual(payload["grobid"]["anchor"], "grobid-setup")
        self.assertFalse(payload["codebuddy"]["cli"]["configured"])
        self.assertFalse(payload["codebuddy"]["campus_lit"]["configured"])
        self.assertFalse(payload["codebuddy"]["ready"])
        self.assertTrue(payload["codebuddy"]["optional"])
        self.assertEqual(payload["codebuddy"]["chrome_port"], 9333)
        self.assertEqual(payload["libraries_count"], 0)

    async def test_suggestions_fall_back_to_the_portable_layout(self):
        await self._start()
        _, payload = await self._diag()
        suggested = payload["suggested_paths"]
        self.assertFalse(suggested["detected_from_system"])
        base = self.root.resolve() / "tools" / "CodeBuddyCLI"
        self.assertEqual(Path(suggested["codebuddy_cli_path"]),
                         base / "bin" / "codebuddy.ps1")
        self.assertEqual(Path(suggested["campus_lit_dir"]), base / "campus-lit")
        self.assertEqual(Path(suggested["codebuddy_config_dir"]), base / "data")
        # 探测顺序固定：先 ps1、再 cmd、最后无扩展名。
        self.assertEqual(self.which_calls[:3], ["codebuddy.ps1", "codebuddy.cmd", "codebuddy"])

    async def test_no_suggestion_ever_points_at_a_developer_machine(self):
        await self._start()
        status, payload = await self._diag()
        self.assertEqual(status, 200)
        blob = json.dumps(payload, ensure_ascii=False)
        for needle in ("E:/Softwares", "E:\\\\Softwares", "C:/Users"):
            self.assertNotIn(needle, blob)

    async def test_a_system_install_is_detected_and_its_root_is_used(self):
        cli = str(self.root.parent / "CodeBuddyCLI" / "bin" / "codebuddy.ps1")
        await self._start(which_map={"codebuddy.ps1": cli})
        _, payload = await self._diag()
        suggested = payload["suggested_paths"]
        self.assertTrue(suggested["detected_from_system"])
        self.assertEqual(suggested["codebuddy_cli_path"], cli)
        base = Path(cli).parent.parent
        self.assertEqual(Path(suggested["campus_lit_dir"]), base / "campus-lit")
        self.assertEqual(Path(suggested["codebuddy_config_dir"]), base / "data")

    async def test_configured_paths_are_probed_not_assumed(self):
        cli = self.root.parent / "CodeBuddyCLI" / "bin" / "codebuddy.ps1"
        cli.parent.mkdir(parents=True, exist_ok=True)
        cli.write_text("# fake\n", encoding="utf-8")
        campus = self.root.parent / "CodeBuddyCLI" / "campus-lit"
        campus.mkdir(parents=True, exist_ok=True)
        (campus / "start-campus-chrome.ps1").write_text("# fake\n", encoding="utf-8")
        config = PortableConfig(codebuddy_cli_path=str(cli), campus_lit_dir=str(campus))
        await self._start(config=config)
        _, payload = await self._diag()
        self.assertTrue(payload["codebuddy"]["cli"]["configured"])
        self.assertTrue(payload["codebuddy"]["cli"]["exists"])
        self.assertTrue(payload["codebuddy"]["campus_lit"]["ready"])
        self.assertTrue(payload["codebuddy"]["ready"])

    async def test_a_campus_dir_without_the_skill_is_not_ready(self):
        campus = self.root.parent / "empty-campus"
        campus.mkdir(parents=True, exist_ok=True)
        await self._start(config=PortableConfig(campus_lit_dir=str(campus)))
        _, payload = await self._diag()
        self.assertTrue(payload["codebuddy"]["campus_lit"]["exists"])
        self.assertFalse(payload["codebuddy"]["campus_lit"]["ready"])
        self.assertFalse(payload["codebuddy"]["ready"])

    async def test_sources_are_reported_as_counts_only(self):
        await self._start()
        clean = {k: v for k, v in os.environ.items() if k != "UNPAYWALL_EMAIL"}
        with mock.patch.dict(os.environ, clean, clear=True):
            _, payload = await self._diag()
        sources = payload["sources"]
        self.assertGreaterEqual(sources["total"], 13)
        self.assertGreaterEqual(sources["enabled"], 1)
        self.assertLessEqual(sources["effective"], sources["total"])
        self.assertFalse(sources["unpaywall_ready"])
        self.assertEqual(sources["anchor"], "sources-guide")
        # 只有四个计数 + 锚点：源名、密钥名、变量值都不出现在这里。
        self.assertEqual(set(sources), {"total", "enabled", "effective",
                                        "unpaywall_ready", "anchor"})

    async def test_a_set_unpaywall_email_is_reported_but_never_echoed(self):
        await self._start()
        secret = "wave4-tester@example.invalid"
        with mock.patch.dict(os.environ, {"UNPAYWALL_EMAIL": secret}, clear=False):
            status, payload = await self._diag()
        self.assertEqual(status, 200)
        self.assertTrue(payload["sources"]["unpaywall_ready"])
        blob = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(secret, blob)
        self.assertNotIn("example.invalid", blob)

    async def test_no_token_or_key_ever_appears_in_the_response(self):
        await self._start()
        response = await self.client.get(
            "/api/diagnostics", headers={TOKEN_HEADER: self.guard.token})
        body = await response.text()
        self.assertNotIn(self.guard.token, body)
        for name in ("UNPAYWALL_EMAIL", "CORE_API_KEY", "ELSEVIER_KEY", "WILEY_TDM_TOKEN"):
            self.assertNotIn(name, body)

    async def test_diagnostics_needs_the_session_token(self):
        await self._start()
        response = await self.client.get("/api/diagnostics")
        self.assertEqual(response.status, 401)


# --------------------------------------------------------------------------- #
# 4. 界面语言走设置接口
# --------------------------------------------------------------------------- #
class SettingsLanguageApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.root.mkdir()
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.guard = AccessGuard()
        app = create_app(self.root, self.web, guard=self.guard,
                         grobid_probe=lambda: {"available": False}, which_fn=lambda name: None)
        self.server = TestServer(app)
        self.client = TestClient(self.server)
        await self.client.start_server()
        self.guard.bind(self.server.port)

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self._tmp.cleanup()

    async def test_switch_to_english_is_saved_and_read_back(self):
        response = await self.client.patch(
            "/api/settings/ui", json={"ui_language": "en"},
            headers={TOKEN_HEADER: self.guard.token})
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["settings"]["ui_language"], "en")
        self.assertEqual(load_config(self.paths).ui_language, "en")

    async def test_an_unknown_language_is_refused_and_not_written(self):
        response = await self.client.patch(
            "/api/settings/ui", json={"ui_language": "fr"},
            headers={TOKEN_HEADER: self.guard.token})
        self.assertEqual(response.status, 400)
        payload = await response.json()
        self.assertEqual(payload["error"], "E_CONFIG_UI_LANGUAGE")
        self.assertEqual(load_config(self.paths).ui_language, "auto")


# --------------------------------------------------------------------------- #
# 5. Stage-3 右下角提醒双语
# --------------------------------------------------------------------------- #
class ToastLanguageTests(unittest.TestCase):
    def test_english_labels_and_wording(self):
        toast = attention_toast_text("wiley", 0, "captcha", "en")
        self.assertEqual(toast["title"], "Action needed · Wiley")
        self.assertIn("human verification or sign-in", toast["message"])
        self.assertEqual(toast["yes_label"], TOAST_LABELS_EN["yes"])
        self.assertEqual(toast["no_label"], TOAST_LABELS_EN["no"])

    def test_english_counts_are_appended(self):
        toast = attention_toast_text("elsevier", 3, "login", "en")
        self.assertEqual(toast["title"], "Action needed · Elsevier (3)")

    def test_chinese_and_auto_keep_the_original_copy(self):
        for language in ("zh-CN", "auto", "", None):
            toast = attention_toast_text("wiley", 2, "captcha", language)
            self.assertTrue(toast["title"].startswith("需要人工处理"), language)
            self.assertEqual(toast["yes_label"], TOAST_LABELS_ZH["yes"])

    def test_french_is_not_silently_treated_as_english(self):
        toast = attention_toast_text("wiley", 0, "captcha", "fr")
        self.assertEqual(toast["yes_label"], TOAST_LABELS_ZH["yes"])


# --------------------------------------------------------------------------- #
# 6. 前端源码层面的双语与新手引导纪律
# --------------------------------------------------------------------------- #
class FrontendSourceTests(unittest.TestCase):
    UI = SOURCE / "ui" / "src"

    def read(self, *parts: str) -> str:
        return self.UI.joinpath(*parts).read_text(encoding="utf-8")

    def test_every_page_goes_through_the_shared_translator(self):
        for name in ("App.tsx", "pages/DiscoverPage.tsx", "pages/AcquirePage.tsx",
                     "pages/LibraryPage.tsx", "pages/ReviewReportsPage.tsx",
                     "pages/SettingsShell.tsx", "pages/SettingsSources.tsx",
                     "pages/ThemePage.tsx", "pages/HelpPage.tsx",
                     "components/TerminalDock.tsx", "components/ModuleGrid.tsx"):
            text = read_page_source(self.UI.joinpath(*name.split("/")))
            self.assertTrue("i18n" in text, name)
            self.assertTrue(re.search(r"\bt\(|useI18n\(", text), name)

    def test_the_english_table_holds_no_chinese_values(self):
        text = self.read("i18n", "en.ts")
        values = re.findall(r'":\s*"((?:[^"\\]|\\.)*)"', text)
        offenders = [v for v in values if re.search(r"[\u4e00-\u9fff]", v)
                     and v not in ("简体中文",)]
        self.assertEqual(offenders, [], "英文表里不该出现中文文案")

    def test_thirteen_builtin_sources_are_named_in_both_languages(self):
        text = self.read("i18n", "index.tsx")
        zh = text[text.index("SOURCE_META_ZH"):text.index("SOURCE_META_EN")]
        en = text[text.index("SOURCE_META_EN"):text.index("export function sourceMeta")]
        names = ("scihub", "openalex_content", "europepmc", "unpaywall", "openaire",
                 "openalex", "semantic_scholar", "core", "bhl", "internet_archive",
                 "wiley_tdm", "elsevier_tdm", "campus_direct")
        for name in names:
            self.assertIn(name, zh, name)
            self.assertIn(name, en, name)

    def test_copy_doi_buttons_exist_on_both_pages(self):
        discover = read_page_source(self.UI / "pages" / "DiscoverPage.tsx")
        acquire = read_page_source(self.UI / "pages" / "AcquirePage.tsx")
        self.assertIn("copyPickedDois", discover)
        self.assertIn('t("复制 DOI 列表")', discover)
        self.assertIn("copyQueueDois", acquire)
        self.assertIn('t("已复制 {n} 条 DOI"', discover)

    def test_dois_are_deduplicated_before_copying(self):
        discover = read_page_source(self.UI / "pages" / "DiscoverPage.tsx")
        acquire = read_page_source(self.UI / "pages" / "AcquirePage.tsx")
        self.assertIn("if (doi && !out.includes(doi)) out.push(doi);", discover)
        self.assertIn("const seen = new Set<string>();", acquire)

    def test_onboarding_shows_up_when_no_library_exists(self):
        library = read_page_source(self.UI / "pages" / "LibraryPage.tsx")
        acquire = read_page_source(self.UI / "pages" / "AcquirePage.tsx")
        self.assertIn("libraries.length === 0", library)
        self.assertIn('t("还没有文献库：先建一个目标库，下载才会归档进去")', library)
        self.assertIn("libraryCount === 0", acquire)
        self.assertIn('t("先去文献库")', acquire)

    def test_help_dots_link_to_the_right_sections(self):
        sources = self.read("pages", "SettingsSources.tsx")
        discover = read_page_source(self.UI / "pages" / "DiscoverPage.tsx")
        self.assertIn('onOpenHelp("source:" + entry.name)', sources)
        self.assertIn('onOpenHelp("grobid-setup")', discover)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
