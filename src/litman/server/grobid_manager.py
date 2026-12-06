"""GROBID 的「状态 + 静默启动」小模块（V3.1 Wave 8）。

GROBID 是可选外挂（ADR-0001 / Q3）：没有它，PDF 解析退回内置文本层，主流程照
样跑完。但"可选"不等于"只能靠用户自己去双击 bat"——那样每次换机都要重来一遍，
而且失败时没人知道为什么。这里只做三件小事，且都必须是静默的：

* **只回答在不在**：探测走 ``detect_grobid_status``（只探回环），异常一律吞掉；
* **后台起，不弹窗**：Windows 上带 ``CREATE_NO_WINDOW``，stdout/stderr 全部重
  定向到 ``logs/grobid.log``，绝不用 ``shell=True``（参数注入面为零）；
* **可重复调用**：已经活着就直接报 ``already_running``；刚起过还在宽限期内就报
  ``already_starting``，不会因为界面轮询就一次拉起十个 JVM。

进程用 ``CREATE_NEW_PROCESS_GROUP`` 起，所以它不随 LitMan 退出而死——GROBID 是
常驻服务，重启界面不该顺带重启它。
"""

from __future__ import annotations

import os
import subprocess  # noqa: S404 - 启动的是用户自己指定的本机程序
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from ..portable import DEFAULT_GROBID_AUTO_START, DEFAULT_GROBID_BASE

#: 一个新进程在这段时间内算"正在启动"：重复点击不会拉起第二个 JVM。
STARTUP_GRACE_SECONDS = 60.0
LOG_NAME = "grobid.log"


class GrobidStartError(RuntimeError):
    """启动失败，带一个可翻译的错误码。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


def _stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _strip_outer_quotes(text: str) -> str:
    """资源管理器「复制路径」会给路径套引号，用户往往连引号一起粘进来。"""
    value = str(text or "").strip()
    for _ in range(2):
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1].strip()
        else:
            break
    return value


def _argv_for(target: Path) -> list:
    """脚本按类型挑解释器；可执行文件直接跑。"""
    suffix = target.suffix.casefold()
    if suffix in (".bat", ".cmd"):
        return ["cmd.exe", "/c", str(target)]
    if suffix == ".ps1":
        return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(target)]
    return [str(target)]


def default_starter(argv, *, cwd: str, log_path: Path):
    """真正把进程拉起来的那一步（可注入，测试里换成假的）。"""
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = log_path.open("a", encoding="utf-8", errors="replace")
    try:
        handle.write("\n[litman] %s 启动 GROBID：%s\n" % (_stamp(), " ".join(argv)))
        handle.flush()
        kwargs = {
            "cwd": cwd,
            "stdin": subprocess.DEVNULL,
            "stdout": handle,
            "stderr": subprocess.STDOUT,
            "shell": False,
            "close_fds": True,
        }
        if sys.platform == "win32":
            # 不弹黑窗 + 独立进程组：界面重启不影响这个常驻服务。
            kwargs["creationflags"] = (subprocess.CREATE_NO_WINDOW
                                       | subprocess.CREATE_NEW_PROCESS_GROUP)
        return subprocess.Popen(argv, **kwargs)  # noqa: S603 - argv 已拆好，无 shell
    finally:
        # 子进程已经继承了句柄；父进程留着只会占住日志文件。
        handle.close()


class GrobidManager:
    def __init__(self, portable_root, *, starter=None) -> None:
        self.portable_root = Path(portable_root)
        self._starter = starter or default_starter
        self._lock = threading.Lock()
        self._process = None
        self._started_at = 0.0

    # -- state ------------------------------------------------------------
    def log_path(self) -> Path:
        return self.portable_root / "logs" / LOG_NAME

    def _alive(self) -> bool:
        process = self._process
        if process is None:
            return False
        try:
            return process.poll() is None
        except Exception:  # noqa: BLE001 - 假进程也必须能回答"还活着吗"
            return False

    def _starting(self) -> bool:
        if not self._alive():
            return False
        return (time.monotonic() - self._started_at) < STARTUP_GRACE_SECONDS

    # -- views ------------------------------------------------------------
    @staticmethod
    def _safe_probe(probe_fn) -> dict:
        try:
            probe = probe_fn() if callable(probe_fn) else {}
        except Exception as exc:  # noqa: BLE001 - 探测失败只是"不可用"
            return {"available": False, "base": "", "detail": str(exc)}
        return probe if isinstance(probe, dict) else {}

    def _view(self, config, probe: dict, *, starting=None) -> dict:
        base = str(getattr(config, "grobid_base", "") or DEFAULT_GROBID_BASE)
        launch_cmd = str(getattr(config, "grobid_launch_cmd", "") or "").strip()
        return {
            "available": bool(probe.get("available")),
            "base": str(probe.get("base") or base),
            "detail": str(probe.get("detail") or ""),
            "launch_cmd": launch_cmd,
            "launch_configured": bool(launch_cmd),
            "auto_start": bool(getattr(config, "grobid_auto_start",
                                       DEFAULT_GROBID_AUTO_START)),
            "starting": self._starting() if starting is None else bool(starting),
            "log_path": str(self.log_path()),
        }

    def status(self, config, probe_fn) -> dict:
        return self._view(config, self._safe_probe(probe_fn))

    # -- start ------------------------------------------------------------
    def resolve_target(self, launch_cmd: str) -> Path:
        """校验并解析启动脚本：空 → E_GROBID_NO_CMD；不存在 → E_GROBID_CMD_MISSING。"""
        text = _strip_outer_quotes(launch_cmd)
        if not text:
            raise GrobidStartError("E_GROBID_NO_CMD",
                                   "未配置 GROBID 启动脚本或程序路径")
        candidate = Path(os.path.expandvars(text)).expanduser()
        if not candidate.is_absolute():
            # 相对路径一律相对便携根：start-grobid.bat 里常写 ../grobid/...
            candidate = self.portable_root / candidate
        try:
            target = candidate.resolve()
        except OSError as exc:
            raise GrobidStartError("E_GROBID_CMD_MISSING", str(exc)) from exc
        if not target.is_file():
            raise GrobidStartError("E_GROBID_CMD_MISSING", str(target))
        return target

    def start(self, config, probe_fn) -> dict:
        probe = self._safe_probe(probe_fn)
        if probe.get("available"):
            return dict(self._view(config, probe, starting=False), ok=True,
                        started=False, already_running=True, already_starting=False)

        target = self.resolve_target(str(getattr(config, "grobid_launch_cmd", "") or ""))
        with self._lock:
            # 锁内二次探测：并发的第二个请求不该再起一个 JVM。
            probe = self._safe_probe(probe_fn)
            if probe.get("available"):
                return dict(self._view(config, probe, starting=False), ok=True,
                            started=False, already_running=True, already_starting=False)
            if self._starting():
                return dict(self._view(config, probe, starting=True), ok=True,
                            started=False, already_running=False, already_starting=True)

            argv = _argv_for(target)
            try:
                process = self._starter(argv, cwd=str(target.parent),
                                        log_path=self.log_path())
            except OSError as exc:
                raise GrobidStartError("E_GROBID_LAUNCH_FAILED", str(exc)) from exc
            self._process = process
            self._started_at = time.monotonic()
            return dict(self._view(config, probe, starting=True), ok=True,
                        started=True, already_running=False, already_starting=False)
