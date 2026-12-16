"""知网（CNKI）CDP 页面脚本常量与求值工具（P2 Wave 49A 自 cnki_cdp 拆出）。

只做读取与点击，不含任何"绕过"逻辑；脚本字符串与 ``_click_js``/``_eval_click``
保持原实现逐字不变，``cnki_cdp`` 继续完整 re-export。
"""

from __future__ import annotations

import json

# --------------------------------------------------------------------------- #
# 页面脚本（只做读取与点击，不做任何"绕过"）
# --------------------------------------------------------------------------- #

#: 可见性判定的公共前缀：两个诊断脚本共用，避免"两处阈值各写一遍"。
#:
#: 三条硬规矩（Wave 38A）：
#:
#: * ``offsetParent === null`` **不能**用来判隐藏——``position: fixed`` / ``sticky``
#:   的弹层本来就没有 offsetParent，会把自己判成不可见，正好放过真的验证码；
#: * ``opacity: 0`` 的元素浏览器照样排版（``innerText`` 也会收它的字），必须显式排除；
#: * 宽高都塌成 0 才是"没占位"，只在宽或高其一为 0 时不算——单行文字的 ``<br>``
#:   与零宽字符容器很容易碰到这种情况，一刀切会把正文也删掉。
_LM_VISIBILITY_HELPERS = """
  function _lmSelfHidden(el) {
    if (!el || el.nodeType !== 1) { return false; }
    var style = null;
    try { style = window.getComputedStyle(el); } catch (e) { style = null; }
    if (style) {
      if (style.display === 'none') { return true; }
      if (style.visibility === 'hidden' || style.visibility === 'collapse') { return true; }
      var opacity = parseFloat(style.opacity);
      if (!isNaN(opacity) && opacity === 0) { return true; }
      if (style.clipPath && style.clipPath.indexOf('inset(50%') === 0) { return true; }
    }
    if (el.hasAttribute && el.hasAttribute('hidden')) { return true; }
    if (el.getAttribute && el.getAttribute('aria-hidden') === 'true') { return true; }
    var rect = null;
    try { rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null; } catch (e) { rect = null; }
    if (rect && !isNaN(rect.width) && !isNaN(rect.height)
        && rect.width === 0 && rect.height === 0) { return true; }
    return false;
  }
  function _lmHidden(el) {
    var node = el;
    var depth = 0;
    while (node && node.nodeType === 1 && depth < 64) {
      if (_lmSelfHidden(node)) { return true; }
      node = node.parentElement;
      depth += 1;
    }
    return false;
  }
  function _lmRect(el) {
    try { return el.getBoundingClientRect ? el.getBoundingClientRect() : null; }
    catch (e) { return null; }
  }
  function _lmVisible(el) {
    if (!el || el.nodeType !== 1) { return false; }
    if (_lmHidden(el)) { return false; }
    var rect = _lmRect(el);
    if (rect && !isNaN(rect.width) && !isNaN(rect.height)
        && (rect.width <= 0 || rect.height <= 0)) { return false; }
    return true;
  }
  var _lmSkipTags = {SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1, HEAD: 1, TITLE: 1};
  function _lmVisibleText(limit) {
    var root = document.body;
    if (!root || !document.createTreeWalker) { return ''; }
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null, false);
    var parts = [];
    var total = 0;
    var node = walker.nextNode();
    while (node) {
      var parent = node.parentElement;
      var text = node.nodeValue || '';
      if (text.trim() && parent
          && !_lmSkipTags[(parent.tagName || '').toUpperCase()]
          && _lmVisible(parent)) {
        parts.push(text.trim());
        total += text.length;
        if (total >= limit) { break; }
      }
      node = walker.nextNode();
    }
    return parts.join(' ').slice(0, limit);
  }
"""

#: 页面可见文字（截断）：阻断识别的输入。**只收可见节点**，绝不退回
#: ``textContent``——那正是"隐藏弹窗里的安全验证被当成真的"这条误报的来源。
JS_BODY_TEXT = """/*LM_CNKI_BODY*/(function(){""" + _LM_VISIBILITY_HELPERS + """
  return _lmVisibleText(4000);
})()"""

