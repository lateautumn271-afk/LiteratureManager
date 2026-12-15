"""统一来源模块 SDK（V2.3-T1）。

一个"来源模块"（内置或用户自定义）只需要三样东西：

* 模块级 ``PLUGIN_MANIFEST``：声明 ``api_version``、名字、版本、需要/可选的环境变量；
* 一个适配器对象（有 ``fetch``）**或**一个 ``fetch(doi, context)`` 函数；
* ``create_source(context)`` 工厂（简写形态可直接导出 ``fetch``）。

本模块提供两件关键的东西：

1. :class:`SourceContext` —— 插件能拿到的**全部**能力。它拿不到数据库、拿不到
   文献库路径、碰不到磁盘归档；读环境变量还必须事先在清单里声明过变量名，
   防止自定义插件窥探别的来源的密钥。
2. :class:`SafePluginAdapter` —— 把任意插件产出包成标准 ``SourceResult``，并强制
   只放行 ``http(s)`` 协议 + 过 ``sanitize_url``；插件抛异常只变成 ``SOURCE_ERROR``，
   绝不击穿主流程。

安全边界与 ``acquisition.sources`` 同源：URL 一律脱敏，密钥一律只从环境变量读。
"""

from __future__ import annotations

import inspect
import json
import re
import urllib.error
import urllib.parse

from dataclasses import dataclass

from ..env_lookup import first_env
from .sources import Candidate, SourceResult, sanitize_url

PLUGIN_API_VERSION = 1
SOURCE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

# 这些名字是保留的：L2 兜底源、链本身、以及"未知"哨兵。
RESERVED_SOURCE_NAMES = frozenset({"scihub", "libgen", "annas_archive", "chain", "unknown",
                                   "generic_open_pdf"})

_ALLOWED_SCHEMES = ("http", "https")


