"""网页 AI CDP 桥（Wave 54）：把全景提示词送进 Chrome 已登录的网页 AI 并抓回答案。

边界（全部与 AGENTS.md 一致）：

- 只连回环 CDP（默认 9333，拒绝 9222）；不接管别的浏览器配置，不读 cookie；
- 遇到登录墙 / Cloudflare / 验证码立即停止并回 ``need_human`` / ``captcha_required``，
  **绝不尝试绕过人机验证**；
- 抓回的答案只解析成候选，必须经 ``verify_ai_search_result`` 服务端强制验真才落盘；
- 后台轮询状态机见 ``search_web_watch``（此处重导出 ``WebAiWatchManager``）。
"""
from __future__ import annotations

import json
from urllib.parse import quote, urlsplit

from ..acquisition.cdp_client import (CdpClient, CdpError, DEFAULT_CDP_PORT,
                                      check_endpoint)
from ..portable import WEB_AI_GENERIC_INPUT_SELECTOR
from .search_ai import extract_marker_blocks, parse_ai_search_response, resolve_web_ai_site
from .search_web_watch import (WEB_AI_MAX_WAIT_SECONDS, WEB_AI_POLL_SECONDS,
                               WEB_AI_STABLE_GAP_SECONDS, WEB_AI_STATUSES,
                               WebAiWatchManager, capture_payload as _capture_payload,
                               content_hash as _content_hash)

WEB_AI_SCAN_TEXT_LIMIT = 400000
CNKI_SEARCH_URL = "https://kns.cnki.net/kns8s/defaultresult/index?kw="

_CAPTCHA_PATTERNS = ("just a moment", "verify you are human", "checking your browser",
                     "cf-challenge", "cf_chl", "turnstile", "captcha", "cloudflare",
                     "验证码", "人机验证", "安全验证", "请完成验证", "确认您是真人", "滑动拼图")
_LOGIN_PATH_TOKENS = ("/login", "/signin", "/sign-in", "/auth/", "/signup")
_LOGIN_TEXT_PATTERNS = ("请先登录", "登录后继续", "登录 / 注册", "登录/注册", "账号登录",
                        "扫码登录", "log in to", "sign in to", "登录", "sign in")
_BLANK_URL_PREFIXES = ("about:blank", "chrome://newtab", "chrome://new-tab-page",
                       "edge://newtab", "edge://new-tab-page")


def _url_host(url) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").casefold()
    except ValueError:
        return ""


def _host_matches(url, hosts) -> bool:
    host = _url_host(url)
    if not host:
        return False
    for pattern in hosts or []:
        text = str(pattern or "").strip().casefold()
        if not text:
            continue
        if text.startswith("*."):
            if host.endswith(text[1:]) and host != text[2:]:
                return True
        elif host == text:
            return True
    return False


def _is_blank_url(url) -> bool:
    text = str(url or "").strip().casefold()
    return not text or text.startswith(_BLANK_URL_PREFIXES)


def detect_web_ai_block_signal(url: str = "", title: str = "", text: str = "") -> dict | None:
    """登录墙 / Cloudflare / 验证码红线检测；命中返回中文指引，否则 ``None``。"""
    haystack = ("%s\n%s" % (title or "", (text or "")[:8000])).casefold()
    try:
        path = (urlsplit(str(url or "")).path or "").casefold()
    except ValueError:
        path = ""
    if any(token in haystack for token in _CAPTCHA_PATTERNS):
        return {"status": "captcha_required", "reason": "captcha",
                "action": "CAPTCHA_REQUIRED", "error": "E_WEB_AI_CAPTCHA",
                "detail": "页面出现人机验证 / Cloudflare 校验：请在 Chrome 里手动完成验证后重试。"
                          "程序不会绕过验证码。"}
    if (any(token in path for token in _LOGIN_PATH_TOKENS)
            or any(token in haystack for token in _LOGIN_TEXT_PATTERNS)):
        return {"status": "need_human", "reason": "login",
                "action": "NEED_HUMAN", "error": "E_WEB_AI_NEED_HUMAN",
                "detail": "页面要求登录：请在 Chrome 里手动登录该站点并打开对话页后重试。"}
    return None


# --------------------------------------------------------------------------- #
# 页面 JS（只读扫描 / 聚焦清空 / 点发送）
# --------------------------------------------------------------------------- #
_JS_PAGE_INFO = """(() => ({
  url: String(location.href || ''),
  title: String(document.title || ''),
  text: document.body ? String(document.body.innerText || '').slice(0, 8000) : ''
}))()"""

