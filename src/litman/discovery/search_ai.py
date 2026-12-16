"""AI 全景检索提示词协议与响应解析（Wave 54）。

纯数据与文件协议：不发起网络请求、不打开浏览器、不写 Zotero、不碰影子库。

- 起止标记与七家网页 AI 预设：``BUILTIN_WEB_AI_PRESETS``；
- ``build_panoramic_prompt``：把检索参数编成"全景覆盖 + 严禁编造"提示词；
- ``parse_ai_search_response``：多级容错解析（实现见 ``search_ai_parse``，此处重导出）；
- ``write_search_brief`` / ``read_search_brief``：``staging_discovery/search_brief.json``；
- ``record_search_history`` / ``list_search_history``：``search_history.json`` 最近 20 条。
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

from ..portable import (WEB_AI_BUILTIN_IDS, WEB_AI_GENERIC_INPUT_SELECTOR,
                        PortableError, normalize_web_ai_site_entry)
from ..text_utils import utc_now_iso
from .search_ai_parse import (MAX_PROMPT_ITEMS, SEARCH_END_MARKER, SEARCH_START_MARKER,
                              clip_text as _clip, extract_marker_blocks,
                              is_template_block, parse_ai_search_response)
from .search_engine import build_cnki_query, ensure_params

STAGING_DISCOVERY_DIRNAME = "staging_discovery"
SEARCH_BRIEF_FILENAME = "search_brief.json"
SEARCH_HISTORY_FILENAME = "search_history.json"
SEARCH_HISTORY_LIMIT = 20

_GENERIC_SEND_SELECTORS = ("button[type='submit']",)


def _preset(site_id: str, name: str, url: str, hosts: tuple, inputs: tuple,
            sends: tuple, *, temp_url: str = "", temp_mode: str = "reuse_tab",
            no_login_hint: bool = False, temp_selectors: tuple = (),
            sidebar_toggle_selectors: tuple = ()) -> dict:
    selectors: list = list(inputs)
    if WEB_AI_GENERIC_INPUT_SELECTOR not in selectors:
        selectors.append(WEB_AI_GENERIC_INPUT_SELECTOR)
    send_list = list(sends)
    for fallback in _GENERIC_SEND_SELECTORS:
        if fallback not in send_list:
            send_list.append(fallback)
    entry = {"id": site_id, "name": name, "url": url, "match_hosts": list(hosts),
             "input_selectors": selectors, "send_selectors": send_list, "builtin": True,
             "temp_url": temp_url, "temp_mode": temp_mode,
             "no_login_hint": bool(no_login_hint)}
    if temp_selectors:
        entry["temp_selectors"] = list(temp_selectors)
    if sidebar_toggle_selectors:
        entry["sidebar_toggle_selectors"] = list(sidebar_toggle_selectors)
    return entry


BUILTIN_WEB_AI_PRESETS: tuple = (
    _preset("deepseek", "DeepSeek", "https://chat.deepseek.com/",
            ("chat.deepseek.com", "www.chat.deepseek.com"),
            ("textarea#chat-input", "textarea[placeholder]"),
            ("div[aria-label='发送']", "button[aria-label='发送']", "div[class*='send-btn']")),
    _preset("kimi", "Kimi", "https://www.kimi.com/", ("www.kimi.com", "kimi.com"),
            ("div.chat-input-editor[contenteditable='true']", "[data-lexical-editor='true']"),
            ("div[class*='send-button']", "button[aria-label*='发送']")),
    _preset("chatgpt", "ChatGPT", "https://chatgpt.com/",
            ("chatgpt.com", "www.chatgpt.com", "chat.openai.com"),
            ("#prompt-textarea", "div.ProseMirror[contenteditable='true']"),
            ("button[data-testid='send-button']", "button[aria-label*='Send']"),
            temp_url="https://chatgpt.com/?temporary-chat=true", temp_mode="url_temp"),
    _preset("claude", "Claude", "https://claude.ai/", ("claude.ai", "www.claude.ai"),
            ("div.ProseMirror[contenteditable='true']",
             "[contenteditable='true'][data-placeholder]"),
            ("button[aria-label='Send message']", "button[aria-label*='Send']"),
            temp_url="https://claude.ai/new?incognito", temp_mode="url_temp"),
    _preset("gemini", "Gemini", "https://gemini.google.com/", ("gemini.google.com",),
            ("div.ql-editor[contenteditable='true']", "rich-textarea [contenteditable='true']"),
            ("button[aria-label*='Send']", "button.send-button"),
            temp_mode="click_temp",
            temp_selectors=('[aria-label*="Temporary chat" i]',
                            'button[aria-label*="临时对话"]',
                            '[aria-label*="临时对话"]',
                            'button[aria-label*="临时聊天"]',
                            '[data-test-id*="temporary-chat" i]'),
            sidebar_toggle_selectors=('button[aria-label*="Main menu" i]',
                                      'button[aria-label*="主菜单"]',
                                      'button[aria-label*="菜单"]')),
    _preset("perplexity", "Perplexity", "https://www.perplexity.ai/",
            ("www.perplexity.ai", "perplexity.ai"),
            ("textarea[placeholder]", "#ask-input", "div[contenteditable='true']"),
            ("button[aria-label*='Submit']", "button[data-testid='submit-button']"),
            no_login_hint=True),
    _preset("metaso", "秘塔搜索", "https://metaso.cn/", ("metaso.cn", "www.metaso.cn"),
            ("textarea[placeholder]", "div[contenteditable='true']"),
            ("div[class*='send']", "button[aria-label*='发送']"),
            no_login_hint=True),
)

#: 与 ``portable.WEB_AI_BUILTIN_IDS`` 保持同一份 id 集合（测试会钉住）。
BUILTIN_WEB_AI_IDS = tuple(item["id"] for item in BUILTIN_WEB_AI_PRESETS)
assert set(BUILTIN_WEB_AI_IDS) == set(WEB_AI_BUILTIN_IDS)


# --------------------------------------------------------------------------- #
# 自定义站点与预设解析
# --------------------------------------------------------------------------- #
def normalize_custom_web_ai_site(raw) -> dict:
    """校验并规范化一个自定义网页 AI 站点；只接受 http/https 地址。

    非对象、缺失/畸形 URL（``javascript:`` / ``file:`` / 无协议）、与内置预设
    重名的 id 一律抛 :class:`ValueError`。
    """
    try:
        return normalize_web_ai_site_entry(raw)
    except PortableError as exc:
        raise ValueError(exc.detail or str(exc)) from None


def effective_web_ai_presets(custom_sites=None) -> list:
    """内置七家预设（深拷贝）+ 通过校验的自定义站点；坏条目跳过不拖垮列表。"""
    presets = [json.loads(json.dumps(item)) for item in BUILTIN_WEB_AI_PRESETS]
    known = {item["id"] for item in presets}
    if isinstance(custom_sites, dict):
        custom_sites = list(custom_sites.values())
    for raw in custom_sites or []:
        try:
            entry = normalize_custom_web_ai_site(raw)
        except ValueError:
            continue
        if entry["id"] in known:
            continue
        known.add(entry["id"])
        presets.append(entry)
    return presets


def resolve_web_ai_site(site, custom_sites=None) -> dict | None:
    """``site`` 可以是站点 id、预设/自定义站点字典；找不到返回 ``None``。"""
    presets = effective_web_ai_presets(custom_sites)
    if isinstance(site, str):
        wanted = site.strip().casefold()
        for item in presets:
            if item["id"] == wanted:
                return item
        return None
    if isinstance(site, dict):
        if site.get("builtin") and site.get("id") in BUILTIN_WEB_AI_IDS:
            return next(item for item in presets if item["id"] == site["id"])
        try:
            entry = normalize_custom_web_ai_site(site)
        except ValueError:
            return None
        for item in presets:
            if item["id"] == entry["id"]:
                return item
        return entry
    return None


# --------------------------------------------------------------------------- #
# 全景提示词
# --------------------------------------------------------------------------- #
_LANGUAGE_HINTS = {
    "zh": "以中文文献为主（可少量引用英文经典）",
    "en": "以英文文献为主（可少量引用中文核心）",
    "bilingual": "中英文文献兼顾，两边都要有代表性条目",
}
_TIER_HINTS = {
    "loose": "宽松：只排除明显不相关或无法核实的条目",
    "standard": "标准：排除水刊、掠夺性期刊、会议灌水与无实质贡献的条目",
    "strict": "严格：只保留顶刊、权威综述、高被引奠基与近三年高质量研究",
}
_STANCE_GUIDE = (
    ("seminal", "奠基/经典：领域绕不开的高被引原著或开创性工作"),
    ("recent", "前沿：近三年内有实质推进的新成果"),
    ("review", "综述：权威综述或系统评价，能勾勒领域全貌"),
    ("support", "支持：支持主流结论的关键证据"),
    ("oppose", "反对/质疑：反例、争议、可复现性批评或替代解释"),
)


def _prompt_count(target_count) -> int:
    try:
        count = int(target_count)
    except (TypeError, ValueError):
        count = 40
    if count <= 15:
        return 15
    if count <= 30:
        return 30
    return 50


def _new_brief_id() -> str:
    return "sb-%s-%s" % (time.strftime("%Y%m%dT%H%M%S", time.gmtime()),
                         uuid.uuid4().hex[:8])


def build_panoramic_prompt(params, *, brief_id: str = "",
                           for_local_agent: bool = False) -> dict:
    """生成"全景覆盖"提示词：五类立场 + 语言/篇数/质量档位 + 严禁编造 DOI/论文。"""
    params = ensure_params(params)
    cnki_query = build_cnki_query(params.query, params.author, params.journal,
                                  params.year_from, params.year_to)
    asked = _prompt_count(params.target_count)
    language = _LANGUAGE_HINTS.get(params.language, _LANGUAGE_HINTS["bilingual"])
    tier = _TIER_HINTS.get(params.quality_tier, _TIER_HINTS["standard"])
    years = "%s–%s" % (params.year_from or "不限", params.year_to or "至今")
    lines = [
        "你是学术文献检索与分析专家。请围绕下面的研究主题做一次「全景式」文献检索，"
        "覆盖全部五类立场，不要只挑一类：",
    ]
    for stance, desc in _STANCE_GUIDE:
        lines.append("- %s（%s）：%s" % (stance, stance, desc))
    lines += [
        "",
        "【检索约束】",
        "研究主题：%s" % params.query,
        "年份范围：%s" % years,
        "文献类型：%s" % params.work_types,
        "语言要求：%s" % language,
        "质量档位：%s" % tier,
        "目标篇数：约 %d 条候选（15/30/50 三档，宁缺毋滥，最多 %d 条）"
        % (asked, MAX_PROMPT_ITEMS),
    ]
    if params.author:
        lines.append("作者限定：%s" % params.author)
    if params.journal:
        lines.append("期刊限定：%s" % params.journal)
    lines += [
        "",
        "【硬性规则】",
        "1. 严禁编造 DOI 或论文：不确定的字段一律留空字符串 \"\"；不确定的 DOI 必须留空，"
        "绝不猜测、拼接或生成不存在的编号；无法确认真实存在的文献不要列入。",
        "2. 主动筛除低质水文：掠夺性期刊、水刊、会议灌水、明显凑数或来源无法核实的条目，"
        "仍可保留在 items 中但必须把 ai_quality_flag 置为 \"low\" 并在 ai_filter_reason "
        "写清理由；其余条目 ai_quality_flag 置为 \"ok\"、ai_filter_reason 留空字符串。",
        "3. summary 用 150–300 字中文写清领域脉络、主要共识、核心争议与研究空白。",
        "4. cnki_query 给一条可直接粘贴知网的专业检索式（SU/AU/JN/YE 字段）。",
        "5. 每条候选的 stance 只能取 seminal|recent|review|support|oppose 之一；"
        "ai_reason 用一句话说明纳入理由或质疑点。",
        "6. 只输出一个 JSON 对象，包在下面这对起止标记之间（标记单独成行、逐字一致），"
        "标记外不要写任何解释文字。",
    ]
    if for_local_agent:
        hint_id = brief_id or "（先用 litman_get_search_brief 读取最新简报）"
        lines += [
            "",
            "【本地 Agent 指令】",
            "你作为本机 Agent 运行：先调用 MCP 工具 litman_get_search_brief 读取本次检索简报"
            "（brief_id=%s）；需要补充核实或补检时调用 litman_search_academic"
            "（只走 L1 合法公开源，最多 50 篇，不绕过验证码、不碰影子库）；"
            "完成后调用 litman_submit_search_result 提交 {brief_id, summary, cnki_query, "
            "items, quality_tier, offline}，服务端会逐条强制验真。" % hint_id,
        ]
    template = {
        "summary": "<研究主题> 的 150–300 字中文综述：领域脉络、主要共识、核心争议与空白",
        "cnki_query": "SU%='<研究主题>'",
        "items": [{
            "title": "<文献标题>", "doi": "<DOI，确实不确定就留空字符串>",
            "authors": ["<作者>"], "year": 2024, "journal": "<期刊或会议名>",
            "stance": "seminal|recent|review|support|oppose",
            "ai_reason": "<一句话说明纳入理由或质疑点>",
            "ai_quality_flag": "ok|low",
            "ai_filter_reason": "<ai_quality_flag 为 low 时写清理由，否则留空字符串>",
        }],
    }
    lines += [
        "输出格式要求：只输出标记之间的 JSON，字段如下（示例里的尖括号占位内容必须替换成真实内容）：",
        SEARCH_START_MARKER, json.dumps(template, ensure_ascii=False, indent=2),
        SEARCH_END_MARKER,
    ]
    return {"prompt": "\n".join(lines), "cnki_query": cnki_query,
            "start_marker": SEARCH_START_MARKER, "end_marker": SEARCH_END_MARKER,
            "brief_id": str(brief_id or "")}


# --------------------------------------------------------------------------- #
# 文件协议：简报与历史
# --------------------------------------------------------------------------- #
def _staging_dir(portable_root) -> Path:
    return Path(portable_root).expanduser() / STAGING_DISCOVERY_DIRNAME


def brief_path(portable_root) -> Path:
    return _staging_dir(portable_root) / SEARCH_BRIEF_FILENAME


def history_path(portable_root) -> Path:
    return _staging_dir(portable_root) / SEARCH_HISTORY_FILENAME


def _atomic_write_json(path: Path, payload) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(path.name + ".tmp")
    staging.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8", newline="\n")
    os.replace(staging, path)
    return path


def _read_json_file(path: Path):
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def write_search_brief(portable_root, params, prompt_bundle) -> dict:
    """把本次检索简报写到 ``staging_discovery/search_brief.json``（原子替换）。"""
    params = ensure_params(params)
    bundle = prompt_bundle if isinstance(prompt_bundle, dict) else {}
    brief_id = _clip(bundle.get("brief_id"), 80) or _new_brief_id()
    cnki_query = _clip(bundle.get("cnki_query"), 500) or build_cnki_query(
        params.query, params.author, params.journal, params.year_from, params.year_to)
    brief = {
        "brief_id": brief_id, "created_at": utc_now_iso(), "query": params.query,
        "params": params.to_dict(), "cnki_query": cnki_query,
        "prompt": str(bundle.get("prompt") or ""),
        "start_marker": bundle.get("start_marker") or SEARCH_START_MARKER,
        "end_marker": bundle.get("end_marker") or SEARCH_END_MARKER,
        "submitted_session_id": "", "submitted_at": "",
    }
    _atomic_write_json(brief_path(portable_root), brief)
    return brief


def read_search_brief(portable_root, brief_id: str = "") -> dict | None:
    """读最新简报；给了 ``brief_id`` 就必须匹配，否则返回 ``None``。"""
    payload = _read_json_file(brief_path(portable_root))
    if not isinstance(payload, dict) or not str(payload.get("brief_id") or "").strip():
        return None
    wanted = str(brief_id or "").strip()
    if wanted and str(payload.get("brief_id") or "").strip() != wanted:
        return None
    return payload


def update_search_brief_submission(portable_root, brief_id: str,
                                   session_id: str) -> dict | None:
    """把服务端落盘后的会话号写回简报（``submitted_session_id``）。"""
    brief = read_search_brief(portable_root, brief_id)
    if brief is None:
        return None
    brief["submitted_session_id"] = str(session_id or "").strip()
    brief["submitted_at"] = utc_now_iso()
    _atomic_write_json(brief_path(portable_root), brief)
    return brief


def _history_entries(path: Path) -> list:
    payload = _read_json_file(path)
    if isinstance(payload, dict):
        payload = payload.get("entries")
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def _history_key(entry: dict) -> str:
    session_id = str(entry.get("session_id") or "").strip()
    if session_id:
        return "sid:" + session_id
    return "q:%s|%s|%s" % (entry.get("mode") or "", entry.get("query") or "",
                           entry.get("source") or "")


def record_search_history(portable_root, entry: dict) -> dict:
    """记录一次检索（按 session_id 或 mode+query+source 去重，仅保留最近 20 条）。"""
    if not isinstance(entry, dict):
        raise ValueError("检索历史条目必须是对象")
    saved = {key: value for key, value in entry.items() if key != "_key"}
    if not str(saved.get("recorded_at") or "").strip():
        saved["recorded_at"] = utc_now_iso()
    key = _history_key(saved)
    rest = [item for item in _history_entries(history_path(portable_root))
            if _history_key(item) != key]
    kept = ([saved] + rest)[:SEARCH_HISTORY_LIMIT]
    _atomic_write_json(history_path(portable_root), kept)
    return saved


def list_search_history(portable_root, limit: int = SEARCH_HISTORY_LIMIT) -> list:
    """最近检索历史（最新在前），最多 ``SEARCH_HISTORY_LIMIT`` 条。"""
    try:
        cap = max(1, min(int(limit), SEARCH_HISTORY_LIMIT))
    except (TypeError, ValueError):
        cap = SEARCH_HISTORY_LIMIT
    return _history_entries(history_path(portable_root))[:cap]


__all__ = [
    "BUILTIN_WEB_AI_IDS", "BUILTIN_WEB_AI_PRESETS", "MAX_PROMPT_ITEMS",
    "SEARCH_BRIEF_FILENAME", "SEARCH_END_MARKER", "SEARCH_HISTORY_FILENAME",
    "SEARCH_HISTORY_LIMIT", "SEARCH_START_MARKER", "STAGING_DISCOVERY_DIRNAME",
    "brief_path", "build_panoramic_prompt", "effective_web_ai_presets",
    "extract_marker_blocks", "history_path", "is_template_block",
    "list_search_history", "normalize_custom_web_ai_site", "parse_ai_search_response",
    "read_search_brief", "record_search_history", "resolve_web_ai_site",
    "update_search_brief_submission", "write_search_brief",
]
