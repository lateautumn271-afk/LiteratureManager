"""V4.3 Wave 40B：前端 UI —— 下载加速 / 外部下载器 / L2 三子源 / 帮助页指南。

这一波**不动 `src/litman/`**：后端在 Wave 38A / 39A 已经把契约全部落地，这里守的是
界面有没有把那些契约真的接上，并且没有踩任何一条界面红线。

全程离线：只读 `ui/src` 下的源码文本，不起服务、不联网、不打包。

守卫分六组：

1. `types.ts` / `api.ts`：四个新类型 + 八个具名函数，路径与方法逐条钉死。
2. `AcquirePage.tsx`：暂停/出错时**明细与统计一个字都不少**、跨重启断点横幅、
   冷却跳过与下载通道的人话标签。
3. `DownloadersCard.tsx`：内置加速六键、外部下载器注册表的五个动词、
   "只填环境变量名"与"仅回环"两条安全文案。
4. `SettingsSources.tsx`：三个 L2 子源并列、逐字风险告知不缩水。
5. `HelpPage.tsx`：两块新指南，且 `groups[0..6]` 的下标没有被顶歪。
6. 样式与 i18n：新表接进层叠、全部 < 700 行、减弱动效双分支、新文案零缺零重。
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from tests.ui_source import read_page_source  # noqa: E402

# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」而不是「types.ts 这一个文件」，
# 所以读取时要把 re-export 内联（与编译器同形），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402

UI = REPO / "ui" / "src"
STYLES = UI / "styles"

NEW_FILES = (
    UI / "components" / "DownloadersCard.tsx",
    STYLES / "downloaders.css",
    UI / "pages" / "AcquirePage.tsx",
    UI / "pages" / "SettingsSources.tsx",
    UI / "pages" / "HelpPage.tsx",
    UI / "types.ts",
    UI / "api.ts",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class TypesAndApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.types = read_types(UI / "types.ts")
        cls.api = _read(UI / "api.ts")

    def test_the_four_new_types_exist(self):
        for name in ("PipelineCheckpoint", "DownloaderEntry", "DownloadersView",
                     "DownloaderTestResult"):
            self.assertIn("export interface %s {" % name, self.types, name)

    def test_ui_settings_carries_the_accelerator_keys(self):
        block = self.types[self.types.index("export interface UiSettings {"):
                           self.types.index("export interface GrobidStatus")]
        for key in ("temp_max_mb", "download_concurrency", "download_segments",
                    "download_segment_min_mb", "external_downloader_enabled",
                    "default_downloader_id", "external_downloader_min_mb", "downloaders"):
            self.assertIn(key, block, key)

    def test_snapshot_and_attempt_carry_the_optional_diagnostics(self):
        self.assertIn("pause_reason?: string | null;", self.types)
        self.assertIn("detail?: string | null;", self.types)
        self.assertIn("channel?: string | null;", self.types)

    def test_the_eight_callables_hit_the_documented_routes(self):
        expected = {
            "getPipelineCheckpoint": ('"GET", "/api/pipeline/checkpoint"'),
            "resumePipelineCheckpoint": ('"POST", "/api/pipeline/resume"'),
            "clearPipelineCheckpoint": ('"DELETE", "/api/pipeline/checkpoint"'),
            "listDownloaders": ('"GET", "/api/downloaders"'),
            "setDefaultDownloader": ('"POST", "/api/downloaders/default"'),
        }
        for name, call in expected.items():
            self.assertIn("export function %s(" % name, self.api, name)
            self.assertIn(call, self.api, name)
        self.assertIn("export function upsertDownloader(", self.api)
        self.assertIn('"POST", "/api/downloaders"', self.api)
        self.assertIn("export function deleteDownloader(", self.api)
        self.assertIn('"DELETE", `/api/downloaders/${encodeURIComponent(id)}`', self.api)
        self.assertIn("export function testDownloader(", self.api)
        self.assertIn("/test`", self.api)

    def test_the_test_endpoint_failure_is_documented_as_an_error(self):
        # 失败也是 HTTP 400：`request()` 会抛 ApiError，界面必须 catch 而不是读 ok。
        self.assertIn("ApiError", self.api)


class AcquirePageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.page = read_page_source(UI / "pages" / "AcquirePage.tsx")

    def test_the_checkpoint_endpoints_are_wired(self):
        for name in ("getPipelineCheckpoint", "resumePipelineCheckpoint",
                     "clearPipelineCheckpoint"):
            self.assertIn(name, self.page, name)

    def test_paused_and_error_states_explain_themselves(self):
        self.assertIn('snapshot?.state === "PAUSED"', self.page)
        self.assertIn('snapshot?.state === "ERROR"', self.page)
        self.assertIn("E_TEMP_BUDGET", self.page)
        self.assertIn('t("Stage-2 已暂停：{reason}"', self.page)
        self.assertIn('t("Stage-2 出错：{code}"', self.page)

    def test_a_paused_or_failed_run_never_blanks_the_items(self):
        # 明细与统计的渲染条件只能是"有没有数据"，绝不能带上 state 判断——
        # 那正是"跑了一半暂停，界面却像什么都没发生"的根因。
        self.assertIn("const counts = snapshot?.counts ?? {};", self.page)
        self.assertIn("snapshot?.items ?? []", self.page)
        self.assertNotIn('state === "ERROR" ? []', self.page)
        self.assertNotIn('state === "PAUSED" ? []', self.page)

    def test_the_checkpoint_banner_offers_resume_and_discard(self):
        self.assertIn("checkpoint && !running", self.page)
        self.assertIn('t("继续剩余 {n} 条"', self.page)
        self.assertIn('t("放弃断点")', self.page)
        self.assertIn('t("上次还有未跑完的条目")', self.page)
        self.assertIn("void resumeCheckpoint()", self.page)
        self.assertIn("void dropCheckpoint()", self.page)

    def test_the_checkpoint_is_refetched_when_a_run_stops(self):
        self.assertIn("void loadCheckpoint();", self.page)
        self.assertIn("[running, snapshot?.state, loadCheckpoint]", self.page)

    def test_cooldown_and_channel_get_human_labels(self):
        self.assertIn('COOLDOWN_SKIPPED: "源冷却跳过"', self.page)
        self.assertIn('builtin_segmented: "内置分片"', self.page)
        self.assertIn('builtin_single: "内置单流"', self.page)
        self.assertIn('t("外部下载器")', self.page)
        self.assertIn("function attemptChannel(", self.page)
        self.assertIn("diag-cooldown", self.page)

    def test_the_single_header_law_still_holds(self):
        self.assertNotIn('className="page-title"', self.page)


class DownloadersCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.card = _read(UI / "components" / "DownloadersCard.tsx")

    def test_the_card_exists_and_talks_to_the_registry(self):
        for name in ("listDownloaders", "upsertDownloader", "setDefaultDownloader",
                     "deleteDownloader", "testDownloader"):
            self.assertIn(name, self.card, name)

    def test_every_accelerator_key_is_editable(self):
        for key in ("temp_max_mb", "download_concurrency", "download_segments",
                    "download_segment_min_mb", "external_downloader_enabled",
                    "external_downloader_min_mb"):
            self.assertIn(key, self.card, key)
        self.assertIn('"/api/settings/ui"', self.card)

    def test_the_two_safety_promises_are_spelled_out(self):
        self.assertIn("只填环境变量名（如 MOTRIX_RPC_SECRET），绝不填写密钥本身", self.card)
        self.assertIn("仅允许 http://127.0.0.1:16800/jsonrpc 这类本机回环地址", self.card)
        self.assertIn("rpc_secret_env", self.card)
        self.assertIn("外部落盘后仍要过完整的 SHA-256 与 PDF 验真才会归档", self.card)
        self.assertIn("含 API 密钥的受保护 TDM 源强制走内置下载器", self.card)

    def test_cli_placeholders_are_offered(self):
        self.assertIn("支持 {url} {dir} {filename} 占位符", self.card)

    def test_builtin_presets_cannot_be_deleted_from_the_ui(self):
        self.assertIn("entry.builtin ? null :", self.card)

    def test_no_secret_looking_literal_is_shipped(self):
        self.assertNotIn("rpc_secret=", self.card)
        self.assertNotIn("secret:", self.card)


class SettingsShellAndSourcesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.shell = _read(UI / "pages" / "SettingsShell.tsx")
        cls.sources = _read(UI / "pages" / "SettingsSources.tsx")

    def test_the_card_is_mounted_in_the_general_section(self):
        self.assertIn('import DownloadersCard from "../components/DownloadersCard";',
                      self.shell)
        self.assertIn("<DownloadersCard onNotice={onNotice} onOpenHelp={onOpenHelp} />",
                      self.shell)

    def test_the_settings_nav_contract_is_untouched(self):
        for label in ("外观", "常规与终端", "数据源与密钥", "帮助与关于"):
            self.assertIn('label: "%s"' % label, self.shell, label)

    def test_the_three_l2_sub_sources_are_listed_side_by_side(self):
        self.assertIn("l2Sources", self.sources)
        self.assertIn("l1Sources", self.sources)
        self.assertIn('className="l2-source-grid"', self.sources)
        # 三个子源各有一个独立开关，而不是共用一个总开关。
        self.assertIn("l2Sources.map((entry) =>", self.sources)
        self.assertIn("void toggle(entry)", self.sources)

    def test_the_verbatim_risk_notice_is_not_shortened(self):
        self.assertIn("SHADOW_RISK_NOTICE", self.sources)
        self.assertIn("风险告知：影子库（Sci-Hub、LibGen 一类）资源未经版权许可", self.sources)
        self.assertIn("不绕过验证码、不开放给 MCP 自动化入口。", self.sources)
        self.assertIn("acknowledge_risk: needsConfirm", self.sources)

    def test_the_non_secret_l2_environment_variables_are_documented(self):
        for name in ("ANNAS_ARCHIVE_SECRET_KEY", "LITMAN_LIBGEN_MIRRORS",
                     "LITMAN_ANNAS_MIRRORS"):
            self.assertIn(name, self.sources, name)

    def test_the_source_help_anchor_still_works(self):
        self.assertIn('onOpenHelp("source:" + entry.name)', self.sources)


class HelpPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.help = _read(UI / "pages" / "HelpPage.tsx")

    def test_the_new_guides_are_appended_not_inserted(self):
        titles = re.findall(r'\{ id: "([^"]+)", title:', self.help)
        self.assertEqual(titles[:7], ["quick-start", "sources-guide", "grobid-setup",
                                      "zotero-setup", "codebuddy-setup", "agent-setup",
                                      "faq"])
        # V4.5 Wave 55 同样把「文献全景检索」追加在末尾，不顶歪既有下标。
        self.assertEqual(titles[7:], ["cn-guide", "download-accel", "search-guide"])
        self.assertIn("groups[7].label", self.help)
        self.assertIn("groups[8].label", self.help)
        self.assertIn("groups[9].label", self.help)

    def test_both_sections_exist_with_anchors(self):
        self.assertIn('id="cn-guide"', self.help)
        self.assertIn('id="download-accel"', self.help)

    def test_the_cnki_guide_names_the_read_only_cdp_flow(self):
        for needle in (":9333", "读取当前知网页", "补查知网元数据",
                       "Stage-3 知网补齐", "不自动过验证码"):
            self.assertIn(needle, self.help, needle)

    def test_the_acceleration_guide_names_the_real_knobs(self):
        for needle in ("1024 MiB", "MOTRIX_RPC_SECRET", "127.0.0.1:16800",
                       "继续剩余 N 条", "SHA-256"):
            self.assertIn(needle, self.help, needle)


class StyleAndI18nTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app_css = _read(STYLES / "app.css")
        cls.new_css = _read(STYLES / "downloaders.css")
        cls.en = _read(UI / "i18n" / "en.ts")

    def test_the_new_stylesheet_sits_just_before_the_fluent_layer(self):
        # fluent.css 必须留在最后（tests/test_v4_ui_governance.py 钉死）：它是对
        # .card / .btn 这些既有表面的增强层。新表只引入新类名，所以排在它前面。
        imports = re.findall(r'@import\s+"([^"]+)";', self.app_css)
        self.assertEqual(imports[-1], "./fluent.css")
        # V4.5 Wave 55：search.css 插在 downloaders 与 fluent 之间，仍把最后一条留给 fluent。
        self.assertEqual(imports[-2], "./search.css")
        self.assertEqual(imports[-3], "./downloaders.css")

    def test_the_cascade_registry_knows_the_new_table(self):
        wave13 = _read(REPO / "tests" / "test_v3_wave13.py")
        block = wave13[wave13.index("EXPECTED_CASCADE = ["):
                       wave13.index("def _strip_comments")]
        names = re.findall(r'"([a-z]+)"', block)
        self.assertIn("downloaders", names)
        self.assertLess(names.index("downloaders"), names.index("fluent"))

    def test_every_stylesheet_is_under_the_ceiling(self):
        for path in sorted(STYLES.glob("*.css")):
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLess(lines, 700, "%s: %d 行" % (path.name, lines))
        self.assertLess(len(self.new_css.splitlines()), 500)

    def test_the_four_crowded_tables_did_not_grow(self):
        for name, ceiling in (("library.css", 695), ("workspace.css", 685),
                              ("pipeline.css", 678), ("fluent.css", 500)):
            lines = len((STYLES / name).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, ceiling, "%s 变长了（%d 行）" % (name, lines))

    def test_new_motion_has_both_reduced_branches(self):
        self.assertIn("transition:", self.new_css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", self.new_css)
        self.assertIn(':root[data-motion="reduced"]', self.new_css)

    def test_new_colors_are_derived_not_hardcoded(self):
        for line in self.new_css.splitlines():
            if line.strip().startswith(("color:", "background:")):
                self.assertTrue("var(--lm-" in line or "color-mix(" in line, line)

    def test_the_new_copy_is_in_the_dictionary_exactly_once(self):
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', self.en, re.MULTILINE)
        for key in ("下载加速与外部下载器", "继续剩余 {n} 条", "放弃断点",
                    "源冷却跳过", "内置分片", "内置单流", "外部下载器",
                    "影子库兜底（L2 最后备选）", "中文文献检索与知网 CDP 下载指南",
                    "下载加速与外部下载器配置指南"):
            self.assertEqual(keys.count(key), 1, key)


class HygieneTests(unittest.TestCase):
    def test_no_personal_path_or_credential_leaked_into_the_new_files(self):
        # ``http://…`` 里的 ``p:/`` 不是盘符，所以要求盘符字母前面不是字母数字。
        drive = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
        secret = re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*[\"'][^\"']{6,}")
        for path in NEW_FILES:
            text = _read(path)
            self.assertIsNone(drive.search(text), "%s 里有盘符路径" % path.name)
            self.assertIsNone(secret.search(text), "%s 里有疑似凭据" % path.name)

    def test_downloaders_card_never_exposes_plaintext_secret_inputs(self):
        # 外部下载器卡片只允许采集环境变量名（rpc_secret_env），不得提供明文密钥字段。
        text = _read(UI / "components" / "DownloadersCard.tsx")
        self.assertIn("rpc_secret_env", text)
        self.assertNotIn("rpc_secret\"", text)
        self.assertNotIn("type=\"password\"", text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
