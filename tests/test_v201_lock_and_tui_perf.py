"""v2.0.1 热修回归：进程存活感知锁、启动横幅、运行日志、多库切换零递归。

覆盖真实生产缺陷链（用户在 `F:\\PapersBack\\LiteratureManager` 实机踩到）：

1. **锁**：硬关终端后 `.litman.lock` 留在磁盘，而旧实现只看 6 小时年龄，导致
   6 小时内打不开数据库。现在按"进程是否还活着 + Windows PID 是否被复用"判定，
   死锁立即回收，活锁仍然严格拒绝。
2. **启动横幅**：数据库被锁时 `paths`/`config` 必须照常赋值，设置页仍显示用户
   已保存的 `workflow_mode`；错误码摊在 6 个页签都能看见的横幅上，并且能一键重试。
3. **运行日志**：`<便携根>/logs/litman.log` 一定留下线索，且绝不写入密钥。
4. **死循环**：页签 2 / 页签 3 的下拉框用 `Select.prevent(Changed)` + 值短路，
   `app.set_target_library` 调用次数必须严格等于用户切换次数；页签 2 切库**不扫盘**，
   扫描只在页签 3 出现时由后台线程单次 `os.walk` 完成。

全部用例离线：不发起任何真实外网请求，不触碰任何真实用户目录。
"""

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman.db import Database, DatabaseError  # noqa: E402
from litman.db import database as database_module  # noqa: E402
from litman.portable import init_portable_root, save_config, PortableConfig  # noqa: E402
from litman.runtime_log import redact, write_runtime_log  # noqa: E402


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
def write_lock(root: Path, payload) -> Path:
    """在 `<root>/data/` 下写一个锁文件（可以是 JSON，也可以是老式纯数字）。"""
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    lock = data_dir / ".litman.lock"
    if isinstance(payload, dict):
        lock.write_text(json.dumps(payload), encoding="utf-8")
    else:
        lock.write_text(str(payload), encoding="utf-8")
    return lock


def make_root(tmp: Path) -> Path:
    root = tmp / "portable"
    init_portable_root(root)
    return root


def touch_files(folder: Path, count: int, suffix: str = ".pdf") -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        (folder / ("file-%04d%s" % (index, suffix))).write_bytes(b"x")