#: 一页一次的完整诊断：可见文字 + 三类可见性信号。合并成一次 ``Runtime.evaluate``
#: 是因为每次往返都要等一个 CDP 回包，而这几个判据看的是同一个时刻的 DOM——
#: 分三次取反而会读到"翻页翻到一半"的中间态。
JS_PAGE_DIAGNOSTIC = """/*LM_CNKI_DIAG*/(function(){""" + _LM_VISIBILITY_HELPERS + """
  var out = {
    url: '', title: '', visible_text: '',
    has_result_rows: false, result_row_count: 0,
    has_detail_content: false,
    has_visible_overlay: false, overlay_kind: '', overlay_text: ''
  };
  try { out.url = location.href; } catch (e) {}
  try { out.title = document.title; } catch (e) {}
  out.visible_text = _lmVisibleText(4000);

  function firstVisible(sels) {
    for (var i = 0; i < sels.length; i++) {
      var nodes = document.querySelectorAll(sels[i]);
      for (var j = 0; j < nodes.length; j++) {
        if (_lmVisible(nodes[j]) && (nodes[j].innerText || '').trim()) { return nodes[j]; }
      }
    }
    return null;
  }

  // 检索结果行：只数可见且带文字的行，表头/占位行不算。
  var rows = document.querySelectorAll(
    'table.result-table-list tbody tr, .result-table-list tbody tr');
  var visibleRows = 0;
  for (var r = 0; r < rows.length; r++) {
    var row = rows[r];
    if (!_lmVisible(row)) { continue; }
    if (((row.innerText || '') + '').trim()) { visibleRows += 1; }
  }
  out.result_row_count = visibleRows;
  out.has_result_rows = visibleRows > 0;

  // 详情页：可见题名 + 至少一处可见的摘要/作者/下载区，才算"真的有内容"。
  var detailTitle = firstVisible(['h1', '.wx-tit h1', '.doc-top h1', '.brief h1',
                                  '.wx-tit', '.doc-top']);
  var detailBody = firstVisible(['#ChDivSummary', '.abstract-text', '.abstract',
                                 '#authorpart', '.wx-tit .author', '.doc-top .tips',
                                 '#pdfDown', '.btn-dlpdf', 'a[href*="dflag=pdfdown"]']);
  out.has_detail_content = !!(detailTitle && detailBody);

  // 可见遮罩：先按选择器找"天生就是验证码/登录的东西"，再按文字认通用弹层。
  var captchaRe = /captcha|tcaptcha|geetest|nc_wrapper|slider|verify|vcode|验证码|滑块|安全验证|人机验证|拖动/;
  var loginRe = /login|passport|signin|登录|机构认证|统一身份认证|CARSI/i;
  var overlaySels = ['#tcaptcha_iframe', '.tcaptcha', '.geetest_panel', '.geetest_holder',
                     '.nc_wrapper', '#nc_1_wrapper', '.verify-wrap', '.verify-box',
                     '.slider-verify', '#captcha', '.captcha', '#vcodeDiv',
                     '.layui-layer', '.layui-layer-page', '.modal', '.modal-dialog',
                     '.dialog', '.popup', '.mask', '.overlay', '.login-dialog',
                     '#loginDialog'];
  function describe(el) {
    var text = ((el.innerText || '') + '').trim();
    var signature = ((el.id || '') + ' ' + (el.className || '')).toString();
    var kind = '';
    if (captchaRe.test(signature)) { kind = 'captcha'; }
    else if (loginRe.test(signature)) { kind = 'login'; }
    else if (captchaRe.test(text)) { kind = 'captcha'; }
    else if (loginRe.test(text)) { kind = 'login'; }
    return {kind: kind, text: text.slice(0, 200)};
  }
  for (var s = 0; s < overlaySels.length && !out.has_visible_overlay; s++) {
    var nodes = document.querySelectorAll(overlaySels[s]);
    for (var n = 0; n < nodes.length; n++) {
      var el = nodes[n];
      if (!_lmVisible(el)) { continue; }
      var rect = _lmRect(el);
      if (rect && (rect.width <= 0 || rect.height <= 0)) { continue; }
      var info = describe(el);
      // 通用弹层（modal / layui-layer / mask）只有在自带验证码/登录证据时才算遮罩：
      // 知网详情页也会挂可见的广告层，把它当遮罩等于把正常页全拦下来。
      var generic = /layui-layer|modal|dialog|popup|mask|overlay/.test(overlaySels[s]);
      if (info.kind || !generic) {
        out.has_visible_overlay = true;
        out.overlay_kind = info.kind || 'other';
        out.overlay_text = info.text;
        break;
      }
    }
  }
  if (!out.has_visible_overlay) {
    var frames = document.querySelectorAll('iframe');
    for (var f = 0; f < frames.length; f++) {
      var frame = frames[f];
      if (!_lmVisible(frame)) { continue; }
      var rect2 = _lmRect(frame);
      if (rect2 && (rect2.width <= 0 || rect2.height <= 0)) { continue; }
      var sig = ((frame.id || '') + ' ' + (frame.name || '') + ' '
                 + (frame.getAttribute('src') || '')).toString();
      if (captchaRe.test(sig)) {
        out.has_visible_overlay = true; out.overlay_kind = 'captcha';
        out.overlay_text = sig.slice(0, 200); break;
      }
      if (loginRe.test(sig)) {
        out.has_visible_overlay = true; out.overlay_kind = 'login';
        out.overlay_text = sig.slice(0, 200); break;
      }
    }
  }
  if (!out.has_visible_overlay && document.querySelectorAll) {
    // 可见的密码框 = 登录遮罩（知网未登录时顶部会盖一层登录卡片）。
    var passwords = document.querySelectorAll('input[type="password"]');
    for (var p = 0; p < passwords.length; p++) {
      if (_lmVisible(passwords[p])) {
        out.has_visible_overlay = true; out.overlay_kind = 'login';
        out.overlay_text = 'input[type=password]'; break;
      }
    }
  }
  return out;
})()"""

