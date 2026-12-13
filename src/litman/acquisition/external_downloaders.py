"""外部下载器驱动（Motrix / Ghost Downloader / IDM 一类），Wave 39A。

三条不可协商的边界，全部落在本模块里：

1. **零明文密钥**：RPC 的 ``token`` 只从 ``rpc_secret_env`` 指定的环境变量读，
   永不写入 ``settings.json``、永不进日志、永不进异常消息（:func:`_scrub` 兜底）。
2. **回环白名单**：``aria2_rpc`` 的端点必须是回环地址。把一条文献 URL 交给外部
   RPC 进程已经是"信任边界之外"的动作，再允许它指向公网主机就是把整条下载链
   外包给陌生人。
3. **零命令注入**：``cli`` 驱动一律 ``subprocess.run(..., shell=False)``，且只对
   argv 列表元素做 ``{url}`` / ``{dir}`` / ``{filename}`` / ``{out}`` 四个占位符
   的**字面替换**（不是 ``str.format``——那会顺带吃掉用户 argv 里的花括号）。

驱动失败一律返回 ``ok=False`` 的结果对象而不是抛穿调用方：上层据此**无感回退**
到 LitMan 内置下载器。外部下载器只是"更快的一条路"，不是"唯一的一条路"。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from ..env_lookup import read_env_var

__all__ = [
    "ExternalDownloadError",
    "ExternalDownloadResult",
    "delegate_to_external",
    "describe_downloader",
    "is_loopback_endpoint",
    "test_downloader",
]

#: JSON-RPC 的超时：本机回环，1.5s 已经足够宽松（Motrix 冷启动时偶尔要 800ms）。
RPC_TIMEOUT = 5.0
#: aria2 轮询间隔与总体等待上限。上限刻意给到 10 分钟：一条 200 MB 的 PDF 走
#: 代理时确实可能跑这么久，超过它不是"慢"而是"卡住了"。
POLL_INTERVAL = 0.5
DOWNLOAD_DEADLINE = 600.0

#: 读 RPC 错误响应体的上限：够放下一个 JSON-RPC error 对象，又不至于被恶意
#: 端点用几个 G 的回话把我们拖死。
ERROR_BODY_LIMIT = 4096

#: 三种"鉴权类失败"的引导文案。**只出现环境变量名，绝不出现它的值**——用户需要
#: 的是"去哪配"，不是"密钥是什么"。
AUTH_HINT_NO_ENV_NAME = (
    "Motrix/aria2 已启用 RPC 密钥鉴权，但当前下载器配置未填写 RPC 密钥环境变量名"
    "（例如 MOTRIX_RPC_SECRET）。请在下载器设置里填写变量名后重试。")
AUTH_HINT_ENV_MISSING = (
    "Motrix/aria2 要求 RPC 密钥鉴权，但当前未读到环境变量 %s"
    "（请在系统/用户环境变量中配置并点击确定，或核对变量名拼写）。")
AUTH_HINT_REJECTED = (
    "Motrix/aria2 拒绝了环境变量 %s 中的 RPC 密钥，"
    "请核对下载器设置里的 RPC 密钥与环境变量中的值是否一致。")
#: CLI 驱动等文件稳定的采样：两次 size 相同且间隔 ``CLI_SETTLE`` 才算落盘完成。
CLI_SETTLE = 1.0
CLI_DEADLINE = 600.0
CLI_TIMEOUT = 30.0

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"})
_PLACEHOLDERS = ("url", "dir", "filename", "out")
_FAILED_STATES = frozenset({"error", "removed"})


class ExternalDownloadError(RuntimeError):
    """外部下载器的一次失败：``code`` 是稳定错误码，``detail`` 必须已脱敏。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


@dataclass
class ExternalDownloadResult:
    ok: bool
    code: str = ""
    path: str | None = None
    bytes_written: int = 0
    channel: str = ""
    detail: str = ""


# --------------------------------------------------------------------------- #
# 安全边界
# --------------------------------------------------------------------------- #
def is_loopback_endpoint(url: str) -> bool:
    """端点是否指向本机回环。解析失败一律 ``False``（宁可拒绝，不冒险）。"""
    try:
        parts = urllib.parse.urlsplit(str(url or "").strip())
        host = (parts.hostname or "").strip().casefold()
    except ValueError:
        return False
    if parts.scheme.casefold() not in ("http", "https"):
        return False
    if parts.username or parts.password:
        return False
    return host in _LOOPBACK_HOSTS


