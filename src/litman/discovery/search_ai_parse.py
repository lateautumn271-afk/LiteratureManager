"""AI 检索响应解析内核（Wave 54，``search_ai`` 的私有辅助模块）。

只做纯文本解析：起止标记切块、模板示例过滤、四级容错（标记块 → Markdown JSON
→ 裸 JSON → 截断恢复 / DOI 与题录行），不联网、不落盘。
"""
from __future__ import annotations

import json
import re

from .bib_record import normalize_doi

SEARCH_START_MARKER = "<<<LITMAN_SEARCH_V1>>>"
SEARCH_END_MARKER = "<<<END_LITMAN_SEARCH_V1>>>"
MAX_PROMPT_ITEMS = 50

_DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")
_VALID_DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
_PLACEHOLDER_RE = re.compile(r"<[^<>{}\"'\n]{1,40}>")
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_TEMPLATE_HINT = "输出格式要求"
_LOW_FLAGS = {"low", "低", "低质", "low_quality", "low-quality", "weak", "可疑"}
_STANCE_ALIASES = {
    "seminal": "seminal", "经典": "seminal", "奠基": "seminal", "经典高引": "seminal",
    "review": "review", "综述": "review", "review_article": "review",
    "support": "support", "支持": "support", "支持性": "support", "正面": "support",
    "oppose": "oppose", "反对": "oppose", "质疑": "oppose", "争议": "oppose",
    "recent": "recent", "最新": "recent", "近期": "recent", "新近": "recent", "前沿": "recent",
}


