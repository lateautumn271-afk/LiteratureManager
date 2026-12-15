"""V4.4 Wave 37B：知网 Chrome :9333 确定性 CDP 的前端底座。

Wave 37A 只做完后端（capture / enrich / stage3 三条链路 + `cnki_delay_*` 设置）。
这一波验收的是「前端真的用上了」，并且**没有**破坏既有契约：

1. 类型与客户端：`UiSettings` 认得两个间隔字段；四个载荷类型；九个 api 方法；
   409 的 `pause_reason` 必须能被界面拿到（`ApiError.pauseReason`）。
2. 发现页：读取条与 Zotero 条同级、默认折叠；补查按钮只在有中文行/任务在跑时出现；
   `PAUSED_NEED_HUMAN` 要说人话并给出「切回 Chrome / 继续 / 停止」。
3. 下载页：知网批量下 PDF 与「一键校园网补齐」并列，但**不许**再出现第二个实心
   主按钮（Single-Primary-CTA）；`CAJ_ONLY` 必须是人可读的徽章。
4. 设置页：两个间隔输入框 + 2–60 秒且 max ≥ min 的本地校验。
5. i18n 零缺零重、CSS 天花板、减弱动效双分支、无个人路径与密钥。

全程只读文件：不联网、不启服务、不碰 `src/`、不写任何用户数据。
"""

from __future__ import annotations

import os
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
PAGES = UI / "pages"
STYLES = UI / "styles"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class Wave37BBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.types = read_types(UI / "types.ts")
        cls.api = _read(UI / "api.ts")
        cls.work_key = _read(UI / "lib" / "workKey.ts")
        cls.discover = read_page_source(PAGES / "DiscoverPage.tsx")
        cls.acquire = read_page_source(PAGES / "AcquirePage.tsx")
        cls.settings = _read(PAGES / "SettingsShell.tsx")
        cls.en = _read(UI / "i18n" / "en.ts")


# --------------------------------------------------------------------------- #
# 1. 类型与客户端
# --------------------------------------------------------------------------- #


class TypeAndApiTests(Wave37BBase):
    def test_ui_settings_carry_both_delays(self) -> None:
        block = self.types.split("export interface UiSettings {", 1)[1].split("\n}", 1)[0]
        self.assertIn("cnki_delay_min?: number;", block)
        self.assertIn("cnki_delay_max?: number;", block)

    def test_the_four_payload_types_exist(self) -> None:
        for name in ("export interface CnkiCaptureResult {",
                     "export interface CnkiEnrichStatus {",
                     "export interface CnkiStage3ItemResult {",
                     "export interface CnkiStage3Status {"):
            with self.subTest(name=name):
                self.assertIn(name, self.types)

    def test_status_types_carry_the_pause_and_count_fields(self) -> None:
        enrich = self.types.split("export interface CnkiEnrichStatus {", 1)[1].split("\n}", 1)[0]
        for field in ("state:", "current_row_id:", "pause_reason:", "pause_detail:",
                      "enriched:", "notes:"):
            with self.subTest(field=field):
                self.assertIn(field, enrich)
        stage3 = self.types.split("export interface CnkiStage3Status {", 1)[1].split("\n}", 1)[0]
        for field in ("archived:", "caj_only:", "need_review:", "current_item:", "items:"):
            with self.subTest(field=field):
                self.assertIn(field, stage3)

    def test_every_route_has_a_client_method(self) -> None:
        for route in ('"/api/discover/cnki/capture"',
                      "/api/discover/sessions/${encodeURIComponent(sessionId)}/enrich-cnki",
                      "/api/discover/sessions/${encodeURIComponent(sessionId)}/enrich-cnki/resume",
                      "/api/discover/sessions/${encodeURIComponent(sessionId)}/enrich-cnki/stop",
                      "/api/discover/sessions/${encodeURIComponent(sessionId)}/enrich-cnki/status",
                      '"/api/stage3/cnki/start"', '"/api/stage3/cnki/resume"',
                      '"/api/stage3/cnki/stop"', '"/api/stage3/cnki/status"'):
            with self.subTest(route=route):
                self.assertIn(route, self.api)
        for method in ("captureCnkiTab:", "startCnkiEnrich:", "resumeCnkiEnrich:",
                       "stopCnkiEnrich:", "getCnkiEnrichStatus:", "startStage3Cnki:",
                       "resumeStage3Cnki:", "stopStage3Cnki:", "getStage3CnkiStatus:"):
            with self.subTest(method=method):
                self.assertIn(method, self.api)

    def test_the_409_pause_reason_reaches_the_ui(self) -> None:
        self.assertIn("pauseReason", self.api)
        self.assertIn('String(record.pause_reason ?? "")', self.api)

    def test_candidate_helpers_live_in_the_shared_lib(self) -> None:
        self.assertIn("export function hasCjk(", self.work_key)
        self.assertIn("export function isCnkiCandidateItem(", self.work_key)
        self.assertIn("export const CNKI_PAUSE_LABEL", self.work_key)


