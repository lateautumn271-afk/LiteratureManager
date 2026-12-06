"""运行诊断日志：``<便携根>/logs/litman.log``。

这个模块只回答一个问题——**用户点 `×` 关掉窗口之后，下一次该去哪里找线索**。
所以它必须满足三条硬约束：

1. **只写"发生了什么"，绝不知道"密钥是什么"**。所有形如
   ``api_key=...`` / ``token: ...`` / ``Bearer ...`` 的片段都会被打成 ``***``；
   URL 里的 userinfo（``http://user:pw@host``）整段抹掉。写日志本身不能成为
   泄露通道，这是和 `acquisition.sources.sanitize_url` 同一条纪律。
2. **写不进去就算了**。便携根只读、磁盘满、被杀软锁住——任何一种情况都只返回
   ``None``，绝不把异常抛回界面。
3. **不会无限长大**。单文件超过 5 MiB 轮转一份 ``.1``，留最近两轮足够定位问题。

调用方：`pipeline/orchestrator.py` 的收尾事件、`acquisition/source_registry.py`
的来源审计，以及各后台 worker 的 `except` 分支。（v3.1 Wave 11 删除了 TUI
工作台，本模块本身与界面无关，只写 `<便携根>/logs/litman.log`。）
"""

from __future__ import annotations

import os
import re
import threading
from datetime import datetime
from pathlib import Path

LOG_FILENAME = "litman.log"
MAX_BYTES = 5 * 1024 * 1024

_LOCK = threading.Lock()

# key=value / key: value 形式的凭证，值整段吃掉。
_SECRET_ASSIGN = re.compile(
    r"(?i)\b(api[_-]?key|apikey|token|secret|password|passwd|credential|"
    r"s2[_-]?key|s2key)\b(\s*[:=]\s*)([^\s,;\"'&]+)")
# URL userinfo：scheme://user:pw@host → scheme://***@host
_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^/\s@]+@")
# Authorization 头被误贴进日志的情况。
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=\-]{8,}")


def redact(text) -> str:
    """把一行文本里的凭证痕迹抹平；纯文本输入永不抛异常。"""
    if text is None:
        return ""
    value = str(text)
    value = _USERINFO.sub(r"\1***@", value)
    value = _BEARER.sub(r"\1 ***", value)
    value = _SECRET_ASSIGN.sub(r"\1\2***", value)
    return value


def _log_path(root_or_paths) -> Path | None:
    if root_or_paths is None:
        return None
    logs = getattr(root_or_paths, "logs", None)
    if logs is not None:
        return Path(logs) / LOG_FILENAME
    return Path(root_or_paths) / "logs" / LOG_FILENAME


def _rotate_if_needed(path: Path) -> None:
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size <= MAX_BYTES:
        return
    backup = path.with_name(path.name + ".1")
    try:
        backup.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        os.replace(path, backup)
    except OSError:
        pass


def write_runtime_log(root_or_paths, level: str, event: str, detail: str = "") -> Path | None:
    """追加一行诊断日志并返回日志路径；任何失败都静默返回 ``None``。

    ``root_or_paths`` 可以是便携根 ``Path``，也可以是 ``PortablePaths``。
    """
    path = _log_path(root_or_paths)
    if path is None:
        return None
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    line = "%s [pid %d] %-7s %s" % (
        stamp, os.getpid(), str(level or "INFO").upper()[:7], redact(event))
    if detail:
        line += " | " + redact(detail)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            _rotate_if_needed(path)
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(line + "\n")
        return path
    except Exception:  # noqa: BLE001 - 日志写不进去绝不能影响主流程
        return None