#: 检索结果表 → 行数组。选择器按"新站 → 老站 → 兜底"三级依次尝试：知网改版频繁，
#: 写死一个类名等于给自己埋一个三个月后必炸的定时炸弹。
#:
#: ``kns.cnki.net`` 现行的列序是：``td.name``（题名，链接 ``a.fz14``）/ ``td.author``
#: （作者）/ ``td.source``（来源）/ ``td.date``（发表时间）/ ``td.data``（数据库）。
#: 列名先行、``:nth-child`` 兜底——表格列顺序改过的老页面只剩位置可认。
JS_SEARCH_ROWS = """/*LM_CNKI_ROWS*/(function(){
  var out = [];
  var rows = document.querySelectorAll(
    'table.result-table-list tbody tr, table.result-table-list tr, .result-table-list tr, .list-item');
  function pick(root, sels) {
    for (var i = 0; i < sels.length; i++) {
      var nodes = root.querySelectorAll(sels[i]);
      for (var j = 0; j < nodes.length; j++) {
        var text = (nodes[j].innerText || '').trim();
        if (text) { return text; }
      }
    }
    return '';
  }
  for (var i = 0; i < rows.length; i++) {
    var row = rows[i];
    if (row.querySelector && row.querySelector('th')) { continue; }
    var link = row.querySelector(
      'td.name a.fz14, td.name a, a.fz14, a[href*="filename="], a[href*="detail"]');
    if (!link) { continue; }
    var title = (link.innerText || '').trim();
    if (!title) { continue; }
    var href = link.href || '';
    var params = {};
    try { new URL(href).searchParams.forEach(function(v, k){ params[k] = v; }); } catch (e) {}
    out.push({
      title: title,
      authors: pick(row, ['td.author', '.author', 'td:nth-child(2)']),
      source: pick(row, ['td.source', '.source', 'td:nth-child(3)']),
      year: pick(row, ['td.date', '.date', 'td:nth-child(4)']),
      database: pick(row, ['td.data', '.data', 'td:nth-child(5)']),
      dbcode: params.dbcode || '',
      dbname: params.dbname || '',
      filename: params.filename || '',
      url: href
    });
  }
  return out;
})()"""

