"""外挂依赖的只读状态探测（ADR-0001 / Q3 / Q11）。

DOFE 融合进 v2.0 后，GROBID 与「外部 CLI LLM」从必需依赖降级为**可选外挂**：
没有它们，PDF 解析退到内置文本层、裁决退到规则链，主流程仍能跑完。所以这里
只回答「在不在」，不负责安装、不负责修复，也绝不因为探测失败而抛异常——一个
健康检查把主流程炸掉，比外挂缺失本身更糟。

安全边界：
    * GROBID 只探测本地回环地址，请求强制绕过代理（避免把 127.0.0.1 发给远端
      代理）；
    * 环境变量检查只回报「有没有配置」，**绝不回报密钥明文**。
"""
from __future__ import annotations

import os
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

# 地址默认值只有一处定义：配置层（portable）。这里复用它，避免两处各写一个
# 字符串、改了一处忘了另一处。
from litman.portable import DEFAULT_GROBID_BASE

DEFAULT_GROBID_TIMEOUT = 1.5

# GROBID 的存活探针；200 + 非空 body 视为可用。
_ALIVE_PATH = "/api/isalive"

# 只读诊断的环境变量名（值一律不回传）。
ENV_LLM_CMD = "DOFE_LLM_CMD"
ENV_S2_KEY = "DOFE_S2_KEY"
ENV_LLM_TIMEOUT = "DOFE_LLM_TIMEOUT"

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"}


def _is_loopback(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").strip().casefold()
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def detect_grobid_status(base: str = DEFAULT_GROBID_BASE,
                         timeout: float = DEFAULT_GROBID_TIMEOUT) -> dict:
    """只读探测本机 GROBID；不可用时快速返回 ``available=False``。

    返回字典固定包含 ``available``、``base``、``detail``、``optional`` 四个键，
    调用方无需区分「探测失败」和「未安装」——两者都只是「不可用，走降级」。
    任何异常都被吞掉并转成 detail，绝不向上抛。
    """
    base_text = str(base or DEFAULT_GROBID_BASE).strip().rstrip("/")
    result = {
        "available": False,
        "base": base_text,
        "detail": "",
        "optional": True,
    }

    if not _is_loopback(base_text):
        # 只认回环：远程 GROBID 会把用户 PDF 的正文送到外部主机。
        result["detail"] = "仅探测本地回环地址，已跳过非本机地址"
        return result

    try:
        timeout_value = max(0.1, float(timeout))
    except (TypeError, ValueError):
        timeout_value = DEFAULT_GROBID_TIMEOUT

    url = base_text + _ALIVE_PATH
    try:
        request = urllib.request.Request(url, headers={"Accept": "*/*"})
        # 空 ProxyHandler：回环请求绝不经过系统代理。
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=timeout_value) as response:
            status = getattr(response, "status", 200)
            body = response.read(256)
        if status == 200:
            result["available"] = True
            result["detail"] = "GROBID 已就绪"
        else:
            result["detail"] = "GROBID 返回 HTTP %s" % status
    except urllib.error.HTTPError as exc:
        result["detail"] = "GROBID 返回 HTTP %s" % exc.code
    except (urllib.error.URLError, OSError, ValueError) as exc:
        result["detail"] = "未检测到 GROBID（%s）" % type(exc).__name__
    except Exception as exc:  # noqa: BLE001 - 健康检查绝不炸主流程
        result["detail"] = "探测异常（%s）" % type(exc).__name__
    return result


def detect_dofe_env_status() -> dict:
    """只读检查 DOFE 相关环境变量是否配置；**不回传任何密钥明文**。

    ``llm_cmd_program`` 只给可执行文件名（``basename``，去掉参数），够诊断
    「配的是哪个命令」，又不至于把命令行里可能带的凭证回显到日志或界面。
    """
    llm_cmd = (os.environ.get(ENV_LLM_CMD) or "").strip()
    s2_key = (os.environ.get(ENV_S2_KEY) or "").strip()
    timeout_raw = (os.environ.get(ENV_LLM_TIMEOUT) or "").strip()

    program = ""
    if llm_cmd:
        first = llm_cmd.split()[0].strip("\"'")
        if first:
            try:
                program = Path(first).name
            except (OSError, ValueError):
                program = ""

    timeout_value = None
    if timeout_raw:
        try:
            parsed = float(timeout_raw)
            timeout_value = int(parsed) if parsed.is_integer() else parsed
        except ValueError:
            timeout_value = None

    return {
        # 只答「有没有」，不答「是什么」。
        "llm_cmd_configured": bool(llm_cmd),
        "llm_cmd_program": program,
        "s2_key_configured": bool(s2_key),
        "llm_timeout_configured": bool(timeout_raw),
        "llm_timeout": timeout_value,
        "optional": True,
    }


def collect_status(grobid_base: str = DEFAULT_GROBID_BASE) -> dict:
    """把两组探测合成一份可直接展示的状态快照（供 CLI/TUI 与流水线前置检查）。"""
    return {
        "grobid": detect_grobid_status(grobid_base),
        "dofe_env": detect_dofe_env_status(),
    }