class PluginValidationError(Exception):
    """插件契约不满足；``code`` 是稳定可断言的错误码。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class SourceManifest:
    api_version: int
    name: str
    display_name: str
    version: str
    description: str
    builtin: bool = False
    default_enabled: bool = True
    required_env: tuple = ()
    optional_env: tuple = ()
    homepage: str = ""

    @property
    def env_names(self) -> tuple:
        return tuple(self.required_env) + tuple(
            name for name in self.optional_env if name not in self.required_env)

    def as_dict(self) -> dict:
        return {
            "api_version": self.api_version,
            "name": self.name,
            "display_name": self.display_name,
            "version": self.version,
            "description": self.description,
            "builtin": self.builtin,
            "default_enabled": self.default_enabled,
            "required_env": list(self.required_env),
            "optional_env": list(self.optional_env),
            "homepage": self.homepage,
        }


def _require_text(raw: dict, key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PluginValidationError("E_PLUGIN_FIELD", "%s 必须是非空字符串" % key)
    return value.strip()


def _env_tuple(raw: dict, key: str) -> tuple:
    value = raw.get(key)
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise PluginValidationError("E_PLUGIN_ENV", "%s 必须是字符串列表" % key)
    names = []
    for item in value:
        if not isinstance(item, str) or not ENV_NAME_RE.match(item.strip()):
            raise PluginValidationError(
                "E_PLUGIN_ENV", "%s 里的 %r 不是合法的环境变量名" % (key, item))
        name = item.strip()
        if name not in names:
            names.append(name)
    return tuple(names)


def parse_manifest(raw, *, builtin: bool = False, reserved_names=()) -> SourceManifest:
    """严格校验 ``PLUGIN_MANIFEST``；任何不符都抛 :class:`PluginValidationError`。"""
    if not isinstance(raw, dict):
        raise PluginValidationError("E_PLUGIN_MANIFEST", "PLUGIN_MANIFEST 必须是 dict")

    api_version = raw.get("api_version")
    if isinstance(api_version, bool) or not isinstance(api_version, int):
        raise PluginValidationError("E_PLUGIN_API_VERSION", "api_version 必须是整数")
    if api_version != PLUGIN_API_VERSION:
        raise PluginValidationError(
            "E_PLUGIN_API_VERSION",
            "只支持 api_version=%d，收到 %d" % (PLUGIN_API_VERSION, api_version))

    name = _require_text(raw, "name")
    if not SOURCE_NAME_RE.match(name):
        raise PluginValidationError(
            "E_PLUGIN_NAME", "name 必须匹配 %s" % SOURCE_NAME_RE.pattern)
    reserved = {str(item).casefold() for item in (reserved_names or ())}
    if name in reserved or name in RESERVED_SOURCE_NAMES:
        raise PluginValidationError("E_PLUGIN_NAME_RESERVED", "%s 是保留的来源名" % name)

    display_name = _require_text(raw, "display_name")
    version = _require_text(raw, "version")
    description = _require_text(raw, "description")
    required_env = _env_tuple(raw, "required_env")
    optional_env = _env_tuple(raw, "optional_env")
    overlap = set(required_env) & set(optional_env)
    if overlap:
        raise PluginValidationError("E_PLUGIN_ENV",
                                    "变量同时出现在 required/optional：%s" % sorted(overlap))

    homepage = raw.get("homepage") or ""
    if not isinstance(homepage, str):
        raise PluginValidationError("E_PLUGIN_FIELD", "homepage 必须是字符串")
    default_enabled = raw.get("default_enabled", True)
    if not isinstance(default_enabled, bool):
        raise PluginValidationError("E_PLUGIN_FIELD", "default_enabled 必须是布尔值")

    return SourceManifest(
        api_version=api_version, name=name, display_name=display_name,
        version=version, description=description, builtin=bool(builtin),
        default_enabled=default_enabled, required_env=required_env,
        optional_env=optional_env, homepage=homepage.strip(),
    )


def _http_code(status) -> str:
    if status is None:
        return "TRANSPORT_ERROR"
    if status == 403:
        return "FORBIDDEN"
    if status == 404:
        return "NOT_FOUND"
    if status == 429:
        return "RATE_LIMITED"
    if isinstance(status, int) and status >= 500:
        return "SERVICE_UNAVAILABLE"
    return "HTTP_%s" % status


class SourceContext:
    """插件能看到的全部世界：一个 HTTP 传输、被白名单限定的环境变量、脱敏工具。

    刻意**没有**：数据库句柄、文献库路径、文件写入、归档 API。插件只产出候选 URL。
    """

    def __init__(self, transport, *, proxy_url: str | None = None,
                 allowed_env=(), source_name: str = "") -> None:
        self.transport = transport
        self.proxy_url = proxy_url
        self.allowed_env = frozenset(str(name) for name in (allowed_env or ()))
        self.source_name = str(source_name or "")

    # -- HTTP --------------------------------------------------------------

    def open_stream(self, url: str, headers: dict | None = None):
        return self.transport.open_stream(url, headers or {})

    def get_json(self, url: str, *, headers: dict | None = None,
                 max_body: int = 512 * 1024) -> tuple:
        """返回 ``(payload, error_code, http_status)``；成功时 error_code 为 None。"""
        try:
            response = self.open_stream(
                url, {"Accept": "application/json", **(headers or {})})
        except urllib.error.HTTPError as exc:
            return None, _http_code(exc.code), exc.code
        except (urllib.error.URLError, OSError, ValueError):
            return None, "TRANSPORT_ERROR", None
        with response:
            status = getattr(response, "status", 200)
            try:
                body = response.read(int(max_body) if max_body else 512 * 1024)
            except (OSError, ConnectionError):
                return None, "TRANSPORT_ERROR", status
        if status != 200:
            return None, _http_code(status), status
        try:
            return json.loads(body.decode("utf-8", "replace")), None, status
        except ValueError:
            return None, "INVALID_RESPONSE", status

    # -- 环境变量（白名单） -------------------------------------------------

    def env(self, name: str, default: str = "") -> str:
        """只允许读取清单里声明过的变量名；未声明一律返回 ``default``。"""
        key = str(name or "").strip()
        if not key or key not in self.allowed_env:
            return default
        value = first_env((key,))
        return value or default

    # -- 候选构造 -----------------------------------------------------------

    def sanitize_url(self, url: str) -> str:
        return sanitize_url(url)

    def make_candidate(self, url: str, *, doi: str | None = None,
                       note: str = "oa_pdf") -> Candidate:
        return Candidate(self.source_name or "plugin", sanitize_url(url), doi=doi,
                         note=note)


def _accepts_two_positional(func) -> bool:
    """``fetch(doi, context)`` 形态判定：至少两个位置参数或带 ``*args``。"""
    try:
        parameters = list(inspect.signature(func).parameters.values())
    except (TypeError, ValueError):
        return True
    positional = [p for p in parameters
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    has_varargs = any(p.kind is p.VAR_POSITIONAL for p in parameters)
    return has_varargs or len(positional) >= 2


class SafePluginAdapter:
    """把任意插件产出包成标准适配器，并做协议/脱敏/异常三重过滤。"""

    def __init__(self, source, manifest: SourceManifest, context: SourceContext, *,
                 enabled: bool = True) -> None:
        self._source = source
        self._context = context
        self.manifest = manifest
        self.name = manifest.name
        self.enabled = bool(enabled)
        self._is_function = callable(source) and not hasattr(source, "fetch")
        self._takes_context = _accepts_two_positional(source) if self._is_function else False
        self._fetch_takes_context = False
        if not self._is_function:
            try:
                self._fetch_takes_context = "context" in inspect.signature(
                    source.fetch).parameters
            except (TypeError, ValueError):
                self._fetch_takes_context = False

    # -- 调用 ---------------------------------------------------------------

    def _invoke(self, *, doi, target, batch_id, item_id):
        if self._is_function:
            if self._takes_context:
                return self._source(doi, self._context)
            return self._source(doi)
        if self._fetch_takes_context:
            return self._source.fetch(doi=doi, context=self._context)
        return self._source.fetch(doi=doi, target=target, batch_id=batch_id,
                                  item_id=item_id)

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        try:
            raw = self._invoke(doi=doi, target=target, batch_id=batch_id,
                               item_id=item_id)
        except Exception as exc:  # noqa: BLE001 - 插件异常绝不击穿主流程
            return SourceResult(self.name, "SOURCE_ERROR", [],
                                detail=type(exc).__name__)
        return self._coerce(raw, doi)

    # -- 产出归一 -----------------------------------------------------------

    def _safe_candidate(self, item, doi):
        if isinstance(item, Candidate):
            url, note = item.url, (item.note or "oa_pdf")
        elif isinstance(item, str):
            url, note = item, "oa_pdf"
        elif isinstance(item, dict):
            url = str(item.get("url") or "")
            note = str(item.get("note") or "oa_pdf")
        else:
            return None
        url = str(url or "").strip()
        if not url:
            return None
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            return None
        if parts.scheme.casefold() not in _ALLOWED_SCHEMES or not parts.hostname:
            return None      # file://、ftp://、javascript: 一律丢弃
        safe = sanitize_url(url)
        if not safe.startswith(("http://", "https://")):
            return None
        return Candidate(self.name, safe, doi=doi, note=note[:32])

    def _coerce(self, raw, doi) -> SourceResult:
        if isinstance(raw, SourceResult):
            rows = [c for c in (self._safe_candidate(item, doi)
                                for item in (raw.candidates or ())) if c]
            code = raw.code
            if code == "CANDIDATES" and not rows:
                code = "NO_OA_CANDIDATE"
            return SourceResult(self.name, code, rows,
                                detail=(raw.detail or "")[:160],
                                skipped=raw.skipped, http_status=raw.http_status)
        if isinstance(raw, (list, tuple, set)):
            rows = [c for c in (self._safe_candidate(item, doi) for item in raw) if c]
            return SourceResult(self.name, "CANDIDATES" if rows else "NO_OA_CANDIDATE",
                                rows)
        if raw is None:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "插件未返回候选")
        return SourceResult(self.name, "SOURCE_ERROR", [],
                            "unsupported return type: %s" % type(raw).__name__)


__all__ = [
    "PLUGIN_API_VERSION",
    "SOURCE_NAME_RE",
    "ENV_NAME_RE",
    "RESERVED_SOURCE_NAMES",
    "PluginValidationError",
    "SourceManifest",
    "parse_manifest",
    "SourceContext",
    "SafePluginAdapter",
]