def _scrub(text, secret: str = "") -> str:
    """把可能出现在服务端回话里的密钥抹掉，再截断到可落库的长度。

    外部进程的回话是**不可信文本**：即便我们从不主动打印密钥，某些 RPC 实现会在
    错误消息里回显请求参数。这里做最后一次兜底，保证 ``source_attempts.detail``
    与 ``candidate_json`` 里不会有密钥。
    """
    value = str(text or "")
    if secret:
        value = value.replace(secret, "REDACTED")
    return value[:200]


def _rpc_secret(entry) -> str:
    """按 ``rpc_secret_env`` 读环境变量；未设置就是"不带 token"，不是错误。

    读值一律走 :func:`litman.env_lookup.read_env_var`：它在 Windows 上会回退到
    注册表，于是"刚在用户环境变量里加了一条、没重启 litman"这种情况也能读到。
    """
    name = str((entry or {}).get("rpc_secret_env") or "").strip()
    if not name:
        return ""
    return read_env_var(name)


def _rpc_secret_env_name(entry) -> str:
    return str((entry or {}).get("rpc_secret_env") or "").strip()


def _read_error_body(exc) -> dict:
    """从 ``HTTPError`` 里读一个限长 JSON 体；读不到就返回空字典。

    Motrix 开 RPC 密钥后，不带正确 token 的调用会回 ``400`` + 一个 JSON-RPC
    ``{"error":{"code":1,"message":"Unauthorized"}}``。泛化成 ``E_DOWNLOADER_HTTP``
    会让用户以为"服务没起"，所以这里必须把那个对象读出来看一眼。
    """
    try:
        raw = exc.read(ERROR_BODY_LIMIT)
    except Exception:  # noqa: BLE001 - 读不出体就按普通 HTTP 错误处理
        return {}
    if not raw:
        return {}
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _rpc_error_is_auth(status: int, payload: dict) -> bool:
    """这次失败是不是"密钥不对/没带密钥"。

    两条判据缺一不可地宽松：HTTP 本身就是 401；或者 400 + JSON-RPC 说
    ``Unauthorized``（aria2 的 ``code == 1``）。别的 400 一律不冒充鉴权问题。
    """
    if status == 401:
        return True
    error = payload.get("error")
    if not isinstance(error, dict):
        return False
    message = str(error.get("message") or "").strip().casefold()
    if "unauthorized" in message or "forbidden" in message:
        return status in (400, 401, 403)
    try:
        code = int(error.get("code"))
    except (TypeError, ValueError):
        return False
    return code == 1 and status in (400, 401)


def _auth_hint(env_name: str, secret_present: bool) -> str:
    """按"变量名有没有/值读没读到"给出三种不同的可操作诊断。"""
    if not env_name:
        return AUTH_HINT_NO_ENV_NAME
    if not secret_present:
        return AUTH_HINT_ENV_MISSING % env_name
    return AUTH_HINT_REJECTED % env_name


