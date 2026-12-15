"""Stage-3 browser bridge for the desktop shell (V3.0-M2).

Stage-2 can only reach what the network sources expose. Everything it could not
archive lands in the unresolved manifest; the user then fetches those PDFs
through the campus network in a real Chrome window, drops them into
``staging_browser``, and this bridge claims them back through
``import_manual_directory`` — the same code path the CLI already uses, so
``archive_verified`` stays the single writer of ``SUCCESS``.

Boundaries kept here:

* every handler opens the database through :func:`litman.server.db_access.short_db`
  and releases it before responding, so the embedded terminal can run
  ``export`` / ``manual-import`` at any moment;
* the Chrome probe only ever touches ``127.0.0.1:<campus_chrome_port>`` with a
  250 ms timeout — never a remote host, never port 9222;
* launching Chrome is an injected callable, so the whole module is testable with
  zero processes started.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web

from litman.portable import PortableConfig, PortableError, init_portable_root, load_config

from . import db_access
from .http_utils import (
    BadJsonError,
    json_response as _json,
    read_json_dict,
    truthy as _truthy,
)
from .pty_manager import TerminalError, TerminalManager

STAGE3 = web.AppKey("stage3", object)

CHROME_PROBE_TIMEOUT = 0.25
CHROME_READY_TIMEOUT = 10.0
CHROME_READY_POLL = 0.15
MAX_TERMINAL_INPUT = 16 * 1024
STAGING_DIRNAME = "staging_browser"
MANIFEST_FILENAME = "unresolved.json"
CHROME_SCRIPT = "start-campus-chrome.ps1"
CHROME_PROFILE_DIRNAME = "chrome-profile"
CHROME_LOG_FILENAME = "chrome-launch.log"
FORBIDDEN_CHROME_PORTS = (9222,)

# The terminal gate. CodeBuddy paints an Ink UI and a raw Windows console paints
# ``PS C:\...>``; both are recognised after the colour codes are stripped.
#
# V3.1 Wave 7 widened this from "CodeBuddy or a console" to "any engine the user
# registered". A pattern here is a *readiness* signal only — the bridge sends the
# task text once and then hands the terminal back to the human, so a false
# positive costs a slightly early paste, while a false negative would deadlock
# the handoff until ``TERMINAL_READY_TIMEOUT``. Every engine pattern is therefore
# anchored on the product wordmark followed by the input caret, or on the bare
# caret glyph Codex/Claude paint at the end of their input box.
TERMINAL_READY_TIMEOUT = 12.0
TERMINAL_SUBMIT_DELAY = 0.18
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
PROMPT_PATTERNS = (
    re.compile(r"CodeBuddy[\s\S]{0,600}?>"),
    # Codex CLI: wordmark banner, or the ``›`` / ``❯`` caret it draws alone.
    re.compile(r"Codex[\s\S]{0,600}?>"),
    re.compile(r"[›❯][^\S\r\n]*$", re.MULTILINE),
    # Claude Code: the welcome box, then its ``>`` marker.
    re.compile(r"Claude[\s\S]{0,600}?>"),
    # OpenCode: lowercase wordmark in the TUI title bar.
    re.compile(r"opencode[\s\S]{0,600}?>", re.IGNORECASE),
    # A raw Windows console (PowerShell fallback included).
    re.compile(r"PS [^\r\n]{0,600}>"),
)

# Where Chrome and Edge live when the campus script is not deployed.
BROWSER_CANDIDATES = (
    ("chrome", "chrome.exe", r"Google\Chrome\Application\chrome.exe"),
    ("edge", "msedge.exe", r"Microsoft\Edge\Application\msedge.exe"),
)
BROWSER_ROOTS = ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
APP_PATHS_KEY = r"Software\Microsoft\Windows\CurrentVersion\App Paths"
APP_PATHS_HIVES = ("HKEY_CURRENT_USER", "HKEY_LOCAL_MACHINE")


class BridgeInputError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


class ChromeLaunchError(RuntimeError):
    """Raised by a launcher that could not even spawn a process."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class ChromeLaunchPlan:
    """Everything a launcher needs, resolved before the process starts."""

    mode: str                       # "script" (campus .ps1) | "builtin" (direct exe)
    port: int
    profile_dir: Path
    download_dir: Path
    script: Path | None = None
    browser: Path | None = None
    family: str = ""

    def as_dict(self) -> dict:
        return {"mode": self.mode, "port": self.port,
                "script": str(self.script or ""), "browser": str(self.browser or ""),
                "browser_family": self.family,
                "profile_dir": str(self.profile_dir),
                "download_dir": str(self.download_dir)}


@dataclass
class LaunchHandle:
    """What a launcher hands back so readiness can be polled without guessing."""

    process: object | None = None
    log_path: Path | None = None
    extra: dict = field(default_factory=dict)

    def poll(self):
        if self.process is None:
            return None
        try:
            return self.process.poll()
        except Exception:  # noqa: BLE001 - a broken handle must not 500 the panel
            return None

    def log_tail(self, limit: int = 600) -> str:
        if self.log_path is None:
            return ""
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""
        return text[-limit:]


def _float_or(value, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(fallback)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def prompt_ready(text: str) -> bool:
    cleaned = strip_ansi(text)
    return any(pattern.search(cleaned) for pattern in PROMPT_PATTERNS)


def _windows_creation_flags() -> int:
    """No console window, but a real process.

    ``DETACHED_PROCESS`` looks tempting and is silently fatal: PowerShell 5.1
    exits 0 without running a single line when it has no console, which is
    exactly the "clicked the button, nothing happened" bug this replaces.
    """
    if sys.platform != "win32":
        return 0
    return (getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))