# --------------------------------------------------------------------------- #
# 2. 发现与导入
# --------------------------------------------------------------------------- #


class DiscoverCnkiTests(Wave37BBase):
    def test_the_capture_bar_sits_next_to_the_zotero_bar(self) -> None:
        block = self.discover[self.discover.index('id: "zotero"'):]
        block = block[:block.index('id: "results"')]
        self.assertIn("autoHeight: true", block, "wave28 的自然高度契约不能破")
        self.assertIn('title={t("从浏览器知网页面读取（Chrome :9333）")}', block)
        self.assertIn('t("读取当前知网页")', block)
        self.assertIn("api.captureCnkiTab({ max_pages: cnkiPages })", self.discover)

    def test_a_successful_capture_takes_over_the_session(self) -> None:
        block = self.discover.split("const captureCnki = useCallback(", 1)[1]
        block = block.split("\n  }, [", 1)[0]
        for token in ("setSessionId(payload.session_id)", "setResult(payloadOfSession(summary))",
                      "setAllConfirmedSelected(true)"):
            with self.subTest(token=token):
                self.assertIn(token, block)

    def test_need_human_is_explained_not_swallowed(self) -> None:
        self.assertIn('caught.status === 409', self.discover)
        self.assertIn("setCnkiNeedHuman(", self.discover)
        self.assertIn('t("请在校园网 Chrome 完成登录或验证后重试")', self.discover)
        self.assertIn('t("切回 Chrome")', self.discover)

    def test_the_enrich_button_is_on_demand_and_guarded(self) -> None:
        self.assertIn("const hasChineseRows = useMemo(", self.discover)
        self.assertIn('t("补查知网元数据")', self.discover)
        self.assertIn("hasChineseRows || pendingCount > 0 || enrichState !== \"IDLE\"", self.discover)

    def test_enrich_polls_and_pauses_loudly(self) -> None:
        self.assertIn("api.getCnkiEnrichStatus(sessionId)", self.discover)
        self.assertIn("api.resumeCnkiEnrich(sessionId)", self.discover)
        self.assertIn("api.stopCnkiEnrich(sessionId)", self.discover)
        self.assertIn('enrichState === "PAUSED_NEED_HUMAN"', self.discover)
        self.assertIn('t("请在 Chrome 完成验证后点击继续")', self.discover)
        self.assertIn('t("需要人工处理：{reason}"', self.discover)

    def test_a_finished_run_reloads_the_session(self) -> None:
        block = self.discover.split("跑完就重读会话", 1)[1]
        block = block.split("}, [sessionId, enrichState]);", 1)[0]
        self.assertIn("void loadSessionPage(false);", block)
        self.assertIn("void refreshSession(sessionId);", block)


# --------------------------------------------------------------------------- #
# 3. 下载与补齐（Stage-3）
# --------------------------------------------------------------------------- #


class AcquireCnkiTests(Wave37BBase):
    def test_the_batch_button_appears_only_with_candidates_or_a_run(self) -> None:
        self.assertIn("const cnkiCandidates = useMemo(", self.acquire)
        self.assertIn("isCnkiCandidateItem(item)", self.acquire)
        self.assertIn('cnkiCandidates.length > 0 || cnkiState !== "IDLE"', self.acquire)
        self.assertIn('t("知网批量下 PDF（CDP）")', self.acquire)

    def test_the_stage3_block_still_has_exactly_one_primary(self) -> None:
        actions = re.search(
            r'className="cmd-bar stage3-actions"(.*?)className="cmd-trigger',
            self.acquire, re.S)
        self.assertIsNotNone(actions)
        self.assertNotIn('className="btn primary"', actions.group(1),
                         "Single-Primary-CTA：这一块同一时刻只能有一个实心主按钮")
        self.assertIn('className={`btn${stagingPdfCount === 0 ? " primary" : ""}`}', self.acquire)

    def test_the_run_is_polled_and_paused_loudly(self) -> None:
        self.assertIn("api.getStage3CnkiStatus()", self.acquire)
        self.assertIn("api.resumeStage3Cnki()", self.acquire)
        self.assertIn("api.stopStage3Cnki()", self.acquire)
        self.assertIn('cnkiState === "PAUSED_NEED_HUMAN"', self.acquire)
        self.assertIn('t("请在 Chrome 完成验证后点击继续")', self.acquire)
        self.assertIn("void loadStage3();", self.acquire, "跑完必须重读未完成清单")

    def test_caj_only_is_a_readable_badge(self) -> None:
        self.assertIn('CAJ_ONLY: "仅 CAJ（需人工）"', self.acquire)
        self.assertIn('className="badge warn caj-only"', self.acquire)
        self.assertIn('t("仅 CAJ（需人工）")', self.acquire)

    def test_wave35b_contracts_still_hold(self) -> None:
        for token in ("function IdentifierCell(", "only_queueable: true,",
                      't("待下载队列（{n} 条）", { n: queue.length })'):
            with self.subTest(token=token):
                self.assertIn(token, self.acquire)