# --------------------------------------------------------------------------- #
# JSON-RPC 2.0（aria2 协议）
# --------------------------------------------------------------------------- #
def _rpc_call(endpoint: str, method: str, params: list, *, secret: str = "",
              timeout: float = RPC_TIMEOUT, opener=None, secret_env: str = ""):
    """发一次 JSON-RPC 2.0 调用并返回 ``result``；失败抛 :class:`ExternalDownloadError`。

    ``params`` 里的 ``token:<secret>`` 若存在必须是**第一个**参数——这是 aria2
    的协议约定，不是我们的选择。

    ``secret_env`` 只用来在鉴权失败时拼一句"该去配什么"的引导；它本身是变量名，
    可以安全地出现在错误详情里，而它的**值**永远不出现。
    """
    if not is_loopback_endpoint(endpoint):
        raise ExternalDownloadError("E_DOWNLOADER_NON_LOOPBACK",
                                    "endpoint is not a loopback address")
    call_params = list(params)
    if secret:
        call_params = ["token:" + secret] + call_params
    body = json.dumps({"jsonrpc": "2.0", "id": "litman", "method": method,
                       "params": call_params}).encode("utf-8")
    request = urllib.request.Request(
        endpoint, data=body,
        headers={"Content-Type": "application/json",
                 "Accept": "application/json"}, method="POST")
    try:
        open_fn = opener or urllib.request.urlopen
        response = open_fn(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        payload = _read_error_body(exc)
        if _rpc_error_is_auth(status, payload):
            # 先擦掉可能被回显的密钥，再拼引导——顺序不能反。
            raise ExternalDownloadError(
                "E_DOWNLOADER_AUTH",
                _scrub(_auth_hint(secret_env, bool(secret)), secret)) from None
        raise ExternalDownloadError("E_DOWNLOADER_HTTP",
                                    "HTTP %s" % status) from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ExternalDownloadError("E_DOWNLOADER_UNREACHABLE",
                                    _scrub(type(exc).__name__, secret)) from None
    with response:
        try:
            raw = response.read(256 * 1024)
        except (OSError, ConnectionError) as exc:
            raise ExternalDownloadError("E_DOWNLOADER_READ",
                                        _scrub(type(exc).__name__, secret)) from None
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise ExternalDownloadError("E_DOWNLOADER_BAD_JSON", "response is not JSON") from None
    if not isinstance(payload, dict):
        raise ExternalDownloadError("E_DOWNLOADER_BAD_JSON", "response is not an object")
    error = payload.get("error")
    if isinstance(error, dict):
        raise ExternalDownloadError(
            "E_DOWNLOADER_RPC",
            _scrub("rpc %s: %s" % (error.get("code", ""), error.get("message", "")), secret))
    if "result" not in payload:
        raise ExternalDownloadError("E_DOWNLOADER_BAD_JSON", "response has no result")
    return payload["result"]


def _aria2_options(dest: Path) -> dict:
    """落盘参数：目录与文件名都由 LitMan 指定（外部进程不许自己挑地方）。"""
    return {
        "dir": str(dest.parent),
        "out": dest.name,
        # 覆盖/改名一律关掉：槽位文件名是我们自己的契约，被 aria2 悄悄改成
        # ``name.1.pdf`` 会让后续 SHA-256 读到一个不存在的路径。
        "allow-overwrite": "true",
        "auto-file-renaming": "false",
        "continue": "false",
    }


def _wait_for_aria2(endpoint: str, gid: str, *, secret: str, dest: Path,
                    sleep=time.sleep, deadline: float = DOWNLOAD_DEADLINE,
                    poll_interval: float = POLL_INTERVAL, clock=time.monotonic,
                    secret_env: str = "") -> int:
    """轮询 ``aria2.tellStatus`` 到终态；返回落盘字节数。"""
    start = clock()
    last_status = ""
    while True:
        if clock() - start > deadline:
            raise ExternalDownloadError("E_DOWNLOADER_TIMEOUT",
                                        "aria2 did not finish within %.0fs" % deadline)
        status = _rpc_call(endpoint, "aria2.tellStatus", [gid], secret=secret,
                           secret_env=secret_env)
        if isinstance(status, dict):
            last_status = str(status.get("status") or "")
        else:
            last_status = ""
        if last_status == "complete":
            try:
                return int(dest.stat().st_size)
            except OSError:
                raise ExternalDownloadError("E_DOWNLOADER_EMPTY",
                                            "aria2 reported complete but the file is gone") from None
        if last_status in _FAILED_STATES:
            detail = ""
            if isinstance(status, dict):
                detail = str(status.get("errorMessage") or status.get("errorCode") or "")
            raise ExternalDownloadError("E_DOWNLOADER_ARIA2_" + last_status.upper(),
                                        _scrub(detail, secret))
        sleep(poll_interval)


def download_via_aria2(entry, *, url: str, dest: Path, sleep=time.sleep,
                       opener=None, deadline: float = DOWNLOAD_DEADLINE,
                       poll_interval: float = POLL_INTERVAL,
                       clock=time.monotonic) -> ExternalDownloadResult:
    """``aria2.addUri`` + 轮询 ``tellStatus``：外部下载器最常用的一条路。"""
    endpoint = str((entry or {}).get("endpoint") or "").strip()
    secret = _rpc_secret(entry)
    secret_env = _rpc_secret_env_name(entry)
    channel = "external:%s" % str((entry or {}).get("id") or "aria2")
    dest = Path(dest)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExternalDownloadError("E_DOWNLOADER_TARGET",
                                    _scrub(type(exc).__name__)) from None
    gid = _rpc_call(endpoint, "aria2.addUri", [[url], _aria2_options(dest)],
                    secret=secret, opener=opener, secret_env=secret_env)
    if not isinstance(gid, str) or not gid.strip():
        raise ExternalDownloadError("E_DOWNLOADER_RPC", "aria2.addUri returned no gid")
    written = _wait_for_aria2(endpoint, gid.strip(), secret=secret, dest=dest,
                              sleep=sleep, deadline=deadline,
                              poll_interval=poll_interval, clock=clock,
                              secret_env=secret_env)
    if written <= 0:
        raise ExternalDownloadError("E_DOWNLOADER_EMPTY", "downloaded file is empty")
    return ExternalDownloadResult(ok=True, code="DOWNLOADED", path=str(dest),
                                  bytes_written=written, channel=channel)


# --------------------------------------------------------------------------- #
# CLI 驱动
# --------------------------------------------------------------------------- #
def render_argv(args, *, url: str, dest: Path) -> list:
    """把占位符替换成字面值（**不是** ``str.format``）。

    只替换元素里出现的 ``{url}`` / ``{dir}`` / ``{filename}`` / ``{out}`` 四个
    记号，其余花括号原样保留——否则用户的 argv 模板里任何一个 ``{`` 都会让
    ``format`` 抛 ``KeyError``，甚至把环境里的值拼进命令。
    """
    dest = Path(dest)
    values = {"url": str(url or ""), "dir": str(dest.parent),
              "filename": dest.name, "out": str(dest)}
    out = []
    for item in args or ():
        text = str(item)
        for name in _PLACEHOLDERS:
            token = "{%s}" % name
            if token in text:
                text = text.replace(token, values[name])
        out.append(text)
    return out


def _wait_for_cli_output(dest: Path, *, sleep=time.sleep, deadline: float = CLI_DEADLINE,
                         settle: float = CLI_SETTLE, clock=time.monotonic) -> int:
    """等外部 CLI 把文件真正写完：**两次采样大小相同**才算稳定。

    IDM 这类程序 run 完就返回，文件是它自己的进程异步写的；只"等文件出现"
    会在半截文件上算 SHA-256，随后被 pdf_tech 判成截断。
    """
    start = clock()
    last = -1
    while True:
        try:
            size = dest.stat().st_size
        except OSError:
            size = -1
        if size > 0 and size == last:
            return size
        if clock() - start > deadline:
            raise ExternalDownloadError("E_DOWNLOADER_TIMEOUT",
                                        "external CLI produced no file within %.0fs" % deadline)
        last = size if size > 0 else -1
        sleep(settle if size > 0 else 0.25)


def download_via_cli(entry, *, url: str, dest: Path, runner=None, environ=None,
                     sleep=time.sleep, deadline: float = CLI_DEADLINE,
                     timeout: float = CLI_TIMEOUT,
                     clock=time.monotonic) -> ExternalDownloadResult:
    """``subprocess.run(shell=False)`` 调起外部可执行文件，再等它把文件写完。"""
    dest = Path(dest)
    channel = "external:%s" % str((entry or {}).get("id") or "cli")
    executable = str((entry or {}).get("resolved_executable")
                     or (entry or {}).get("executable") or "").strip()
    if not executable:
        raise ExternalDownloadError("E_DOWNLOADER_NOT_INSTALLED",
                                    "no executable configured or detected")
    argv = [executable] + render_argv((entry or {}).get("args") or [], url=url, dest=dest)
    run = runner or subprocess.run
    env = dict(os.environ if environ is None else environ)
    env.update(dict((entry or {}).get("env") or {}))
    try:
        completed = run(argv, shell=False, timeout=timeout, capture_output=True,
                        env=env, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ExternalDownloadError("E_DOWNLOADER_CLI_FAILED",
                                    _scrub(type(exc).__name__)) from None
    code = int(getattr(completed, "returncode", 0) or 0)
    if code != 0:
        raise ExternalDownloadError("E_DOWNLOADER_CLI_EXIT",
                                    "exit code %d" % code)
    written = _wait_for_cli_output(dest, sleep=sleep, deadline=deadline, clock=clock)
    return ExternalDownloadResult(ok=True, code="DOWNLOADED", path=str(dest),
                                  bytes_written=written, channel=channel)


def delegate_to_external(entry, *, url: str, dest: Path, **kwargs) -> ExternalDownloadResult:
    """按 ``kind`` 分派；任何失败都收束成 ``ok=False`` 的结果，绝不往上抛。"""
    kind = str((entry or {}).get("kind") or "").strip().casefold()
    try:
        if kind == "aria2_rpc":
            return download_via_aria2(entry, url=url, dest=dest, **kwargs)
        if kind == "cli":
            return download_via_cli(entry, url=url, dest=dest, **kwargs)
        return ExternalDownloadResult(ok=False, code="E_DOWNLOADER_KIND",
                                      detail="unsupported kind: %s" % (kind or "none"),
                                      channel="external:%s" % (entry or {}).get("id", ""))
    except ExternalDownloadError as exc:
        return ExternalDownloadResult(ok=False, code=exc.code, detail=exc.detail,
                                      channel="external:%s" % (entry or {}).get("id", ""))
    except Exception as exc:  # noqa: BLE001 - 外部驱动异常不得中断下载链
        return ExternalDownloadResult(ok=False, code="E_DOWNLOADER_ERROR",
                                      detail=_scrub(type(exc).__name__),
                                      channel="external:%s" % (entry or {}).get("id", ""))


# --------------------------------------------------------------------------- #
# 诊断（``POST /api/downloaders/{id}/test``）
# --------------------------------------------------------------------------- #
def test_downloader(entry, *, opener=None, isfile=os.path.isfile, clock=time.monotonic,
                    environ=None) -> dict:
    """连通性自测：``aria2_rpc`` 打 ``aria2.getVersion``，``cli`` 只查文件存在。

    ``cli`` **绝不在测试时真的启动程序**：IDM 的测试动作不该在用户屏幕上弹一个
    下载框，更不该顺手排一条真实的下载任务。
    """
    kind = str((entry or {}).get("kind") or "").strip().casefold()
    started = clock()
    if kind == "aria2_rpc":
        endpoint = str((entry or {}).get("endpoint") or "").strip()
        secret = _rpc_secret(entry)
        secret_env = _rpc_secret_env_name(entry)
        # 只回布尔：前端要区分"没填变量名 / 填了但没读到 / 读到了被拒"三种引导，
        # 这三种判断都不需要密钥本身，也绝不允许它出现在响应里。
        probe = {"secret_env_configured": bool(secret_env),
                 "secret_env_present": bool(secret)}
        try:
            version = _rpc_call(endpoint, "aria2.getVersion", [], secret=secret,
                                opener=opener, secret_env=secret_env)
        except ExternalDownloadError as exc:
            return {"ok": False, "error": exc.code, "detail": exc.detail, **probe,
                    "elapsed_ms": int(max(0.0, clock() - started) * 1000)}
        info = version if isinstance(version, dict) else {}
        return {"ok": True, "kind": kind,
                "version": str(info.get("version") or ""),
                "enabled_features": list(info.get("enabledFeatures") or [])[:12],
                **probe,
                "elapsed_ms": int(max(0.0, clock() - started) * 1000)}
    if kind == "cli":
        executable = str((entry or {}).get("resolved_executable")
                         or (entry or {}).get("executable") or "").strip()
        exists = False
        if executable:
            try:
                exists = bool(isfile(executable))
            except OSError:
                exists = False
        if not exists:
            return {"ok": False, "error": "E_DOWNLOADER_NOT_INSTALLED",
                    "detail": "executable not found on disk",
                    "elapsed_ms": int(max(0.0, clock() - started) * 1000)}
        return {"ok": True, "kind": kind, "executable": executable,
                "elapsed_ms": int(max(0.0, clock() - started) * 1000)}
    return {"ok": False, "error": "E_DOWNLOADER_KIND",
            "detail": "unsupported kind: %s" % (kind or "none"),
            "elapsed_ms": 0}


def describe_downloader(entry, *, environ=None, isfile=os.path.isfile) -> dict:
    """``GET /api/downloaders`` 里单条下载器的读视图（含本机探测结果）。"""
    item = dict(entry or {})
    if not item.get("resolved_executable"):
        from ..portable import detect_downloader_executable

        item["resolved_executable"] = detect_downloader_executable(
            item, environ=environ, isfile=isfile)
    item["detected"] = bool(item["resolved_executable"]) or kind_is_rpc(item)
    return item


def kind_is_rpc(entry) -> bool:
    return str((entry or {}).get("kind") or "").strip().casefold() == "aria2_rpc"