def _app_paths_executable(exe_name: str) -> Path | None:
    """Read ``App Paths\\<exe>`` — the same lookup Windows' Run dialog uses."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:  # pragma: no cover - win32 always ships winreg
        return None
    for hive_name in APP_PATHS_HIVES:
        hive = getattr(winreg, hive_name, None)
        if hive is None:  # pragma: no cover - defensive
            continue
        try:
            with winreg.OpenKey(hive, "%s\\%s" % (APP_PATHS_KEY, exe_name)) as key:
                value, _kind = winreg.QueryValueEx(key, "")
        except OSError:
            continue
        candidate = Path(str(value).strip().strip('"'))
        if candidate.is_file():
            return candidate
    return None


def resolve_browser() -> tuple[str, Path] | None:
    """First installed Chrome, then Edge. ``None`` when neither exists."""
    for family, exe_name, relative in BROWSER_CANDIDATES:
        found = _app_paths_executable(exe_name)
        if found is not None:
            return family, found
        for root in BROWSER_ROOTS:
            base = (os.environ.get(root) or "").strip()
            if not base:
                continue
            candidate = Path(base) / relative
            try:
                if candidate.is_file():
                    return family, candidate
            except OSError:
                continue
    return None


def _section(payload: dict, key: str) -> dict:
    value = payload.get(key)
    if not isinstance(value, dict):
        value = {}
        payload[key] = value
    return value


def prepare_profile(profile_dir: Path, download_dir: Path) -> Path | None:
    """Seed ``Default/Preferences`` so PDFs land in staging and open externally.

    Chrome treats a fresh ``--user-data-dir`` as a brand-new install: it asks for
    a default browser, shows the welcome tab, and keeps PDFs inside the built-in
    viewer where the staging directory never sees them. Writing these keys before
    the first start removes all three surprises. A locked or unreadable profile
    is ignored on purpose — launching matters more than prettifying it.
    """
    prefs = profile_dir / "Default" / "Preferences"
    payload: dict = {}
    try:
        if prefs.is_file():
            loaded = json.loads(prefs.read_text(encoding="utf-8") or "{}")
            if isinstance(loaded, dict):
                payload = loaded
    except (OSError, ValueError):
        payload = {}
    download = _section(payload, "download")
    download["default_directory"] = str(download_dir)
    download["prompt_for_download"] = False
    download["directory_upgrade"] = True
    download["open_pdf_in_system_reader"] = True
    _section(payload, "savefile")["default_directory"] = str(download_dir)
    _section(payload, "plugins")["always_open_pdf_externally"] = True
    # Forced, not defaulted: a profile left behind by a killed Chrome keeps
    # exit_type="Crashed" and greets the user with a restore bubble.
    _section(payload, "profile")["exit_type"] = "Normal"
    # 机构 SSO（CARSI / 校园统一认证）的登录态活在会话 Cookie 里。Chrome 默认
    # 不恢复上次会话，关一次窗口就得重新登录一次；打开 restore_on_startup 让
    # 它把 Cookies / Login Data 一并带回来。只写这一个键，绝不重建或覆盖既有
    # Cookies、Login Data 文件 —— 那是用户已经登录成功的凭证。
    _section(payload, "session")["restore_on_startup"] = 1
    try:
        prefs.parent.mkdir(parents=True, exist_ok=True)
        prefs.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        return None
    return prefs


def _default_launch(plan: ChromeLaunchPlan) -> LaunchHandle:
    """Start the campus script, or Chrome/Edge directly, and keep its log."""
    log_path = plan.profile_dir.parent / CHROME_LOG_FILENAME
    try:
        plan.profile_dir.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        log_path = None

    if plan.mode == "script":
        script = Path(plan.script) if plan.script else Path("")
        argv = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(script), "-Port", str(plan.port)]
        cwd = str(script.parent) if str(script) else str(plan.profile_dir.parent)
    else:
        if plan.browser is None:  # pragma: no cover - the plan builder guarantees it
            raise ChromeLaunchError("E_CHROME_NO_BROWSER")
        prepare_profile(plan.profile_dir, plan.download_dir)
        argv = [
            str(plan.browser),
            "--remote-debugging-port=%d" % plan.port,
            "--remote-debugging-address=127.0.0.1",
            "--user-data-dir=%s" % plan.profile_dir,
            "--no-first-run",
            "--no-default-browser-check",
            "--restore-last-session",
            "--disable-features=Translate,MediaRouter",
            "--disable-background-networking",
            "about:blank",
        ]
        cwd = str(plan.profile_dir.parent)

    flags = _windows_creation_flags()
    try:
        if log_path is not None:
            with open(log_path, "wb") as log:
                process = subprocess.Popen(  # noqa: S603,S607 - fixed argv
                    argv, cwd=cwd, creationflags=flags, close_fds=True,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        else:  # pragma: no cover - only when the campus dir is unwritable
            process = subprocess.Popen(  # noqa: S603,S607
                argv, cwd=cwd, creationflags=flags, close_fds=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE)
    except OSError as exc:
        raise ChromeLaunchError("E_CHROME_LAUNCH", str(exc)) from exc
    return LaunchHandle(process=process, log_path=log_path,
                        extra={"argv": argv, "mode": plan.mode})


async def _read_json(request: web.Request) -> dict:
    """请求体解析走 http_utils；错误类型仍是本模块的 ``BridgeInputError``。"""
    try:
        return await read_json_dict(request)
    except BadJsonError:
        raise BridgeInputError("E_BAD_JSON") from None
def _port_open(port: int, timeout: float = CHROME_PROBE_TIMEOUT) -> bool:
    """Loopback-only TCP probe. Nothing else is ever contacted."""
    import socket

    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def _pdf_count(directory: Path) -> int:
    try:
        return sum(1 for path in directory.glob("*.pdf") if path.is_file())
    except OSError:
        return 0


def stage3_prompt(*, manifest: Path, staging: Path, port: int) -> str:
    """The one-line instruction the terminal needs; no secrets, no URLs off-loopback.

    Deliberately single-line: it is pasted into an Ink TUI, where a newline is
    an Enter keypress. The ordering advice mirrors ``PUBLISHER_EXECUTION_ORDER``
    — finish the publishers that rarely challenge a session, skip whatever asks
    for a login/captcha/terms click, and report that residue once at the end
    instead of stalling on the first hard one.
    """
    return ("使用 campus-literature-download 技能，先看清单里的 publisher_groups："
            "按 tier 先做 low_friction（springer、nature、cup、rsc、ieee、aps、acm、oup、sage、iop、jstor），"
            "再做 human_likely（wiley、elsevier、pnas、taylor_francis、acs、science、unknown）；"
            "用校园网 Chrome 调试端口 127.0.0.1:%d 打开 %s 里每条的 landing_url，"
            "PDF 存到 %s，文件名用 suggested_filename；"
            "遇到登录、条款确认或人机验证时记录该条并跳过，继续处理其它出版商，不要反复重试或等待；"
            "全部跑完后集中列出仍需人工处理的出版商与篇数，并在最后单独输出一行 "
            "[LM_ATTENTION] publisher=<出版商> count=<篇数> reason=<login|terms|captcha|blocked> | <一句话说明>；"
            "完成后我点『批量校验归档』。"
            % (port, manifest, staging))


#: Pass 2 的默认口径：不点名出版商时就说"剩下的全部"。
RESUME_PUBLISHERS_FALLBACK = "清单里仍未落盘的全部出版商"


def stage3_resume_prompt(*, manifest: Path, staging: Path, port: int,
                         publishers: str = "") -> str:
    """人工验证完验证码/登录之后，第二轮的提示词（Pass 2）。

    和 ``stage3_prompt`` 一样必须单行（Ink TUI 里换行就是回车）。区别只有两点：
    已经落盘的文件不再重下、已经过手的那一步不再交给模型去"想办法"。
    本函数只生成一句话，**不做任何自动点击、自动等待或验证绕过**。
    """
    who = str(publishers or "").strip() or RESUME_PUBLISHERS_FALLBACK
    return ("使用 campus-literature-download 技能做第二轮补齐（Pass 2）："
            "先看 %s 的 publisher_groups，跳过 %s 里已经存在同名 PDF 的条目；"
            "本轮重点重试：%s；"
            "验证码与机构登录已经由我在 Chrome 里人工完成，"
            "用校园网 Chrome 调试端口 127.0.0.1:%d 继续打开这些 landing_url，"
            "PDF 仍存到 %s，文件名仍用 suggested_filename；"
            "若又出现新的人机验证或条款确认，仍然记录该条并跳过，不要自动点击、不要等待、不要反复重试；"
            "跑完后集中列出仍需人工处理的出版商与篇数，并在最后单独输出一行 "
            "[LM_ATTENTION] publisher=<出版商> count=<篇数> reason=<login|terms|captcha|blocked> | <一句话说明>；"
            "完成后我点『批量校验归档』。"
            % (manifest, staging, who, port, staging))


# --------------------------------------------------------------------------- #
# attention: Stage-3 output -> desktop toast + in-app banner
# --------------------------------------------------------------------------- #
ATTENTION_MARKER = "[LM_ATTENTION]"
ATTENTION_COOLDOWN = 15.0
MAX_NOTIFY_TITLE = 120
MAX_NOTIFY_MESSAGE = 400
#: 桌面卡片按钮文案。默认中文；``ui_language=en`` 时整张卡片换英文。
TOAST_LABELS_ZH = {"yes": "是（回到页面）", "no": "否（稍后）"}
TOAST_LABELS_EN = {"yes": "Open Chrome", "no": "Later"}
# 窄终端会把一行 [LM_ATTENTION] 折成多行：最多接 4 段续行就必须落地，
# 不能因为等一个永远不来的句号而把提醒吞掉。
ATTENTION_WRAP_LINES = 4
ATTENTION_PARAGRAPH_MARKS = ("✓", "✔", ">", "•", "→", "…", "——")
ATTENTION_CARRY_LIMIT = 400

_ATTENTION_LINE = re.compile(r"\[LM_ATTENTION\](?P<body>[^\r\n]*)")
_ATTENTION_KV = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=([^\s|]*)")
# 提示词回显：``publisher=<出版商> count=<篇数> reason=<login|...>``。
# 那是模板，不是运行结果，绝不能当成真提醒弹出来。
_ATTENTION_PLACEHOLDER = re.compile(r"<[^<>]{1,80}>")


def _attention_is_complete(line: str) -> bool:
    """``|`` 之后还有正文，才算一句能交给用户看的话。"""
    _, separator, tail = (line or "").partition("|")
    return bool(separator) and bool(tail.strip())


def _attention_is_bare(line: str) -> bool:
    """只有标记、没有任何键值：伙伴脚本的最小输出，也照样弹提醒。"""
    body = (line or "").split(ATTENTION_MARKER, 1)[-1]
    return "=" not in body and "|" not in body


def _attention_breaks_paragraph(line: str) -> bool:
    """空行或 TUI 的段落符号表示上一条逻辑行已经结束。"""
    stripped = (line or "").strip()
    return not stripped or stripped.startswith(ATTENTION_PARAGRAPH_MARKS)


def _clip(text, limit: int) -> str:
    """Trim untrusted text and drop control characters (never strip to empty)."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()
    return cleaned[:limit]


def parse_attention_line(line: str) -> dict | None:
    """Parse ``[LM_ATTENTION] publisher=wiley count=3 reason=captcha | 说明``.

    Missing keys are fine — the marker alone is enough to raise the banner, and
    a partner script that only knows the marker still gets through.
    """
    match = _ATTENTION_LINE.search(line or "")
    if match is None:
        return None
    head, _, tail = match.group("body").partition("|")
    fields = {key.lower(): value.strip() for key, value in _ATTENTION_KV.findall(head)}
    # 提示词本身会被 Ink TUI 回显一遍，里面写的是 ``publisher=<出版商>``。
    # 模板占位符不是运行结果：直接忽略，绝不弹提醒。``reason=<login|captcha>``
    # 里的 ``|`` 会把 KV 切成半截，所以除了成对括号，还要拦住单个尖括号。
    if ("<" in head or ">" in head) or _ATTENTION_PLACEHOLDER.search(head):
        return None
    raw_count = fields.get("count", "")
    try:
        count = max(0, int(raw_count))
    except (TypeError, ValueError):
        count = 0
    return {
        # 80 而不是 40：多出版商列表（elsevier,science,taylor_francis,wiley,acs）
        # 会被 40 一刀截断，剩下半个出版商名字比不显示更糟。
        "publisher": _clip(fields.get("publisher", ""), 80) or "unknown",
        "count": count,
        "reason": _clip(fields.get("reason", ""), 40) or "unknown",
        "message": _clip(tail, MAX_NOTIFY_MESSAGE),
    }


# -- Win32: which process owns the campus debug port, and its main window ---- #


def _tcp_listener_pid(port: int) -> int | None:
    """Owning PID of the socket listening on ``127.0.0.1:port`` (stdlib ctypes).

    Port-based on purpose: it identifies *our* Chrome (the one we launched with
    ``--remote-debugging-port``) and can never latch onto the user's everyday
    browser, which does not expose a debug port at all.
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    af_inet = 2
    table_owner_pid_listener = 3
    iphlpapi = ctypes.WinDLL("iphlpapi.dll")
    size = wintypes.DWORD(0)
    iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, af_inet,
                                 table_owner_pid_listener, 0)
    if size.value <= 0:
        return None
    buffer = ctypes.create_string_buffer(size.value)
    if iphlpapi.GetExtendedTcpTable(buffer, ctypes.byref(size), False, af_inet,
                                    table_owner_pid_listener, 0) != 0:
        return None
    rows = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD))[0]
    base = ctypes.addressof(buffer) + ctypes.sizeof(wintypes.DWORD)
    row_type = wintypes.DWORD * 6          # MIB_TCPROW_OWNER_PID
    stride = ctypes.sizeof(row_type)
    for index in range(int(rows)):
        row = row_type.from_address(base + index * stride)
        # dwLocalPort keeps the 16-bit port in network byte order.
        local_port = ((row[2] & 0xFF) << 8) | ((row[2] >> 8) & 0xFF)
        if local_port == int(port):
            return int(row[5])
    return None


def _main_window(pid: int) -> tuple[int, str] | None:
    """First visible, titled top-level window owned by ``pid``."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    found: list = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _visit(hwnd, _lparam):  # noqa: ANN001 - Win32 callback signature
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid or not user32.IsWindowVisible(hwnd):
            return True
        length = int(user32.GetWindowTextLengthW(hwnd) or 0)
        if length <= 0:
            return True
        title = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title, length + 1)
        found.append((int(hwnd), title.value))
        return True

    user32.EnumWindows(_visit, 0)
    return found[0] if found else None


