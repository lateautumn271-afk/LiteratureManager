"""V4.4 Wave 35B：中文文献支持的前端底座。

Wave 35A 只把**后端**做完了（`external_ids` / `work_key` / `doc_type` / `degree` /
`institution` / `issue` / `language` / `source_url` 八个字段、`only_queueable`
筛选、`is_queueable` 放行无 DOI 的中文文献）。这一波验收的是「前端真的用上了」：

1. **类型**：`BibRecordDict` 认得那八个字段，队列/Stage-2/Stage-3 的行也一样。
2. **判定只有一个口径**：`ui/src/lib/workKey.ts` 的 `isQueueableRecord` 与后端
   `BibRecord.is_queueable` 同形，发现页的 `selectable` / 默认勾选都走它——带 DOI
   的老文献一条不丢，无 DOI 的中文文献也不再被灰掉。
3. **标识列不再是一个 `—`**：真 DOI 原样显示，`cnki:` / `fp:` 之类给紧凑徽章，
   完整键进 tooltip；学位论文补一个克制的学位标签。
4. **题录文件**：`accept` 与拖拽后缀过滤都放行 `.ris` / `.enw`，与后端
   `DISCOVER_SUFFIXES` 逐项一致。
5. **队列预览**：`only_queueable` 而不是 `only_with_doi`，否则中文文献在「待下载
   队列」里整条消失。
6. **别把平台键当 DOI 复制**：Stage-3 的「复制 DOI」只认真 `10.` 开头。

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


class Wave35BBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.types = read_types(UI / "types.ts")
        cls.api = _read(UI / "api.ts")
        cls.work_key = _read(UI / "lib" / "workKey.ts")
        cls.discover = read_page_source(PAGES / "DiscoverPage.tsx")
        cls.acquire = read_page_source(PAGES / "AcquirePage.tsx")
        cls.en = _read(UI / "i18n" / "en.ts")


# --------------------------------------------------------------------------- #
# 1. 类型契约
# --------------------------------------------------------------------------- #


class TypeContractTests(Wave35BBase):
    def test_bib_record_carries_the_eight_chinese_fields(self) -> None:
        block = self.types.split("export interface BibRecordDict {", 1)[1]
        block = block.split("\n}", 1)[0]
        for field in ("external_ids?", "source_url?", "doc_type?", "degree?",
                      "institution?", "language?", "work_key?", "issue?"):
            with self.subTest(field=field):
                self.assertIn(field, block, "%s 必须出现在 BibRecordDict 里" % field)

    def test_rows_query_accepts_only_queueable(self) -> None:
        block = self.types.split("export interface DiscoverSessionRowsQuery {", 1)[1]
        block = block.split("\n}", 1)[0]
        self.assertIn("only_queueable?: boolean;", block)
        self.assertIn("only_with_doi?: boolean;", block, "旧参数必须留着，兼容旧调用方")

    def test_stage_items_carry_the_platform_identity(self) -> None:
        for name in ("export interface PipelineItem {", "export interface Stage3Item {"):
            block = self.types.split(name, 1)[1].split("\n}", 1)[0]
            with self.subTest(interface=name):
                self.assertIn("work_key?", block)

    def test_api_sends_the_new_filter(self) -> None:
        self.assertIn('params.set("only_queueable", "1")', self.api)
        self.assertIn('params.set("only_with_doi", "1")', self.api)


# --------------------------------------------------------------------------- #
# 2. 判定与展示只有一个口径
# --------------------------------------------------------------------------- #


class WorkKeyHelperTests(Wave35BBase):
    def test_the_helper_module_exports_the_shared_entry_points(self) -> None:
        for token in ("export function isQueueableRecord(",
                      "export function recordIdentifierBadge(",
                      "export function identifierBadge(",
                      "export function isRealDoi(",
                      "export function recordDegreeLabel(",
                      "export function hasBibliographicCore("):
            with self.subTest(token=token):
                self.assertIn(token, self.work_key)

    def test_queueable_needs_confirmation_first(self) -> None:
        block = self.work_key.split("export function isQueueableRecord(", 1)[1]
        block = block.split("\n}", 1)[0]
        self.assertIn('record.confirmation_status !== "confirmed"', block)
        # 四条路：有 DOI / 有平台标识 / 题名+作者+年份 / work_key + 题名。
        self.assertIn("record.doi", block)
        self.assertIn("record.external_ids", block)
        self.assertIn("hasBibliographicCore(record)", block)
        self.assertIn("record.work_key", block)

    def test_real_doi_rejects_namespaced_keys(self) -> None:
        block = self.work_key.split("const DOI_SHAPE = ", 1)[1].split("\n", 1)[0]
        self.assertIn("10\\.", block, "DOI 形状必须锚在 10. 上，cnki: / fp: 一律为假")

    def test_badge_only_applies_when_there_is_no_doi(self) -> None:
        block = self.work_key.split("export function recordIdentifierBadge(", 1)[1]
        block = block.split("\n}", 1)[0]
        self.assertIn('String(record.doi ?? "").trim()', block)
        self.assertIn("return null", block, "有 DOI 时调用方原样显示，不许再套徽章")


# --------------------------------------------------------------------------- #
# 3. 发现与导入页
# --------------------------------------------------------------------------- #


class DiscoverPageTests(Wave35BBase):
    def test_chinese_reference_files_are_accepted(self) -> None:
        self.assertIn('const DISCOVER_SUFFIXES = [".pdf", ".txt", ".json", ".ris", ".enw"]',
                      self.discover)
        self.assertIn("accept={DISCOVER_ACCEPT}", self.discover)
        self.assertNotIn('accept=".pdf,.txt,.json"', self.discover)
        self.assertIn("hasDiscoverSuffix(item.name)", self.discover,
                      "拖拽进来的文件也要按同一份后缀表过滤")

    def test_selection_follows_the_backend_queueable_rule(self) -> None:
        self.assertIn("const selectable = (record: BibRecordDict) => isQueueableRecord(record);",
                      self.discover)
        self.assertIn("if (isQueueableRecord(record)) picked.add(index);", self.discover)
        self.assertNotIn('record.confirmation_status === "confirmed" && Boolean(record.doi)',
                         self.discover, "旧的「已确认且带 DOI」口径必须退场")

    def test_the_checkbox_explains_itself_in_the_new_wording(self) -> None:
        self.assertIn('t("未确认或缺少可识别书目信息，不可入队")', self.discover)

    def test_a_doi_less_chinese_row_can_be_confirmed_by_hand(self) -> None:
        self.assertIn("hasBibliographicCore(record)", self.discover)
        self.assertIn('t("人工确认这条无 DOI 的中文文献（凭题名 + 作者 + 年份）")',
                      self.discover)

    def test_the_identifier_column_renders_a_badge_instead_of_a_dash(self) -> None:
        self.assertIn('<th>{t("DOI / 标识")}</th>', self.discover)
        self.assertIn('className="badge id-badge"', self.discover)
        self.assertIn('className="badge degree-badge"', self.discover)
        self.assertIn("recordIdentifierBadge(record, t)", self.discover)

    def test_the_review_drawer_shows_the_chinese_extras(self) -> None:
        for token in ('t("中文题录扩展")', "record.source_url", "record.institution",
                      "record.issue", "record.work_key"):
            with self.subTest(token=token):
                self.assertIn(token, self.discover)

    def test_the_exportable_count_uses_the_queueable_filter(self) -> None:
        self.assertIn("only_queueable: true, limit: 1,", self.discover)


# --------------------------------------------------------------------------- #
# 4. 下载与补齐页
# --------------------------------------------------------------------------- #


class AcquirePageTests(Wave35BBase):
    def test_the_preview_pages_by_queueable(self) -> None:
        block = self.acquire.split("const loadMorePreview = useCallback(", 1)[1]
        block = block.split("\n  }, [", 1)[0]
        self.assertIn("only_queueable: true,", block)
        self.assertIn('status: "confirmed",', block)

    def test_the_identifier_cell_is_shared_by_all_four_tables(self) -> None:
        self.assertIn("function IdentifierCell(", self.acquire)
        self.assertGreaterEqual(self.acquire.count("<IdentifierCell"), 4,
                                "手动队列 / 会话队列 / Stage-2 / Stage-3 都要用它")

    def test_queue_rows_no_longer_show_a_bare_dash(self) -> None:
        self.assertNotIn('{record.doi || "—"}', self.acquire,
                         "标识列不许再退回一个破折号")

    def test_copying_a_doi_never_copies_a_platform_key(self) -> None:
        self.assertIn('disabled: !String(doi ?? "").trim() || !isRealDoi(doi),',
                      self.acquire)
        self.assertIn("const doi = isRealDoi(item.doi) ? String(item.doi ?? \"\").trim() : \"\";",
                      self.acquire)
        self.assertIn("if (!isRealDoi(value)) {", self.acquire)
        self.assertIn('t("这一条没有 DOI（中文文献常用 CNKI / 万方标识）")', self.acquire)

    def test_the_legacy_queue_contracts_survive(self) -> None:
        """Wave 34 / Wave 33B / polish4 钉死的字面量一个都不许少。"""
        for token in ('t("待下载队列（{n} 条）", { n: queue.length })',
                      'queue.length ? " accent" : ""',
                      "onClick={() => onRemoveQueued(index)}",
                      "() => queue.map((record, index) => ({ record, index }))",
                      'data-testid="download-queue"', "queue-remove", "清空队列"):
            with self.subTest(token=token):
                self.assertIn(token, self.acquire)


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
        source = _read(UI / "i18n" / "en.ts")
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', source, re.MULTILINE)
        missing = sorted(key for key in used if key not in set(keys))
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        self.assertEqual(missing, [], "新增中文文案必须同步进 en.ts")
        self.assertEqual(duplicates, [], "en.ts 里不许出现重复键")

    def test_the_new_keys_are_present_exactly_once(self) -> None:
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', _read(UI / "i18n" / "en.ts"),
                          re.MULTILINE)
        for key in ("DOI / 标识", "中文题录扩展", "期号", "学位论文", "指纹",
                    "未确认或缺少可识别书目信息，不可入队",
                    "这一条没有 DOI（中文文献常用 CNKI / 万方标识）"):
            with self.subTest(key=key):
                self.assertEqual(keys.count(key), 1)

    def test_every_stylesheet_stays_under_its_ceiling(self) -> None:
        for path in sorted(STYLES.glob("*.css")):
            lines = len(_read(path).splitlines())
            ceiling = 500 if path.name == "fluent.css" else 700
            self.assertLess(lines, ceiling, "%s 有 %d 行" % (path.name, lines))

    def test_the_badge_styles_live_in_discover_css(self) -> None:
        css = _read(STYLES / "discover.css")
        self.assertIn(".badge.id-badge", css)
        self.assertIn(".badge.degree-badge", css)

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