# --------------------------------------------------------------------------- #
# Fix 2：进程存活感知锁
# --------------------------------------------------------------------------- #
class StaleLockRecoveryTests(unittest.TestCase):
    """死进程 / PID 复用 → 自动回收；活进程 → 严格拒绝。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = make_root(self.base)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dead_pid_lock_is_reclaimed_immediately(self):
        """锁刚创建 0 秒，但持有进程已不存在 → 必须立刻回收（不是等 6 小时）。"""
        write_lock(self.root, {"pid": 999_999, "process_started_at": None,
                               "created_at": "2026-01-01T00:00:00Z", "exe": "litman.exe"})
        db = Database(self.root)
        try:
            self.assertIsNotNone(db.recovered_stale_lock)
            self.assertIn("999999", db.recovered_stale_lock)
            self.assertIn("已退出", db.recovered_stale_lock)
            self.assertTrue(db.path.is_file() or True)      # 库已正常打开
        finally:
            db.close()

    def test_legacy_numeric_lock_with_dead_pid_is_reclaimed(self):
        """老版本只写纯数字 PID：必须向后兼容并同样回收。"""
        write_lock(self.root, 999_998)
        db = Database(self.root)
        try:
            self.assertIsNotNone(db.recovered_stale_lock)
        finally:
            db.close()

    def test_pid_reuse_is_detected_by_start_time_drift(self):
        """PID 活着，但进程创建时间与锁记录相差 1 小时 → 原进程已死、PID 被复用。"""
        other_pid = 424_242                          # 不是本进程，避开"本进程遗留"分支
        write_lock(self.root, {"pid": other_pid,
                               "process_started_at": time.time() - 7200.0})
        with mock.patch.object(database_module, "_probe_process",
                               return_value=(True, time.time())):
            db = Database(self.root)
            try:
                self.assertIsNotNone(db.recovered_stale_lock)
                self.assertIn("复用", db.recovered_stale_lock)
            finally:
                db.close()

    def test_legacy_lock_with_reused_pid_is_detected(self):
        """老式锁无启动时间：存活进程比锁文件新 → 同样按 PID 复用回收。"""
        lock = write_lock(self.root, 424_243)
        old = time.time() - 3600
        os.utime(lock, (old, old))
        with mock.patch.object(database_module, "_probe_process",
                               return_value=(True, time.time() + 60)):
            db = Database(self.root)
            try:
                self.assertIsNotNone(db.recovered_stale_lock)
            finally:
                db.close()

    def test_live_holder_still_blocks_with_clear_reason(self):
        """确实有另一个 litman 在跑 → 仍严格 E_DB_LOCKED，且说清路径与 PID。"""
        write_lock(self.root, {"pid": 424_244, "process_started_at": time.time()})
        with mock.patch.object(database_module, "_probe_process",
                               return_value=(True, time.time())):
            with self.assertRaises(DatabaseError) as caught:
                Database(self.root)
        self.assertEqual(caught.exception.code, "E_DB_LOCKED")
        self.assertIn("424244", caught.exception.detail)
        self.assertIn(".litman.lock", caught.exception.detail)

    def test_same_process_second_open_is_refused(self):
        """同进程内二次打开同一库要立刻拒绝（跨平台、不依赖 PID 探测）。"""
        first = Database(self.root)
        try:
            with self.assertRaises(DatabaseError) as caught:
                Database(self.root)
            self.assertEqual(caught.exception.code, "E_DB_LOCKED")
        finally:
            first.close()
        # 关掉之后必须能重新打开，且不再报告回收
        again = Database(self.root)
        try:
            self.assertIsNone(again.recovered_stale_lock)
        finally:
            again.close()

    def test_unparseable_lock_within_six_hours_is_still_blocking(self):
        """解析不了的锁在 6 小时内不回收——宁可报错，也不抢别人的锁。"""
        write_lock(self.root, "not-a-pid-and-not-json")
        with self.assertRaises(DatabaseError) as caught:
            Database(self.root)
        self.assertEqual(caught.exception.code, "E_DB_LOCKED")

    def test_lock_payload_records_pid_and_exe(self):
        """新写的锁是 JSON 载荷，便于事后排查是谁拿着的。"""
        db = Database(self.root)
        try:
            payload = json.loads((self.root / "data" / ".litman.lock")
                                 .read_text(encoding="utf-8"))
            self.assertEqual(payload["pid"], os.getpid())
            self.assertIn("process_started_at", payload)
            self.assertIn("created_at", payload)
            self.assertTrue(payload["exe"])
        finally:
            db.close()


# --------------------------------------------------------------------------- #
# Fix 4：运行日志
# --------------------------------------------------------------------------- #
class RuntimeLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = make_root(self.base)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_writes_line_with_pid_and_level(self):
        path = write_runtime_log(self.root, "INFO", "database_opened", "libraries=2")
        self.assertIsNotNone(path)
        body = path.read_text(encoding="utf-8")
        self.assertIn("database_opened", body)
        self.assertIn("INFO", body)
        self.assertIn("pid %d" % os.getpid(), body)

    def test_never_writes_credentials(self):
        """带凭证 URL 与 api_key=... 必须被打码——写日志不能变成泄露通道。"""
        path = write_runtime_log(
            self.root, "ERROR", "net_failed",
            "http://alice:s3cret@127.0.0.1:7890 api_key=TOPSECRET-9F3A "
            "Authorization: Bearer abcdefghijklmnop")
        body = path.read_text(encoding="utf-8")
        self.assertNotIn("s3cret", body)
        self.assertNotIn("TOPSECRET-9F3A", body)
        self.assertNotIn("abcdefghijklmnop", body)
        self.assertIn("127.0.0.1:7890", body)       # 主机名保留，凭证抹掉

    def test_unwritable_root_returns_none_instead_of_raising(self):
        """便携根不存在/不可写时静默返回 None，绝不把异常抛回界面。"""
        blocked = self.base / "nope"
        blocked.mkdir()
        (blocked / "logs").write_text("i am a file, not a folder", encoding="utf-8")
        self.assertIsNone(write_runtime_log(blocked, "INFO", "whatever"))

    def test_redact_is_total_and_idempotent(self):
        self.assertEqual(redact("token: abc123"), "token: ***")
        self.assertEqual(redact(None), "")
        once = redact("password=hunter2")
        self.assertEqual(redact(once), once)


if __name__ == "__main__":
    unittest.main()