def _force_foreground(hwnd: int) -> None:
    """Restore + raise a window the way a user click would."""
    import ctypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    sw_restore = 9
    asfw_any = -1
    user32.ShowWindow(hwnd, sw_restore)
    user32.AllowSetForegroundWindow(asfw_any)
    foreground = user32.GetForegroundWindow()
    other_thread = int(user32.GetWindowThreadProcessId(foreground, None) or 0)
    own_thread = int(kernel32.GetCurrentThreadId())
    attached = False
    if other_thread and other_thread != own_thread:
        attached = bool(user32.AttachThreadInput(own_thread, other_thread, True))
    try:
        user32.SetForegroundWindow(hwnd)
        user32.BringWindowToTop(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(own_thread, other_thread, False)


def _default_focus_chrome(port: int, profile_dir=None) -> dict:
    """Bring the campus Chrome/Edge window forward; never the daily browser.

    ``profile_dir`` is accepted for call-site symmetry and reporting only: the
    lookup is strictly by debug port, so a wrong profile path can never make us
    activate an unrelated window.
    """
    port = int(port)
    if port in FORBIDDEN_CHROME_PORTS:
        raise BridgeInputError("E_CHROME_PORT_FORBIDDEN",
                               "拒绝操作日常浏览器端口 %d" % port)
    if os.name != "nt":
        raise BridgeInputError("E_CHROME_WINDOW_NOT_FOUND", "仅 Windows 支持窗口置顶")
    pid = _tcp_listener_pid(port)
    if pid is None:
        raise BridgeInputError("E_CHROME_WINDOW_NOT_FOUND",
                               "127.0.0.1:%d 没有监听进程，先点『启动 Chrome』" % port)
    window = _main_window(pid)
    if window is None:
        raise BridgeInputError("E_CHROME_WINDOW_NOT_FOUND",
                               "进程 %d 没有可见主窗口" % pid)
    hwnd, title = window
    _force_foreground(hwnd)
    return {"focused": True, "hwnd": hwnd, "pid": pid, "title": title,
            "port": port, "profile_dir": str(profile_dir or "")}


# -- Win32: bottom-right toast (no third-party modules) --------------------- #

# 命名事件：新卡片出现前先 SetEvent，旧卡片在 200ms 内自己滑出。
TOAST_EVENT_NAME = r"Local\LiteratureManager_Stage3Toast"
SYNCHRONIZE_ACCESS = 0x00100000


def _signal_toast_close(name: str = TOAST_EVENT_NAME) -> bool:
    """Best-effort "close the card on screen" without owning its process."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenEventW.restype = wintypes.HANDLE
        kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        kernel32.SetEvent.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenEventW(SYNCHRONIZE_ACCESS, False, name)
        # 没有旧卡片时事件根本不存在：OpenEventW 返回 NULL，什么都不用做。
        if not handle:
            return False
        try:
            return bool(kernel32.SetEvent(handle))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 - 信号只是锦上添花，失败也要继续弹新卡
        return False

_NOTIFY_SCRIPT = r"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$script:hwnd = [IntPtr]::Zero
if ($env:LM_NOTIFY_HWND) {
  # int64：HWND 在 64 位上不保证落在 Int32 范围里。
  try { $script:hwnd = [IntPtr][int64]$env:LM_NOTIFY_HWND } catch { $script:hwnd = [IntPtr]::Zero }
}

# 命名事件：新卡片会把旧卡片"请走"，屏幕上永远只有最新的一张（绝不堆叠）。
$script:signal = $null
if ($env:LM_NOTIFY_EVENT) {
  try {
    $script:signal = New-Object System.Threading.EventWaitHandle(
      $false, [System.Threading.EventResetMode]::AutoReset, $env:LM_NOTIFY_EVENT)
  } catch { $script:signal = $null }
}

# 一次编译两件事：Win32 的还原窗口入口，以及一个不抢键盘焦点的窗体基类。
# ShowWithoutActivation + WS_EX_NOACTIVATE(0x08000000)：卡片滑入时键盘焦点留在
# 用户正在敲的地方；WS_EX_TOOLWINDOW(0x00000080)：不占 Alt-Tab；
# WS_EX_TOPMOST(0x00000008)：浮在普通窗口之上。
# 不用 Microsoft.VisualBasic 的 AppActivate：它无法还原最小化的窗口。
Add-Type -TypeDefinition @'
using System;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Windows.Forms;

public static class LmNotifyWin {
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] public static extern bool AllowSetForegroundWindow(int dwProcessId);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hWnd);
}

public class LmToastForm : Form {
    protected override bool ShowWithoutActivation { get { return true; } }
    protected override CreateParams CreateParams {
        get {
            CreateParams cp = base.CreateParams;
            cp.ExStyle |= 0x08000000 | 0x00000080 | 0x00000008;
            return cp;
        }
    }
}
'@ -ReferencedAssemblies System.Windows.Forms, System.Drawing

# 所有文案与窗口句柄都走环境变量：出版商名是数据，不是代码。
$script:title = $env:LM_NOTIFY_TITLE
if (-not $script:title) { $script:title = "LiteratureManager" }
$script:body = $env:LM_NOTIFY_MESSAGE
if (-not $script:body) { $script:body = "Open LiteratureManager for details." }
$script:yesText = $env:LM_NOTIFY_YES
if (-not $script:yesText) { $script:yesText = "Yes" }
$script:noText = $env:LM_NOTIFY_NO
if (-not $script:noText) { $script:noText = "No" }

$script:ink = [System.Drawing.ColorTranslator]::FromHtml("#202020")
$script:accent = [System.Drawing.ColorTranslator]::FromHtml("#4CC2FF")
$script:primary = [System.Drawing.ColorTranslator]::FromHtml("#0078D4")
$script:muted = [System.Drawing.ColorTranslator]::FromHtml("#C8C8C8")
$script:edge = [System.Drawing.ColorTranslator]::FromHtml("#3A3A3A")

$script:form = New-Object LmToastForm
$script:form.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::None
$script:form.StartPosition = [System.Windows.Forms.FormStartPosition]::Manual
$script:form.TopMost = $true
$script:form.ShowInTaskbar = $false
$script:form.BackColor = $script:ink
$script:form.ClientSize = New-Object System.Drawing.Size(384, 158)
$script:form.Text = "LiteratureManager"

$script:card = New-Object System.Windows.Forms.Panel
$script:card.Dock = [System.Windows.Forms.DockStyle]::Fill
$script:card.BackColor = $script:ink
$script:card.BorderStyle = [System.Windows.Forms.BorderStyle]::FixedSingle
$script:form.Controls.Add($script:card)

$script:bar = New-Object System.Windows.Forms.Panel
$script:bar.Dock = [System.Windows.Forms.DockStyle]::Top
$script:bar.Height = 3
$script:bar.BackColor = $script:accent
$script:card.Controls.Add($script:bar)

$script:titleLabel = New-Object System.Windows.Forms.Label
$script:titleLabel.AutoSize = $false
$script:titleLabel.Location = New-Object System.Drawing.Point(18, 18)
$script:titleLabel.Size = New-Object System.Drawing.Size(348, 24)
$script:titleLabel.BackColor = [System.Drawing.Color]::Transparent
$script:titleLabel.ForeColor = [System.Drawing.Color]::White
$script:titleLabel.Font = New-Object System.Drawing.Font("Microsoft YaHei UI", 10.5, [System.Drawing.FontStyle]::Bold)
$script:titleLabel.Text = $script:title
$script:titleLabel.AutoEllipsis = $true
$script:card.Controls.Add($script:titleLabel)

$script:msgLabel = New-Object System.Windows.Forms.Label
$script:msgLabel.AutoSize = $false
$script:msgLabel.Location = New-Object System.Drawing.Point(18, 46)
$script:msgLabel.Size = New-Object System.Drawing.Size(348, 54)
$script:msgLabel.BackColor = [System.Drawing.Color]::Transparent
$script:msgLabel.ForeColor = $script:muted
$script:msgLabel.Font = New-Object System.Drawing.Font("Microsoft YaHei UI", 9)
$script:msgLabel.Text = $script:body
$script:card.Controls.Add($script:msgLabel)

$script:yes = New-Object System.Windows.Forms.Button
$script:yes.Text = $script:yesText
$script:yes.Location = New-Object System.Drawing.Point(232, 108)
$script:yes.Size = New-Object System.Drawing.Size(134, 32)
$script:yes.FlatStyle = [System.Windows.Forms.FlatStyle]::Flat
$script:yes.FlatAppearance.BorderSize = 0
$script:yes.BackColor = $script:primary
$script:yes.ForeColor = [System.Drawing.Color]::White
$script:yes.Font = New-Object System.Drawing.Font("Microsoft YaHei UI", 9)
$script:yes.Cursor = [System.Windows.Forms.Cursors]::Hand
$script:card.Controls.Add($script:yes)

$script:no = New-Object System.Windows.Forms.Button
$script:no.Text = $script:noText
$script:no.Location = New-Object System.Drawing.Point(128, 108)
$script:no.Size = New-Object System.Drawing.Size(96, 32)
$script:no.FlatStyle = [System.Windows.Forms.FlatStyle]::Flat
$script:no.FlatAppearance.BorderSize = 0
$script:no.BackColor = $script:edge
$script:no.ForeColor = $script:muted
$script:no.Font = New-Object System.Drawing.Font("Microsoft YaHei UI", 9)
$script:no.Cursor = [System.Windows.Forms.Cursors]::Hand
$script:card.Controls.Add($script:no)

$script:area = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
$script:targetX = $script:area.Right - $script:form.Width - 16
$script:targetY = $script:area.Bottom - $script:form.Height - 16
$script:startX = $script:area.Right + 8
$script:form.Location = New-Object System.Drawing.Point($script:startX, $script:targetY)

$script:closing = $false
$script:hover = $false
$script:remaining = 25
$script:frame = 0
$script:outFrame = 0

$script:bringForward = {
  $h = $script:hwnd
  if ($h -eq [IntPtr]::Zero) { return }
  try {
    [LmNotifyWin]::ShowWindow($h, 9) | Out-Null
    [LmNotifyWin]::AllowSetForegroundWindow(-1) | Out-Null
    [LmNotifyWin]::BringWindowToTop($h) | Out-Null
    [LmNotifyWin]::SetForegroundWindow($h) | Out-Null
  } catch { }
}

$script:countdown = New-Object System.Windows.Forms.Timer
$script:countdown.Interval = 1000
$script:countdown.add_Tick({
  if ($script:hover) { return }
  $script:remaining--
  if ($script:remaining -le 0) { & $script:dismiss }
})

$script:slideOut = New-Object System.Windows.Forms.Timer
$script:slideOut.Interval = 15
$script:slideOut.add_Tick({
  $script:countdown.Stop()
  $script:outFrame++
  $p = [Math]::Min(1.0, $script:outFrame / 12.0)
  $x = [int]($script:targetX + ($script:startX - $script:targetX) * ($p * $p))
  $script:form.Location = New-Object System.Drawing.Point($x, $script:targetY)
  if ($p -ge 1.0) {
    $script:slideOut.Stop()
    $script:form.Hide()
    [System.Windows.Forms.Application]::Exit()
  }
})

$script:dismiss = {
  if ($script:closing) { return }
  $script:closing = $true
  $script:slideIn.Stop()
  $script:countdown.Stop()
  $script:slideOut.Start()
}

$script:slideIn = New-Object System.Windows.Forms.Timer
$script:slideIn.Interval = 15
$script:slideIn.add_Tick({
  $script:frame++
  $p = [Math]::Min(1.0, $script:frame / 15.0)
  $eased = 1.0 - [Math]::Pow(1.0 - $p, 3.0)
  $x = [int]($script:startX + ($script:targetX - $script:startX) * $eased)
  $script:form.Location = New-Object System.Drawing.Point($x, $script:targetY)
  if ($p -ge 1.0) {
    $script:slideIn.Stop()
    if (-not $script:closing) { $script:countdown.Start() }
  }
})

$script:watch = New-Object System.Windows.Forms.Timer
$script:watch.Interval = 200
$script:watch.add_Tick({
  if ($script:signal -and $script:signal.WaitOne(0)) { & $script:dismiss }
})

$script:yes.add_Click({ & $script:bringForward; & $script:dismiss })
$script:no.add_Click({ & $script:dismiss })
$script:form.add_Click({ & $script:dismiss })
$script:titleLabel.add_Click({ & $script:dismiss })
$script:msgLabel.add_Click({ & $script:dismiss })
$script:bar.add_Click({ & $script:dismiss })
$script:card.add_Click({ & $script:dismiss })

# 鼠标停在卡片里就不倒计时：正在读的时候不该被抢走。
$script:hoverOn = { $script:hover = $true }
$script:hoverOff = { $script:hover = $false }
$script:watchHover = {
  param($node)
  $node.add_MouseEnter($script:hoverOn)
  $node.add_MouseLeave($script:hoverOff)
  foreach ($kid in $node.Controls) { & $script:watchHover $kid }
}
& $script:watchHover $script:form

$script:form.Show()
$script:form.BringToFront()
$script:slideIn.Start()
$script:watch.Start()
[System.Windows.Forms.Application]::Run($script:form)

$script:watch.Stop()
$script:slideIn.Stop()
$script:countdown.Stop()
$script:slideOut.Stop()
$script:form.Dispose()
"""


def _toast_labels(language) -> dict:
    return TOAST_LABELS_EN if str(language or "").strip().casefold() == "en" else TOAST_LABELS_ZH


def attention_toast_text(publisher, count, reason, language="auto", *,
                         base_url: str = "") -> dict:
    """把一条 attention 变成卡片文案：``auto``/``zh-CN`` 中文，``en`` 英文。

    只产出文案，不碰进程、不碰网络——测试可以直接断言它。
    """
    who = display_publisher(publisher)
    count = int(count or 0)
    labels = _toast_labels(language)
    if labels is TOAST_LABELS_EN:
        title = ("Action needed · %s" % who) if count <= 0 else (
            "Action needed · %s (%d)" % (who, count))
        message = ("%s requires human verification or sign-in. "
                   "Return to the browser?" % who)
    else:
        title = "需要人工处理 · %s" % who
        if count > 0:
            title = "需要人工处理 · %s（%d 篇）" % (who, count)
        message = attention_question(publisher, reason)
    return {"title": title, "message": message,
            "yes_label": labels["yes"], "no_label": labels["no"]}


def _default_notify(title: str, message: str, *, port: int = 0, profile_dir=None,
                    focus_chrome: bool = False,
                    yes_label: str = "", no_label: str = ""):
    """Fire-and-forget Win11 Fluent card in the bottom-right corner.

    The tray balloon is gone on purpose: under Windows 11 Focus Assist and the
    hidden-icon tray it collapsed to an anonymous blue "!" users never noticed.
    This helper instead shows a borderless topmost card that slides in from the
    right edge in ~220 ms, never takes the keyboard focus, and slides out again
    on click, on "no", or after 25 s.

    The text travels as **environment variables**, never interpolated into the
    PowerShell source: a publisher name is data, not code. The child process
    owns exactly one window and exits when that window is gone, so a failure can
    leave neither a tray icon nor a zombie process behind.

    When ``focus_chrome`` is set we resolve the *window handle* up front (same
    port -> PID -> main window chain the explicit "bring Chrome forward" button
    uses) and hand it over as ``LM_NOTIFY_HWND``. The primary button then
    restores and raises that exact window, including a minimised one.
    """
    if os.name != "nt":
        return None
    exe = shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"
    env = dict(os.environ)
    env["LM_NOTIFY_TITLE"] = _clip(title, MAX_NOTIFY_TITLE) or "LiteratureManager"
    # 空正文会让卡片只剩一条空白，必须兜底成一句人话。
    env["LM_NOTIFY_MESSAGE"] = _clip(message, MAX_NOTIFY_MESSAGE) or "请查看 LiteratureManager"
    env["LM_NOTIFY_YES"] = _clip(yes_label, 40) or TOAST_LABELS_ZH["yes"]
    env["LM_NOTIFY_NO"] = _clip(no_label, 40) or TOAST_LABELS_ZH["no"]
    env["LM_NOTIFY_EVENT"] = TOAST_EVENT_NAME
    env["LM_NOTIFY_PID"] = ""
    env["LM_NOTIFY_HWND"] = ""
    if focus_chrome and port:
        try:
            pid = _tcp_listener_pid(int(port))
        except Exception:  # noqa: BLE001 - a toast without a click target is still useful
            pid = None
        if pid is not None:
            env["LM_NOTIFY_PID"] = str(pid)
            try:
                window = _main_window(pid)
            except Exception:  # noqa: BLE001
                window = None
            if window is not None:
                env["LM_NOTIFY_HWND"] = str(int(window[0]))
    return subprocess.Popen(
        [exe, "-NoProfile", "-STA", "-WindowStyle", "Hidden", "-Command", _NOTIFY_SCRIPT],
        env=env, creationflags=_windows_creation_flags(),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# -- attention -> 人话 ------------------------------------------------------- #

# Stage-3 报的是机器名（wiley、taylor_francis…），卡片上写给人看要体面一点。
PUBLISHER_DISPLAY = {
    "wiley": "Wiley",
    "elsevier": "Elsevier",
    "nature": "Nature",
    "science": "Science",
    "springer": "Springer",
    "acs": "ACS",
    "taylor_francis": "Taylor & Francis",
    "pnas": "PNAS",
    "ieee": "IEEE",
    "acm": "ACM",
    "aps": "APS",
    "rsc": "RSC",
    "oup": "Oxford Academic",
    "cup": "Cambridge Core",
    "sage": "Sage",
    "iop": "IOP",
    "jstor": "JSTOR",
    "aip": "AIP",
    "aps_physiology": "APS Physiology",
    "annual_reviews": "Annual Reviews",
    "nejm": "NEJM",
    "unknown": "未知出版商",
}

_CAPTCHA_REASONS = {"captcha"}
_LOGIN_REASONS = {"login", "sso"}
_TERMS_REASONS = {"terms"}


def display_publisher(raw) -> str:
    """``nature,science,unknown`` -> ``Nature、Science、未知出版商``."""
    names = [part.strip() for part in str(raw or "").split(",") if part.strip()]
    if not names:
        return PUBLISHER_DISPLAY["unknown"]
    return "、".join(PUBLISHER_DISPLAY.get(name.casefold(), name) for name in names)


def attention_question(publisher, reason) -> str:
    """Turn ``reason=login,captcha`` into one natural Chinese question.

    The four branches mirror the only things Stage-3 ever asks a human to do:
    clear a captcha, sign in through the institution, accept terms, or a mix
    that we cannot name more precisely.
    """
    who = display_publisher(publisher)
    tokens = {token.strip().casefold() for token in str(reason or "").split(",")
              if token.strip()}
    core = tokens & (_CAPTCHA_REASONS | _LOGIN_REASONS | _TERMS_REASONS)
    if core == _CAPTCHA_REASONS:
        return "%s 弹出了人机验证，是否回到页面完成验证？" % who
    if core and core <= _LOGIN_REASONS:
        return "%s 需要机构登录，是否回到页面完成登录？" % who
    if core == _TERMS_REASONS:
        return "%s 需要确认使用条款，是否回到页面确认？" % who
    return "%s 需要人工完成登录或人机验证，是否回到页面处理？" % who


# --------------------------------------------------------------------------- #
# database helpers (always run off the event loop, always short-lived)
# --------------------------------------------------------------------------- #

def _config_for(root: Path) -> PortableConfig:
    paths = init_portable_root(root)
    try:
        return load_config(paths)
    except PortableError:
        return PortableConfig()


def _campus_dir(root: Path, config: PortableConfig) -> Path:
    raw = str(config.campus_lit_dir or "").strip()
    return Path(raw).expanduser() if raw else root


def _chrome_port(config: PortableConfig) -> int:
    port = int(config.campus_chrome_port or 9333)
    return 9333 if port in FORBIDDEN_CHROME_PORTS else port


def _resolve_job(database, selector, library_id: str | None) -> int | None:
    raw = str(selector or "").strip()
    if not raw or raw.casefold() == "latest":
        return database.get_latest_job_id(library_id=library_id)
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise BridgeInputError("E_JOB_SELECTOR", raw) from None


def _collect(root: Path, selector, library_id: str | None) -> dict:
    """Read the unresolved set for one job; lock is gone when this returns."""
    from litman.reporting import collect_unresolved

    with db_access.short_db(root) as database:
        job_id = _resolve_job(database, selector, library_id)
        if job_id is None:
            return {"job_id": None, "library_id": library_id, "total_items": 0,
                    "unresolved_count": 0, "success_rows": 0, "skipped_rows": 0,
                    "items": []}
        return collect_unresolved(database, int(job_id))


# --------------------------------------------------------------------------- #
# the bridge
# --------------------------------------------------------------------------- #


class Stage3Bridge:
    def __init__(self, portable_root: Path | str, *,
                 terminal_manager: TerminalManager | None = None,
                 chrome_probe=None, chrome_launcher=None,
                 chrome_focuser=None, notifier=None,
                 ready_timeout: float = CHROME_READY_TIMEOUT,
                 terminal_ready_timeout: float = TERMINAL_READY_TIMEOUT,
                 submit_delay: float = TERMINAL_SUBMIT_DELAY) -> None:
        self.root = Path(portable_root).expanduser().resolve()
        self.terminals = terminal_manager
        self.probe = chrome_probe or _port_open
        self.launch = chrome_launcher or _default_launch
        # Injected in tests: zero real windows touched, zero real toasts fired.
        self.focus = chrome_focuser or _default_focus_chrome
        self.notifier = notifier or _default_notify
        self.ready_timeout = float(ready_timeout)
        self.terminal_ready_timeout = float(terminal_ready_timeout)
        self.submit_delay = float(submit_delay)
        self._attention: dict | None = None
        self._attention_seen: dict[tuple[str, str], float] = {}
        # ConPTY（Ink TUI）每次刷屏都会把历史行重画一遍：15 秒冷却一过，同一条
        # [LM_ATTENTION] 就又"活"了。指纹按会话记死，重绘多少次都只弹一次。
        self._attention_emitted: dict[str, set[tuple[str, str, int, str]]] = {}
        self._attention_lock = threading.Lock()
        # 同一时刻屏幕右下角只允许一张卡片：新的来了，旧的先请走。
        self._active_toast_proc = None
        self._toast_lock = threading.Lock()
        # 窄终端把一行折成多段：正在攒的那条逻辑行，以及上一块没写完的半行。
        self._attention_pending: dict[str, list[str]] = {}
        self._attention_carry: dict[str, str] = {}
        self._attention_wrap_lock = threading.Lock()

    # -- shared state ------------------------------------------------------

    def _status(self) -> dict:
        config = _config_for(self.root)
        campus = _campus_dir(self.root, config)
        port = _chrome_port(config)
        staging = campus / STAGING_DIRNAME
        manifest = campus / MANIFEST_FILENAME
        try:
            running = bool(self.probe(port))
        except Exception:  # noqa: BLE001 - a broken probe must not 500 the panel
            running = False
        script = campus / CHROME_SCRIPT
        try:
            resolved = resolve_browser()
        except Exception:  # noqa: BLE001 - the panel renders even on a broken registry
            resolved = None
        return {
            "chrome_port": port,
            "chrome_running": running,
            "campus_lit_dir": str(campus),
            "campus_lit_dir_exists": campus.is_dir(),
            "staging_dir": str(staging),
            "staging_pdf_count": _pdf_count(staging),
            "manifest_path": str(manifest),
            "chrome_script": str(script),
            "chrome_script_exists": script.is_file(),
            "chrome_browser": str(resolved[1]) if resolved else "",
            "chrome_browser_family": resolved[0] if resolved else "",
            "chrome_profile_dir": str(campus / CHROME_PROFILE_DIRNAME),
        }

    def _plan(self, status: dict) -> ChromeLaunchPlan:
        campus = Path(status["campus_lit_dir"]) if status["campus_lit_dir"] else self.root
        port = int(status["chrome_port"])
        staging = Path(status["staging_dir"]) if status["staging_dir"] else campus / STAGING_DIRNAME
        script = Path(status["chrome_script"]) if status["chrome_script"] else None
        if script is not None and script.is_file():
            return ChromeLaunchPlan(mode="script", port=port, script=script,
                                    profile_dir=campus / CHROME_PROFILE_DIRNAME,
                                    download_dir=staging)
        resolved = resolve_browser()
        if resolved is None:
            raise BridgeInputError("E_CHROME_NO_BROWSER",
                                   "未找到 start-campus-chrome.ps1，也没找到 Chrome 或 Edge")
        family, executable = resolved
        return ChromeLaunchPlan(mode="builtin", port=port, browser=executable,
                                family=family, profile_dir=campus / CHROME_PROFILE_DIRNAME,
                                download_dir=staging)

    # -- attention ---------------------------------------------------------

    def attention_snapshot(self) -> dict:
        with self._attention_lock:
            state = dict(self._attention) if self._attention else None
        if state is None:
            return {"active": False, "publisher": "", "count": 0, "reason": "",
                    "message": "", "at": "", "sid": ""}
        return state

    def clear_attention(self, sid: str | None = None) -> dict:
        """Dismiss the banner; also forget what was already shown to the user.

        Clearing is the human saying "I saw it". Whether the terminal repaints the
        same lines afterwards must not resurrect the card, so the per-session
        fingerprints are dropped here — the *next* genuine occurrence can notify
        again, an old screen redraw cannot.
        """
        with self._attention_lock:
            self._attention = None
            if sid is None:
                self._attention_emitted.clear()
            else:
                self._attention_emitted.pop(str(sid), None)
        return self.attention_snapshot()

    def observe_terminal_output(self, sid: str, chunk: str) -> None:
        """Terminal hook: pick ``[LM_ATTENTION]`` lines out of a live Stage-3 run.

        The real-device bug this fixes: a 60-column right-hand terminal wraps

            [LM_ATTENTION] publisher=nature,science,unknown
            count=5 reason=login,captcha | …

        into several physical lines, so a single-line match lost ``count``,
        ``reason`` and the message. A marker line that is not yet a finished
        sentence is therefore buffered together with its continuation lines and
        only parsed once it has a ``|`` plus a body, or when a blank line, a new
        TUI paragraph, or the 4-line ceiling says "that was all of it".
        """
        if not chunk:
            return
        text = strip_ansi(chunk)
        with self._attention_wrap_lock:
            waiting = self._attention_pending.get(sid)
            if (ATTENTION_MARKER not in text and not waiting
                    and not self._attention_carry.get(sid)):
                return
            combined = self._attention_carry.pop(sid, "") + text
            lines = combined.split("\n")
            if lines and lines[-1] == "":
                # 末尾那个空串只是这一块结尾的换行，不是空行，不能当段落结束。
                lines.pop()
            tail = ""
            if not combined.endswith("\n"):
                tail = lines.pop() if lines else ""
                # 已经写完的一行（有 | 且有正文，或只有裸标记）不该等下一块。
                probe = " ".join((waiting or []) + ([tail.strip()] if tail.strip() else []))
                if tail and (_attention_is_complete(probe)
                             or (not waiting and _attention_is_bare(tail))):
                    lines.append(tail)
                    tail = ""
                elif len(tail) > ATTENTION_CARRY_LIMIT:  # pragma: no cover - 防御性
                    tail = tail[-ATTENTION_CARRY_LIMIT:]
            if tail:
                self._attention_carry[sid] = tail

            buffered: list[str] = list(waiting or [])
            flushed: list[dict] = []
            for raw in lines:
                line = raw.rstrip("\r")
                if buffered:
                    if _attention_breaks_paragraph(line):
                        flushed.append(self._finish_attention(sid, buffered))
                        buffered = []
                        if not line.strip():
                            continue
                    else:
                        buffered.append(line.strip())
                        if (len(buffered) >= ATTENTION_WRAP_LINES
                                or _attention_is_complete(" ".join(buffered))):
                            flushed.append(self._finish_attention(sid, buffered))
                            buffered = []
                        continue
                if ATTENTION_MARKER not in line:
                    continue
                if _attention_is_complete(line) or _attention_is_bare(line):
                    flushed.append(self._finish_attention(sid, [line.strip()]))
                else:
                    buffered = [line.strip()]
            if buffered and _attention_is_complete(" ".join(buffered)):
                flushed.append(self._finish_attention(sid, buffered))
                buffered = []
            if buffered:
                self._attention_pending[sid] = buffered
            else:
                self._attention_pending.pop(sid, None)
        for parsed in flushed:
            if parsed is not None:
                self._note_attention(parsed, sid)

    def _finish_attention(self, sid: str, buffered: list[str]) -> dict | None:
        """Join the wrapped pieces back into one logical line and parse it."""
        self._attention_pending.pop(sid, None)
        return parse_attention_line(" ".join(part for part in buffered if part))

    def _note_attention(self, parsed: dict, sid: str) -> bool:
        key = (parsed["publisher"], parsed["reason"])
        # 指纹必须包含正文与篇数：同一出版商换了一批篇数是新情况，要弹；
        # 同一句话被 ConPTY 重绘出来只是旧屏幕内容，绝不再弹。
        fingerprint = (str(parsed["publisher"]).casefold(), str(parsed["reason"]).casefold(),
                       int(parsed["count"]), str(parsed["message"]).casefold())
        now = time.monotonic()
        with self._attention_lock:
            emitted = self._attention_emitted.setdefault(str(sid or ""), set())
            if fingerprint in emitted:
                return False
            last = self._attention_seen.get(key)
            if last is not None and now - last < ATTENTION_COOLDOWN:
                return False
            emitted.add(fingerprint)
            self._attention_seen[key] = now
            state = dict(parsed)
            state.update({
                "active": True,
                "sid": sid,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
            self._attention = state
        self._publish_attention(state)
        if self._notifications_enabled():
            self._notify_in_background(state)
        return True

    def _notifications_enabled(self) -> bool:
        try:
            return bool(_config_for(self.root).ui_stage3_notifications)
        except Exception:  # noqa: BLE001 - a broken settings file must not mute the banner
            return True

    def _publish_attention(self, state: dict) -> None:
        broadcast = getattr(self.terminals, "broadcast_event", None)
        if callable(broadcast):
            try:
                broadcast(state)
            except Exception:  # noqa: BLE001 - the banner is not worth a crash
                pass

    def _notify_in_background(self, state: dict) -> None:
        try:
            status = _status_safe(self)
            port = int(status.get("chrome_port") or 0)
            profile_dir = status.get("chrome_profile_dir") or ""
        except Exception:  # noqa: BLE001
            port, profile_dir = 0, ""
        try:
            language = _config_for(self.root).ui_language
        except Exception:  # noqa: BLE001 - a broken settings file falls back to Chinese
            language = "auto"
        text = attention_toast_text(state.get("publisher") or "unknown",
                                    state.get("count") or 0, state.get("reason"),
                                    language)

        def _run() -> None:
            try:
                self._fire_toast(text["title"], text["message"], port=port,
                                 profile_dir=profile_dir, focus_chrome=True,
                                 yes_label=text["yes_label"],
                                 no_label=text["no_label"])
            except Exception:  # noqa: BLE001 - a muted toast must never surface as an error
                pass

        threading.Thread(target=_run, name="stage3-notify", daemon=True).start()

    # -- toast lifetime: 一次只留一张卡片 ----------------------------------

    def _fire_toast(self, title: str, message: str, *, port: int = 0,
                    profile_dir=None, focus_chrome: bool = False,
                    yes_label: str = "", no_label: str = ""):
        """Dismiss whatever is on screen, then show exactly one new card."""
        self._dismiss_active_toast()
        # 先给旧卡片发信号让它自己滑出（动画不留残影），再由新卡片接棒。
        _signal_toast_close()
        proc = self.notifier(title, message, port=port, profile_dir=profile_dir,
                             focus_chrome=focus_chrome,
                             yes_label=yes_label, no_label=no_label)
        with self._toast_lock:
            self._active_toast_proc = proc
        return proc

    def _dismiss_active_toast(self) -> None:
        """Terminate the previous card process, if it is somehow still alive."""
        with self._toast_lock:
            proc = self._active_toast_proc
            self._active_toast_proc = None
        if proc is None:
            return
        try:
            if callable(getattr(proc, "poll", None)) and proc.poll() is None:
                proc.terminate()
        except Exception:  # noqa: BLE001 - a dead child is not an error
            pass

    # -- handlers ----------------------------------------------------------

    async def unresolved(self, request: web.Request) -> web.Response:
        selector = request.query.get("job_id")
        library_id = (request.query.get("library_id") or "").strip() or None
        try:
            collected = await asyncio.to_thread(_collect, self.root, selector, library_id)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
        except db_access.DatabaseError as exc:
            status = 409 if exc.code == "E_DB_LOCKED" else 503
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status)
        except KeyError:
            return _json({"ok": False, "error": "E_JOB_MISSING"}, 400)
        return _json({"ok": True,
                      "job_id": collected["job_id"],
                      "library_id": collected["library_id"],
                      "unresolved_count": collected["unresolved_count"],
                      "total_items": collected["total_items"],
                      # V3.6-W25: the count of rows the user dismissed. Kept
                      # separate from ``success_rows`` so the panel can say
                      # "3 条已放弃" instead of quietly shrinking the total.
                      "skipped_rows": collected.get("skipped_rows", 0),
                      "publisher_groups": collected.get("publisher_groups", []),
                      "items": collected["items"],
                      "attention": self.attention_snapshot(),
                      **_status_safe(self)})

    async def dismiss_unresolved(self, request: web.Request) -> web.Response:
        """``POST /api/stage3/unresolved/dismiss`` — "这些我不要了"。

        V3.6 Wave 25。Stage-3 的待补齐清单里总会剩下一些**永远拿不到**的条目：撤
        稿、只有纸本、机构订阅彻底不覆盖。在此之前用户只有一个选择——让它们永远躺
        在 `N 未完成` 里，把真正的缺口淹掉。

        这条路由把"放弃"写成 ``job_items.state = 'SKIPPED'``：只改作业条目，不动
        ``works`` / ``work_files``，不动硬盘。三个请求形状共用一条路径：

        * ``job_item_ids``：表格里逐行/勾选移除；
        * ``dois``：按 DOI 或命名空间键（``fp:…`` / ``cstr:…``）移除，大小写不敏感；
        * ``dismiss_all``：清空本作业所有未完成条目。

        三者都空 → 400 ``E_BAD_INPUT``。一个空请求绝不能被解释成"全部放弃"。
        """
        try:
            payload = await _read_json(request)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)

        selector = payload.get("job_id")
        library_id = str(payload.get("library_id") or "").strip() or None
        raw_ids = payload.get("job_item_ids")
        raw_dois = payload.get("dois")
        dismiss_all = _truthy(payload.get("dismiss_all"))
        job_item_ids = [value for value in raw_ids] if isinstance(raw_ids, list) else []
        dois = [str(value) for value in raw_dois if str(value or "").strip()] \
            if isinstance(raw_dois, list) else []
        if not job_item_ids and not dois and not dismiss_all:
            return _json({"ok": False, "error": "E_BAD_INPUT",
                          "detail": "job_item_ids / dois / dismiss_all 至少给一个"}, 400)

        def _run() -> dict:
            from litman.reporting import collect_unresolved

            with db_access.short_db(self.root) as database:
                job_id = _resolve_job(database, selector, library_id)
                if job_id is None:
                    raise BridgeInputError("E_JOB_MISSING", "还没有任何作业")
                # Wave 47A：先按与面板同一套判定读出当前清单。其中 state 仍是
                # SUCCESS、归档文件却已经不在盘上的「僵尸行」，正是用户点
                # 「移除」/「清空未完成」永远移不掉的条目；只有这些 id 进白名单，
                # 允许被降级成 SKIPPED。盘上确有归档 PDF 的 SUCCESS 不在清单里，
                # 因此永远不会被点名。
                before = collect_unresolved(database, int(job_id))
                missing_success_ids = [
                    int(item["job_item_id"]) for item in before["items"]
                    if item.get("state") == "SUCCESS"
                    and item.get("job_item_id") is not None]
                dismissed = database.dismiss_job_items(
                    int(job_id), job_item_ids=job_item_ids, dois=dois,
                    dismiss_all=dismiss_all, allow_success_ids=missing_success_ids)
                # Re-read through the same collector the panel uses: the numbers in
                # the response are the numbers the next render will show, so the
                # badge can never disagree with the table.
                collected = collect_unresolved(database, int(job_id))
                return {"dismissed": dismissed["dismissed"],
                        "dismissed_ids": dismissed.get("job_item_ids", []),
                        "job_id": int(job_id),
                        "unresolved_count": collected["unresolved_count"],
                        "skipped_rows": collected.get("skipped_rows", 0),
                        "total_items": collected["total_items"],
                        "items": collected["items"],
                        "publisher_groups": collected.get("publisher_groups", [])}

        try:
            result = await asyncio.to_thread(_run)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
        except db_access.DatabaseError as exc:
            status = 409 if exc.code == "E_DB_LOCKED" else 503
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status)
        except KeyError:
            return _json({"ok": False, "error": "E_JOB_MISSING"}, 400)
        return _json({"ok": True, **result})

    async def export(self, request: web.Request) -> web.Response:
        try:
            payload = await _read_json(request)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code}, 400)
        selector = payload.get("job_id")
        library_id = str(payload.get("library_id") or "").strip() or None
        status = _status_safe(self)
        output = str(payload.get("output_path") or "").strip()

        def _run() -> dict:
            from litman.reporting import export_unresolved_manifest

            with db_access.short_db(self.root) as database:
                job_id = _resolve_job(database, selector, library_id)
                if job_id is None:
                    raise BridgeInputError("E_JOB_MISSING", "还没有任何作业")
                target = Path(output).expanduser() if output else None
                if target is None:
                    campus = Path(status["campus_lit_dir"])
                    target = ((campus / MANIFEST_FILENAME) if campus.is_dir()
                              else self.root / "reports" / ("unresolved_job_%d.json" % job_id))
                return export_unresolved_manifest(database, int(job_id), target)

        try:
            result = await asyncio.to_thread(_run)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
        except db_access.DatabaseError as exc:
            status_code = 409 if exc.code == "E_DB_LOCKED" else 503
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status_code)
        except KeyError:
            return _json({"ok": False, "error": "E_JOB_MISSING"}, 400)
        except OSError as exc:
            return _json({"ok": False, "error": "E_EXPORT_IO", "detail": str(exc)}, 500)
        return _json({"ok": True, **result,
                      "prompt": stage3_prompt(manifest=Path(result["path"]),
                                              staging=Path(status["staging_dir"]),
                                              port=int(status["chrome_port"])),
                      "staging_dir": status["staging_dir"],
                      "staging_pdf_count": status["staging_pdf_count"],
                      "manifest_path": status["manifest_path"]})

    async def resume(self, request: web.Request) -> web.Response:
        """把"我已经人工验证完了"变成第二轮提示词，交回终端。

        这里刻意什么都不自己干：不点 Chrome、不碰验证码、不监听页面。人工在
        Chrome 里过完那一关之后，只有"再给模型一句话"这一步需要自动化。
        """
        status = _status_safe(self)
        try:
            payload = await _read_json(request)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code}, 400)

        raw_manifest = str(payload.get("manifest")
                           or status.get("manifest_path") or "").strip()
        if not raw_manifest:
            return _json({"ok": False, "error": "E_MANIFEST_MISSING",
                          "detail": "还没有导出未完成清单"}, 400)
        manifest = Path(raw_manifest).expanduser()
        if not manifest.is_file():
            return _json({"ok": False, "error": "E_MANIFEST_MISSING",
                          "detail": str(manifest)}, 400)

        raw_staging = str(payload.get("staging")
                          or status.get("staging_dir") or "").strip()
        staging = (Path(raw_staging).expanduser() if raw_staging
                   else self.root / STAGING_DIRNAME)
        port = int(status.get("chrome_port") or 9333)
        publishers = str(payload.get("publishers") or "").strip()
        return _json({
            "ok": True,
            "prompt": stage3_resume_prompt(manifest=manifest, staging=staging,
                                           port=port, publishers=publishers),
            "manifest_path": str(manifest),
            "staging_dir": str(staging),
            "chrome_running": bool(status.get("chrome_running")),
            "port": port,
        })

    async def launch_chrome(self, request: web.Request) -> web.Response:
        status = _status_safe(self)
        port = int(status["chrome_port"])
        if status["chrome_running"]:
            return _json({"ok": True, "already_running": True, "port": port})
        try:
            plan = self._plan(status)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail,
                          "port": port}, 400)
        try:
            plan.download_dir.mkdir(parents=True, exist_ok=True)
            plan.profile_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _json({"ok": False, "error": "E_CHROME_PROFILE",
                          "detail": str(exc), "port": port}, 500)
        try:
            handle = await asyncio.to_thread(self.launch, plan)
        except ChromeLaunchError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail,
                          "port": port}, 500)
        except (OSError, RuntimeError) as exc:
            return _json({"ok": False, "error": "E_CHROME_LAUNCH",
                          "detail": str(exc), "port": port}, 500)
        ready, waited, failure = await self._await_ready(port, handle)
        if failure is not None:
            return _json({"ok": False, "error": failure.code, "detail": failure.detail,
                          "port": port, "waited_ms": waited, **plan.as_dict()}, 500)
        return _json({"ok": True, "already_running": False, "port": port,
                      "ready": ready, "waited_ms": waited, **plan.as_dict()})

    async def focus_chrome(self, request: web.Request) -> web.Response:
        status = _status_safe(self)
        port = int(status["chrome_port"])
        if port in FORBIDDEN_CHROME_PORTS:  # pragma: no cover - _chrome_port rewrites it
            return _json({"ok": False, "error": "E_CHROME_PORT_FORBIDDEN", "port": port}, 400)
        profile_dir = Path(status["chrome_profile_dir"] or self.root)
        try:
            info = await asyncio.to_thread(self.focus, port, profile_dir)
        except BridgeInputError as exc:
            code = 404 if exc.code == "E_CHROME_WINDOW_NOT_FOUND" else 400
            return _json({"ok": False, "error": exc.code, "detail": exc.detail,
                          "port": port}, code)
        except (OSError, RuntimeError) as exc:  # pragma: no cover - defensive
            return _json({"ok": False, "error": "E_CHROME_FOCUS", "detail": str(exc),
                          "port": port}, 500)
        payload = {"ok": True, "port": port}
        payload.update(info or {})
        return _json(payload)

    async def notify(self, request: web.Request) -> web.Response:
        """Explicit toast (the settings-page test button). Text is clipped, never logged."""
        try:
            payload = await _read_json(request)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code}, 400)
        title = _clip(payload.get("title") or "LiteratureManager", MAX_NOTIFY_TITLE)
        message = _clip(payload.get("message") or "", MAX_NOTIFY_MESSAGE)
        kind = _clip(payload.get("kind") or "info", 20)
        # 显式传入的文案优先；按钮文案同理（测试提醒按钮要能验证双语）。
        labels = _toast_labels(payload.get("language"))
        yes_label = _clip(payload.get("yes_label") or labels["yes"], 40)
        no_label = _clip(payload.get("no_label") or labels["no"], 40)
        status = _status_safe(self)
        port = int(status.get("chrome_port") or 0)
        profile_dir = status.get("chrome_profile_dir") or ""
        try:
            await asyncio.to_thread(
                self._fire_toast, title, message, port=port,
                profile_dir=profile_dir, focus_chrome=False,
                yes_label=yes_label, no_label=no_label)
        except Exception as exc:  # noqa: BLE001 - surface a stable code, not a traceback
            return _json({"ok": False, "error": "E_NOTIFY_FAILED", "detail": str(exc)}, 500)
        return _json({"ok": True, "sent": True, "kind": kind,
                      "notifications_enabled": self._notifications_enabled()})

    async def attention_get(self, request: web.Request) -> web.Response:
        return _json({"ok": True, "attention": self.attention_snapshot()})

    async def attention_clear(self, request: web.Request) -> web.Response:
        return _json({"ok": True, "attention": self.clear_attention()})

    async def _await_ready(self, port: int, handle, timeout: float | None = None):
        """Poll the debug port until Chrome answers; never return before it does.

        The old handler fired the process and replied 200 immediately, so the
        panel showed "started" while nothing was listening — the second half of
        the "启动 Chrome 无反应" bug report.
        """
        budget = self.ready_timeout if timeout is None else float(timeout)
        started = time.monotonic()
        deadline = started + max(0.0, budget)
        while True:
            try:
                if self.probe(port):
                    return True, int((time.monotonic() - started) * 1000), None
            except Exception:  # noqa: BLE001 - keep probing, a bad probe is not fatal
                pass
            code = handle.poll() if handle is not None else None
            if code not in (None, 0):
                tail = handle.log_tail() if handle is not None else ""
                return False, int((time.monotonic() - started) * 1000), BridgeInputError(
                    "E_CHROME_LAUNCH", tail or ("启动进程退出码 %s" % code))
            if time.monotonic() >= deadline:
                tail = handle.log_tail() if handle is not None else ""
                detail = "等待 %.0f 秒后 127.0.0.1:%d 仍无响应" % (budget, port)
                return False, int((time.monotonic() - started) * 1000), BridgeInputError(
                    "E_CHROME_NOT_READY", ("%s %s" % (detail, tail)).strip())
            await asyncio.sleep(CHROME_READY_POLL)

    async def import_staging(self, request: web.Request) -> web.Response:
        try:
            payload = await _read_json(request)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code}, 400)
        library_id = str(payload.get("library_id") or "").strip()
        if not library_id:
            return _json({"ok": False, "error": "E_LIBRARY_REQUIRED"}, 400)

        status = _status_safe(self)
        directory = Path(str(payload.get("dir") or status["staging_dir"])).expanduser()
        manifest = Path(str(payload.get("manifest") or status["manifest_path"])).expanduser()
        selector = payload.get("job_id")
        move_processed = bool(payload.get("move_processed", True))
        allow_single_page = bool(payload.get("allow_single_page", False))
        use_manifest = manifest.is_file()

        def _run() -> dict:
            from litman.archive import import_manual_directory

            with db_access.short_db(self.root) as database:
                job_id = None if use_manifest else _resolve_job(database, selector, None)
                return import_manual_directory(
                    database, directory, library_id, job_id=job_id,
                    manifest_path=manifest if use_manifest else None,
                    move_processed=move_processed,
                    allow_single_page=allow_single_page)

        try:
            result = await asyncio.to_thread(_run)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
        except db_access.DatabaseError as exc:
            code = 409 if exc.code == "E_DB_LOCKED" else 503
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, code)
        except Exception as exc:  # noqa: BLE001 - ArchiveError and friends carry codes
            code = getattr(exc, "code", "E_IMPORT_FAILED")
            return _json({"ok": False, "error": code, "detail": str(exc)}, 400)
        return _json({"ok": True, **result,
                      "staging_dir": str(directory),
                      "staging_pdf_count": _pdf_count(directory),
                      "used_manifest": use_manifest})

    async def terminal_input(self, request: web.Request) -> web.Response:
        if self.terminals is None:  # pragma: no cover - always injected by create_app
            return _json({"ok": False, "error": "E_PTY_DISABLED"}, 503)
        try:
            payload = await _read_json(request)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code}, 400)
        data = payload.get("data")
        if not isinstance(data, str) or not data:
            return _json({"ok": False, "error": "E_BAD_INPUT"}, 400)
        if len(data) > MAX_TERMINAL_INPUT:
            return _json({"ok": False, "error": "E_INPUT_TOO_LARGE"}, 400)
        sid = request.match_info["sid"]

        # Legacy shape: a bare {data} write keeps working for the xterm socket path.
        wait_ready = _truthy(payload.get("wait_ready"))
        submit = _truthy(payload.get("submit"))
        if not wait_ready and not submit:
            try:
                self.terminals.write(sid, data)
            except TerminalError as exc:
                status = 404 if exc.code == "E_PTY_UNKNOWN" else 400
                return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status)
            return _json({"ok": True, "session": sid, "bytes": len(data)})

        try:
            result = await asyncio.to_thread(
                self._write_gated, sid, data,
                wait_ready=wait_ready,
                ready_timeout=_float_or(payload.get("ready_timeout"),
                                        self.terminal_ready_timeout),
                submit=submit,
                submit_delay=_float_or(payload.get("submit_delay"), self.submit_delay))
        except TerminalError as exc:
            status = {"E_PTY_UNKNOWN": 404, "E_PTY_CLOSED": 409}.get(exc.code, 400)
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status)
        return _json({"ok": True, "session": sid, "bytes": result.pop("bytes"), **result})

    # -- terminal gate (runs off the event loop: it blocks on purpose) -----

    def _write_gated(self, sid: str, data: str, *, wait_ready: bool,
                     ready_timeout: float, submit: bool, submit_delay: float) -> dict:
        session = self._live_session(sid)
        text = data.replace("\r\n", "\n")
        if submit:
            text = text.rstrip("\r\n").rstrip()

        ready, waited = False, 0
        if wait_ready:
            ready, waited = self._wait_for_prompt(session, ready_timeout)

        if submit:
            if text:
                session.write(text)
            if submit_delay > 0:
                # Ink/fzf style readers treat a chunked "text\r" as noise; the
                # trailing Enter has to arrive as its own keystroke.
                time.sleep(float(submit_delay))
            session.write("\r")
        else:
            session.write(data)
        return {"bytes": len(data), "ready": ready, "ready_waited_ms": waited,
                "submitted": submit}

    def _live_session(self, sid: str):
        getter = getattr(self.terminals, "get", None)
        session = getter(sid) if callable(getter) else None
        if session is None:
            raise TerminalError("E_PTY_UNKNOWN", "no terminal session %r" % sid)
        if getattr(session, "closed", False):
            raise TerminalError("E_PTY_CLOSED", "terminal %r already exited" % sid)
        return session

    def _wait_for_prompt(self, session, timeout: float) -> tuple[bool, int]:
        """Wait for a painted prompt, tolerating Ink's continuously redrawn UI."""
        started = time.monotonic()
        budget = max(0.0, float(timeout))
        deadline = started + budget
        matched_at: float | None = None
        previous: str | None = None
        while True:
            if getattr(session, "closed", False):
                raise TerminalError("E_PTY_CLOSED",
                                    "terminal exited while waiting for its prompt")
            text = strip_ansi(session.snapshot() or "")
            if prompt_ready(text):
                now = time.monotonic()
                if matched_at is None:
                    matched_at = now
                if (previous is not None and previous == text) or now - matched_at >= 0.5:
                    return True, int((now - started) * 1000)
                previous = text
            else:
                matched_at, previous = None, None
            if time.monotonic() >= deadline:
                # Best effort: an unfamiliar banner is not a reason to refuse the
                # prompt, it only means the caller cannot claim readiness.
                return False, int((time.monotonic() - started) * 1000)
            time.sleep(0.1)


