"""公共 HTTP 抓取内核（Wave 53 内部辅助模块，供 ``search_sources`` / ``search_verify`` 复用）。

只做标准库 ``urllib.request`` 抓取、错误归一与 OpenAlex 期刊指标补全；不写盘、
不读环境变量、不碰影子库。所有函数都接受注入的 ``http_get`` / ``http_get_json``，
任何异常都不外抛（测试 100% 离线）。
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request

from . import search_parsers as _p
from .cn_sources import looks_like_captcha

DEFAULT_TIMEOUT, MAX_BODY = 10.0, 1024 * 1024
USER_AGENT = "LiteratureManager/4.5 (+L1 open search; no credential storage)"


def decode(body) -> str:
    if isinstance(body, str):
        return body
    if not body:
        return ""
    raw = bytes(body)
    for encoding in ("utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", "replace")


def default_http_get(url: str, headers: dict | None = None, timeout: float = DEFAULT_TIMEOUT) -> tuple:
    """GET→``(status, body, error)``；TLS 不降级，超时归一成 ``timeout``。"""
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT, "Accept": "application/json,text/html;q=0.9", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return int(getattr(response, "status", 200)), response.read(MAX_BODY), ""
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(MAX_BODY)
        except Exception:  # noqa: BLE001
            body = b""
        finally:
            try:
                exc.close()
            except Exception:  # noqa: BLE001
                pass
        return int(exc.code), body, "HTTPError"
    except (TimeoutError, socket.timeout):
        return None, b"", "timeout"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        text = ("%s %s" % (type(exc).__name__, getattr(exc, "reason", ""))).lower()
        return None, b"", "timeout" if ("timeout" in text or "timed out" in text) else type(exc).__name__


def http_get_json(url: str, headers: dict | None = None, timeout: float = DEFAULT_TIMEOUT) -> tuple:
    """默认 JSON getter：``(status, payload, error)``。"""
    status, body, error = default_http_get(url, headers=headers, timeout=timeout)
    if status != 200:
        return status, None, error
    text = decode(body)
    if looks_like_captcha(text) and not text.lstrip().startswith(("{", "[")):
        return status, None, "captcha"
    try:
        return status, json.loads(text), ""
    except ValueError:
        return status, None, "invalid_json"


def error_name(exc) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    text = str(exc).lower()
    return "timeout" if ("timeout" in text or "timed out" in text) else type(exc).__name__


def as_tuple(result) -> tuple:
    if isinstance(result, tuple):
        if len(result) >= 3:
            return result[0], result[1], result[2] or ""
        if len(result) == 2:
            return result[0], result[1], ""
    return None, None, "invalid_http_get_result"


def call_json(url: str, http_get=None, http_get_json_fn=None, timeout: float = DEFAULT_TIMEOUT,
              headers: dict | None = None) -> tuple:
    """统一两个注入口 → ``(status, payload, error)``；任何异常都不外抛。"""
    if http_get_json_fn is not None:
        try:
            raw = http_get_json_fn(url, headers or {}, timeout)
        except TypeError:
            raw = http_get_json_fn(url)
        except Exception as exc:  # noqa: BLE001
            return None, None, error_name(exc)
    else:
        getter = http_get or default_http_get
        try:
            raw = getter(url, {"Accept": "application/json", **(headers or {})}, timeout)
        except TypeError:
            raw = getter(url)
        except Exception as exc:  # noqa: BLE001
            return None, None, error_name(exc)
    status, payload, error = as_tuple(raw)
    if status is None:
        return None, None, str(error or "transport")
    try:
        status = int(status)
    except (TypeError, ValueError):
        return None, None, "invalid_status"
    if status != 200:
        return status, None, str(error or "")
    if isinstance(payload, (bytes, bytearray)):
        payload = decode(payload)
    if isinstance(payload, str) or payload is None:
        text = payload or ""
        if looks_like_captcha(text) and not text.lstrip().startswith(("{", "[")):
            return status, None, "captcha"
        try:
            payload = json.loads(text) if text.strip() else None
        except ValueError:
            return status, None, "invalid_json"
    return status, payload, ""


def attach_openalex_venues(hits: list, http_get, get_json, timeout: float) -> None:
    """本批去重后的 ``source_id`` 一次批量补指标；无论成败都清理临时键（可降级）。"""
    ids = list(dict.fromkeys(str(h.get("_oa_sid") or "") for h in hits
                             if h.get("_oa_sid") and (h.get("venue_if") is None or h.get("h_index") is None)))
    stats_map: dict = {}
    if ids:
        query = urllib.parse.urlencode({"filter": "openalex:" + "|".join(ids[:50]),
                                        "per-page": "50", "select": "id,summary_stats"}, safe=":|")
        status, payload, _e = call_json("https://api.openalex.org/sources?" + query,
                                        http_get, get_json, timeout)
        if status == 200 and isinstance(payload, dict):
            for item in payload.get("results") or []:
                if isinstance(item, dict):
                    st = item.get("summary_stats") if isinstance(item.get("summary_stats"), dict) else {}
                    stats_map[str(item.get("id") or "").rsplit("/", 1)[-1]] = (
                        _p.to_float(st.get("2yr_mean_citedness")), _p.to_int(st.get("h_index")))
    for hit in hits:
        stats = stats_map.get(str(hit.pop("_oa_sid", "") or ""))
        if stats:
            if hit.get("venue_if") is None and stats[0] is not None:
                hit["venue_if"] = stats[0]
            if hit.get("h_index") is None and stats[1] is not None:
                hit["h_index"] = stats[1]
