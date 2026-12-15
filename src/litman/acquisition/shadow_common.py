"""L2 影子库公共核（纯标准库）：镜像池环境解析、URL 归一/绝对化、页面 GET。

三份内核（``shadow_scihub`` / ``shadow_libgen`` / ``shadow_annas``）原本各写一份
同样的实现，任何一处修正都会在另外两处漏掉。这里只收口**与 L1/L2 门控无关**的
公共原语；门控本身仍在 ``LastResortShadowAdapter`` 与 ``ShadowRetrieval``：

* **绝不弱化 TLS**：请求走调用方注入的 ``transport``（默认证书校验级别），本模块
  不提供任何跳过证书校验的开关；
* **绝不绕过人机验证**：本模块只做 GET 与链接字符串处理，命中验证码页面的判定
  仍由各内核返回 ``captcha``，上层只报 ``CAPTCHA_REQUIRED``；
* **零凭证外发**：页面请求头固定为 :data:`PAGE_HEADERS`（浏览器 UA + Accept），
  不读取、不附加任何 API Key / Cookie。

环境变量读取统一走 :func:`litman.env_lookup.first_env`：默认只看 ``os.environ``，
不回落 Windows 注册表，保证 ``mock.patch.dict(os.environ, ...)`` 的测试完全隔离。
"""

from __future__ import annotations

import urllib.error
import urllib.parse

from ..env_lookup import first_env

__all__ = [
    "absolutize",
    "absolutize_strict",
    "fetch_page",
    "mirrors_from_env",
    "normalize_mirror",
    "validate_mirror",
]


def normalize_mirror(value: str) -> str:
    """把一个镜像地址归一成 ``scheme://host[:port][/path]``；非法返回空串。

    拒绝：非 http(s) 协议、带用户名/口令的 URL（明文凭证）、主机名为空。
    方案名小写、尾斜杠去掉；路径其余部分保留。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme.casefold() not in ("http", "https"):
        return ""
    if not parts.hostname:
        return ""
    if parts.username or parts.password:
        return ""
    netloc = parts.netloc.rsplit("@", 1)[-1]
    path = parts.path.rstrip("/")
    return "%s://%s%s" % (parts.scheme.casefold(), netloc, path)


def validate_mirror(value: str) -> str:
    """更保守的镜像归一：只校验合法性并去掉尾斜杠，保留调用方原样拼写。"""
    text = str(value or "").strip().rstrip("/")
    if not text:
        return ""
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme.casefold() not in ("http", "https") or not parts.hostname:
        return ""
    if parts.username or parts.password:
        return ""
    return text


def mirrors_from_env(env_name, defaults, *, environ=None, normalize=None,
                     accept_semicolon: bool = False) -> list:
    """解析 ``env_name``（逗号分隔，可选分号兼容）→ 去重后的镜像列表。

    为空或全非法时退回 ``list(defaults)``；从环境变量读到的值只用于构造镜像
    地址，不会进日志或异常消息。
    """
    raw = ""
    try:
        if environ is None:
            raw = first_env((env_name,))
        else:
            raw = str(environ.get(env_name) or "").strip()
    except Exception:  # noqa: BLE001 - 注入的假 environ
        raw = ""
    if not raw:
        return list(defaults)
    text = raw.replace(";", ",") if accept_semicolon else raw
    normalizer = normalize or validate_mirror
    mirrors: list = []
    seen: set = set()
    for chunk in text.split(","):
        item = normalizer(chunk)
        if not item or item in seen:
            continue
        seen.add(item)
        mirrors.append(item)
    return mirrors or list(defaults)


def absolutize(url: str, base: str) -> str:
    """Sci-Hub 口径的宽松绝对化：相对路径 / 协议相对 / 任意 ``scheme://`` 都接受。

    ``extract_pdf_candidates`` 依赖它对 JS 转义链接（已还原 ``\\/``）的宽容：
    认不出协议的串会拼到镜像根下，再由上层只接受 http(s) 时丢弃。
    """
    text = str(url or "")
    if text.startswith("//"):
        return "https:" + text
    if text.startswith("/"):
        return str(base or "").rstrip("/") + text
    if text.startswith(("http://", "https://")):
        return text
    if "://" in text:
        return text
    return str(base or "").rstrip("/") + "/" + text.lstrip("/")


def absolutize_strict(url: str, base: str) -> str:
    """LibGen / Anna's 口径的严格绝对化：只认 ``//``、``/`` 与 http(s)。

    其余（``javascript:`` / ``mailto:`` / ``#`` / 裸相对片段）一律返回空串。
    """
    text = str(url or "").strip()
    if not text or text.startswith(("javascript:", "mailto:", "#")):
        return ""
    if text.startswith("//"):
        return "https:" + text
    if text.startswith("/"):
        return "%s%s" % (str(base or "").rstrip("/"), text)
    if text.lower().startswith(("http://", "https://")):
        return text
    return ""


def fetch_page(transport, url: str, *, include_retry_after: bool = False) -> tuple:
    """GET 一个 L2 页面，返回 ``(status, headers, body)``。

    只带固定的 :data:`PAGE_HEADERS`（浏览器 UA + Accept），**绝不**携带任何
    凭证。失败统一抛 ``shadow_scihub.SciHubRequestError``：

    * ``include_retry_after=True``（Sci-Hub 口径）把 ``Retry-After`` 带进异常，
      供指数退避重试使用；
    * 其它内核保持旧口径（``retry_after`` 为 ``None``），只分类错误。

    延迟导入 ``shadow_scihub`` 是为了避免 ``shadow_scihub`` 导入本模块时的循环。
    """
    from .shadow_scihub import (
        PAGE_HEADERS,
        PAGE_MAX_BYTES,
        SciHubRequestError,
        _retry_after_of,
        _status_kind,
        classify_error,
    )

    try:
        status, headers, body = transport.fetch_bytes(
            url, headers=PAGE_HEADERS, max_bytes=PAGE_MAX_BYTES)
    except SciHubRequestError:
        raise
    except urllib.error.HTTPError as exc:
        kwargs: dict = {"status": getattr(exc, "code", None)}
        if include_retry_after:
            kwargs["retry_after"] = _retry_after_of(getattr(exc, "headers", None))
        raise SciHubRequestError(_status_kind(getattr(exc, "code", None)),
                                 "HTTP %s" % getattr(exc, "code", ""),
                                 **kwargs) from None
    except Exception as exc:  # noqa: BLE001 - 统一交给 classify_error 归一
        kind = classify_error(exc)
        raise SciHubRequestError(kind, "%s: %s" % (type(exc).__name__, exc)) from exc
    status = int(status or 0)
    if status >= 400:
        kwargs = {"status": status}
        if include_retry_after:
            kwargs["retry_after"] = _retry_after_of(headers)
        raise SciHubRequestError(_status_kind(status), "HTTP %d" % status, **kwargs)
    return status, dict(headers or {}), bytes(body or b"")