def _status_safe(bridge: Stage3Bridge) -> dict:
    try:
        return bridge._status()
    except Exception:  # noqa: BLE001 - the panel must render even with a bad config
        return {"chrome_port": 9333, "chrome_running": False, "campus_lit_dir": "",
                "campus_lit_dir_exists": False, "staging_dir": "", "staging_pdf_count": 0,
                "manifest_path": "", "chrome_script": "", "chrome_script_exists": False,
                "chrome_browser": "", "chrome_browser_family": "",
                "chrome_profile_dir": ""}


def _cnki_stage3(bridge: Stage3Bridge):
    """惰性挂一个知网 Stage-3 管理器在 bridge 上；注入的东西优先。"""
    from litman.acquisition.cnki_cdp import CnkiStage3Manager

    current = getattr(bridge, "cnki_stage3", None)
    if isinstance(current, CnkiStage3Manager):
        return current
    created = CnkiStage3Manager(
        bridge.root, config=_config_for(bridge.root),
        cdp_factory=getattr(bridge, "cnki_cdp_factory", None),
        sleep_fn=getattr(bridge, "cnki_sleep_fn", None),
        validator_backend=getattr(bridge, "cnki_validator_backend", None))
    try:
        bridge.cnki_stage3 = created
    except AttributeError:  # pragma: no cover - 被注入的假 bridge
        pass
    return created


