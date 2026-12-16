"""网页 AI CDP 页面脚本常量与构造器（Wave 56B 自 search_web_cdp 拆出）。

只包含在页面里执行的只读扫描 / 聚焦输入框 / 点击可见按钮的 JS 字符串；
不发起网络请求、不绕过验证码。``search_web_cdp`` 继续 import 这些名字，
对外行为与原来逐字一致。
"""
from __future__ import annotations

import json

WEB_AI_SCAN_TEXT_LIMIT = 400000

_JS_PAGE_INFO = (
    "(() => ({ url: String(location.href || ''), title: String(document.title || ''), "
    "text: document.body ? String(document.body.innerText || '').slice(0, 8000) : '' }))()")

_JS_SCAN_ANSWER = """(() => {
  const texts = [], seen = new Set();
  for (const el of document.querySelectorAll('pre, code')) {
    const t = String(el.innerText || el.textContent || '');
    if (!t || t.length > 400000 || seen.has(t)) continue;
    seen.add(t); texts.push(t);
    if (texts.length >= 60) break;
  }
  const body = document.body ? String(document.body.innerText || '') : '';
  return { url: String(location.href || ''), title: String(document.title || ''),
           text: body.slice(0, %d), pre_texts: texts };
})()""" % WEB_AI_SCAN_TEXT_LIMIT

_FINDER_JS = """
  const isVisible = (el) => {
    if (!el) return false;
    const rect = el.getBoundingClientRect(), style = window.getComputedStyle(el);
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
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


def _js_focus_input(selectors: list) -> str:
    return "(() => {\n" + _FINDER_JS + """
  const selectors = __SELECTORS__;
  const editable = (el) => {
    const tag = (el.tagName || '').toLowerCase();
    if (tag === 'textarea' || tag === 'input') return !el.disabled && !el.readOnly;
    return el.isContentEditable === true || el.getAttribute('contenteditable') === 'true';
  };
  const hit = pickLast(selectors, editable);
  if (!hit) return { found: false, selector: '', tag: '' };
  const el = hit.el, tag = (el.tagName || '').toLowerCase();
  try { el.scrollIntoView({ block: 'center' }); } catch (err) {}
  el.focus();
  if (tag === 'textarea' || tag === 'input') {
    el.value = '';
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  } else {
    try {
      const range = document.createRange();
      range.selectNodeContents(el);
      const sel = window.getSelection();
      sel.removeAllRanges(); sel.addRange(range);
      document.execCommand('delete', false, null);
    } catch (err) { el.textContent = ''; }
    el.dispatchEvent(new Event('input', { bubbles: true }));
  }
  return { found: true, selector: hit.selector, tag: el.tagName || '' };
})()""".replace("__SELECTORS__", json.dumps(list(selectors)))


def _js_click_send(selectors: list) -> str:
    return "(() => {\n" + _FINDER_JS + """
  const selectors = __SELECTORS__;
  const usable = (el) => !el.disabled && el.getAttribute('aria-disabled') !== 'true';
  const hit = pickLast(selectors, usable);
  if (!hit) return { clicked: false, selector: '' };
  try { hit.el.click(); } catch (err) { return { clicked: false, selector: hit.selector }; }
  return { clicked: true, selector: hit.selector };
})()""".replace("__SELECTORS__", json.dumps(list(selectors)))


def _js_click_first(selectors: list, marker: str) -> str:
    """点第一个可见且可用的匹配按钮；``marker`` 给测试桩一个稳定识别串。"""
    return ("/*%s*/(() => {\n" % marker) + _FINDER_JS + """
  const selectors = __SELECTORS__;
  for (const selector of selectors) {
    let nodes = [];
    try { nodes = Array.from(document.querySelectorAll(selector)); } catch (err) { continue; }
    for (const el of nodes) {
      if (!isVisible(el) || el.disabled) continue;
      try { el.click(); return { clicked: true, selector: selector }; }
      catch (err) { return { clicked: false, selector: selector }; }
    }
  }
  return { clicked: false, selector: '' };
})()""".replace("__SELECTORS__", json.dumps(list(selectors)))


#: 当前是否已在 Gemini 的原生临时对话（Temporary chat）里。
JS_WEB_AI_TEMP_STATE = """/*LM_WEB_AI_TEMP_STATE*/(() => {
  const url = String(location.href || '').toLowerCase();
  const body = document.body ? String(document.body.innerText || '') : '';
  const pressed = document.querySelector(
    '[aria-pressed="true"][aria-label*="Temporary chat" i], ' +
    '[aria-pressed="true"][aria-label*="临时对话"], ' +
    '[aria-pressed="true"][aria-label*="临时聊天"]');
  if (pressed) return { active: true };
  if (/temporary[-_ ]?chat|incognito|temporary/.test(url)) return { active: true };
  const hasHistory = document.querySelectorAll(
    '[data-test-id*="conversation"], .conversation-container, .chat-history').length > 0;
  return { active: /temporary chat|临时对话/i.test(body) && !hasHistory };
})()"""
