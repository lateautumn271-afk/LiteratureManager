"""题名补齐与质量判定：GROBID 没给出题名时，用 DOFE 自己的解析器再解一次并择优。

背景：200 篇实测里 24% 的条目 GROBID 给不出题名（书的章节、老文献、残缺条目）。
直接拿 DOFE 的 title 补会灌进一堆 `Cell 25, 591-602`、`Chromosoma 97` 这种刊尾碎片，
所以必须过一道质量闸门：像"真题名"才收。
"""
from __future__ import annotations

import re
import unicodedata

# 期刊尾部碎片：刊名 + 数字开头（Cell 25, 591-602 / Chromosoma 97 / J Immunol 1995;154:5255-64）
_JOURNAL_TAIL_RE = re.compile(
    r'^(?:[A-Z][A-Za-z&. ]{2,30}\s+\d{1,4}\s*[,;:(]|'     # Cell 25, 591-602
    r'[A-Z][A-Za-z&. ]{2,30}\s+\d{1,4}$|'                  # Chromosoma 97
    r'\d+\s*[,;:]\s*\d|(?:pp?\.|vol\.|no\.)\s*\d)', re.I)
# 纯作者串："Smith J, Jones A" / "Smith J. et al"
_AUTHOR_ONLY_RE = re.compile(
    r'^(?:[A-Z][\w’\'-]{1,25},?\s+(?:[A-Z]\.?\s*){1,3}[,;.]?\s*){1,6}(?:et\s+al\.?)?$')
# 学位/出版信息
_META_RE = re.compile(r'\b(?:PhD|thesis|dissertation|University|Press|ISBN|doi|http)\b', re.I)

_WORD_RE = re.compile(r'[A-Za-z\u00c0-\u024f]{3,}')


def norm(text: str) -> str:
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', text or '')).strip()


def title_score(title: str) -> float:
    """给候选题名打分，0 表示不可用。

    真题名的特征：有 3 个以上实词、含小写长词、不以数字/刊名碎片开头、长度合理。
    """
    t = norm(title).strip(' .,;:-')
    if len(t) < 20 or len(t) > 320:
        return 0.0
    if _JOURNAL_TAIL_RE.match(t):
        return 0.0
    if _AUTHOR_ONLY_RE.match(t):
        return 0.0
    if _META_RE.search(t) and len(t) < 45:
        return 0.0
    # "Surname, L.P.; Surname2, I.E." 这类作者串（比 _AUTHOR_ONLY_RE 更宽）
    if len(re.findall(r'[A-Z][a-z\u00c0-\u024f]{2,}[,;]?\s+(?:[A-Z]\.\s*){1,3}', t)) >= 2:
        return 0.0
    words = _WORD_RE.findall(t)
    if len(words) < 4:
        return 0.0
    lower_words = [w for w in words if w.islower()]
    if len(lower_words) < 3:            # 全大写的多半是标题行/栏目标题，不是论文题名
        return 0.0
    digits = sum(ch.isdigit() for ch in t)
    if digits / len(t) > 0.35:          # 数字太多，像页码/年份串
        return 0.0
    if t.endswith(('．', '..')) or t.count('(') != t.count(')'):
        return 0.0
    # 截断痕迹：以虚词/连词收尾（"The minimal gene complement of"）、带分隔符残留
    if re.search(r'\b(?:of|the|in|and|for|with|to|on|by|from|at|as|a|an)\W*$', t, re.I):
        return 0.0
    if '|' in t or '\u2026' in t or t.endswith((':', ',', ';', '-')):
        return 0.0
    score = 0.55
    if 45 <= len(t) <= 220:
        score += 0.15
    if len(words) >= 6:
        score += 0.10
    if re.search(r'\b(?:of|in|the|for|and|with|from|by|on|to)\b', t, re.I):
        score += 0.05
    if t.endswith('.'):
        score += 0.05
    return min(1.0, score)


def pick_title(raw: str, grobid_title: str) -> tuple[str, str]:
    """返回 (最终题名, 来源标记)。只在 GROBID 给不出合格题名时才动用备用解析。"""
    primary = norm(grobid_title)
    primary_score = title_score(primary)
    if primary_score >= 0.7:
        return primary, 'grobid'

    fallback = ''
    try:
        from .dofe_facade import parse_references

        refs = parse_references(raw)
        if refs:
            fallback = norm(refs[0].title or '')
    except Exception:
        fallback = ''
    fallback_score = title_score(fallback)

    if fallback_score > primary_score:
        return fallback, 'dofe'
    if primary:
        return primary, 'grobid-weak'
    return '', 'none'