#: 对外文档里用的名字（Wave 38A）：与 :data:`JS_SEARCH_ROWS` 是同一个脚本。
JS_EXTRACT_SEARCH_RESULTS = JS_SEARCH_ROWS

#: 空白检索页兜底（Wave 56B）：把目标关键词写进顶部检索框并点蓝色检索按钮。
#: 目标关键词取自当前 URL 的 ``kw`` 参数；只点知网自己的检索提交按钮，
#: 绝不碰验证码 / 登录框。
JS_SUBMIT_CNKI_SEARCH = """/*LM_CNKI_SUBMIT*/(function(){
  var target = '';
  try { target = (new URL(location.href).searchParams.get('kw') || '').trim(); } catch (e) {}
  var boxSels = ['#txt_search', 'input.search-input', 'input[name="txt_search"]',
                 '.search-box input[type="text"]'];
  function visible(el) {
    var box = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    return !!(box && box.width > 0 && box.height > 0);
  }
  var input = null;
  for (var i = 0; i < boxSels.length && !input; i++) {
    var boxes = document.querySelectorAll(boxSels[i]);
    for (var j = 0; j < boxes.length; j++) {
      if (boxes[j] && String(boxes[j].tagName || '').toUpperCase() === 'INPUT') {
        input = boxes[j]; break;
      }
    }
  }
  if (input && target && String(input.value || '').indexOf(target) === -1) {
    try {
      var setter = Object.getOwnPropertyDescriptor(
        window.HTMLInputElement.prototype, 'value');
      if (setter && setter.set) { setter.set.call(input, target); }
      else { input.value = target; }
    } catch (e) { try { input.value = target; } catch (e2) {} }
    try { input.dispatchEvent(new Event('input', {bubbles: true})); } catch (e) {}
    try { input.dispatchEvent(new Event('change', {bubbles: true})); } catch (e) {}
  }
  var btnSels = ['input.search-btn', 'button.search-btn', '.search-btn',
                 '.icon-search', '#btnSearch'];
  for (var k = 0; k < btnSels.length; k++) {
    var btns = document.querySelectorAll(btnSels[k]);
    for (var m = 0; m < btns.length; m++) {
      var btn = btns[m];
      if (!visible(btn)) { continue; }
      try { btn.click(); return { submitted: true, method: 'button' }; } catch (e) {}
    }
  }
  return { submitted: false, method: 'none' };
})()"""

#: 单篇详情页 → 一个对象。学位论文的 ``degree`` / ``institution`` 就在这里。
JS_DETAIL = """/*LM_CNKI_DETAIL*/(function(){
  function text(sels) {
    for (var i = 0; i < sels.length; i++) {
      var el = document.querySelector(sels[i]);
      if (el && (el.innerText || '').trim()) { return el.innerText.trim(); }
    }
    return '';
  }
  var title = text(['h1', '.wx-tit h1', '.doc-top h1', '.brief h1']);
  var authors = text(['#authorpart', '.author', '.wx-tit .author', 'h3.author']);
  var source = text(['.top-tip a', '.top-tip', '.doc-top .source', '.journal-name']);
  var date = text(['.top-tip span', '.doc-top .date', '.head-time']);
  var tip = text(['.tips', '.doc-top .tips', '.remark']);
  var params = {};
  try { new URL(location.href).searchParams.forEach(function(v, k){ params[k] = v; }); } catch (e) {}
  return {
    title: title, authors: authors, source: source, year: date,
    dbcode: params.dbcode || '', dbname: params.dbname || '',
    filename: params.filename || '', url: location.href,
    doc_type_hint: tip
  };
})()"""

#: 当前页码文本（翻页是否真的发生了，靠它和内容双重确认）。
JS_PAGE_NO = """/*LM_CNKI_PAGENO*/(function(){
  var el = document.querySelector('#PageCount, .countPageText, .pagebar .cur');
  return el ? (el.innerText || '').trim() : '';
})()"""

#: 点"下一页"。没有下一页按钮就返回 false —— 调用方据此干净停止。
JS_NEXT_PAGE = """/*LM_CNKI_NEXT*/(function(){
  var btn = document.querySelector('#PageNext, a.next, .page-next, .btn-next');
  if (!btn || btn.disabled) { return false; }
  btn.click();
  return true;
})()"""