# --------------------------------------------------------------------------- #
# 4. 设置页
# --------------------------------------------------------------------------- #


class SettingsTests(Wave37BBase):
    def test_both_delay_inputs_exist(self) -> None:
        self.assertIn('t("知网 CDP 防风控间隔（秒）")', self.settings)
        self.assertIn('set("cnki_delay_min", Number(event.target.value))', self.settings)
        self.assertIn('set("cnki_delay_max", Number(event.target.value))', self.settings)

    def test_out_of_range_values_are_flagged_before_saving(self) -> None:
        self.assertIn("const cnkiDelayInvalid = !(", self.settings)
        self.assertIn("cnkiDelayMin >= 2 && cnkiDelayMin <= 60", self.settings)
        self.assertIn("cnkiDelayMax >= cnkiDelayMin", self.settings)
        self.assertIn('t("间隔必须在 2–60 秒之间，且最大值不小于最小值")', self.settings)


# --------------------------------------------------------------------------- #
# 5. i18n、样式与卫生
# --------------------------------------------------------------------------- #


class I18nAndStyleTests(unittest.TestCase):
    def test_every_cjk_key_has_an_english_entry_and_no_duplicates(self) -> None:
        cjk = re.compile(r"[\u4e00-\u9fff]")
        pattern = re.compile(r"""\bt\(\s*"((?:[^"\\]|\\.)*)"\s*[,)]""")
        used: set[str] = set()
        for base, dirs, names in os.walk(UI):
            dirs[:] = [item for item in dirs if item != "node_modules"]
            for name in names:
                if not name.endswith((".tsx", ".ts")) or name == "en.ts":
                    continue
                for match in pattern.finditer(_read(Path(base) / name)):
                    if cjk.search(match.group(1)):
                        used.add(match.group(1))
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:',
                          _read(UI / "i18n" / "en.ts"), re.MULTILINE)
        missing = sorted(key for key in used if key not in set(keys))
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        self.assertEqual(missing, [], "新增中文文案必须同步进 en.ts")
        self.assertEqual(duplicates, [], "en.ts 里不许出现重复键")

    def test_the_new_keys_are_present_exactly_once(self) -> None:
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:',
                          _read(UI / "i18n" / "en.ts"), re.MULTILINE)
        for key in ("知网批量下 PDF（CDP）", "补查知网元数据", "仅 CAJ（需人工）",
                    "需要人工处理：{reason}", "切回 Chrome",
                    "知网 CDP 防风控间隔（秒）", "读取当前知网页"):
            with self.subTest(key=key):
                self.assertEqual(keys.count(key), 1)

    def test_every_stylesheet_stays_under_its_ceiling(self) -> None:
        for path in sorted(STYLES.glob("*.css")):
            lines = len(_read(path).splitlines())
            ceiling = 500 if path.name == "fluent.css" else 700
            self.assertLess(lines, ceiling, "%s 有 %d 行" % (path.name, lines))

    def test_the_four_crowded_sheets_were_not_touched(self) -> None:
        for name, ceiling in (("fluent.css", 500), ("library.css", 696),
                              ("workspace.css", 686), ("pipeline.css", 679)):
            with self.subTest(name=name):
                self.assertLess(len(_read(STYLES / name).splitlines()), ceiling)

    def test_the_new_styles_live_in_discover_css_with_both_motion_branches(self) -> None:
        css = _read(STYLES / "discover.css")
        for selector in (".cnki-bar", ".cnki-panel", ".cnki-progress", ".cnki-pause",
                         ".badge.caj-only"):
            with self.subTest(selector=selector):
                self.assertIn(selector, css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        self.assertIn(':root[data-motion="reduced"]', css)

    def test_no_personal_paths_or_secrets_leaked_into_the_front_end(self) -> None:
        drive = re.compile(r"[A-Za-z]:\\\\")
        secret = re.compile(
            r"""(?ix)
            (?: \b (?: api[_-]?key | secret | token | password ) \b \s* [:=] \s*
                ["'] [A-Za-z0-9_\-]{12,} ["'] )
            | (?: \bsk- [A-Za-z0-9_\-]{16,} )
            | (?: \bbearer \s+ [A-Za-z0-9_\-.]{16,} )
            """)
        for base, dirs, names in os.walk(UI):
            dirs[:] = [item for item in dirs if item != "node_modules"]
            for name in names:
                if not name.endswith((".tsx", ".ts", ".css")):
                    continue
                body = _read(Path(base) / name)
                self.assertIsNone(secret.search(body), "%s 里有疑似密钥" % name)
                if name == "en.ts":
                    continue
                self.assertIsNone(drive.search(body), "%s 里有盘符绝对路径" % name)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