def _cnki_failure(exc) -> web.Response:
    """知网 Stage-3 的错误映射：要人处理是 409，忙也是 409，其余 400。"""
    code = getattr(exc, "code", "") or "E_CNKI_STAGE3"
    detail = getattr(exc, "detail", "") or str(exc)
    if code == "E_CNKI_NEED_HUMAN":
        return _json({"ok": False, "error": code,
                      "pause_reason": getattr(exc, "pause_reason", "") or "login",
                      "detail": detail}, 409)
    if code in ("E_CNKI_STAGE3_BUSY", "E_CNKI_NOT_PAUSED", "E_CNKI_NOT_RUNNING",
                "E_DB_LOCKED"):
        return _json({"ok": False, "error": code, "detail": detail}, 409)
    if code == "E_CNKI_NO_CANDIDATES":
        return _json({"ok": False, "error": code, "detail": detail}, 400)
    return _json({"ok": False, "error": code, "detail": detail}, 400)


async def _cnki_stage3_start(request: web.Request) -> web.Response:
    """``POST /api/stage3/cnki/start`` —— 串行下 PDF 并归档（能力 C）。"""
    bridge: Stage3Bridge = request.app[STAGE3]
    try:
        payload = await _read_json(request)
    except BridgeInputError as exc:
        return _json({"ok": False, "error": exc.code}, 400)
    params: dict = {}
    for key in ("job_id", "library_id"):
        if payload.get(key) not in (None, ""):
            params[key] = payload[key]
    ids = payload.get("job_item_ids")
    if isinstance(ids, list):
        params["job_item_ids"] = [item for item in ids if str(item or "").strip()]
    for key in ("delay_min", "delay_max"):
        value = payload.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            params[key] = float(value)
        except (TypeError, ValueError):
            continue
    manager = _cnki_stage3(bridge)
    try:
        snapshot = await manager.start(**params)
    except Exception as exc:  # noqa: BLE001 - 稳定码由 _cnki_failure 归一
        return _cnki_failure(exc)
    return _json({"ok": True, "status": snapshot})


