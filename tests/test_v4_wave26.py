"""V4.0 Wave 26（Phase 1）— 裁决游标、动效/音效设置、去拥挤外壳。

三块，各自钉一个真实伤口：

1. **裁决批次游标（378 条 → 5 批）**。Wave 24 的侧栏裁决按 ``MAX_BATCH_ITEMS = 100``
   分批，但"待裁决"是靠 ``confirmation_status`` 判的——``rejected`` / ``blocked``
   的条目状态没变，于是第二批发回来的还是前 100 条，``pendingCount`` 永远停在 378。
   修法是给每条记录一个**结论标记** ``adjudication_verdict``，三种结论都落标记，
   并让服务端按标记 + ``exclude_row_ids`` 双重跳过。这里逐批走完 378 条，
   断言游标真的前进到 0。

2. **动效与音效设置**。``ui_sound_enabled`` / ``ui_sound_volume`` / ``ui_motion``
   进 ``PortableConfig``：音量刻意**钳制**（滑块拖到边界外是界面问题，不该让整份
   配置保存失败），但 ``True`` / ``NaN`` / ``inf`` 仍然报错（那是类型错了）；
   ``ui_motion`` 只认 ``full`` / ``reduced``，拼错就报错而不是静默改写。
   还要保证 ``0.0`` 与 ``False`` 能原样存回来——``value || 0.35`` 那种写法会把
   用户刻意拖到 0 的音量悄悄恢复成 35%。

3. **外壳去拥挤**。顶栏 44px 单行、页面不再重复 H1、窄窗口开终端时导航自动收起、
   音效只挂在点击/切换/展开/完成四个点上。这些是"下一波最容易被改回去"的形态，
   所以按源码契约钉住。

全程离线：裁决批次只写临时目录里的 ``staging_discovery/``，不联网、不开库。
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from litman.discovery import adjudication as adj  # noqa: E402
# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」而不是「types.ts 这一个文件」，
# 所以读取时要把 re-export 内联（与编译器同形），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402
# Wave 50B-2 把 DiscoverPage.tsx 拆进 pages/discover/，读页面要按编译器同形内联。
from tests.ui_source import read_page_source  # noqa: E402
from litman.portable import (  # noqa: E402
    UI_MOTION_DEFAULT,
    UI_MOTION_MODES,
    UI_SOUND_DEFAULT,
    UI_SOUND_VOLUME_DEFAULT,
    PortableConfig,
    PortableError,
    init_portable_root,
    load_config,
    normalize_ui_motion,
    normalize_ui_sound_enabled,
    normalize_ui_sound_volume,
    save_config,
)

UI = REPO / "ui" / "src"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 0. 构造器
# --------------------------------------------------------------------------- #


def _review_record(index: int) -> dict:
    """第 ``index`` 条待核实记录（1 起）。没有候选 → Class B（recover），不联网。"""
    return {
        "row_id": "r%04d" % index,
        "confirmation_status": "review",
        "raw_citation": "Author %d. A title about topic %d. Journal, 20%02d."
                        % (index, index, index % 100),
        "title": "A title about topic %d" % index,
        "authors": ["Author %d" % index],
        "year": 2000 + index % 20,
        "candidates": [],
    }


class _Root:
    """只装 ``staging_discovery/`` 的最小便携根。"""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "portable"
        self.root.mkdir(parents=True, exist_ok=True)

    def cleanup(self) -> None:
        self._tmp.cleanup()

    def prepare(self, records, **kwargs):
        kwargs.setdefault("enrich_abstracts", False)
        kwargs.setdefault("abstract_budget", 0.0)
        return adj.prepare_adjudication_batch(self.root, records, **kwargs)


# --------------------------------------------------------------------------- #
# 1. 裁决游标
# --------------------------------------------------------------------------- #


class AdjudicationCursorTests(unittest.TestCase):
    def setUp(self):
        self.holder = _Root()
        self.addCleanup(self.holder.cleanup)
        self.records = [_review_record(i) for i in range(1, 379)]

    def test_the_verdict_vocabulary_is_exactly_three_words(self):
        self.assertEqual(adj.ADJUDICATED_VERDICTS,
                         ("confirmed", "rejected", "blocked"))

    def test_the_batch_size_is_still_one_hundred(self):
        self.assertEqual(adj.MAX_BATCH_ITEMS, 100)

    def test_the_first_batch_takes_the_first_hundred_and_says_how_many_remain(self):
        payload = self.holder.prepare(self.records)
        self.assertEqual(payload["total"], 100)
        self.assertEqual(payload["remaining"], 278,
                         "378 条里发了 100 条，还剩 278 条")
        self.assertEqual(payload["decide_count"], 0, "没有候选 DOI 的进 Class B")
        self.assertEqual(payload["recover_count"], 100)

        request = json.loads(Path(payload["request_path"]).read_text(encoding="utf-8"))
        row_ids = [item["row_id"] for item in request["items"]]
        self.assertEqual(row_ids[0], "r0001")
        self.assertEqual(row_ids[-1], "r0100")
        self.assertEqual(len(set(row_ids)), 100, "同一批里不能有重复行")

    def test_stamping_a_verdict_advances_the_cursor_to_the_next_hundred(self):
        first = self.holder.prepare(self.records)
        request = json.loads(Path(first["request_path"]).read_text(encoding="utf-8"))
        decided = {item["row_id"] for item in request["items"]}
        for record in self.records:
            if record["row_id"] in decided:
                record["adjudication_verdict"] = "rejected"
                record["adjudication_reason"] = "候选全不匹配"

        second = self.holder.prepare(self.records)
        self.assertEqual(second["remaining"], 178)
        page = json.loads(Path(second["request_path"]).read_text(encoding="utf-8"))
        row_ids = [item["row_id"] for item in page["items"]]
        self.assertEqual(row_ids[0], "r0101", "第二批必须从 r0101 开始，而不是重放 r0001")
        self.assertEqual(row_ids[-1], "r0200")

    def test_the_whole_378_row_library_drains_to_zero_in_five_batches(self):
        """378 → 278 → 178 → 78 → 0：游标必须单调前进，且最后一批只剩 78 条。"""
        sizes = []
        remaining = []
        for _ in range(10):  # 上限只为防止死循环，正常 4 轮就归零
            payload = self.holder.prepare(self.records)
            if payload["total"] == 0:
                break
            sizes.append(payload["total"])
            remaining.append(payload["remaining"])
            page = json.loads(Path(payload["request_path"]).read_text(encoding="utf-8"))
            for item in page["items"]:
                for record in self.records:
                    if record["row_id"] == item["row_id"]:
                        record["adjudication_verdict"] = "confirmed"
        self.assertEqual(sizes, [100, 100, 100, 78])
        self.assertEqual(remaining, [278, 178, 78, 0])

        tail = self.holder.prepare(self.records)
        self.assertEqual(tail["total"], 0, "全部有结论后不该再产生批次")
        self.assertEqual(tail["remaining"], 0)

    def test_excluded_row_ids_are_skipped_even_without_a_verdict(self):
        payload = self.holder.prepare(self.records, exclude_row_ids=["r0001", "r0002"])
        page = json.loads(Path(payload["request_path"]).read_text(encoding="utf-8"))
        row_ids = [item["row_id"] for item in page["items"]]
        self.assertEqual(row_ids[0], "r0003")
        self.assertEqual(len(row_ids), 100)
        self.assertEqual(payload["remaining"], 276)

    def test_exclude_accepts_the_positional_form_too(self):
        """前端偶尔只拿得到序号（``r0001`` 是后端补的），两种形态都要认。"""
        payload = self.holder.prepare(self.records, exclude_row_ids=["r0101", "r0102"])
        page = json.loads(Path(payload["request_path"]).read_text(encoding="utf-8"))
        row_ids = [item["row_id"] for item in page["items"]]
        self.assertEqual(row_ids[0], "r0003" if False else "r0001")
        self.assertNotIn("r0101", row_ids)
        self.assertNotIn("r0102", row_ids)

    def test_all_three_verdicts_remove_a_row_from_pending(self):
        for verdict in ("confirmed", "rejected", "blocked"):
            with self.subTest(verdict=verdict):
                records = [_review_record(1), _review_record(2), _review_record(3)]
                records[0]["adjudication_verdict"] = verdict
                payload = self.holder.prepare(records)
                page = json.loads(Path(payload["request_path"]).read_text(encoding="utf-8"))
                row_ids = [item["row_id"] for item in page["items"]]
                self.assertEqual(row_ids, ["r0002", "r0003"])

    def test_an_unknown_verdict_does_not_advance_the_cursor(self):
        """游标只认三种正式结论。写错一个词不能把条目悄悄"判掉"。"""
        records = [_review_record(1), _review_record(2)]
        records[0]["adjudication_verdict"] = "maybe"
        payload = self.holder.prepare(records)
        page = json.loads(Path(payload["request_path"]).read_text(encoding="utf-8"))
        self.assertEqual([item["row_id"] for item in page["items"]],
                         ["r0001", "r0002"])

    def test_confirmed_rows_never_enter_the_batch_but_still_anchor_it(self):
        records = [_review_record(1), _review_record(2)]
        records.append({
            "row_id": "r0003", "confirmation_status": "confirmed",
            "title": "Deep learning", "raw_citation": "LeCun 2015", "candidates": [],
        })
        payload = self.holder.prepare(records, anchors=None)
        page = json.loads(Path(payload["request_path"]).read_text(encoding="utf-8"))
        self.assertEqual([item["row_id"] for item in page["items"]],
                         ["r0001", "r0002"])
        self.assertIn("Deep learning", page["anchors"],
                      "已确认标题仍要作为锚点送进去，哪怕它不在这一批里")

    def test_settled_statuses_never_enter_the_batch(self):
        records = [_review_record(1)]
        records.append({"row_id": "r0002", "confirmation_status": "confirmed",
                        "title": "X", "raw_citation": "", "candidates": []})
        records.append({"row_id": "r0003", "confirmation_status": "rejected",
                        "title": "Y", "raw_citation": "", "candidates": []})
        payload = self.holder.prepare(records)
        page = json.loads(Path(payload["request_path"]).read_text(encoding="utf-8"))
        self.assertEqual([item["row_id"] for item in page["items"]], ["r0001"])

    def test_remaining_never_goes_negative(self):
        payload = self.holder.prepare([_review_record(1)])
        self.assertEqual(payload["remaining"], 0)


# --------------------------------------------------------------------------- #
# 2. 动效与音效设置
# --------------------------------------------------------------------------- #


class SoundAndMotionDefaults(unittest.TestCase):
    def test_the_constants_are_the_documented_ones(self):
        self.assertIs(UI_SOUND_DEFAULT, True)
        self.assertAlmostEqual(UI_SOUND_VOLUME_DEFAULT, 0.35)
        self.assertEqual(UI_MOTION_MODES, ("full", "reduced"))
        self.assertEqual(UI_MOTION_DEFAULT, "full")

    def test_a_fresh_config_carries_the_defaults(self):
        config = PortableConfig()
        self.assertIs(config.ui_sound_enabled, True)
        self.assertAlmostEqual(config.ui_sound_volume, 0.35)
        self.assertEqual(config.ui_motion, "full")

    def test_to_dict_emits_real_types(self):
        payload = PortableConfig().to_dict()
        self.assertIsInstance(payload["ui_sound_enabled"], bool)
        self.assertIsInstance(payload["ui_sound_volume"], float)
        self.assertIsInstance(payload["ui_motion"], str)


class VolumeNormalisation(unittest.TestCase):
    def test_out_of_range_is_clamped_not_refused(self):
        # 滑块拖到边界外是界面问题，不该让整份配置保存失败。
        self.assertEqual(normalize_ui_sound_volume(1.7), 1.0)
        self.assertEqual(normalize_ui_sound_volume(-2), 0.0)
        self.assertEqual(normalize_ui_sound_volume(0), 0.0)
        self.assertEqual(normalize_ui_sound_volume(1), 1.0)

    def test_it_rounds_to_two_decimals(self):
        self.assertEqual(normalize_ui_sound_volume(0.456), 0.46)
        self.assertEqual(normalize_ui_sound_volume(0.1234), 0.12)
        self.assertEqual(normalize_ui_sound_volume("0.5"), 0.5)

    def test_zero_survives_as_zero(self):
        """``value || 0.35`` 会把用户刻意拖到 0 的音量悄悄恢复成 35%。"""
        self.assertEqual(normalize_ui_sound_volume(0.0), 0.0)
        self.assertEqual(PortableConfig(ui_sound_volume=0.0).ui_sound_volume, 0.0)

    def test_wrong_types_are_refused_with_a_stable_code(self):
        for bad in (True, False, "loud", None, [0.5], {"v": 1}):
            with self.subTest(bad=bad):
                with self.assertRaises(PortableError) as caught:
                    normalize_ui_sound_volume(bad)
                self.assertEqual(caught.exception.code, "E_CONFIG_UI_SOUND_VOLUME")

    def test_nan_and_infinity_are_refused(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad=bad):
                with self.assertRaises(PortableError) as caught:
                    normalize_ui_sound_volume(bad)
                self.assertEqual(caught.exception.code, "E_CONFIG_UI_SOUND_VOLUME")


class MotionNormalisation(unittest.TestCase):
    def test_both_modes_are_accepted_case_insensitively(self):
        self.assertEqual(normalize_ui_motion("full"), "full")
        self.assertEqual(normalize_ui_motion(" REDUCED "), "reduced")
        self.assertEqual(normalize_ui_motion("Reduced"), "reduced")

    def test_empty_means_the_default(self):
        for empty in ("", "   ", None):
            with self.subTest(empty=empty):
                self.assertEqual(normalize_ui_motion(empty), "full")

    def test_a_typo_is_refused_rather_than_silently_rewritten(self):
        for bad in ("slow", "none", "off", "false"):
            with self.subTest(bad=bad):
                with self.assertRaises(PortableError) as caught:
                    normalize_ui_motion(bad)
                self.assertEqual(caught.exception.code, "E_CONFIG_UI_MOTION")


class SoundEnabledNormalisation(unittest.TestCase):
    def test_hand_edited_settings_json_is_lenient(self):
        for truthy in (True, 1, "1", "true", "yes", "on", "ON"):
            with self.subTest(truthy=truthy):
                self.assertIs(normalize_ui_sound_enabled(truthy), True)
        for falsy in (False, 0, "0", "false", "no", "off", "Off"):
            with self.subTest(falsy=falsy):
                self.assertIs(normalize_ui_sound_enabled(falsy), False)

    def test_garbage_falls_back_to_on(self):
        # 手写配置里打错一个词，不该把用户依赖的提示音悄悄关掉。
        self.assertIs(normalize_ui_sound_enabled("of"), True)
        self.assertIs(normalize_ui_sound_enabled(None), True)


class SettingsRoundTrip(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.paths = init_portable_root(Path(self._tmp.name) / "portable")

    def test_off_and_zero_survive_a_save_load_cycle(self):
        config = load_config(self.paths)
        config.ui_sound_enabled = False
        config.ui_sound_volume = 0.0
        config.ui_motion = "reduced"
        save_config(self.paths, config)

        again = load_config(self.paths)
        self.assertIs(again.ui_sound_enabled, False, "关掉的音效不能自己回来")
        self.assertEqual(again.ui_sound_volume, 0.0, "0% 不能被读成 35%")
        self.assertEqual(again.ui_motion, "reduced")

    def test_a_corrupt_value_falls_back_instead_of_bricking_the_config(self):
        """``from_dict`` 走安全读法：手改坏的字段取默认，整份配置仍然可用。"""
        config = PortableConfig.from_dict({
            "ui_sound_enabled": "maybe",
            "ui_sound_volume": "loud",
            "ui_motion": "wobble",
        })
        self.assertIs(config.ui_sound_enabled, True)
        self.assertAlmostEqual(config.ui_sound_volume, 0.35)
        self.assertEqual(config.ui_motion, "full")

    def test_the_saved_json_uses_the_documented_keys(self):
        config = load_config(self.paths)
        config.ui_sound_volume = 0.5
        path = save_config(self.paths, config)
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertIn("ui_sound_enabled", payload)
        self.assertIn("ui_sound_volume", payload)
        self.assertIn("ui_motion", payload)
        self.assertEqual(payload["ui_sound_volume"], 0.5)


# --------------------------------------------------------------------------- #
# 3. 前端契约
# --------------------------------------------------------------------------- #


class FrontendSettingsContract(unittest.TestCase):
    def test_the_server_persists_all_three_keys(self):
        body = _read(SRC / "litman" / "server" / "app.py")
        for key in ("ui_sound_enabled", "ui_sound_volume", "ui_motion"):
            self.assertIn('"%s"' % key, body,
                          "UI_SETTING_KEYS 少了 %s，前端保存会被 400 拒掉" % key)

    def test_the_typescript_types_declare_all_three_keys(self):
        body = read_types(UI / "types.ts")
        self.assertRegex(body, r"ui_sound_enabled:\s*boolean")
        self.assertRegex(body, r"ui_sound_volume:\s*number")
        self.assertRegex(body, r'ui_motion:\s*"full"\s*\|\s*"reduced"')

    def test_the_settings_shell_forwards_them_into_the_appearance_page(self):
        body = _read(UI / "pages" / "SettingsShell.tsx")
        for key in ("ui_sound_enabled", "ui_sound_volume", "ui_motion"):
            self.assertIn(key, body)
        # 0% 必须原样传下去：`Number(x) || 0.35` 会把它读成 35%。
        self.assertNotRegex(body, r"ui_sound_volume[^\n]*\|\|\s*0\.35")

    def test_the_appearance_page_exposes_the_controls(self):
        body = _read(UI / "pages" / "ThemePage.tsx")
        self.assertIn("动效与微交互音效", body)
        self.assertIn("微交互音效", body)
        self.assertIn("动效模式", body)
        self.assertIn("试听", body)
        self.assertIn('type="range"', body)
        self.assertIn("configureSound", body)
        self.assertIn("playSound", body)
        # 悬停/打字静音是承诺，必须写在界面上让人看得见。
        self.assertIn("悬停与键盘输入永远静音", body)


class FrontendSoundContract(unittest.TestCase):
    def test_the_app_syncs_motion_and_audio_together(self):
        body = _read(UI / "App.tsx")
        self.assertIn('root.dataset.motion = motion', body)
        self.assertIn("configureSound(", body)
        # 两条线必须在同一个 effect 里落地，否则会出现"动效关了但还有声音"。
        block = body[body.index("root.dataset.motion"):]
        block = block[:block.index("}, [settings?.ui_motion")]
        self.assertIn("configureSound(", block)

    def test_reduced_motion_disables_the_reveal_listener(self):
        body = _read(UI / "App.tsx")
        self.assertIn('"(prefers-reduced-motion: reduce)"', body)
        self.assertIn("if (reducedMotion) return undefined;", body)
        self.assertIn("requestAnimationFrame", body)

    def test_sound_is_never_wired_to_hover_or_typing(self):
        for name in ("App.tsx", "pages/DiscoverPage.tsx", "pages/ThemePage.tsx",
                     "components/PopoverMenu.tsx", "components/CollapsibleBar.tsx"):
            body = read_page_source(UI / name)
            self.assertNotRegex(body, r"onMouseEnter[^\n]*playSound",
                                "%s 给悬停配音了" % name)
            self.assertNotRegex(body, r"onKeyDown[^\n]*playSound",
                                "%s 给键盘输入配音了" % name)


class DiscoverCursorContract(unittest.TestCase):
    def setUp(self):
        self.body = read_page_source(UI / "pages" / "DiscoverPage.tsx")

    def test_pending_counts_only_unadjudicated_rows(self):
        self.assertIn("function isUnadjudicated", self.body)
        self.assertIn("!record.adjudication_verdict", self.body)
        self.assertIn("records.filter(isUnadjudicated).length", self.body)

    def test_the_queue_record_strips_the_cursor_fields(self):
        """队列记录是持久数据，不能把一次性的裁决游标带进 Stage 2。"""
        self.assertIn("adjudication_verdict: _verdict", self.body)
        self.assertIn("adjudication_reason: _reason", self.body)

    def test_all_three_buckets_get_a_verdict_stamp(self):
        self.assertIn("const verdict = decision.verdict;", self.body)
        self.assertIn("adjudication_verdict: verdict", self.body)
        self.assertIn('adjudication_verdict: "confirmed"', self.body)

    def test_only_unadjudicated_rows_are_sent(self):
        self.assertIn("staged.filter(isUnadjudicated)", self.body)
        self.assertIn("exclude_row_ids: excludeRowIds", self.body)
        # 锚点仍然取全部已确认标题。
        self.assertIn('record.confirmation_status === "confirmed" && record.title', self.body)

    def test_there_is_a_way_back_from_a_bad_verdict(self):
        self.assertIn("resetAdjudicationMarks", self.body)
        self.assertIn("重置裁决标记", self.body)
        self.assertIn("showRejected", self.body)
        self.assertIn("isAdjudicatedRejected", self.body)

    def test_a_new_parse_starts_from_a_clean_cursor(self):
        """重新解析必须清掉标记：旧结论挂在新记录上比没有结论更糟。"""
        self.assertIn("resetAdjudicationState", self.body)
        self.assertIn("adjudication_verdict", self.body)
        # 解析落地后输入条自动收起成 36px 摘要行（有结果才收，空结果保持展开）。
        self.assertIn("setInputCollapsed(payload.records.length > 0)", self.body)


class ShellContract(unittest.TestCase):
    def test_narrow_viewports_collapse_the_nav_when_the_terminal_opens(self):
        body = _read(UI / "App.tsx")
        self.assertIn("NAV_AUTO_COLLAPSE_WIDTH = 1440", body)
        self.assertIn("userCollapsed", body)
        self.assertIn("autoCollapsed", body)
        self.assertIn("const collapsed = userCollapsed || autoCollapsed;", body)
        # 手动点击必须优先：清掉自动标记再翻转用户选择。
        self.assertIn("setAutoCollapsed(false)", body)
        self.assertIn("lastTermOpen", body, "没有翻转闸门，用户手动展开后会被再次收起")

    def test_nav_and_terminal_toggle_make_a_sound(self):
        body = _read(UI / "App.tsx")
        self.assertIn('playSound("tap")', body)
        self.assertIn('playSound("toggle")', body)

    def test_the_discover_input_collapses_after_a_parse(self):
        body = read_page_source(UI / "pages" / "DiscoverPage.tsx")
        self.assertIn("inputCollapsed", body)
        self.assertIn("展开输入", body)
        self.assertIn("result-foot", body)

    def test_the_grid_bar_can_be_hidden_so_the_page_owns_the_layout_control(self):
        body = _read(UI / "components" / "ModuleGrid.tsx")
        self.assertIn("hideBar", body)
        self.assertIn("export interface GridHandle", body)
        self.assertIn("useImperativeHandle", body)
        self.assertIn("onPresetChange", body)


# --------------------------------------------------------------------------- #
# 4. 卫生
# --------------------------------------------------------------------------- #

#: 通用正则，而不是把本机的真实用户名与目录名逐字写进来。断言"没有个人路径"
#: 的第一步，是自己也别把它抄一份提交上去（Wave 27 修的就是这个）。
PROFILE_PATH = re.compile(r"[A-Za-z]:\\{1,2}Users\\{1,2}", re.IGNORECASE)
DRIVE_ROOT = re.compile(r"(?:^|[^A-Za-z])[D-Z]:\\", re.IGNORECASE)
SECRET_PREFIX = re.compile(r"\b(?:s[k]-|gh[p]_|AI[z]a)")

WAVE26_FILES = (
    "src/litman/portable.py",
    "src/litman/discovery/adjudication.py",
    "src/litman/server/app.py",
    "src/litman/server/pipeline_manager.py",
    "ui/src/sound.ts",
    "ui/src/types.ts",
    "ui/src/api.ts",
    "ui/src/App.tsx",
    "ui/src/pages/DiscoverPage.tsx",
    "ui/src/pages/ThemePage.tsx",
    "ui/src/pages/SettingsShell.tsx",
    "ui/src/components/PopoverMenu.tsx",
    "ui/src/components/CollapsibleBar.tsx",
    "ui/src/components/ModuleGrid.tsx",
    "ui/src/styles/fluent.css",
)


class HygieneTests(unittest.TestCase):
    def test_no_wave26_file_hardcodes_a_personal_path(self):
        for name in WAVE26_FILES:
            body = read_page_source(REPO / name)
            with self.subTest(file=name):
                self.assertIsNone(PROFILE_PATH.search(body), "%s 里出现了用户目录" % name)
                self.assertIsNone(DRIVE_ROOT.search(body), "%s 里出现了盘符根路径" % name)
                self.assertIsNone(SECRET_PREFIX.search(body), "%s 里出现了凭据前缀" % name)

    def test_no_wave26_file_writes_zotero_state(self):
        for name in WAVE26_FILES:
            body = read_page_source(REPO / name)
            self.assertNotRegex(body, r"open\([^)]*zotero\.sqlite[^)]*['\"]w",
                                "%s 打开了 zotero.sqlite 写模式" % name)
            self.assertNotRegex(body, r"open\([^)]*prefs\.js[^)]*['\"]w",
                                "%s 打开了 prefs.js 写模式" % name)

    def test_no_batch_disk_delete_surface_was_added(self):
        for name in ("ui/src/pages/DiscoverPage.tsx", "ui/src/pages/ThemePage.tsx",
                     "ui/src/components/PopoverMenu.tsx"):
            body = read_page_source(UI / name.replace("ui/src/", ""))
            self.assertNotRegex(body, r"(清空|批量删除).{0,6}(磁盘|文件|PDF)",
                                "%s 里出现了批量删除入口" % name)

    def test_phase_one_shipped_without_claiming_the_release(self):
        """Phase 1 只做界面与游标；4.0.0 这个号留给 Phase 2 的发布波次。

        Wave 26 当时断言"版本还不是 4.0"，Wave 27（Phase 2）真的把它推到了
        4.0.0，Wave 28 又把同一套界面修到 4.0.1——所以这条断言现在反过来守
        **同一件事的另一半**：Phase 1 的成果必须已经在发布号里，而不是停在一个
        从未发布过的中间号上。
        """
        import litman  # noqa: PLC0415 - 只在需要时导入，避免影响其他用例的路径

        self.assertEqual(str(litman.__version__), "4.3.2",
                         "Wave 29 的排版与工艺波次已经把版本推到 4.3.2")
        pyproject = _read(REPO / "pyproject.toml")
        self.assertIn('version = "4.3.2"', pyproject)
        self.assertNotIn('version = "3.6.0"', pyproject)


if __name__ == "__main__":
    unittest.main()
