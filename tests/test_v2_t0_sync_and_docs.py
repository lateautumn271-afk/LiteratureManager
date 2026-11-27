"""V2-T0: 领域术语表 / ADR 结构校验，以及便携目录增量同步脚本的端到端实测。

覆盖三件事：
    1. GLOSSARY.md 与 docs/adr/0001~0003 存在且结构合规（术语齐备、_Avoid_ 标注、
       ADR 讲清背景/决定/理由/权衡）；
    2. tools/sync_portable_dist.ps1 真的能跑：首次镜像、增量增/改/删、预演零改动；
    3. 七个便携用户数据目录与运行锁文件在镜像过程中字节完全不被触碰（红线）。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GLOSSARY = REPO / "GLOSSARY.md"
ADR_DIR = REPO / "docs" / "adr"
SYNC_SCRIPT = REPO / "tools" / "sync_portable_dist.ps1"
SYNC_BAT = REPO / "同步到便携目录.bat"

PROTECTED_DIRS = ("config", "data", "cache", "logs", "reports", "backups", "temp")

CORE_TERMS = (
    "Portable Root",
    "Discipline Library",
    "Citation Entry",
    "Searchability Tier",
    "BibRecord",
    "Confirmation Decision",
    "Two-Stage Mode",
    "Unattended Mode",
    "Library Short-Circuit",
    "Dual Validation Gate",
    "Approval Plan",
    "Verified Archive",
)


def _find_powershell():
    """返回可用的 PowerShell 可执行文件；找不到则返回 None（相关测试跳过）。"""
    for name in ("powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        r"C:\Program Files\PowerShell\7\pwsh.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


POWERSHELL = _find_powershell()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot(root: Path) -> dict:
    """相对路径 -> (字节数, sha256)，用于证明磁盘未被改动。"""
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            result[rel] = (path.stat().st_size, _sha256(path))
    return result


class GlossaryStructure(unittest.TestCase):
    """术语表必须覆盖 v2.0 全部核心术语，并显式标注该避免的说法。"""

    @classmethod
    def setUpClass(cls):
        cls.text = GLOSSARY.read_text(encoding="utf-8")
        # 按 "## " 切节，便于逐术语核对
        cls.sections = {}
        current = None
        for line in cls.text.splitlines():
            if line.startswith("## "):
                current = line[3:].strip()
                cls.sections[current] = []
            elif current is not None:
                cls.sections[current].append(line)

    def _section_of(self, term: str) -> str:
        for title, body in self.sections.items():
            if title.startswith(term):
                return "\n".join(body)
        return ""

    def test_glossary_exists(self):
        self.assertTrue(GLOSSARY.is_file(), "GLOSSARY.md 缺失")
        self.assertGreater(len(self.text), 1500, "术语表内容过短，疑似占位")

    def test_every_core_term_has_its_own_section(self):
        missing = [t for t in CORE_TERMS if not self._section_of(t)]
        self.assertEqual(missing, [], "以下核心术语没有独立定义节：%s" % missing)

    def test_every_core_term_marks_avoided_synonyms(self):
        missing = [t for t in CORE_TERMS if "_Avoid_" not in self._section_of(t)]
        self.assertEqual(missing, [], "以下术语缺少 _Avoid_ 标注：%s" % missing)

    def test_terms_cross_reference_each_other(self):
        # 互引用用 **粗体**；每条术语至少一处、整体应远超术语条数
        self.assertGreaterEqual(self.text.count("**"), len(CORE_TERMS) * 2)
        linked = [
            t for t in CORE_TERMS
            if "**%s**" % t in self.text or "**%s（" % t in self.text
        ]
        self.assertGreaterEqual(len(linked), 5, "术语之间几乎互不引用，术语表形同孤岛")

    def test_glossary_stays_out_of_implementation_details(self):
        for forbidden in (".json", ".sqlite3", ".py", "src/", "tests/", "literature_manager"):
            self.assertNotIn(forbidden, self.text, "术语表混入了实现细节：%s" % forbidden)


class AdrStructure(unittest.TestCase):
    """三份 ADR 必须短小，并讲清背景/决定/理由/权衡。"""

    EXPECTED = {
        "0001-integrated-portable-suite.md": (
            "doi_finder_data",
            "dofe_settings.json",
            "dofe_metadata.json",
            "dofe_technical.log",
            "GROBID",
            "LLM",
        ),
        "0002-bibrecord-metadata-precedence.md": (
            "BibRecord",
            "River Valley",
            "review",
            "内嵌",
        ),
        "0003-configurable-pipeline-with-approval-gate.md": (
            "Two-Stage Mode",
            "Unattended Mode",
            "审批",
            "短路",
            "双重校验",
        ),
    }

    def test_adr_directory_exists_and_is_not_cluttered(self):
        self.assertTrue(ADR_DIR.is_dir(), "docs/adr 目录缺失")
        names = sorted(p.name for p in ADR_DIR.glob("*.md"))
        for name in self.EXPECTED:
            self.assertIn(name, names)
        self.assertLessEqual(len(names), 6, "ADR 目录混入了本票之外的文档：%s" % names)

    def test_each_adr_has_required_sections_and_is_short(self):
        for name in self.EXPECTED:
            with self.subTest(adr=name):
                text = (ADR_DIR / name).read_text(encoding="utf-8")
                for heading in ("## 背景", "## 决定", "## 理由", "## 权衡"):
                    self.assertIn(heading, text, "%s 缺少 %s 段" % (name, heading))
                lines = [line for line in text.splitlines() if line.strip()]
                self.assertGreaterEqual(len(lines), 15, "%s 过于单薄" % name)
                self.assertLessEqual(len(lines), 120, "%s 过长，ADR 应短小精悍" % name)
                self.assertIn("已接受", text, "%s 缺少状态标注" % name)

    def test_each_adr_states_its_specific_decision(self):
        for name, keywords in self.EXPECTED.items():
            with self.subTest(adr=name):
                text = (ADR_DIR / name).read_text(encoding="utf-8")
                for keyword in keywords:
                    self.assertIn(keyword, text, "%s 未提及关键决策要素：%s" % (name, keyword))


class SyncScriptStaticChecks(unittest.TestCase):
    """脚本参数与保护清单的静态核对（真正的行为由端到端用例验证）。"""

    def test_sync_script_exists_and_is_utf8_bom(self):
        self.assertTrue(SYNC_SCRIPT.is_file(), "tools/sync_portable_dist.ps1 缺失")
        raw = SYNC_SCRIPT.read_bytes()
        # Windows PowerShell 5.1 只有见到 BOM 才按 UTF-8 解析，否则中文摘要会乱码
        self.assertEqual(raw[:3], b"\xef\xbb\xbf", "脚本缺少 UTF-8 BOM，PS 5.1 下中文会乱码")
        self.assertNotEqual(raw[:6], b"\xef\xbb\xbf\xef\xbb\xbf", "脚本存在重复 BOM")

    def test_sync_script_declares_expected_parameters_and_flags(self):
        text = SYNC_SCRIPT.read_text(encoding="utf-8-sig")
        for flag in ("/MIR", "/XD", "/XF", "/R:2", "/W:1", "/NFL", "/NDL", "/NP", "/L"):
            self.assertIn("'" + flag + "'", text, "未按票面使用 robocopy 参数 %s" % flag)
        for name in PROTECTED_DIRS:
            self.assertIn("'" + name + "'", text, "保护清单缺少用户数据目录 %s" % name)
        self.assertIn("'.litman.lock'", text)
        self.assertIn("$DryRun", text)
        self.assertIn("[switch]$DryRun", text)

    def test_sync_script_translates_robocopy_failure_codes(self):
        text = SYNC_SCRIPT.read_text(encoding="utf-8-sig")
        self.assertIn("-ge 8", text, "未把 robocopy 退出码 8 及以上判为失败")

    def test_batch_entry_point_forwards_to_powershell_script(self):
        self.assertTrue(SYNC_BAT.is_file(), "承诺的根目录便捷入口缺失")
        raw = SYNC_BAT.read_bytes()
        text = raw.decode("gbk", "replace")
        self.assertIn("tools\\sync_portable_dist.ps1", text)
        self.assertIn("-ExecutionPolicy Bypass", text)
        self.assertIn("set /p", text.lower(), "缺少交互输入目标目录的分支")
        self.assertIn("%~1", text, "缺少命令行传参分支")


@unittest.skipUnless(POWERSHELL, "需要 Windows PowerShell 才能实测 robocopy 同步")
class PortableSyncEndToEnd(unittest.TestCase):
    """在两个临时目录之间真跑 robocopy，验证增/改/删与用户数据红线。"""

    def setUp(self):
        self._src_td = tempfile.TemporaryDirectory(prefix="lm_v2t0_src_")
        self._dst_td = tempfile.TemporaryDirectory(prefix="lm_v2t0_dst_")
        self.addCleanup(self._src_td.cleanup)
        self.addCleanup(self._dst_td.cleanup)
        self.src = Path(self._src_td.name)
        self.dst = Path(self._dst_td.name)

    # -------------------------------------------------- helpers
    def _seed_source(self):
        (self.src / "_internal" / "sub").mkdir(parents=True, exist_ok=True)
        (self.src / "LiteratureManager.exe").write_bytes(b"MZ-fake-portable-exe-v1")
        (self.src / "_internal" / "base_library.zip").write_bytes(b"PK\x03\x04" + b"A" * 60)
        (self.src / "_internal" / "sub" / "old_module.pyd").write_bytes(b"\x11" * 48)

    def _seed_user_data(self, root: Path) -> dict:
        """在目标目录预置 7 个受保护目录内的文件，返回 {相对路径: 原始字节}。"""
        payloads = {
            "config/settings.json": b'{"libraries": ["D:\\\\Papers\\\\Physics"]}',
            "data/litman.sqlite3": b"SQLite format 3\x00" + b"D" * 128,
            "backups/b.sqlite3": b"SQLite format 3\x00" + b"B" * 64,
            "temp/t.tmp": b"partial-download-bytes",
            "reports/r.txt": "运行报告：本次同步未触碰用户数据".encode("utf-8"),
            "logs/l.log": b"2026-11-27 INFO started\r\n",
            "cache/c.json": b'{"key": "value"}',
        }
        written = {}
        for rel, content in payloads.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            written[rel] = content
        return written

    def _run_sync(self, *extra, target=None, source=None):
        cmd = [
            POWERSHELL,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(SYNC_SCRIPT),
            "-Source",
            str(source if source is not None else self.src),
            "-Target",
            str(target if target is not None else self.dst),
            *extra,
        ]
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=300,
        )

    def _assert_user_data_intact(self, expected: dict):
        for rel, content in expected.items():
            path = self.dst / rel
            with self.subTest(file=rel):
                self.assertTrue(path.is_file(), "用户数据被删除：%s" % rel)
                self.assertEqual(path.read_bytes(), content, "用户数据被改写：%s" % rel)

    # -------------------------------------------------- cases
    def test_first_sync_mirrors_program_tree(self):
        self._seed_source()
        result = self._run_sync()
        self.assertEqual(result.returncode, 0, result.stdout.decode("utf-8", "replace"))

        self.assertEqual((self.dst / "LiteratureManager.exe").read_bytes(), b"MZ-fake-portable-exe-v1")
        self.assertTrue((self.dst / "_internal" / "base_library.zip").is_file())
        self.assertTrue((self.dst / "_internal" / "sub" / "old_module.pyd").is_file())

    def test_incremental_sync_applies_add_modify_and_delete(self):
        self._seed_source()
        first = self._run_sync()
        self.assertEqual(first.returncode, 0, first.stdout.decode("utf-8", "replace"))

        # 改 1 个、加 1 个、删 1 个（并显式推动 mtime，避免同秒被 robocopy 判为未变）
        modified = self.src / "_internal" / "base_library.zip"
        modified.write_bytes(b"PK\x03\x04" + b"Z" * 200)
        future = modified.stat().st_mtime + 120
        os.utime(modified, (future, future))
        (self.src / "_internal" / "new_module.pyd").write_bytes(b"\x22" * 24)
        (self.src / "_internal" / "sub" / "old_module.pyd").unlink()

        second = self._run_sync()
        self.assertEqual(second.returncode, 0, second.stdout.decode("utf-8", "replace"))

        self.assertEqual(
            (self.dst / "_internal" / "base_library.zip").read_bytes(),
            b"PK\x03\x04" + b"Z" * 200,
            "修改过的文件没有同步到目标",
        )
        self.assertTrue((self.dst / "_internal" / "new_module.pyd").is_file(), "新增文件未复制")
        self.assertFalse(
            (self.dst / "_internal" / "sub" / "old_module.pyd").exists(),
            "源中已删除的程序文件仍残留在目标（镜像未生效）",
        )

    def test_user_data_directories_survive_mirror(self):
        expected = self._seed_user_data(self.dst)
        lock = self.dst / ".litman.lock"
        lock.write_bytes(b"pid=4242")
        # 旧版本残留：位于程序区，理应被镜像清掉——用来证明"没删"不是因为镜像没生效
        stray = self.dst / "_internal" / "stray_old.dll"
        stray.parent.mkdir(parents=True, exist_ok=True)
        stray.write_bytes(b"\x00" * 8)
        self._seed_source()

        result = self._run_sync()
        self.assertEqual(result.returncode, 0, result.stdout.decode("utf-8", "replace"))

        self._assert_user_data_intact(expected)
        self.assertTrue(lock.is_file(), "运行锁文件 .litman.lock 被镜像逻辑删除")
        self.assertEqual(lock.read_bytes(), b"pid=4242")
        self.assertFalse(stray.exists(), "程序区的旧残留没有被镜像清除，同步可能未真正生效")

        # 七个目录本身也必须仍在
        for name in PROTECTED_DIRS:
            with self.subTest(directory=name):
                self.assertTrue((self.dst / name).is_dir(), "用户数据目录被删除：%s" % name)

    def test_dry_run_leaves_disk_untouched(self):
        self._seed_source()
        self._seed_user_data(self.dst)
        first = self._run_sync()
        self.assertEqual(first.returncode, 0, first.stdout.decode("utf-8", "replace"))
        before = _snapshot(self.dst)

        modified = self.src / "_internal" / "base_library.zip"
        modified.write_bytes(b"PK\x03\x04" + b"Y" * 300)
        future = modified.stat().st_mtime + 240
        os.utime(modified, (future, future))
        (self.src / "_internal" / "another.pyd").write_bytes(b"\x33" * 12)
        (self.src / "_internal" / "sub" / "old_module.pyd").unlink()

        dry = self._run_sync("-DryRun")
        self.assertEqual(dry.returncode, 0, dry.stdout.decode("utf-8", "replace"))
        self.assertEqual(_snapshot(self.dst), before, "预演模式改动了磁盘")

    def test_rejects_identical_source_and_target(self):
        self._seed_source()
        result = self._run_sync(target=self.src)
        self.assertEqual(result.returncode, 2, "同一路径未被拒绝")
        self.assertTrue((self.src / "LiteratureManager.exe").is_file())

    def test_rejects_source_without_executable(self):
        (self.src / "_internal").mkdir(parents=True, exist_ok=True)
        result = self._run_sync()
        self.assertEqual(result.returncode, 2, "缺少 LiteratureManager.exe 的源目录未被拒绝")
        self.assertEqual(list(self.dst.rglob("*")), [], "参数校验失败时仍改动了目标目录")

    def test_batch_entry_point_runs_dry_run_end_to_end(self):
        """根目录 .bat 是给人双击/拖拽用的入口，必须真的能把参数转给脚本。"""
        self._seed_source()
        proc = subprocess.run(
            ["cmd.exe", "/c", str(SYNC_BAT), str(self.dst), "--dry-run"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=300,
        )
        output = proc.stdout.decode("gbk", "replace")
        self.assertEqual(proc.returncode, 0, output)
        self.assertEqual(list(self.dst.rglob("*")), [], "预演经由 .bat 调用后仍改动了磁盘")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
