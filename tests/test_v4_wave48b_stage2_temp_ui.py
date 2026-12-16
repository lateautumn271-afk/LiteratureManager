"""V4.4 Wave 48B：Stage-2 临时缓存说明、一键清理按钮与 OpenAlex 预取进度（前端）。

这一波**只动 `ui/`**：`src/` 一个字没改、不升版本号、不读版本库历史、不提交。
Wave 48A 已经把后端三件事落地（`GET /api/pipeline/temp/status`、
`POST /api/pipeline/temp/clean`、以及 `stage="PREFETCH"` 的实时预取进度帧），
这里守的是界面有没有真的把它们接上，并且**没有**踩红线。

验收分四组：

1. **类型与 API**：`types/acquire.ts` 导出两个 payload，`api.ts` 里两个可调用对象
   逐条钉在文档写明的路由与方法上。
2. **`AcquirePage.tsx`**：`E_TEMP_BUDGET` 时拉一次用量、横幅/断点卡片说清"指的是
   便携目录 `temp/`、待核实文件与文献库不受影响"、一键清理按钮的可用性与两条反馈、
   以及预取阶段的进度呈现。
3. **i18n**：新增中文文案在 `en.ts` 里零缺零重。
4. **样式**：零新 CSS——所有表严格 `< 700` 行，被点名冻结的三张表一行没长。

全程离线：只读 `ui/src` 下的源码文本，不起服务、不联网、不打包。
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

# `types.ts` 现在只是 barrel；断言查的是「UI 从 ./types 导入的那个模块」，
# 所以读取时要把 re-export 内联（与 tsc 同形）。
from tests.types_source import read_types  # noqa: E402

UI = REPO / "ui" / "src"
PAGES = UI / "pages"
STYLES = UI / "styles"
TYPES_DIR = UI / "types"

CSS_CEILING = 700
#: 任务书点名「严禁新增行」的三张表，以及它们本波之前的行数上限。
FROZEN_SHEETS = (("library", 695), ("fluent", 500), ("pipeline", 678))

#: 这一波新增的中文文案（键就是中文原句，必须一字不差）。
NEW_COPY = (
    "temp/ 临时缓存已用 {used} / 配额 {quota} MiB",
    "正在读取 temp/ 临时缓存用量…",
    "清理临时缓存",
    "只清理 temp/ 临时下载缓存，绝不动待核实文件与文献库",
    "可点击清理临时缓存，或在「设置 → 下载加速」调大配额；待核实文件与文献库均不受影响",
    "已清理 {n} 个临时缓存文件，释放 {mb} MiB（待核实文件与文献库未动）",
    "当前没有可清理的空闲临时缓存",
    "清理临时缓存失败：{reason}",
    "正在预取 OpenAlex 元数据…",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_comments(text: str) -> str:
    """去掉 ``/* … */``：注释里的旧字面量是**证据**，不是违规。"""
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


class Wave48BBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.acquire = read_page_source(PAGES / "AcquirePage.tsx")
        cls.api = _read(UI / "api.ts")
        cls.en = _read(UI / "i18n" / "en.ts")
        cls.acquire_types = _read(TYPES_DIR / "acquire.ts")
        cls.types = read_types(UI / "types.ts")


# --------------------------------------------------------------------------- #
# 1. 类型与 API 封装
# --------------------------------------------------------------------------- #


class TypesAndApiTests(Wave48BBase):
    def test_both_payloads_are_exported_from_the_acquire_domain(self) -> None:
        for name in ("PipelineTempStatusPayload", "PipelineTempCleanPayload"):
            with self.subTest(name=name):
                self.assertIn("export interface %s {" % name, self.acquire_types)
                self.assertIn("export interface %s {" % name, self.types)

    def test_the_status_payload_carries_every_documented_field(self) -> None:
        block = self.types[self.types.index("export interface PipelineTempStatusPayload {"):
                            self.types.index("export interface PipelineTempCleanPayload {")]
        for field in ("ok: boolean", "usage_bytes: number", "quota_bytes: number",
                      "file_count: number", "active_count: number",
                      "review_hold_bytes: number", "review_hold_count: number",
                      "root: string"):
            with self.subTest(field=field):
                self.assertIn(field, block)

    def test_the_clean_payload_carries_every_documented_field(self) -> None:
        block = self.types[self.types.index("export interface PipelineTempCleanPayload {"):]
        for field in ("ok: boolean", "freed_bytes: number", "removed_count: number",
                      "usage_bytes: number", "quota_bytes: number",
                      "review_hold_bytes: number", "review_hold_count: number"):
            with self.subTest(field=field):
                self.assertIn(field, block)

    def test_the_snapshot_learned_the_live_stage_and_detail(self) -> None:
        # 预取进度只走 WebSocket 帧：快照类型里没有这两个键，界面就拿不到人话。
        self.assertIn("stage?: string;", self.types)
        self.assertIn("detail?: string | null;", self.types)

    def test_both_callables_hit_the_documented_routes(self) -> None:
        expected = {
            "pipelineTempStatus": '"GET", "/api/pipeline/temp/status"',
            "cleanPipelineTemp": '"POST", "/api/pipeline/temp/clean"',
        }
        for name, call in expected.items():
            with self.subTest(name=name):
                self.assertIn("%s: () =>" % name, self.api)
                self.assertIn(call, self.api)

    def test_the_api_imports_both_payload_types(self) -> None:
        head = self.api[:self.api.index("} from \"./types\";")]
        for name in ("PipelineTempStatusPayload", "PipelineTempCleanPayload"):
            with self.subTest(name=name):
                self.assertIn(name, head)


# --------------------------------------------------------------------------- #
# 2. AcquirePage：配额说明、一键清理、预取进度
# --------------------------------------------------------------------------- #


class AcquireTempBudgetTests(Wave48BBase):
    def test_the_pause_banner_keeps_its_wave38a_wording(self) -> None:
        # 旧契约字面量一个字不能改：详情与按钮是**补充**，不是替换。
        self.assertIn('snapshot.pause_reason === "E_TEMP_BUDGET"', self.acquire)
        self.assertIn('t("临时目录配额用尽：释放空间后可从断点继续")', self.acquire)

    def test_both_sources_of_the_temp_budget_pause_are_recognised(self) -> None:
        body = _strip_comments(self.acquire)
        self.assertIn('snapshot?.state === "PAUSED" && snapshot.pause_reason === "E_TEMP_BUDGET"',
                      body)
        self.assertIn('checkpoint?.reason === "E_TEMP_BUDGET"', body)
        self.assertIn("const tempBudgetPaused =", body)

    def test_the_usage_is_fetched_once_when_the_quota_runs_out(self) -> None:
        body = _strip_comments(self.acquire)
        self.assertIn("const [tempStatus, setTempStatus] = useState<PipelineTempStatusPayload | null>(null);",
                      body)
        self.assertIn("const [cleaningTemp, setCleaningTemp] = useState(false);", body)
        self.assertIn("if (!tempBudgetPaused) return;", body)
        self.assertIn("await api.pipelineTempStatus();", body)
        self.assertIn("[tempBudgetPaused]", body)

    def test_the_block_names_the_directory_and_the_quota(self) -> None:
        body = _strip_comments(self.acquire)
        self.assertIn('t("temp/ 临时缓存已用 {used} / 配额 {quota} MiB"', body)
        self.assertIn("used: toMib(tempStatus.usage_bytes)", body)
        self.assertIn("quota: toMib(tempStatus.quota_bytes)", body)
        # MiB 保留一位小数：整数会让"已用 0 / 配额 1024"看起来像按钮没生效。
        self.assertIn("(value / 1048576).toFixed(1)", body)

    def test_the_block_promises_the_library_is_untouched(self) -> None:
        body = _strip_comments(self.acquire)
        self.assertIn(
            't("可点击清理临时缓存，或在「设置 → 下载加速」调大配额；待核实文件与文献库均不受影响")',
            body)
        self.assertIn('t("只清理 temp/ 临时下载缓存，绝不动待核实文件与文献库")', body)

    def test_the_clean_button_is_a_soft_tiny_button_guarded_by_two_flags(self) -> None:
        body = _strip_comments(self.acquire)
        self.assertIn("Eraser,", body)
        self.assertIn('<Eraser size={13} /> {t("清理临时缓存")}', body)
        self.assertIn("disabled={cleaningTemp || running}", body)
        self.assertIn("onClick={() => void cleanTemp()}", body)

    def test_the_block_is_rendered_next_to_the_banner_and_in_the_checkpoint_card(self) -> None:
        body = _strip_comments(self.acquire)
        self.assertIn("{tempBannerShown ? tempBudgetBlock : null}", body)
        self.assertIn(
            '{checkpoint.reason === "E_TEMP_BUDGET" && !tempBannerShown ? tempBudgetBlock : null}',
            body)

    def test_cleaning_refreshes_the_usage_and_reports_both_outcomes(self) -> None:
        body = _strip_comments(self.acquire)
        self.assertIn("const cleanTemp = useCallback(async () => {", body)
        self.assertIn("await api.cleanPipelineTemp();", body)
        self.assertIn("setTempStatus(await api.pipelineTempStatus());", body)
        self.assertIn('playSound("success");', body)
        self.assertIn(
            't("已清理 {n} 个临时缓存文件，释放 {mb} MiB（待核实文件与文献库未动）"',
            body)
        self.assertIn('t("当前没有可清理的空闲临时缓存")', body)
        self.assertIn("if (payload.removed_count > 0)", body)

    def test_a_failed_clean_says_so_instead_of_pretending(self) -> None:
        body = _strip_comments(self.acquire)
        self.assertIn('t("清理临时缓存失败：{reason}"', body)
        self.assertIn('playSound("warn");', body)

    def test_nothing_offers_to_delete_library_pdfs(self) -> None:
        # 清理按钮的语义必须锁死在 `temp/`：不许出现"删除文献库/清空 PDF"这类字眼。
        body = _strip_comments(self.acquire)
        for forbidden in ("删除文献库", "清空文献库", "删除待核实", "清空 PDF"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, body)


class AcquirePrefetchProgressTests(Wave48BBase):
    def test_the_live_frame_keeps_its_detail_and_stage(self) -> None:
        body = _strip_comments(self.acquire)
        self.assertIn("detail?: string;", body)
        self.assertIn("stage: message.progress?.stage ?? current.stage,", body)
        self.assertIn("detail: message.detail ?? current.detail,", body)

    def test_the_prefetch_stage_wins_over_the_generic_running_label(self) -> None:
        body = _strip_comments(self.acquire)
        self.assertIn('snapshot.stage === "PREFETCH"', body)
        self.assertIn('snapshot.progress?.stage === "PREFETCH"', body)
        self.assertIn('String(snapshot.detail ?? "").includes("预取")', body)
        self.assertIn('snapshot?.detail || t("正在预取 OpenAlex 元数据…")', body)

    def test_the_generic_running_label_survives_for_the_normal_case(self) -> None:
        body = _strip_comments(self.acquire)
        self.assertIn('t("Stage-2 正在自动下载（{i}/{n}）…"', body)
        self.assertIn('t("正在停止 Stage-2…")', body)

    def test_the_progress_numbers_still_come_from_the_backend_snapshot(self) -> None:
        body = _strip_comments(self.acquire)
        # 进度条与 done/total 只能读后端快照：界面自己算，续跑之后必然与后端错位。
        self.assertIn("const percent = snapshot?.progress.percent ?? 0;", body)
        self.assertIn("{snapshot?.progress.index ?? 0}/{snapshot?.progress.total ?? 0}", body)


# --------------------------------------------------------------------------- #
# 3. i18n
# --------------------------------------------------------------------------- #


class I18nTests(Wave48BBase):
    def test_every_new_string_is_registered_exactly_once(self) -> None:
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', self.en, re.MULTILINE)
        for key in NEW_COPY:
            with self.subTest(key=key):
                self.assertEqual(keys.count(key), 1, key)

    def test_every_new_string_is_actually_used_by_the_page(self) -> None:
        body = _strip_comments(self.acquire)
        for key in NEW_COPY:
            with self.subTest(key=key):
                self.assertIn('t("%s"' % key, body)

    def test_the_dictionary_has_no_duplicates_at_all(self) -> None:
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', self.en, re.MULTILINE)
        self.assertEqual(sorted({key for key in keys if keys.count(key) > 1}), [])


# --------------------------------------------------------------------------- #
# 4. 样式：零新 CSS
# --------------------------------------------------------------------------- #


class CssCeilingTests(unittest.TestCase):
    def test_every_stylesheet_is_strictly_under_the_ceiling(self) -> None:
        sheets = sorted(STYLES.glob("*.css"))
        # Wave 50A 拆出 5 张新表（stage3 / modals / dist / panels / appearance-extra）。
        # V4.5 Wave 55 新增 search.css（发现页一框式文献全景检索），共 22 张。
        self.assertEqual(len(sheets), 22)
        for path in sheets:
            lines = len(path.read_text(encoding="utf-8").splitlines())
            with self.subTest(sheet=path.name):
                self.assertLess(lines, CSS_CEILING, "%s %d 行" % (path.name, lines))

    def test_the_frozen_sheets_did_not_grow(self) -> None:
        for name, ceiling in FROZEN_SHEETS:
            lines = len((STYLES / ("%s.css" % name)).read_text(encoding="utf-8").splitlines())
            with self.subTest(sheet=name):
                self.assertLessEqual(lines, ceiling, "%s.css 变长了（%d 行）" % (name, lines))

    def test_the_new_block_reuses_existing_classes_only(self) -> None:
        # 这一波没有新表、新类名：区块只能用既有的 `.field-row` / `.hint-inline` /
        # `.btn tiny` / `.stage2-banner`。
        page = _strip_comments(read_page_source(PAGES / "AcquirePage.tsx"))
        start = page.index("const tempBudgetBlock = (")
        block = page[start:page.index("</div>", start)]
        for token in ('className="field-row"', 'className="hint-inline"',
                      'className="btn tiny"'):
            with self.subTest(token=token):
                self.assertIn(token, block)


# --------------------------------------------------------------------------- #
# 5. 红线自查
# --------------------------------------------------------------------------- #


class GovernanceSelfCheckTests(unittest.TestCase):
    """本波红线：只改前端、不升版本、不读版本库历史、不提交。

    断言写成**不会命中自己**的形态：本文件的正文也在被扫描之列，
    所以 needle 一律现拼。
    """

    def _self_body(self) -> str:
        return _read(Path(__file__).resolve())

    def test_this_test_file_imports_no_backend_module(self) -> None:
        body = self._self_body()
        self.assertNotIn("import " + "lit" + "man", body)
        self.assertNotIn("from " + "lit" + "man", body)

    def test_this_test_file_reads_no_git_history(self) -> None:
        body = self._self_body()
        self.assertNotIn("import " + "sub" + "process", body)
        self.assertNotIn("git " + "diff", body)
        self.assertNotRegex(body, r'"[0-9a-f]{7,40}"')

    def test_no_personal_path_is_hardcoded(self) -> None:
        body = self._self_body()
        self.assertIsNone(re.search(r"""['"][A-Za-z]:\\""", body))
        self.assertNotIn("\\Us" + "ers\\", body)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