async def _cnki_stage3_resume(request: web.Request) -> web.Response:
    bridge: Stage3Bridge = request.app[STAGE3]
    manager = _cnki_stage3(bridge)
    try:
        snapshot = await manager.resume()
    except Exception as exc:  # noqa: BLE001
        return _cnki_failure(exc)
    return _json({"ok": True, "status": snapshot})


async def _cnki_stage3_pause(request: web.Request) -> web.Response:
    """``POST /api/stage3/cnki/pause`` —— 用户主动暂停，落 ``PAUSED``。

    与 ``PAUSED_NEED_HUMAN`` 的区别只在语义：那个在等用户去浏览器里过验证码/登录，
    这个纯粹是用户想歇一会儿。``resume`` 两种都收，所以前端不必分辨。
    """
    bridge: Stage3Bridge = request.app[STAGE3]
    manager = _cnki_stage3(bridge)
    try:
        snapshot = await manager.pause()
    except Exception as exc:  # noqa: BLE001
        return _cnki_failure(exc)
    return _json({"ok": True, "status": snapshot})


async def _cnki_stage3_stop(request: web.Request) -> web.Response:
    bridge: Stage3Bridge = request.app[STAGE3]
    manager = _cnki_stage3(bridge)
    return _json({"ok": True, "status": await manager.stop()})