_JS_SCAN_ANSWER = """(() => {
  const texts = [];
  const seen = new Set();
  const nodes = document.querySelectorAll('pre, code');
  for (const el of nodes) {
    const t = String(el.innerText || el.textContent || '');
    if (!t || t.length > 400000 || seen.has(t)) continue;
    seen.add(t);
    texts.push(t);
    if (texts.length >= 60) break;
  }
  const body = document.body ? String(document.body.innerText || '') : '';
  return { url: String(location.href || ''), title: String(document.title || ''),
           text: body.slice(0, %d), pre_texts: texts };
})()""" % WEB_AI_SCAN_TEXT_LIMIT

_FINDER_JS = """
  const isVisible = (el) => {
    if (!el) return false;
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    return rect.width > 0 && rect.height > 0
      && style.visibility !== 'hidden' && style.display !== 'none';
  };
  const pickLast = (selectors, ok) => {
    for (const selector of selectors) {
      let nodes = [];
      try { nodes = Array.from(document.querySelectorAll(selector)); } catch (err) { continue; }
      const hits = nodes.filter((el) => isVisible(el) && ok(el));
      if (hits.length) return { el: hits[hits.length - 1], selector: selector };
    }
    return null;
  };
"""


def _input_selectors_of(site: dict) -> list:
    selectors = [str(item) for item in (site.get("input_selectors") or []) if str(item).strip()]
    if WEB_AI_GENERIC_INPUT_SELECTOR not in selectors:
        selectors.append(WEB_AI_GENERIC_INPUT_SELECTOR)
    return selectors


def _js_focus_input(selectors: list) -> str:
    return "(() => {\n" + _FINDER_JS + """
  const selectors = __SELECTORS__;
  const editable = (el) => {
    const tag = (el.tagName || '').toLowerCase();
    if (tag === 'textarea' || tag === 'input') return !el.disabled && !el.readOnly;
    return el.isContentEditable === true
      || el.getAttribute('contenteditable') === 'true';
  };
  const hit = pickLast(selectors, editable);
  if (!hit) return { found: false, selector: '', tag: '' };
  const el = hit.el;
  try { el.scrollIntoView({ block: 'center' }); } catch (err) {}
  el.focus();
  const tag = (el.tagName || '').toLowerCase();
  if (tag === 'textarea' || tag === 'input') {
    el.value = '';
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  } else {
    try {
      const range = document.createRange();
      range.selectNodeContents(el);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      document.execCommand('delete', false, null);
    } catch (err) { el.textContent = ''; }
    el.dispatchEvent(new Event('input', { bubbles: true }));
  }
  return { found: true, selector: hit.selector, tag: el.tagName || '' };
})()""".replace("__SELECTORS__", json.dumps(list(selectors)))


def _js_click_send(selectors: list) -> str:
    return "(() => {\n" + _FINDER_JS + """
  const selectors = __SELECTORS__;
  const usable = (el) => !el.disabled
    && el.getAttribute('aria-disabled') !== 'true';
  const hit = pickLast(selectors, usable);
  if (!hit) return { clicked: false, selector: '' };
  try { hit.el.click(); } catch (err) { return { clicked: false, selector: hit.selector }; }
  return { clicked: true, selector: hit.selector };
})()""".replace("__SELECTORS__", json.dumps(list(selectors)))


def _send_selectors_of(site: dict) -> list:
    return [str(item) for item in (site.get("send_selectors") or []) if str(item).strip()]


def _ok_result(port: int):
    host, number = check_endpoint("127.0.0.1", port)
    return host, number


def _pick_page_target(targets, site: dict):
    """匹配 ``match_hosts`` 的已开标签页；否则挑一个空白/新标签页去导航。"""
    pages = [t for t in targets
             if (getattr(t, "target_type", "") or "page") == "page"
             and getattr(t, "ws_url", "")]
    for target in pages:
        if _host_matches(getattr(target, "url", ""), site.get("match_hosts")):
            return target, "existing"
    for target in pages:
        if _is_blank_url(getattr(target, "url", "")):
            return target, "navigate"
    return None, ""


def _find_capture_target(targets, target_id: str, preset):
    pages = [t for t in targets
             if (getattr(t, "target_type", "") or "page") == "page"
             and getattr(t, "ws_url", "")]
    if target_id:
        for target in pages:
            if getattr(target, "id", "") == target_id:
                return target
        return None
    if preset is not None:
        for target in pages:
            if _host_matches(getattr(target, "url", ""), preset.get("match_hosts")):
                return target
    return pages[0] if pages else None


async def _dispatch_enter(session, *, timeout: float = 15.0) -> None:
    base = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13,
            "nativeVirtualKeyCode": 13}
    await session.send("Input.dispatchKeyEvent", dict(base, type="keyDown", text="\r"),
                       timeout=timeout)
    await session.send("Input.dispatchKeyEvent", dict(base, type="keyUp"), timeout=timeout)


