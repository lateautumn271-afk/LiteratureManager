"""M1A portable layout: 7 subdirectories, defaults, secret refusal, relocatability."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman.portable import (  # noqa: E402
    MB,
    SUBDIRS,
    PortableConfig,
    PortableError,
    find_sensitive,
    init_portable_root,
    load_config,
    write_settings,
)


class PortableLayout(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "LM-Portable"

    def tearDown(self):
        self._tmp.cleanup()

    def test_seven_subdirs_created(self):
        paths = init_portable_root(self.root)
        for name in SUBDIRS:
            self.assertTrue((self.root / name).is_dir(), name)
        self.assertEqual(sorted(SUBDIRS), sorted(
            ["config", "data", "cache", "logs", "reports", "backups", "temp"]))
        self.assertEqual(paths.root, self.root.resolve())

    def test_init_is_idempotent(self):
        first = init_portable_root(self.root)
        write_settings(first)
        payload = first.settings.read_bytes()

        second = init_portable_root(self.root)
        self.assertEqual(payload, second.settings.read_bytes())
        self.assertFalse(write_settings(second), "settings must not be rewritten")

    def test_no_system_appdata_fallback(self):
        for name in ("portable.py", "cli.py"):
            text = (SOURCE / "src" / "litman" / name).read_text(encoding="utf-8")
            for token in ('os.environ.get("APPDATA")', "os.environ['APPDATA']",
                          'os.environ.get("LOCALAPPDATA")', "os.environ['LOCALAPPDATA']"):
                self.assertNotIn(token, text, "%s must not read %s" % (name, token))

    def test_defaults_are_explicit(self):
        config = PortableConfig()
        # Wave 38A：默认临时配额由 100 MiB 升到 1 GiB。理由不是"给多一点更保险"，
        # 而是 100 MiB 在真实批次里必然撞墙——Stage-2 有 3 条并发在飞，一条卡在慢
        # 镜像上就能把整个 temp/ 顶满，把一次正常的批量任务变成 TEMP_BUDGET_EXCEEDED
        # 硬错误。旧 settings.json 里写着 104857600 的仍然按 100 MiB 生效（读旧值
        # 原样保留），所以这条改的只是"缺键时的默认值"。
        self.assertEqual(config.temp_max_bytes, 1024 * MB)
        self.assertEqual(config.temp_max_age_days, 7)
        self.assertIsNone(config.temp_single_file_max_bytes)
        self.assertEqual(config.legacy_part_max_age_hours, 24)
        self.assertEqual(config.source_order, ["scihub", "openalex"])
        self.assertEqual(config.libraries, {})

        written = json.loads(json.dumps(config.to_dict()))
        self.assertEqual(written["temp_max_bytes_unit"], "MiB")
        self.assertIsNone(written["temp_single_file_max_bytes"])

    def test_settings_refuse_secret_fields(self):
        paths = init_portable_root(self.root)
        config = PortableConfig(libraries={"main": {"api_key": "sk-not-allowed"}})
        with self.assertRaises(PortableError) as caught:
            write_settings(paths, config)
        self.assertEqual(caught.exception.code, "E_CONFIG_SECRET")
        self.assertFalse(paths.settings.exists(), "secret rejection must not leave a file")

    def test_nested_secret_detected(self):
        hits = find_sensitive({"libraries": {"a": {"token": "x"}}, "ok": 1})
        self.assertEqual(hits, ["libraries.a.token"])

    def test_root_survives_move(self):
        paths = init_portable_root(self.root)
        write_settings(paths)
        moved = Path(self._tmp.name) / "Moved"
        self.root.rename(moved)

        again = init_portable_root(moved)
        config = load_config(again)
        self.assertEqual(config.temp_max_age_days, 7)
        self.assertTrue(again.settings.exists())

    def test_unwritable_root_raises(self):
        blocker = Path(self._tmp.name) / "blocked"
        blocker.write_text("not a directory", encoding="utf-8")
        with self.assertRaises(PortableError) as caught:
            init_portable_root(blocker)
        self.assertIn(caught.exception.code, {"E_PORTABLE_ROOT", "E_PORTABLE_SUBDIR"})


if __name__ == "__main__":
    unittest.main()