async def _cnki_stage3_status(request: web.Request) -> web.Response:
    bridge: Stage3Bridge = request.app[STAGE3]
    manager = _cnki_stage3(bridge)
    return _json(dict(manager.snapshot()))


def add_routes(app: web.Application, bridge: Stage3Bridge) -> None:
    app[STAGE3] = bridge
    router = app.router
    router.add_get("/api/stage3/unresolved", bridge.unresolved)
    router.add_post("/api/stage3/unresolved/dismiss", bridge.dismiss_unresolved)
    router.add_post("/api/stage3/export", bridge.export)
    router.add_post("/api/stage3/resume", bridge.resume)
    router.add_post("/api/stage3/launch-chrome", bridge.launch_chrome)
    router.add_post("/api/stage3/import", bridge.import_staging)
    router.add_post("/api/stage3/focus-chrome", bridge.focus_chrome)
    router.add_post("/api/stage3/notify", bridge.notify)
    router.add_get("/api/stage3/attention", bridge.attention_get)
    router.add_post("/api/stage3/attention/clear", bridge.attention_clear)
    router.add_post("/api/terminal/sessions/{sid}/input", bridge.terminal_input)
    # V4.0-W37A：知网确定性批量下 PDF。全部是 POST + 一个 GET 状态，
    # 由 ``CnkiStage3Manager`` 单实例串行执行；重复启动 409。
    router.add_post("/api/stage3/cnki/start", _cnki_stage3_start)
    router.add_post("/api/stage3/cnki/pause", _cnki_stage3_pause)
    router.add_post("/api/stage3/cnki/resume", _cnki_stage3_resume)
    router.add_post("/api/stage3/cnki/stop", _cnki_stage3_stop)
    router.add_get("/api/stage3/cnki/status", _cnki_stage3_status)