async def send_prompt_to_web_ai(site, prompt, *, port: int = DEFAULT_CDP_PORT,
                                auto_send: bool = True, cdp_factory=None,
                                timeout: float = 15.0) -> dict:
    """把提示词注入网页 AI 的输入框；``auto_send`` 时点发送按钮或发 Enter。

    只连回环 CDP（拒绝 9222）。找不到可用输入框时才判定登录/验证码红线；命中即
    返回 ``need_human`` / ``captcha_required``，绝不绕过。
    """
    text = str(prompt or "")
    if not text.strip():
        return {"ok": False, "status": "error", "error": "E_PROMPT_EMPTY",
                "detail": "提示词不能为空"}
    try:
        _host, number = _ok_result(port)
    except CdpError as exc:
        return {"ok": False, "status": "error", "error": exc.code, "detail": exc.detail}
    preset = resolve_web_ai_site(site)
    if preset is None:
        return {"ok": False, "status": "error", "error": "E_WEB_AI_SITE_UNKNOWN",
                "detail": "未知的网页 AI 站点：%r" % (site if isinstance(site, str) else "")}
    site_id = preset["id"]
    factory = cdp_factory or (lambda p: CdpClient(p))
    try:
        async with factory(number) as client:
            targets = await client.list_targets()
            target, action = _pick_page_target(targets, preset)
            if target is None:
                return {"ok": False, "status": "error", "error": "E_CDP_TAB_NOT_FOUND",
                        "site_id": site_id,
                        "detail": "Chrome :%d 上没有可用标签页：请先打开 %s 并登录"
                                  % (number, preset["url"])}
            session = await client.connect_tab(target)
            if action == "navigate":
                await session.navigate(preset["url"])
            info = await session.eval_js(_JS_PAGE_INFO, await_promise=False) or {}
            info = info if isinstance(info, dict) else {}
            page_url = str(info.get("url") or getattr(target, "url", "") or "")
            page_title = str(info.get("title") or getattr(target, "title", "") or "")
            page_text = str(info.get("text") or "")
            focused = await session.eval_js(_js_focus_input(_input_selectors_of(preset)),
                                            await_promise=False) or {}
            focused = focused if isinstance(focused, dict) else {}
            if not focused.get("found"):
                block = detect_web_ai_block_signal(page_url, page_title, page_text)
                if block:
                    return {"ok": False, "status": block["status"], "reason": block["reason"],
                            "action": block.get("action", ""),
                            "error": block.get("error", "E_WEB_AI_SEND"),
                            "detail": block["detail"], "site_id": site_id,
                            "target_id": getattr(target, "id", ""), "url": page_url}
                return {"ok": False, "status": "error", "error": "E_WEB_AI_INPUT_NOT_FOUND",
                        "site_id": site_id, "target_id": getattr(target, "id", ""),
                        "url": page_url,
                        "detail": "未找到可用的输入框：请确认 %s 页面已加载完成并已登录"
                                  % preset["url"]}
            await session.send("Input.insertText", {"text": text}, timeout=timeout)
            result = {"ok": True, "target_id": getattr(target, "id", ""), "url": page_url,
                      "site_id": site_id,
                      "input_selector": str(focused.get("selector") or "")}
            if not auto_send:
                result.update({"status": "filled", "send_method": ""})
                return result
            method = "enter"
            clicked = await session.eval_js(_js_click_send(_send_selectors_of(preset)),
                                            await_promise=False, user_gesture=True) or {}
            if isinstance(clicked, dict) and clicked.get("clicked"):
                method = "button"
            else:
                await _dispatch_enter(session, timeout=timeout)
            result.update({"status": "sent", "send_method": method})
            return result
    except CdpError as exc:
        return {"ok": False, "status": "error", "error": exc.code, "detail": exc.detail,
                "site_id": site_id}


