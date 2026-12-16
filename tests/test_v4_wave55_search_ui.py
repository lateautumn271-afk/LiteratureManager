"""V4.5 Wave 55：前端 UI — 一框式文献全景检索 / 条件弹层 / AI 协作流 / 全景概览条。

全部断言只读源码文本（不起服务、不联网、不打包；不 import 后端、不写个人路径）：

1. **双模切换与入口壳红线**：顶部 `.seg-control`（文献检索 | 引文与文件解析）、默认
   `parse`、检索会话自动切到 `search`、原解析输入面板（摘要行 + 展开态）原样保留；
   `DiscoverPage.tsx ≤ 1,250` 行。
2. **检索面板与协作流**：`DiscoverSearchPanel.tsx ≤ 550` 行（含折叠态
   `DiscoverSearchSummary`）、条件弹层 2 列微网格与「重置默认」、`.search-ai-box`
   侧栏 Agent / Chrome :9333 网页 AI / 自定义站点 / 粘贴导入 / 实时状态条三态。
3. **全景概览条**：`SearchPanoramaBar.tsx ≤ 250` 行、仅 `search_meta` 时渲染、
   立场/质量芯片联动、快速模式开放源命中概览。
4. **结果表与软过滤捞回**：`ResultRow` 标题微标（立场 2 字 / 类 IF / 被引 / 已撤稿 /
   已筛除）与展开「检索评估与摘要」；`useDiscoverSession` 透传 `stance` /
   `quality_filter`、`adoptSearchSession`、软过滤默认排除。
5. **帮助页与国际化**：`HelpPage` 新增「文献全景检索」章节；`en.ts` 0 缺 0 重。
6. **CSS 三步走与减弱动效**：`search.css ≤ 350` 行、全部 CSS `< 700`、`fluent.css < 500`；
   `app.css` 中 `downloaders → search → fluent`、`EXPECTED_CASCADE` 同步；
   `search.css` 每条动效同时具备 `prefers-reduced-motion` 与 `data-motion="reduced"` 分支。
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

UI = REPO / "ui" / "src"
PAGES = UI / "pages"
DISCOVER = PAGES / "discover"
STYLES = UI / "styles"
EN = UI / "i18n" / "en.ts"

CSS_CEILING = 700
FLUENT_CEILING = 500
MODULE_CEILING = 800
SEARCH_CSS_CEILING = 350
DISCOVER_ENTRY_CEILING = 1250
PANEL_CEILING = 550
PANORAMA_CEILING = 250
HOOK_CEILING = 450


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _lines(path: Path) -> int:
    return len(_read(path).splitlines())


def _block_after(text: str, head: str, tail: str) -> str:
    assert head in text, head
    body = text.split(head, 1)[1]
    assert tail in body, tail
    return body.split(tail, 1)[0]


def _rule(css: str, selector: str) -> str:
    marker = selector + " {"
    assert marker in css, marker
    start = css.index(marker) + len(marker)
    end = css.index("}", start)
    return css[start:end]


class DualModeEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.page = _read(PAGES / "DiscoverPage.tsx")
        cls.agg = read_page_source(PAGES / "DiscoverPage.tsx")

    def test_mode_switch_defaults_to_parse_and_keeps_original_panels(self) -> None:
        page = self.page
        self.assertIn('const [inputMode, setInputMode] = useState<"search" | "parse">("parse");',
                      page)
        self.assertIn('role="tablist" aria-label={t("检索或解析")}', page)
        self.assertIn('t("文献检索")', page)
        self.assertIn('t("引文与文件解析")', page)
        self.assertIn("aria-selected={inputMode === \"search\"}", page)
        self.assertIn("aria-selected={inputMode === \"parse\"}", page)
        # 原有输入面板两个形态都还在，切回解析时 100% 原样渲染。
        self.assertIn("<DiscoverInputSummary {...inputPanelProps} />", page)
        self.assertIn("<DiscoverInputExpanded {...inputPanelProps} />", page)
        self.assertIn("<DiscoverSearchPanel", page)
        self.assertIn("controller={searchApi}", page)
        self.assertIn("collapsed={inputCollapsed && Boolean(result) && isSearchSession}", page)
        self.assertIn("onExpand={() => setInputCollapsed(false)}", page)

    def test_search_sessions_auto_switch_to_the_search_tab(self) -> None:
        page = self.page
        self.assertIn('const isSearchSession = searchKind === "search" || searchKind === "search_ai";',
                      page)
        self.assertIn('if (isSearchSession) setInputMode("search");', page)
        self.assertIn("sessionApi.session?.input_kind", page)

    def test_search_controller_is_wired_to_the_session_adoption(self) -> None:
        page = self.page
        block = _block_after(page, "const searchApi = useDiscoverSearch({", "});")
        self.assertIn("onAdoptSession: sessionApi.adoptSearchSession", block)
        self.assertIn("onSendToTerminal", block)
        # 全景概览条渲染在结果工具条之后、裁决条之前。
        bar = page.index("<SearchPanoramaBar")
        self.assertGreater(bar, page.index('className="cmd-bar result-bar"'))
        self.assertLess(bar, page.index("adjudicate-bar"))
        self.assertIn("meta={result.search_meta}", page)
        self.assertIn("stance={sessionApi.stance}", page)
        self.assertIn("qualityFilter={sessionApi.qualityFilter}", page)
        self.assertIn("searchApi.openCnkiSearch(", page)

    def test_entry_shell_stays_under_the_line_ceiling_and_single_header(self) -> None:
        self.assertLessEqual(_lines(PAGES / "DiscoverPage.tsx"), DISCOVER_ENTRY_CEILING)
        for path in sorted(PAGES.glob("*.tsx")):
            with self.subTest(page=path.name):
                self.assertNotIn("<h1", _read(path), "%s 违反 Single-Header Law" % path.name)
        source = _read(DISCOVER / "DiscoverSearchPanel.tsx")
        self.assertNotIn("<h1", source)


class SearchPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.panel = _read(DISCOVER / "DiscoverSearchPanel.tsx")
        cls.cond = _read(DISCOVER / "SearchConditionsPopover.tsx")
        cls.ai = _read(DISCOVER / "SearchAiCollabBox.tsx")
        cls.agg = _read(DISCOVER / "DiscoverSearchPanel.tsx") + _read(
            DISCOVER / "SearchConditionsPopover.tsx") + _read(DISCOVER / "SearchAiCollabBox.tsx")

    def test_panel_size_and_exported_states(self) -> None:
        self.assertLessEqual(_lines(DISCOVER / "DiscoverSearchPanel.tsx"), PANEL_CEILING)
        self.assertIn("export function DiscoverSearchSummary(", self.panel)
        self.assertIn("export function DiscoverSearchPanel(", self.panel)
        self.assertIn("if (collapsed && onExpand)", self.panel)
        self.assertIn("t(\"展开检索\")", self.panel)
        self.assertIn("t(\"已检索：{q}\"", self.panel)

    def test_main_search_row_has_box_engine_toggle_and_condition_trigger(self) -> None:
        body = self.panel
        self.assertIn('className="search-main-row"', body)
        self.assertIn('className="search-box"', body)
        self.assertIn("t(\"输入研究问题或中英文关键词，回车开始检索…\")", body)
        self.assertIn('className="search-box-clear"', body)
        self.assertIn("t(\"清空关键词\")", body)
        self.assertIn("t(\"检索历史\")", body)
        self.assertIn('className="seg-control search-engine-seg"', body)
        self.assertIn("t(\"快速检索\")", body)
        self.assertIn("t(\"AI 全景\")", body)
        self.assertIn("<ConditionsPopover", body)
        self.assertIn("t(\"开始检索\")", body)
        self.assertIn("t(\"检索中…\")", body)
        self.assertIn("t(\"开始 AI 全景检索\")", body)
        self.assertIn("void c.sendToWebAi();", body)
        self.assertIn("search-spinner", body)
        self.assertIn("c.conditionsActive", body)
        self.assertIn("summarizeConditions(c.form, c.engineMode, t)", body)
        self.assertIn("if (event.key === \"Enter\" && !event.nativeEvent.isComposing)", body)

    def test_conditions_popover_is_a_single_two_column_grid(self) -> None:
        body = self.cond
        self.assertIn("<PopoverMenu", body)
        self.assertIn('className="cmd-trigger"', body)
        self.assertIn('active={c.conditionsActive}', body)
        self.assertIn("width={320}", body)
        self.assertIn('panelClassName="search-cond-panel"', body)
        self.assertIn('className="search-cond-grid"', body)
        for needle in (
            "YEAR_PRESET_OPTIONS", "c.form.yearFrom", "c.form.yearTo",
            "LANGUAGE_OPTIONS", "QUALITY_OPTIONS", "WORK_TYPE_OPTIONS",
            "AI_TARGET_OPTIONS", "QUICK_TARGET_OPTIONS",
            "c.form.author", "c.form.journal", "t(\"起始年\")", "t(\"结束年\")",
            "t(\"重置默认\")", "c.resetConditions",
        ):
            self.assertIn(needle, body)
        self.assertNotIn("<h1", body)

    def test_ai_collab_box_covers_local_agent_web_ai_and_fallbacks(self) -> None:
        body = self.ai
        self.assertIn('className="search-ai-box"', body)
        for needle in (
            "t(\"侧栏 Agent 检索\")", "c.sendToLocalAgent()",
            "t(\"网页 AI 站点\")", "c.presets.map", "c.customSites",
            "t(\"自定义站点\")", "t(\"新增站点\")", "t(\"设为默认\")",
            "t(\"删除站点\")", "c.addCustomSite(", "c.removeCustomSite(",
            "c.setDefaultSite(", "t(\"自动发送\")", "c.setAutoSend(",
            "t(\"发送到网页 AI\")", "c.sendToWebAi()",
            "t(\"读取当前 AI 页\")", "c.captureWebAi()",
            "t(\"复制提示词\")", "c.copyPrompt()",
            "t(\"粘贴回答导入\")", "search-ai-textarea",
            "t(\"验真并导入\")", "c.importPastedAi(pasteText)",
            "t(\"在 Chrome 打开知网\")", "c.openCnkiSearch()",
            "t(\"停止等待\")", "c.cancelWebAi()",
            "t(\"请在 Chrome 完成登录或人机验证后重试，程序不会绕过验证码\")",
            "t(\"重新读取当前页\")", "t(\"关闭提示\")", "c.dismissAiStatus()",
            "t(\"已导入 {n} 条候选文献并加载结果\"",
            "need_human", "captcha_required", "imported", "search-ai-status",
        ):
            self.assertIn(needle, body)
        # 粘贴回答导入默认折叠（textarea 由 pasteOpen 控制）。
        self.assertIn("const [pasteOpen, setPasteOpen] = useState(false);", body)

    def test_new_surfaces_never_play_sound_on_hover_or_typing(self) -> None:
        for name in ("DiscoverSearchPanel.tsx", "SearchConditionsPopover.tsx",
                     "SearchAiCollabBox.tsx", "SearchPanoramaBar.tsx", "ResultRow.tsx"):
            body = _read(DISCOVER / name)
            with self.subTest(module=name):
                self.assertNotRegex(body, r"onMouseEnter[^\n]*playSound")
                self.assertNotRegex(body, r"onKeyDown[^\n]*playSound")


class PanoramaBarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bar = _read(DISCOVER / "SearchPanoramaBar.tsx")
        cls.css = _read(STYLES / "search.css")

    def test_bar_size_and_meta_only_rendering(self) -> None:
        self.assertLessEqual(_lines(DISCOVER / "SearchPanoramaBar.tsx"), PANORAMA_CEILING)
        self.assertIn("export default function SearchPanoramaBar(", self.bar)
        self.assertIn("if (!meta) return null;", self.bar)
        self.assertIn("interface SearchPanoramaBarProps", self.bar)

    def test_header_counts_cnki_actions_and_collapse(self) -> None:
        body = self.bar
        self.assertIn('className="cmd-bar search-panorama-head"', body)
        self.assertIn("setOpen((value) => !value);", body)
        self.assertIn("t(\"AI 研究全景\")", body)
        self.assertIn("t(\"多源检索概览\")", body)
        self.assertIn("t(\"已通过 {passed} · 已筛除低质 {filtered}\"", body)
        self.assertIn("t(\"已验真 {v} · 待验真 {u}\"", body)
        self.assertIn("t(\"在 Chrome 打开知网\")", body)
        self.assertIn("t(\"复制知网检索式\")", body)
        self.assertIn("t(\"收起全景概览\")", body)
        self.assertIn("t(\"展开全景概览\")", body)

    def test_chips_link_stance_and_quality_filters(self) -> None:
        body = self.bar
        self.assertIn('className="search-chip-row"', body)
        self.assertIn("STANCE_ORDER.map", body)
        self.assertIn("if (count <= 0) return null;", body)
        self.assertIn("STANCE_CHIP", body)
        self.assertIn("setStance(active ? \"\" : key)", body)
        self.assertIn("setStance(\"\")", body)
        self.assertIn("t(\"全部\")", body)
        self.assertIn("t(\"全部质量\")", body)
        self.assertIn("t(\"仅看已通过\")", body)
        self.assertIn("t(\"仅看已筛除低质 ({n})\"", body)
        self.assertIn('setQualityFilter("passed")', body)
        self.assertIn('setQualityFilter("filtered")', body)

    def test_quick_mode_shows_muted_open_source_overview(self) -> None:
        body = self.bar
        self.assertIn('className="search-source-row"', body)
        self.assertIn("SOURCE_LABELS", body)
        self.assertIn("OpenAlex", body)
        self.assertIn("rate_limited", body)
        self.assertIn("timeout", body)
        self.assertIn("is-muted", body)
        self.assertIn("!isAi && sourceItems.length", body)

    def test_panorama_css_geometry(self) -> None:
        head = _rule(self.css, ".search-panorama-head")
        self.assertIn("min-height: 34px;", head)
        summary = _rule(self.css, ".search-panorama-summary")
        self.assertIn("font-size: 12.5px;", summary)
        self.assertIn("line-height: 1.55;", summary)
        self.assertIn("max-height: 96px;", summary)
        self.assertIn("overflow-y: auto;", summary)
        self.assertIn(".search-chip-row", self.css)
        self.assertIn(".search-source-row", self.css)


class HookAndApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.hook = _read(DISCOVER / "useDiscoverSearch.ts")
        cls.web = _read(DISCOVER / "useDiscoverSearchWebAi.ts")
        cls.model = _read(DISCOVER / "searchModel.ts")
        cls.combined = cls.hook + cls.web + cls.model
        cls.api = _read(UI / "api.ts")

    def test_hook_line_ceilings(self) -> None:
        self.assertLessEqual(_lines(DISCOVER / "useDiscoverSearch.ts"), HOOK_CEILING)
        self.assertLessEqual(_lines(DISCOVER / "useDiscoverSearchWebAi.ts"), MODULE_CEILING)
        self.assertLessEqual(_lines(DISCOVER / "searchModel.ts"), MODULE_CEILING)
        self.assertIn("export type DiscoverSearchController = ReturnType<typeof useDiscoverSearch>;",
                      self.hook)

    def test_controller_exposes_the_required_operations(self) -> None:
        for name in (
            "form", "updateForm", "resetConditions", "engineMode", "setEngineMode",
            "conditionsActive", "buildParams", "quickBusy", "quickPhase", "runQuickSearch",
            "sendToLocalAgent", "sendToWebAi", "captureWebAi", "cancelWebAi",
            "dismissAiStatus", "copyPrompt", "importPastedAi", "openCnkiSearch",
            "history", "applyHistory", "presets", "customSites", "siteId", "setSiteId",
            "defaultSiteId", "autoSend", "setAutoSend", "addCustomSite",
            "removeCustomSite", "setDefaultSite", "aiStatus", "aiDetail",
            "aiImportedCount", "aiBusy", "error", "notice",
        ):
            with self.subTest(field=name):
                self.assertIn(name, self.combined)
        # 主文件通过 `...webAi` 组合并对外透传全部字段。
        self.assertIn("...webAi,", self.hook)

    def test_all_thirteen_wave54_endpoints_are_called(self) -> None:
        for method in (
            "discoverSearchQuick", "discoverSearchQuickTask", "discoverSearchPrompt",
            "discoverSearchBriefStatus", "discoverSearchImportAi",
            "discoverSearchWebAiSend", "discoverSearchWebAiCapture",
            "discoverSearchWebAiStatus", "discoverSearchWebAiCancel",
            "discoverSearchPresets", "discoverSearchSavePresets",
            "discoverSearchHistory", "discoverSearchOpenCnki",
        ):
            with self.subTest(api=method):
                self.assertIn("api." + method + "(", self.combined)
                self.assertIn(method + ":", self.api)

    def test_quick_search_polls_task_and_cleanup_is_wired(self) -> None:
        body = self.combined
        self.assertIn("async: true", self.hook)
        self.assertIn("window.setTimeout", self.hook)
        self.assertIn("window.clearTimeout", self.hook)
        self.assertIn("aliveRef.current = false;", self.hook)
        self.assertIn("stopQuick()", self.hook)
        self.assertIn("stop(briefTimerRef);", self.web)
        self.assertIn("stop(webTimerRef);", self.web)
        self.assertIn("window.clearTimeout", self.web)
        # 侧栏 Agent 简报轮询：for_local_agent + submitted_session_id 自动接管。
        self.assertIn("for_local_agent: true", self.web)
        self.assertIn("status.submitted_session_id", self.web)
        # 网页 AI：自动发送 + watch 轮询 + capture import。
        self.assertIn("auto_send: autoSend, watch: true", self.web)
        self.assertIn("import: true", self.web)
        self.assertIn("discoverSearchSavePresets", self.web)
        self.assertIn("default_id: nextDefault", self.web)
        # 完成时播 done；错误播 warn；点击切换播 tap。
        self.assertIn('playSound("done")', self.web)
        self.assertIn('playSound("warn")', self.web)
        self.assertIn('playSound("tap")', self.hook)

    def test_model_defaults_targets_and_condition_summary(self) -> None:
        body = self.model
        self.assertIn("QUICK_TARGET_OPTIONS = [20, 40, 80, 120] as const;", body)
        self.assertIn("AI_TARGET_OPTIONS = [15, 30, 50] as const;", body)
        self.assertIn("export function defaultSearchForm()", body)
        self.assertIn("export function buildSearchParams(", body)
        self.assertIn("export function summarizeConditions(", body)
        self.assertIn("export const FALLBACK_SITES", body)
        for needle in ("deepseek", "kimi", "chatgpt", "claude", "gemini", "perplexity", "metaso"):
            self.assertIn(needle, body)
        for label in ("奠基", "综述", "正方", "反方", "前沿", "近期突破"):
            self.assertIn(label, body)
        self.assertIn("quality_tier: form.qualityTier", body)
        self.assertIn("target_count: form.targetCount", body)

    def test_api_rows_endpoint_carries_stance_and_quality_filter(self) -> None:
        start = self.api.index("discoverSessionRows: (sessionId: string")
        block = self.api[start:self.api.index("patchSessionRow:", start)]
        self.assertIn('"stance", "quality_filter"', block)
        self.assertIn('"stance", "quality_filter"', self.api)


class ResultRowAndSessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.row = _read(DISCOVER / "ResultRow.tsx")
        cls.session = _read(DISCOVER / "useDiscoverSession.ts")
        cls.constants = _read(DISCOVER / "constants.ts")
        cls.css = _read(STYLES / "search.css")

    def test_title_cell_has_ellipsis_main_and_micro_badges(self) -> None:
        body = self.row
        self.assertIn("const ResultRow = memo(function ResultRow({", body)
        self.assertIn('className="title-cell"', body)
        self.assertIn('className="title-main"', body)
        self.assertIn('className="search-micro"', body)
        self.assertIn("record.search_info", body)
        self.assertIn("STANCE_SHORT[stanceKey]", body)
        self.assertIn("stance-badge", body)
        self.assertIn('t("类IF {v}"', body)
        self.assertIn('t("被引 {n}"', body)
        self.assertIn("quality-tag", body)
        self.assertIn("retracted-tag", body)
        self.assertIn('t("已撤稿")', body)
        self.assertIn("filtered-tag", body)
        self.assertIn('t("已筛除")', body)
        self.assertIn("quality_filter_reason", body)

    def test_expanded_row_shows_search_assessment_but_keeps_old_blocks(self) -> None:
        body = self.row
        self.assertIn('className="search-info-block"', body)
        self.assertIn('t("检索评估与摘要")', body)
        self.assertIn("info.ai_reason", body)
        self.assertIn("info.abstract_snippet", body)
        self.assertIn('t("软过滤原因：{reason}（可勾选复选框捞回入队）"', body)
        self.assertIn("search-info-caps", body)
        self.assertIn("search-cap", body)
        # 原有 DOI 核对 / 人工确认 / 候选取用区零破坏。
        for needle in (
            't("原始引文")', 't("中文题录扩展")', 't("联网拉取书目")',
            't("复制 DOI")', 't("标记为已核实并勾选")', 't("收起")',
        ):
            self.assertIn(needle, body)

    def test_title_cell_css_geometry(self) -> None:
        cell = _rule(self.css, ".table td.c-title .title-cell")
        self.assertIn("display: flex;", cell)
        self.assertIn("align-items: center;", cell)
        self.assertIn("gap: 6px;", cell)
        self.assertIn("min-width: 0;", cell)
        main = _rule(self.css, ".title-main")
        self.assertIn("flex: 1 1 auto;", main)
        self.assertIn("overflow: hidden;", main)
        self.assertIn("text-overflow: ellipsis;", main)
        self.assertIn("white-space: nowrap;", main)
        micro = _rule(self.css, ".search-micro")
        self.assertIn("flex-shrink: 0;", micro)
        quality = _rule(self.css, ".quality-tag")
        self.assertIn("font-size: 11px;", quality)
        self.assertIn("font-variant-numeric: tabular-nums;", quality)
        info = _rule(self.css, ".search-info-block")
        self.assertIn("max-height: 150px;", info)
        self.assertIn("overflow-y: auto;", info)

    def test_session_passes_filters_and_auto_excludes_soft_filtered_rows(self) -> None:
        body = self.session
        self.assertIn("const [stance, setStance] = useState(\"\");", body)
        self.assertIn("const [qualityFilter, setQualityFilter] = useState(\"\");", body)
        self.assertIn("if (stance) base.stance = stance;", body)
        self.assertIn("if (qualityFilter) base.quality_filter = qualityFilter;", body)
        self.assertIn("stance, qualityFilter, t]);", body)
        self.assertIn("row.search_info?.quality_filtered === true", body)
        self.assertIn("isQueueableRecord(row)", body)
        self.assertIn("setExcludedRowIds", body)
        self.assertIn("softExcludedRef", body)
        # 检索结果会话接管 → 默认全选口径 + 折叠输入卡 + 刷新统计。
        block = _block_after(body, "const adoptSearchSession = useCallback(async (", "}, [payloadOfSession, refreshSession, t]);")
        for needle in (
            "setSessionId(nextSessionId);", "setAllConfirmedSelected(true);",
            "setExcludedRowIds(new Set());", "setIncludedRowIds(new Set());",
            "setInputCollapsed(true);", "setRunTone(\"ok\");",
            "setResult(payloadOfSession(effective));", "setServerCounts(effective.counts);",
            "setServerTierCounts(effective.tier_counts);",
        ):
            self.assertIn(needle, block)
        self.assertIn('t("已加载检索结果：{n} 条"', block)
        self.assertIn("search_meta: summary.search_meta ?? null,", body)
        self.assertIn("setStance,", body)
        self.assertIn("setQualityFilter,", body)
        self.assertIn("adoptSearchSession,", body)

    def test_queue_record_strips_search_info(self) -> None:
        self.assertIn("search_info: _searchInfo", self.constants)
        self.assertIn("adjudication_verdict: _verdict", self.constants)


class HelpAndI18nTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.help = _read(PAGES / "HelpPage.tsx")
        cls.en = _read(EN)

    def test_help_page_has_the_search_guide_section(self) -> None:
        body = self.help
        self.assertIn('id: "search-guide", title: "文献全景检索"', body)
        self.assertIn('id="search-guide"', body)
        self.assertIn("{groups[9].label}", body)
        for needle in (
            "litman_get_search_brief", "litman_search_academic", "litman_submit_search_result",
            "Chrome :9333", "软过滤", "质量三档", "自定义站点",
            "绝不绕过验证码", "OpenAlex", "PubScholar", "粘贴回答导入",
        ):
            self.assertIn(needle, body)

    def test_i18n_dictionary_has_zero_missing_and_zero_duplicates(self) -> None:
        cjk = re.compile(r"[\u4e00-\u9fff]")
        used = set()
        for base, dirs, names in os.walk(UI):
            dirs[:] = [d for d in dirs if d != "node_modules"]
            for name in names:
                if not name.endswith((".tsx", ".ts")) or name == "en.ts":
                    continue
                path = Path(base) / name
                for match in re.finditer(r"""\bt\(\s*"((?:[^"\\]|\\.)*)"\s*[,)]""",
                                         path.read_text(encoding="utf-8")):
                    if cjk.search(match.group(1)):
                        used.add(match.group(1))
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', self.en, re.MULTILINE)
        missing = sorted(key for key in used if key not in set(keys))
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        self.assertEqual(missing, [])
        self.assertEqual(duplicates, [])
        for key in (
            "文献全景检索", "文献检索", "引文与文件解析",
            "输入研究问题或中英文关键词，回车开始检索…", "开始 AI 全景检索",
            "已通过 {passed} · 已筛除低质 {filtered}", "仅看已筛除低质 ({n})",
            "AI 研究全景", "多源检索概览", "检索评估与摘要",
            "软过滤原因：{reason}（可勾选复选框捞回入队）",
            "请在 Chrome 完成登录或人机验证后重试，程序不会绕过验证码",
            "类IF {v}", "被引 {n}", "奠基", "综述", "正方", "反方", "前沿", "近期突破",
            "侧栏 Agent 检索", "发送到网页 AI", "读取当前 AI 页", "验真并导入",
        ):
            with self.subTest(key=key):
                self.assertEqual(keys.count(key), 1, key)


class CssAndGovernanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.css = _read(STYLES / "search.css")
        cls.app = _read(STYLES / "app.css")

    def test_stylesheet_cascade_and_ceilings(self) -> None:
        self.assertTrue((STYLES / "search.css").is_file())
        self.assertLessEqual(_lines(STYLES / "search.css"), SEARCH_CSS_CEILING)
        self.assertGreater(_lines(STYLES / "search.css"), 40)
        for path in sorted(STYLES.glob("*.css")):
            with self.subTest(sheet=path.name):
                self.assertLess(_lines(path), CSS_CEILING, "%s 超过 700 行" % path.name)
        self.assertLess(_lines(STYLES / "fluent.css"), FLUENT_CEILING)
        imports = re.findall(r'@import\s+"\./([^"]+)\.css";', self.app)
        self.assertEqual(imports[-1], "fluent")
        self.assertEqual(imports[-2], "search")
        self.assertEqual(imports[-3], "downloaders")
        self.assertNotIn("{", re.sub(r"/\*.*?\*/", "", self.app, flags=re.S))
        wave13 = _read(REPO / "tests" / "test_v3_wave13.py")
        block = wave13[wave13.index("EXPECTED_CASCADE = ["):wave13.index("def _strip_comments")]
        names = re.findall(r'"([a-z]+)"', block)
        self.assertIn("search", names)
        self.assertLess(names.index("downloaders"), names.index("search"))
        self.assertLess(names.index("search"), names.index("fluent"))

    def test_discover_submodules_under_line_ceiling(self) -> None:
        for path in sorted(DISCOVER.iterdir()):
            if path.suffix not in (".ts", ".tsx"):
                continue
            with self.subTest(module=path.name):
                self.assertLessEqual(_lines(path), MODULE_CEILING,
                                     "%s 超过 800 行" % path.name)

    def test_search_css_geometry_contracts(self) -> None:
        box = _rule(self.css, ".search-box")
        self.assertIn("flex: 1 1 280px;", box)
        self.assertIn("min-width: 180px;", box)
        self.assertIn("height: 34px;", box)
        focus = _rule(self.css, ".search-box:focus-within")
        self.assertIn("border-color: var(--lm-accent);", focus)
        row = _rule(self.css, ".search-main-row")
        self.assertIn("display: flex;", row)
        self.assertIn("gap: 8px;", row)
        self.assertIn("flex-wrap: wrap;", row)
        self.assertIn("row-gap: 8px;", row)
        grid = _rule(self.css, ".search-cond-grid")
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", grid)
        self.assertIn("gap: 10px;", grid)
        self.assertIn("padding: 10px 12px;", grid)
        summary = _rule(self.css, ".search-cond-summary")
        self.assertIn("font-size: 12px;", summary)
        self.assertIn("var(--lm-fg-muted)", summary)

    def test_motion_has_both_reduced_branches(self) -> None:
        css = self.css
        self.assertIn("transition:", css)
        self.assertIn("animation:", css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        self.assertIn(':root[data-motion="reduced"]', css)
        media = _block_after(css, "@media (prefers-reduced-motion: reduce) {", "\n}\n")
        self.assertIn("transition: none;", media)
        self.assertIn("animation: none;", media)
        root = css.split(':root[data-motion="reduced"]', 1)[1]
        self.assertIn("transition: none;", root)
        self.assertIn("animation: none;", root)
        # 所有写了 transition / animation 的类都要出现在两条减弱分支里。
        for selector in (".search-box", ".search-chip", ".search-panorama-toggle svg"):
            self.assertIn(selector + " {", css)
        for selector in (".search-box", ".search-chip", ".search-panorama-toggle svg"):
            self.assertIn(selector, media)
            self.assertIn(selector, root)
        self.assertIn(".search-spinner", media)
        self.assertIn(".search-spinner", root)

    def test_colors_use_tokens_not_hardcoded_pure_colors(self) -> None:
        for number, line in enumerate(self.css.splitlines(), start=1):
            stripped = line.strip()
            if not stripped.startswith(("color:", "background:", "border-color:")):
                continue
            with self.subTest(line=number):
                self.assertTrue(
                    "var(--lm-" in stripped or "color-mix(" in stripped
                    or "transparent" in stripped or "currentColor" in stripped,
                    stripped,
                )
        self.assertNotRegex(self.css, r"#[0-9a-fA-F]{3,8}\b")

    def test_no_personal_path_or_credential_in_new_files(self) -> None:
        drive = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
        secret = re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*[\"'][^\"']{6,}")
        files = [
            DISCOVER / "DiscoverSearchPanel.tsx", DISCOVER / "SearchConditionsPopover.tsx",
            DISCOVER / "SearchAiCollabBox.tsx", DISCOVER / "SearchPanoramaBar.tsx",
            DISCOVER / "useDiscoverSearch.ts", DISCOVER / "useDiscoverSearchWebAi.ts",
            DISCOVER / "searchModel.ts", STYLES / "search.css",
        ]
        for path in files:
            text = _read(path)
            with self.subTest(file=path.name):
                self.assertIsNone(drive.search(text), "%s 里有盘符路径" % path.name)
                self.assertIsNone(secret.search(text), "%s 里有疑似凭据" % path.name)
        own = _read(Path(__file__).resolve())
        self.assertNotIn("import " + "lit" + "man", own)
        self.assertNotIn("from " + "lit" + "man", own)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