def clip_text(value, limit: int) -> str:
    text = " ".join(str(value if value is not None else "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _to_year(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        year = int(str(value).strip()[:4])
    except (TypeError, ValueError):
        return None
    return year if 1000 <= year <= 2999 else None


def _strip_fence(text: str) -> str:
    stripped = str(text or "").strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", stripped)
        if stripped.endswith("```"):
            stripped = stripped[:-3]
    return stripped.strip()


def _try_decode_json(text):
    stripped = _strip_fence(text)
    try:
        return json.loads(stripped)
    except (TypeError, ValueError):
        pass
    decoder = json.JSONDecoder()
    for index, char in enumerate(stripped):
        if char not in "[{":
            continue
        try:
            payload, _end = decoder.raw_decode(stripped, index)
        except ValueError:
            continue
        return payload
    return None


def extract_marker_blocks(text: str) -> list:
    """切出文本里全部 ``SEARCH_START_MARKER … SEARCH_END_MARKER`` 区块（按出现顺序）。"""
    source = str(text or "")
    blocks: list = []
    pos = 0
    while True:
        start = source.find(SEARCH_START_MARKER, pos)
        if start < 0:
            break
        body_start = start + len(SEARCH_START_MARKER)
        end = source.find(SEARCH_END_MARKER, body_start)
        closed = end >= 0
        stop = end + len(SEARCH_END_MARKER) if closed else len(source)
        prefix = source[max(0, start - 200):start]
        inner = source[body_start:end if closed else len(source)]
        blocks.append({"start": start, "end": stop, "inner": inner, "closed": closed,
                       "raw": source[start:stop], "prefix": prefix,
                       "is_template": is_template_block(inner, prefix)})
        pos = stop
    return blocks


def is_template_block(inner: str, prefix: str = "") -> bool:
    """提问模板（尖括号占位符 / 紧跟"输出格式要求"的空壳示例）一律不算答案。"""
    text = str(inner or "")
    if not text.strip():
        return True
    if _PLACEHOLDER_RE.search(text):
        return True
    if _TEMPLATE_HINT in str(prefix or "")[-200:]:
        payload = _try_decode_json(text)
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list) or not items:
            return True
    return False


def _normalize_authors(value) -> list:
    if isinstance(value, str):
        parts = re.split(r"[;；、]", value)
    elif isinstance(value, (list, tuple)):
        parts = [str(item) for item in value if item is not None]
    else:
        parts = []
    return [part.strip()[:160] for part in parts if part.strip()][:50]


def _normalize_item(raw: dict, index: int, warnings: list) -> dict | None:
    title = clip_text(raw.get("title"), 500)
    doi = normalize_doi(raw.get("doi")) or ""
    if doi and not _VALID_DOI_RE.match(doi):
        warnings.append("第 %d 条 DOI 不合法（%s），已清空" % (index, doi[:60]))
        doi = ""
    if not title and not doi:
        return None
    flag_raw = str(raw.get("ai_quality_flag") or raw.get("quality_flag") or "")
    flag = "low" if flag_raw.strip().casefold() in _LOW_FLAGS else "ok"
    stance_key = str(raw.get("stance") or "").strip().casefold()
    return {
        "title": title, "doi": doi, "authors": _normalize_authors(raw.get("authors")),
        "year": _to_year(raw.get("year")), "journal": clip_text(raw.get("journal"), 300),
        "stance": _STANCE_ALIASES.get(stance_key, "") if stance_key else "",
        "ai_reason": clip_text(raw.get("ai_reason") or raw.get("reason")
                               or raw.get("note"), 500),
        "ai_quality_flag": flag,
        "ai_filter_reason": clip_text(raw.get("ai_filter_reason"), 300),
    }


def _collect(payload, warnings: list) -> tuple:
    if isinstance(payload, list):
        raw_items, summary, cnki_query = payload, "", ""
    elif isinstance(payload, dict):
        raw_items = (payload.get("items") or payload.get("results")
                     or payload.get("references") or [])
        summary = clip_text(payload.get("summary"), 1200)
        cnki_query = clip_text(payload.get("cnki_query"), 500)
    else:
        return [], "", ""
    if not isinstance(raw_items, list):
        raw_items = []
    items, skipped = [], 0
    for index, raw in enumerate(raw_items[:200], start=1):
        if not isinstance(raw, dict):
            skipped += 1
            continue
        item = _normalize_item(raw, index, warnings)
        if item is None:
            skipped += 1
        else:
            items.append(item)
    if skipped:
        warnings.append("已忽略 %d 条既无标题也无 DOI 的条目" % skipped)
    return items, summary, cnki_query


def _result(summary: str, cnki_query: str, items: list, parse_mode: str,
            warnings: list) -> dict:
    seen: list = []
    for warning in warnings:
        if warning and warning not in seen:
            seen.append(warning)
    return {"summary": summary, "cnki_query": cnki_query, "items": items,
            "parse_mode": parse_mode, "warnings": seen}


def _first_items_json(text: str):
    decoder = json.JSONDecoder()
    tries = 0
    for index, char in enumerate(text):
        if char != "{":
            continue
        tries += 1
        if tries > 400:
            return None
        try:
            payload, end = decoder.raw_decode(text, index)
        except ValueError:
            continue
        if _PLACEHOLDER_RE.search(text[index:end]):
            continue  # 提示词里的示例 JSON，不是答案
        if isinstance(payload, dict) and isinstance(payload.get("items"), list):
            return payload
    return None


def _match_brace(text: str, open_index: int) -> int | None:
    """从 ``{`` 起找配对的 ``}``（跳过字符串字面量）；截断时返回 ``None``。"""
    depth, in_string, escaped = 0, False, False
    for pos in range(open_index, len(text)):
        ch = text[pos]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth == 0:
                return pos
    return None


def _scan_complete_objects(text: str, start: int) -> list:
    objects: list = []
    index = start
    while index < len(text) and len(objects) < 100:
        char = text[index]
        if char == "]":
            break
        if char != "{":
            index += 1
            continue
        end = _match_brace(text, index)
        if end is None:
            break
        try:
            obj = json.loads(text[index:end + 1])
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            objects.append(obj)
        index = end + 1
    return objects


def _json_string_field(text: str, name: str) -> str:
    match = re.search(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"' % re.escape(name), text)
    if not match:
        return ""
    try:
        value = json.loads('"%s"' % match.group(1))
    except ValueError:
        value = match.group(1)
    return clip_text(value, 1200)


def _salvage_payload(text: str, warnings: list) -> tuple:
    """截断/坏 JSON 的恢复：抄回完整的 item 对象 + summary/cnki_query 字符串字段。"""
    marker = re.search(r'"items"\s*:\s*\[', text)
    objects = _scan_complete_objects(text, marker.end()) if marker else []
    items = []
    for index, raw in enumerate(objects, start=1):
        item = _normalize_item(raw, index, warnings)
        if item is not None:
            items.append(item)
    return items, _json_string_field(text, "summary"), _json_string_field(text, "cnki_query")


def _plain_item(title: str, doi: str, year=None) -> dict:
    return {"title": title, "doi": doi, "authors": [], "year": year, "journal": "",
            "stance": "", "ai_reason": "", "ai_quality_flag": "ok", "ai_filter_reason": ""}


def _doi_items(text: str) -> list:
    items, seen = [], set()
    for match in _DOI_RE.finditer(text or ""):
        doi = normalize_doi(match.group(0).rstrip(".,;:)]}>")) or ""
        if not _VALID_DOI_RE.match(doi) or doi in seen:
            continue
        seen.add(doi)
        items.append(_plain_item("", doi))
        if len(items) >= MAX_PROMPT_ITEMS:
            break
    return items


def _line_items(text: str) -> list:
    items = []
    for line in (text or "").splitlines():
        cleaned = re.sub(r"^\s*(?:[-*•]|\d+[.)、])\s*", "", line).strip()
        if len(cleaned) < 12 or cleaned.startswith(("{", "}", "[", "]", "<<<", "```")):
            continue
        doi_match = _DOI_RE.search(cleaned)
        year_match = _YEAR_RE.search(cleaned)
        if not doi_match and not year_match:
            continue
        doi = normalize_doi(doi_match.group(0).rstrip(".,;:)]}>")) if doi_match else ""
        if doi and not _VALID_DOI_RE.match(doi):
            doi = ""
        items.append(_plain_item(clip_text(cleaned, 500), doi,
                                 int(year_match.group(0)) if year_match else None))
        if len(items) >= MAX_PROMPT_ITEMS:
            break
    return items


def parse_ai_search_response(raw_text: str) -> dict:
    """多级容错解析 AI 响应；``parse_mode`` ∈ markers/markdown/json/salvage/lines/none。"""
    text = str(raw_text or "")
    warnings: list = []
    blocks = extract_marker_blocks(text)
    usable = [block for block in blocks if block["closed"] and not block["is_template"]]
    # ① 最后一对有效标记里的 JSON
    for block in reversed(usable):
        payload = _try_decode_json(block["inner"])
        if payload is None:
            continue
        items, summary, cnki_query = _collect(payload, warnings)
        if items or summary:
            return _result(summary, cnki_query, items, "markers", warnings)
        warnings.append("标记块内没有可用的候选条目")
    # ② Markdown ```json 代码块
    fenced = re.findall(r"```(?:json|JSON)?\s*\n?(.*?)```", text, flags=re.S)
    for raw in reversed(fenced):
        if SEARCH_START_MARKER in raw or _PLACEHOLDER_RE.search(raw):
            continue
        payload = _try_decode_json(raw)
        if isinstance(payload, (dict, list)):
            items, summary, cnki_query = _collect(payload, warnings)
            if items:
                warnings.append("未采用起止标记，已从 Markdown 代码块中解析")
                return _result(summary, cnki_query, items, "markdown", warnings)
    # ③ 响应里首个含 items 的完整 JSON 对象
    payload = _first_items_json(text)
    if payload is not None:
        items, summary, cnki_query = _collect(payload, warnings)
        if items:
            warnings.append("未采用起止标记，已从响应中的 JSON 对象解析")
            return _result(summary, cnki_query, items, "json", warnings)
    # ④ 截断恢复：未闭合标记块 / 已闭合但坏 JSON
    unclosed = [block for block in blocks if not block["closed"] and not block["is_template"]]
    salvage_text = unclosed[-1]["inner"] if unclosed else (usable[-1]["inner"] if usable else "")
    if salvage_text:
        items, summary, cnki_query = _salvage_payload(salvage_text, warnings)
        if items:
            warnings.append("响应 JSON 不完整，已尽力恢复 %d 条完整条目" % len(items))
            return _result(summary, cnki_query, items, "salvage", warnings)
        items = _doi_items(re.sub(r"```[A-Za-z0-9_-]*", " ", salvage_text))
        if items:
            warnings.append("未能解析 JSON，已从文本中提取 %d 个 DOI（无题名）" % len(items))
            return _result(summary, cnki_query, items, "salvage", warnings)
    # ⑤ 题录行兜底（先剔除提问模板块，避免把示例当成答案）
    stripped = text
    for block in blocks:
        stripped = stripped.replace(block["raw"], " ")
    items = _line_items(stripped)
    if items:
        warnings.append("未能解析 JSON，已按题录行提取 %d 条候选" % len(items))
        return _result("", "", items, "lines", warnings)
    warnings.append("未从响应中解析出候选文献")
    return _result("", "", [], "none", warnings)


__all__ = [
    "MAX_PROMPT_ITEMS", "SEARCH_END_MARKER", "SEARCH_START_MARKER", "clip_text",
    "extract_marker_blocks", "is_template_block", "parse_ai_search_response",
]