# --------------------------------------------------------------------------- #
# 抓取答案
# --------------------------------------------------------------------------- #
def analyze_capture_scan(scan: dict) -> dict:
    """把页面扫描结果判成抓取状态：captured / generating / waiting / 红线。"""
    page = scan if isinstance(scan, dict) else {}
    url, title = str(page.get("url") or ""), str(page.get("title") or "")
    body = str(page.get("text") or "")
    pre_texts = [str(item) for item in (page.get("pre_texts") or []) if isinstance(item, str)]
    for source in [body] + list(reversed(pre_texts)):
        if not source:
            continue
        for block in reversed(extract_marker_blocks(source)):
            if not block["closed"] or block["is_template"]:
                continue
            parsed = parse_ai_search_response(block["raw"])
            if not parsed["items"] and not parsed["summary"]:
                continue
            raw = block["raw"].strip()
            return _capture_payload("captured", raw_text=raw, has_end_marker=True,
                                    content_hash=_content_hash(raw), url=url, title=title,
                                    parse_mode=parsed["parse_mode"])
    block = detect_web_ai_block_signal(url, title, body)
    if block:
        return _capture_payload(block["status"], url=url, title=title,
                                reason=block["reason"], detail=block["detail"],
                                action=block.get("action", ""),
                                error=block.get("error", ""))
    for source in [body] + list(reversed(pre_texts)):
        pending = [item for item in extract_marker_blocks(source)
                   if not item["closed"] and not item["is_template"]]
        if pending:
            partial = pending[-1]["inner"][:200000]
            return _capture_payload("generating", raw_text=partial, has_end_marker=False,
                                    content_hash=_content_hash(partial), url=url, title=title)
    return _capture_payload("waiting", url=url, title=title)


async def capture_response_from_web_ai(*, target_id: str = "", site=None,
                                       port: int = DEFAULT_CDP_PORT, cdp_factory=None,
                                       timeout: float = 15.0) -> dict:
    """读取当前网页 AI 标签页里的答案块（不点击、不注入，纯只读）。"""
    try:
        _host, number = _ok_result(port)
    except CdpError as exc:
        return _capture_payload("not_found", error=exc.code, detail=exc.detail)
    preset = resolve_web_ai_site(site) if site is not None else None
    factory = cdp_factory or (lambda p: CdpClient(p))
    try:
        async with factory(number) as client:
            targets = await client.list_targets()
            target = _find_capture_target(targets, target_id, preset)
            if target is None:
                return _capture_payload("not_found", error="E_CDP_TAB_NOT_FOUND",
                                        detail="没有找到可读取的网页 AI 标签页")
            session = await client.connect_tab(target)
            scan = await session.eval_js(_JS_SCAN_ANSWER, await_promise=False,
                                         timeout=timeout) or {}
    except CdpError as exc:
        return _capture_payload("not_found", error=exc.code, detail=exc.detail)
    result = analyze_capture_scan(scan if isinstance(scan, dict) else {})
    result.setdefault("target_id", getattr(target, "id", ""))
    return result


async def open_cnki_search_tab(cnki_query, *, port: int = DEFAULT_CDP_PORT,
                               cdp_factory=None, timeout: float = 20.0) -> dict:
    """在 Chrome 里打开知网检索结果页：``...?kw=<URL 编码的检索式>``。"""
    query = str(cnki_query or "").strip()
    if not query:
        return {"ok": False, "status": "error", "error": "E_QUERY_REQUIRED",
                "detail": "知网检索式不能为空"}
    try:
        _host, number = _ok_result(port)
    except CdpError as exc:
        return {"ok": False, "status": "error", "error": exc.code, "detail": exc.detail}
    url = CNKI_SEARCH_URL + quote(query, safe="")
    factory = cdp_factory or (lambda p: CdpClient(p))
    try:
        async with factory(number) as client:
            targets = await client.list_targets()
            pages = [t for t in targets if getattr(t, "ws_url", "")]
            target = next((t for t in pages
                           if _host_matches(getattr(t, "url", ""), ("cnki.net", "*.cnki.net"))
                           and "defaultresult" in str(getattr(t, "url", ""))), None)
            reused = target is not None
            if target is None:
                target = next((t for t in pages if _is_blank_url(getattr(t, "url", ""))), None)
            if target is None and pages:
                target = pages[0]
            if target is None:
                return {"ok": False, "status": "error", "error": "E_CDP_TAB_NOT_FOUND",
                        "detail": "Chrome :%d 上没有可用标签页：请先新建一个标签页" % number}
            session = await client.connect_tab(target)
            await session.navigate(url, timeout=timeout)
            return {"ok": True, "status": "opened", "url": url, "cnki_query": query,
                    "target_id": getattr(target, "id", ""), "reused_tab": reused}
    except CdpError as exc:
        return {"ok": False, "status": "error", "error": exc.code, "detail": exc.detail}


__all__ = [
    "CNKI_SEARCH_URL", "WEB_AI_MAX_WAIT_SECONDS", "WEB_AI_POLL_SECONDS",
    "WEB_AI_STABLE_GAP_SECONDS", "WEB_AI_STATUSES", "WebAiWatchManager",
    "analyze_capture_scan", "capture_response_from_web_ai", "detect_web_ai_block_signal",
    "open_cnki_search_tab", "send_prompt_to_web_ai",
]