#: 详情页的下载按钮：PDF 优先，CAJ 作为"只有 CAJ"的证据。
#: 返回描述符而不是 DOM 句柄——描述符能跨一次 ``Runtime.evaluate`` 复用。
#:
#: 实机页面上有**两个** ``#pdfDown``：``.download-btns`` 里那个 101x32 可见，
#: ``.operate-btn`` 里那个是 0x0 隐藏的。点隐藏节点不会有任何反应，所以这里
#: 先挑可见的，只有全部不可见（无头 / 测试桩环境）才退回第一个匹配项。
JS_DOWNLOAD_BUTTONS = """/*LM_CNKI_BUTTONS*/(function(){
  var nodes = document.querySelectorAll('a, button');
  function visible(el) {
    var box = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    return !!(box && box.width > 0 && box.height > 0);
  }
  function describe(el) {
    return {
      id: el.id || '',
      cls: el.className || '',
      text: (el.innerText || '').trim().slice(0, 40),
      href: el.getAttribute('href') || ''
    };
  }
  var shown = { pdf: null, caj: null };
  var hidden = { pdf: null, caj: null };
  function consider(kind, el) {
    var bucket = visible(el) ? shown : hidden;
    if (!bucket[kind]) { bucket[kind] = describe(el); }
  }
  for (var i = 0; i < nodes.length; i++) {
    var el = nodes[i];
    var id = el.id || '';
    var cls = (el.className || '').toString();
    var text = (el.innerText || '').trim();
    var href = el.getAttribute('href') || '';
    if (id === 'pdfDown' || cls.indexOf('btn-dlpdf') !== -1
        || href.indexOf('dflag=pdfdown') !== -1
        || (/PDF/.test(text) && /下载/.test(text))) { consider('pdf', el); }
    if (id === 'cajDown' || cls.indexOf('btn-dlcaj') !== -1
        || (/CAJ/.test(text) && /下载/.test(text))) { consider('caj', el); }
  }
  return { pdf: shown.pdf || hidden.pdf, caj: shown.caj || hidden.caj };
})()"""


def _click_js(descriptor: dict) -> str:
    """按描述符点一个按钮（找不到就返回 false，绝不抛）。

    同名节点有多个时**优先点可见的那个**：命中集合里记住第一个，继续往后找，
    谁先满足"宽高都大于 0"就点谁；一个可见的都没有才退回第一个匹配项（这样
    无头环境与只认描述符的测试桩行为不变）。
    """
    return """/*LM_CNKI_CLICK*/(function(){
  var spec = %s;
  var nodes = document.querySelectorAll('a, button');
  var fallback = null;
  function visible(el) {
    var box = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    return !!(box && box.width > 0 && box.height > 0);
  }
  for (var i = 0; i < nodes.length; i++) {
    var el = nodes[i];
    var hit = true;
    if (spec.id && el.id !== spec.id) { hit = false; }
    if (hit && spec.cls && (el.className || '').toString().indexOf(spec.cls) === -1) { hit = false; }
    if (hit && spec.text && (el.innerText || '').trim().indexOf(spec.text) === -1) { hit = false; }
    if (!hit) { continue; }
    if (!fallback) { fallback = el; }
    if (visible(el)) { el.click(); return true; }
  }
  if (fallback) { fallback.click(); return true; }
  return false;
})()""" % json.dumps(descriptor or {}, ensure_ascii=False)


async def _eval_click(session, expression: str) -> bool:
    """点一个"会开新标签页/触发下载"的按钮。

    必须带 ``userGesture``：``target="_blank"`` 的下载链在缺它时会被 Chrome 的
    弹窗拦截器静默吃掉。旧替身（只认 ``expression``/``await_promise``）会抛
    ``TypeError``，那时退回老签名——测试替身不该为了一个 CDP 参数全体改写。
    """
    try:
        return await session.eval_js(expression, await_promise=False, user_gesture=True)
    except TypeError:
        return await session.eval_js(expression, await_promise=False)
