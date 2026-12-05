#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DOI Finder v6 · 多格式参考文献识别、批量 DOI 检索与核验（Python 3.10+，无第三方依赖）。

交互：python doi_finder.py
  粘贴任意常见格式的参考文献，单独一行 :end 开始检索。
  :file 路径 读取文件；:parse 只检查条目切分；:extract 仅提取已有 DOI；:search 在线检索；:quit 退出。
单次：python doi_finder.py "references.txt" --email you@example.com --out-prefix result
安全原则：标题、作者、年份和文献类型需一致才会自动确认；无法核实的 DOI 不会写入已确认列表。
"""

import argparse
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import difflib
import html
import io
from email.utils import parsedate_to_datetime
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import ProxyHandler, Request, build_opener

from ..keepalive import KeepAlivePool

DOI_RE = re.compile(r'(?<![\w])10\.\d{4,9}/[A-Z0-9._;()/:+%\-]+', re.I)
REF_MARKER = re.compile(r'^\s*\[(\d{1,4})\]\s*', re.M)
YEAR_RE = re.compile(r'(?<!\d)((?:18|19|20)\d{2})(?!\d)')
STOP = {'and', 'the', 'a', 'an', 'of', 'to', 'in', 'on', 'at', 'for', 'from', 'with'}
PAGE_FOOTER_RE = re.compile(r'^(?:\d{1,4}|©\s*\d{4}.*)$', re.I)
HEADERS = re.compile(
    r'^(?:(?:references|bibliography|works\s+cited|literature\s+cited|'
    r'references\s+cited|cited\s+references|reference\s+list|bibliographic\s+references)'
    r'\s*[:：]?|Paper\s+\d+|Page\s+\d+(?:\s*(?:of|/)\s*\d+)?|CHI 20\d\d Paper|CHI 20\d\d,.*)$', re.I)
NUMBERED_LINE_RE = re.compile(r'^\s*(?:\[\s*(\d{1,4})\s*\]|\(\s*(\d{1,4})\s*\)|(\d{1,4})[.)])(?=\s|$)\s*')
DOI_ONLY_RE = re.compile(r'(?i)^(?:(?:https?://)?(?:dx\.)?doi\.org/|doi\s*:\s*)?(10\.\d{4,9}/\S+?)\s*$')
# 第一作者的行首特征，而非“看到年份就新建条目”。
_SURNAME_WORD = r"[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÿ’'\-]*[a-zà-ÿ][A-Za-zÀ-ÿ’'\-]*"
_SURNAME = rf"{_SURNAME_WORD}(?:\s+{_SURNAME_WORD}){{0,2}}(?:\s+(?:de|van|von|da|del|la|le)\s+{_SURNAME_WORD})?"
APA_LEAD_RE = re.compile(rf"^(?:(?:de|van|von|da|del|la|le)\s+)?{_SURNAME},\s*(?:(?:[A-Z]\.\s*){{1,5}}|[A-ZÀ-ÖØ-Þ][\w’'-]+)")
NAME_YEAR_RE = re.compile(r"^(?:[A-Z][\w’'-]+\s+){1,3}[A-Z][\w’'-]+\s*[,，]?\s*\(?\s*(?:18|19|20)\d{2}[a-z]?\s*\)?")
_VANCOUVER_SURNAME = r"[A-ZÀ-ÖØ-Þ][\w’'\-]{1,35}"
VANCOUVER_LEAD_RE = re.compile(rf'^{_VANCOUVER_SURNAME}\s+[A-Z]{{1,4}}(?:,\s*{_VANCOUVER_SURNAME}\s+[A-Z]{{1,4}})*\.\s+(?=[A-Z“"\u201c])')

# --- NLM / Nature / 医学期刊风格 -------------------------------------------
# "Birney, E. et al. Title here. Nature 447, 799–816 (2007)."
# 特征：作者块是 "Surname, I.I." 以逗号分隔、"et al." 收尾、年份在句尾括号里。
# 这与 APA（年份在前）和 Vancouver（"Surname AB" 无逗号）都不同，必须单独识别。
_NLM_INITIALS = r"(?:[A-Z]\.\s*){1,4}"
# 段内既可能是 "Wagner, R. W."（逗号）也可能是 "Cooperman B. S."（无逗号，
# 同一份参考文献里混用两种写法很常见）；只认逗号会让作者块在混用处断掉，
# 后半截被当成标题。
# 姓可能是"Di Giorgio"、"Paulo Lorenzo"、"Nina Papavasiliou" 这种带大写前缀词的复合姓，
# 只认单个词会让作者块在中途断掉，剩下的作者被当成标题开头。
_NLM_SURNAME = r"(?:[A-Z][a-z]+[’'\-]*\s+){0,2}[A-Z\u00c0-\u00d6\u00d8-\u00de][\w’'\-]{1,35}"
_NLM_AUTHOR = rf"{_NLM_SURNAME}(?:,\s*|\s+){_NLM_INITIALS}"
_NLM_LEAD_RE = re.compile(
    rf"^(?P<authors>{_NLM_AUTHOR}(?:(?:,\s*|\s*&\s*|\s+and\s+){_NLM_AUTHOR})*"
    rf"(?:,?\s*et\s+al\.?)?)\s*(?P<rest>.+)$")
# 尾部锚点：<期刊> <卷>(<期>), <页> (<年>)  —— 从右往左锚定，卷号取最后一个数字段。
_NLM_TAIL_RE = re.compile(
    r"^(?P<head>.*\S)\s+(?P<volume>\d{1,5})\s*(?:\(\s*[\w–\-/]+\s*\))?\s*,"
    r"\s*(?:pp?\.\s*)?(?P<pages>[\w–\-]{1,20})\s*\(\s*(?P<year>(?:18|19|20)\d{2})\s*\)\s*\.?$",
    re.I)
# 常见刊名缩写首词：用于确定"标题 / 刊名"的分界（左起第一个命中即为分界）。
_JOURNAL_HEADS = {
    'nature', 'science', 'cell', 'naturegenetics', 'nat', 'proc', 'pnas', 'plos', 'bmc',
    'embo', 'j', 'journal', 'annu', 'ann', 'curr', 'trends', 'mol', 'molec', 'biochem',
    'biophys', 'biochim', 'biotechnol', 'biomed', 'bioessays', 'bioinformatics', 'bmcbiol',
    'cancer', 'circulation', 'development', 'dev', 'eur', 'faseb', 'gene', 'genes', 'genet',
    'genetics', 'genome', 'hum', 'immunol', 'immunity', 'int', 'jama', 'lancet', 'leukemia',
    'med', 'methods', 'microbiol', 'natgenet', 'naturereviews', 'neuro', 'nucleic', 'oncogene',
    'pharmacol', 'physiol', 'plant', 'pnas', 'res', 'rev', 'rna', 'sci', 'struct', 'trends',
    'virol', 'acs', 'angew', 'appl', 'arch', 'biomaterials', 'blood', 'brain', 'br', 'chem',
    'clin', 'crit', 'emboj', 'environ', 'front', 'gut', 'hepatol', 'jbc', 'jci', 'mcb',
    'natbiotechnol', 'natcellbiol', 'natcommun', 'natmed', 'natmethods', 'natstructmolbiol',
    'oncotarget', 'physrevlett', 'pnasnexus', 'poultsci', 'theranostics', 'ya', 'yeast',
}
_JOURNAL_CONNECTORS = {'of', 'and', 'the', 'in', 'for', 'on', 'de', 'la', 'le', 'der', '&', 'usa'}
_JOURNAL_TOKEN_RE = re.compile(r"^[A-Z\u00c0-\u00d6\u00d8-\u00de][A-Za-z\u00c0-\u00ff&'’\-.()]*\.?$")


def normalize_input(text: str) -> str:
    text = html.unescape(text)
    text = text.replace('U+200B', '').replace('‚Äč', '').replace('â€‹', '')
    text = text.replace(r'\/', '/')
    for c in '\u200b\u200c\u200d\u2060\ufeff\u00ad':
        text = text.replace(c, '')
    return unicodedata.normalize('NFKC', text).replace('\r\n', '\n').replace('\r', '\n')


def tidy_doi(doi: str) -> str:
    doi = doi.rstrip('.,;:!?')
    while doi.endswith(')') and doi.count(')') > doi.count('('):
        doi = doi[:-1].rstrip('.,;:!?')
    return doi.lower()


# 注册机构返回的 DOI 含 SICI 的 "<>" 等字符（例：
# 10.1002/1098-1128(200103)21:2<105::aid-med1002>3.0.co;2-u）。
# DOI_RE 是"从正文里找 DOI"用的，故意更严，否则会把标点一起吞进来；
# 校验候选 DOI 走这一条。
DOI_OK_RE = re.compile(r'10\.\d{4,9}/\S{1,255}')


def is_doi(value: str) -> bool:
    """候选 DOI 的形状校验（不做提取，允许 SICI 的特殊字符）。"""
    return bool(DOI_OK_RE.fullmatch(str(value or '').strip()))


def extract_dois(text: str) -> list[str]:
    result, seen = [], set()
    for m in DOI_RE.finditer(normalize_input(text)):
        doi = tidy_doi(m.group())
        if doi.casefold() not in seen:
            result.append(doi)
            seen.add(doi.casefold())
    return result


# arXiv 预印本有官方 DataCite DOI（10.48550/arXiv.<id>），但引文里几乎从不写，
# 只写编号：``arXiv:1409.0473`` / ``CoRR, abs/1409.0473`` / ``arxiv.org/abs/1409.0473``，
# 老论文还有 ``hep-th/9901001`` 这种。能转成 DOI 就能走直查，不必靠模糊检索。
_ARXIV_NEW_ID_RE = re.compile(
    r'(?:arxiv\s*:\s*|arxiv\.org/(?:abs|pdf)/|corr\s*,?\s*abs/|abs/)'
    r'(\d{4}\.\d{4,5})(?:v\d+)?', re.I)
_ARXIV_OLD_ID_RE = re.compile(
    r'\b([a-z][a-z\-]*(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?\b', re.I)
ARXIV_DOI_PREFIX = '10.48550/arXiv.'
# 这些前缀长得像老式 arXiv 分类（hep-th / math.GT），但其实是 URL 路径。
_ARXIV_FALSE_PREFIXES = {'doi', 'dx', 'www', 'http', 'https', 'url', 'link', 'abs', 'pdf'}


def arxiv_doi(text: str) -> list[str]:
    """从引文里找 arXiv 编号并转成官方 DOI；去版本号，按出现顺序去重。

    只认带标记的写法（``arXiv:`` / ``abs/`` / ``arxiv.org/`` / ``CoRR``），
    避免把标题里的 "2020.1234" 之类数字误当编号。
    """
    result: list[str] = []
    seen: set[str] = set()
    normalized = normalize_input(text)
    for pattern in (_ARXIV_NEW_ID_RE, _ARXIV_OLD_ID_RE):
        for m in pattern.finditer(normalized):
            ident = m.group(1).strip()
            if not ident:
                continue
            # 老格式形如 "hep-th/9901001"，但同一形状也能撞上 "doi/1234567"、
            # "www/1234567" 这类路径片段——前缀是常见路径词就直接跳过。
            if ident.split('/', 1)[0].casefold() in _ARXIV_FALSE_PREFIXES:
                continue
            doi = ARXIV_DOI_PREFIX + ident
            if doi.casefold() in seen:
                continue
            seen.add(doi.casefold())
            result.append(doi)
    return result


def with_arxiv_dois(dois, text: str, limit: int = 3) -> list[str]:
    """在已有 ``embedded_dois`` 之后去重追加 arXiv 官方 DOI，总数不超过 ``limit``。

    追加而不是替换：引文里真写了 DOI 的时候，那个 DOI 仍然优先直查。
    """
    merged = list(dois or [])
    seen = {str(doi).casefold() for doi in merged}
    for doi in arxiv_doi(text):
        if len(merged) >= limit:
            break
        if doi.casefold() in seen:
            continue
        seen.add(doi.casefold())
        merged.append(doi)
    return merged[:limit]


TAIL_WINDOW = 2048

def flatten_ref(text: str) -> str:
    """把 PDF 换行归并。明显的断字连字符删除，语义复合词保留。"""
    text = normalize_input(text)
    lines = [line.strip() for line in text.split('\n')
             if line.strip() and not HEADERS.fullmatch(line.strip())]
    # Pieces are appended and joined once at the end, and the join decisions only
    # inspect a bounded tail window: both the str += accumulation and the regex
    # scan over the whole accumulated text are quadratic on large inputs.
    pieces: list[str] = []
    tail = ''
    for line in lines:
        if not pieces:
            pieces.append(line)
            tail = line[-TAIL_WINDOW:]
            continue
        if tail.endswith('-') and re.search(r'https?://\S+$', tail):
            # A URL hyphen is part of the address, not a PDF word-break marker.
            pieces.append(line)
            tail = (tail + line)[-TAIL_WINDOW:]
        elif re.search(r'https?://\S+/$', tail) and re.match(r'^[\w%/?#.-]', line):
            # URLs may wrap at a slash without a hyphen.
            pieces.append(line)
            tail = (tail + line)[-TAIL_WINDOW:]
        elif tail.endswith('-') and re.search(r'[a-z]-$', tail) and re.match(r'^[a-z]', line):
            # PDF 断字：lin-\nguistic, educa-\ntion；保留明显的词缀复合词。
            prefix = re.search(r"([A-Za-z]+)-$", tail).group(1).lower()
            if prefix in {'self', 'non', 'co', 're', 'pre', 'post', 'anti', 'cross',
                          'well', 'long', 'short', 'semi', 'micro', 'multi'}:
                pieces.append(line)
                tail = (tail + line)[-TAIL_WINDOW:]
            else:
                pieces[-1] = pieces[-1][:-1]      # drop the word-break hyphen
                pieces.append(line)
                tail = (tail[:-1] + line)[-TAIL_WINDOW:]
        elif tail.endswith('-'):
            pieces.append(line)
            tail = (tail + line)[-TAIL_WINDOW:]
        else:
            pieces.append(' ' + line)
            tail = (tail + ' ' + line)[-TAIL_WINDOW:]
    return re.sub(r'\s+', ' ', ''.join(pieces)).strip()


@dataclass
class Reference:
    number: str
    raw: str
    title: str
    author: str
    year: int | None
    embedded_dois: list[str]
    # New in 7.2: parsed from the citation tail, used to build better queries.
    journal: str = ''
    volume: str = ''
    pages: str = ''
    # v7.11：文献类型（article / preprint / conference / chapter / book / thesis）。
    # 书与书章走 Crossref 基本查不到，改为只走 Semantic Scholar + DataCite。
    kind: str = ''


# 注意：\u00a9 版权行交给 split_reference_entries 里既有的"邻近年份+页码"启发式处理，
# 这里不要抢先删——那套逻辑正是以它为锚点，抢删会让相邻页眉失去定位。
_FURNITURE_LINE_RE = re.compile(
    r'^(?:Page\s+\d+\s*(?:of|/)\s*\d+|Downloaded\s+from\s+.*|'
    r'All\s+rights\s+reserved.*|'
    r'This\s+article\s+is\s+protected\s+by\s+copyright.*)$', re.I)

# 期刊页眉：一段姓氏 + 刊名 + (年份) + 卷:页。它和一条真文献几乎同形，
# 因此只在"夹在两条编号文献之间、且自己不带编号"时才认定。
_RUNNING_HEAD_RE = re.compile(
    r'^[A-Z][\w’\'\-.]{1,40}(?:(?:\s+(?:et\s+al\.?|and|&)\s+)|,\s*)'
    r'[A-Z][\w’\'\-.]{1,40}'
    r'\s+[A-Z][A-Za-z&.\- ]{2,50}?\s*\(\s*(?:1[89]|20)\d{2}\s*\)\s*\d+\s*[:：]\s*[\w\-–.]+\s*\.?$')


def strip_page_furniture(text: str) -> tuple[str, int]:
    """剔除 PDF 页脚/页眉。返回 (新文本, 剔除行数)。

    只删两类：显式标记（Page 3 of 10、©、Downloaded from…），以及夹在两条编号
    文献之间、自身不带编号的期刊页眉。宁可漏删，不可误删——误删一条真文献的
    代价远大于留一行噪声。
    """
    lines = text.split('\n')
    keep: list[str] = []
    stripped = 0
    for index, line in enumerate(lines):
        current = line.strip()
        if not current:
            keep.append(line)
            continue
        if _FURNITURE_LINE_RE.fullmatch(current):
            stripped += 1
            continue
        if _RUNNING_HEAD_RE.fullmatch(current) and not NUMBERED_LINE_RE.match(current) \
                and _between_numbered_entries(lines, index):
            stripped += 1
            continue
        keep.append(line)
    return '\n'.join(keep), stripped


def _between_numbered_entries(lines: list[str], index: int) -> bool:
    def neighbour(step: int) -> str:
        cursor = index + step
        while 0 <= cursor < len(lines):
            text = lines[cursor].strip()
            if text and not _FURNITURE_LINE_RE.fullmatch(text):
                return text
            cursor += step
        return ''

    previous = neighbour(-1)
    following = neighbour(1)
    if not previous or not following:
        return False
    # 上一条已经结束（正常以句点/分号收尾），下一条是编号文献开头。
    return previous.endswith(('.', '。', ';')) and bool(NUMBERED_LINE_RE.match(following))


# 尾部出处语法：一条泛化的模式，覆盖
#   A  <刊名>. <年>;<卷>(<期>):<页>        Nat Rev Microbiol. 2014;12(7):479–92.
#   C  <刊名> <卷>(<期>):<页>              Pediatr Blood Cancer 72(11):e31982.
#   F2 <刊名>. <卷>:<页>（刊名含点号）      Nat. Rev. Mol. Cell Biol. 7:601–11
#   F3 <刊名> <年>, <卷>:<页>              FEMS Microbiol Rev 2015, 39:379-391.
# 只负责填刊名/卷/页（以及尾部年份），不改标题与作者。
_TAIL_RE = re.compile(
    r'^(?P<head>.+?)[.\s]\s*'
    r'(?P<journal>[A-Z][A-Za-z&.\- ]{2,60}?)\s*[.,;]?\s*'
    r'(?:(?P<year>(?:1[89]|20)\d{2})\s*[;,]?\s*)?'
    r'(?P<volume>\d{1,4})\s*'
    r'(?:\(\s*(?P<issue>[\w\-–]+)\s*\))?\s*'
    r'[,:]\s*(?:pp?\.\s*)?'
    r'(?P<pages>[\w\-–.]+(?:\s+[\w\-–.]+)?)\s*'
    r'(?:\(\s*(?:1[89]|20)\d{2}\s*\))?\s*'
    r'(?:in\s+press\.?)?\s*\.?$', re.I)


_PUBLISHER_WORDS = {'springer', 'elsevier', 'wiley', 'wiley-blackwell', 'blackwell',
                    'routledge', 'palgrave', 'sage', 'academic press', 'crc press',
                    'oxford university press', 'cambridge university press'}


def _split_journal_prefix(journal: str) -> tuple[str, str]:
    """把误吞进刊名的标题尾句切出来。返回 (还给标题的部分, 真正的刊名)。"""
    if '. ' not in journal:
        return '', journal
    left, right = journal.split('. ', 1)
    tokens = [t for t in left.split() if t]
    if not tokens or not right.strip():
        return '', journal

    def abbreviation(token: str) -> bool:
        bare = token.rstrip('.')
        return bool(re.fullmatch(r'[A-Z][A-Za-z]{0,5}', bare))

    if all(abbreviation(t) for t in tokens):
        return '', journal
    return left, right.strip()


def tail_fields(rest: str) -> dict | None:
    """从"标题之后的部分"取刊名/卷/页（含可选年份）与标题候选。"""
    text = re.sub(r'\s+', ' ', rest or '').strip()
    if len(text) < 12:
        return None
    match = _TAIL_RE.match(text)
    if not match:
        return None
    head = match.group('head').strip(' .,;:')
    journal = match.group('journal').strip()
    # 泛化匹配可能把标题最后一句一起吞进刊名。判据：首个 ". " 左侧若是缩写链
    # （Nat. / Proc. / Rev. 这类短的全大写或首字母大写词）就整段保留，否则说明
    # 那是标题的句号（"... Enormous Diversity. mBio"），切开。
    prefix, journal = _split_journal_prefix(journal)
    if prefix:
        head = (head + ' ' + prefix).strip()
    if journal.strip().lower() in _PUBLISHER_WORDS:
        # "…Methods and Protocols. Springer; 2019:307-320" 这类是出版社，不是刊名
        return None
    if len(head) < 6:
        return None

    year = match.group('year')
    pages = re.sub(r'\s+', '', match.group('pages')).rstrip('.')
    return dict(head=head[:320], journal=journal[:120],
                volume=match.group('volume'), pages=pages,
                year=int(year) if year else None, issue=match.group('issue') or '')


# "作者块以冒号结尾"的写法（Current Opinion 一类）：
#   Updegrove TB, Shabalina SA, Storz G: How do base-pairing small RNAs evolve? ...
_COLON_AUTHOR_RE = re.compile(r'^(?P<authors>[A-Z][^:]{4,180}?):\s+(?P<rest>\S.*)$')


def _looks_like_author_list(text: str) -> bool:
    if len(text) > 200 or any(ch in text for ch in '?！。；;'):
        return False
    parts = [part.strip() for part in text.split(',') if part.strip()]
    if not parts:
        return False
    pattern = re.compile(r"^[A-Z][\w’'\-]+(?:\s+(?:(?:[A-Z]\.?){1,4}|et\s+al\.?))?$")
    return all(pattern.fullmatch(part) for part in parts)


def _reference_title(rest: str) -> str:
    """抽取文章主标题，调用前通常已剔除书刊出处。"""
    rest = rest.strip(' \t.,;:[]')
    closers = {'“': '”', '"': '"', '‘': '’', "'": "'"}
    if rest and rest[0] in closers:
        stop = rest.find(closers[rest[0]], 1)
        if stop >= 4:
            after_quote = rest[stop + 1:].lstrip()
            if after_quote.startswith((':', '：', '—', '–')):
                return _reference_title(rest[1:stop] + after_quote)
            return rest[1:stop].strip(' .!?;:')[:320]
    for m in re.finditer(r'\.(?=\s|$)', rest):
        prev = rest[max(0, m.start()-8):m.start()+1]
        if re.search(r'(?i)(?:e\.g\.|i\.e\.|u\.s\.|u\.k\.|et al\.|vs\.|\bno\.|\bpp?\.)$', prev):
            continue
        before = rest[:m.start()]
        if re.search(r'(?:^|\s)[A-Z]\.$', before):
            continue
        if len(before.split()) >= 2:
            return before.strip(' .,:;“”"\'')[:320]
    return rest.strip(' .,:;“”"\'')[:320]


def _looks_like_author_header(prefix: str) -> bool:
    prefix = prefix.strip()
    if not prefix or len(prefix) > 255:
        return False
    check = re.sub(r'(?i)\(\s*eds?\.?\s*\)', ' ', prefix)
    check = re.sub(r'\b[A-Z]\.', 'I', check)
    if re.search(r"\.\s+[“\"'\s]*[A-Z][a-z]{2,}", check):
        return False
    if APA_LEAD_RE.match(prefix):
        return True
    if re.fullmatch(r"[A-Z][A-Za-zÀ-ÿ’'\-]+(?:[\s,]+[A-Z][A-Za-zÀ-ÿ’'\-]+){0,18}\.?", prefix):
        return True
    if re.fullmatch(r"[A-Z][A-Za-zÀ-ÿ’'.,&\s\-]{3,250}", prefix) and len(prefix.split()) >= 2:
        return True
    if re.fullmatch(r"(?:[A-Z][A-Za-z0-9&' .\-]{1,75}|\d+\s+[A-Za-z0-9&' .\-]{2,60})", prefix):
        return True
    # 机构作者包含 of/for/the 等小写词，原版未能提取。
    if re.fullmatch(r"[A-Z][A-Za-z&' /\-]{4,115}", prefix) and len(prefix.split()) <= 12:
        return True
    return False


# 常见期刊引文末尾格式：期刊名, 22(3), 203–224 / Journal 42(3), 474–480
_JOURNAL_TAIL = re.compile(
    r',?\s+\d{1,4}\s*(?:\([0-9A-Za-z–\-/]+\))?\s*,\s*'
    r'(?:pp?\.\s*)?(?:\d{1,7}|[A-Za-z]{1,2}\d{1,5})(?:\s*[-–]\s*\d{1,7})?\s*\.?$', re.I)
_CONNECTORS = {'in','of','on','and','the','a','an','for','to','with','from','&','de','la','part'}


def _looks_like_journal(name: str) -> bool:
    words = re.findall(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ'’\-]*", name.strip())
    if not (1 <= len(words) <= 13):
        return False
    major = [x for x in words if x.casefold() not in _CONNECTORS]
    if not major or not major[0][0].isupper():
        return False
    if re.match(r'^Journal\s+(?:of|for|in)\b', name.strip(), re.I):
        return True
    capitalized = sum(x[0].isupper() for x in major)
    return capitalized / len(major) >= 0.72


def _extract_title_and_type(rest: str) -> tuple[str,str]:
    """优先把题名与期刊/出版社/章节载体拆开；避免整条引文当标题。"""
    body = rest.strip(' ,;')
    body = re.split(r'\s+(?:Available online at:|Retrieved from\s+https?://|accessed on)\s*',body,maxsplit=1,flags=re.I)[0].strip(' ,;')
    # e.g., "What are schools for?, in: H. Daniels ..."
    chapter = re.search(r',\s*in\s*:\s+', body, re.I)
    if chapter:
        return body[:chapter.start()].strip(' .,:;'), 'book-chapter'
    # e.g., "Rethinking expertise (Chicago, IL, The Chicago University Press)."
    publisher = re.search(r'\s*\([^()]{5,200}\)\s*\.?$', body)
    if publisher:
        contents = publisher.group().lower()
        # Don't turn a genuine parenthesized subtitle into a publisher by default.
        if (not re.search(r'\b(?:to appear|in press|forthcoming|unpublished|translated by)\b', contents)
            and (',' in contents or re.search(r'\b(press|routledge|verso|palgrave|wiley|blackwell|polity|continuum|springer|publishers|publishing)\b', contents))):
            title = body[:publisher.start()].rstrip(' .,:;')
            title = re.sub(r'\s*\(translated by [^()]+\)\s*$', '', title, flags=re.I)
            return title, 'book'
    tail = _JOURNAL_TAIL.search(body)
    if tail:
        intro = body[:tail.start()].rstrip(' ,')
        # Find the first comma or full stop preceding a plausible title-cased journal.
        possibilities = []
        for m in re.finditer(r'[,.;]\s+', intro):
            source = intro[m.end():].strip(' ,.;')
            title = intro[:m.start()].strip(' ,.;')
            if title and _looks_like_journal(source):
                possibilities.append((m.start(), title, source))
        if possibilities:
            # Long journal names can themselves contain commas; leftmost valid boundary.
            _, title, _ = possibilities[0]
            return title[:320], 'journal-article'
        # Another common pattern: "... science. Journal of Education, 51(1), ..."
        m = re.search(r'\.\s+(?=[A-Z])', intro)
        if m:
            return intro[:m.start()].strip(' ,.;')[:320], 'journal-article'
        return _reference_title(intro), 'journal-article'
    # A journal citation without pages (not safely classifiable); still stop before obvious source.
    return _reference_title(body), 'unknown'


def infer_reference_kind(raw: str) -> str:
    """Infer expected work type from citation conventions, not Crossref candidate."""
    if _NLM_TAIL_RE.match(' '.join(raw.split())):
        return 'journal-article'
    if re.search(r',\s*in\s*:\s+', raw, re.I):
        return 'book-chapter'
    if _JOURNAL_TAIL.search(raw):
        return 'journal-article'
    tail_paren = re.search(r'\(([^()]{5,200})\)\s*\.?$', raw)
    if tail_paren:
        contents = tail_paren.group(1)
        if (not re.search(r'\b(?:to appear|in press|forthcoming|unpublished|translated by)\b', contents, re.I)
            and (',' in contents or re.search(r'\b(?:press|routledge|polity|continuum|verso)\b', contents, re.I))):
            return 'book'
    if re.search(r'https?://|\bavailable online\b', raw, re.I):
        return 'web'
    return 'unknown'


def _journal_head_ok(token: str) -> bool:
    return token.rstrip('.').replace('.', '').lower() in _JOURNAL_HEADS

def _looks_like_journal_run(tokens: list[str]) -> bool:
    if not tokens or len(tokens) > 8:
        return False
    return all(tok.lower() in _JOURNAL_CONNECTORS or _JOURNAL_TOKEN_RE.match(tok)
               for tok in tokens)

def _split_title_journal(head: str) -> tuple[str, str]:
    """把 "<标题>. <刊名>" 拆开。

    左起第一个"刊名首词命中词表"的句点最可靠：词表能区分
    "... by the ENCODE pilot project. Nature"（分界在 project 之后）
    与 "... methylation by RNAi. Science"（RNAi 不是刊名）。
    """
    for m in re.finditer(r'[.?!]\s+', head):
        title = head[:m.start()].strip(' .,;:')
        journal = head[m.end():].strip(' .,;:')
        if not title:
            continue
        tokens = journal.split()
        if tokens and _journal_head_ok(tokens[0]) and _looks_like_journal_run(tokens):
            return title, journal
    # 词表未命中：从右向左扩展，遇到首个"非缩写且小写"的词即停。
    tokens = head.split()
    i = len(tokens)
    while i > 1:
        tok = tokens[i - 1]
        if tok.lower() in _JOURNAL_CONNECTORS or _JOURNAL_TOKEN_RE.match(tok):
            i -= 1
            continue
        break
    if 0 < i < len(tokens) and len(tokens) - i <= 6:
        return ' '.join(tokens[:i]).rstrip(' .,;:'), ' '.join(tokens[i:]).strip(' .,;:')
    return _reference_title(head), ''


def nlm_fields(body: str) -> dict | None:
    """识别 NLM/Nature 风格（年份在句尾括号、作者块逗号+缩写）。不匹配返回 None。"""
    lead = _NLM_LEAD_RE.match(body)
    if not lead:
        return None
    rest = body[lead.start('rest'):].lstrip(' .;,')
    tail = _NLM_TAIL_RE.match(rest)
    if not tail:
        return None
    title, journal = _split_title_journal(tail.group('head'))
    if not title or len(title) < 6:
        return None
    return dict(authors=lead.group('authors').strip(' ,'),
                title=title[:320], journal=journal[:120],
                volume=tail.group('volume'), pages=tail.group('pages'),
                year=int(tail.group('year')))


_INLINE_PAGE_RE = re.compile(r'\bPage\s+\d+\s*(?:of|/)\s*\d+\b\.?', re.I)
_PAGE_RANGE = r'[\w.\-–—]+(?:\s*[–—-]\s*[\w.\-–—]+)?'
# 行内页眉（Running head）有两种常见形状：
#   Koonin and Makarova BMC Biology (2024) 22:295
#   D.J. Min et al. 391 Experimental & Molecular Medicine (2026) 58:382 – 395
# 共同点是结尾 "刊名 (年) 卷:页"；第二种还多一个裸页码，页码里的破折号两侧可以有空格。
_INLINE_HEAD_RE = re.compile(
    rf'\s+(?:[A-Z][\w’\'\-.]{{0,40}}\s+){{0,3}}(?:(?:et\s+al\.?|and|&)\s+)?'
    rf'(?:\d{{1,4}}\s+)?[A-Z][A-Za-z&.\- ]{{2,50}}\s*\(\s*(?:1[89]|20)\d{{2}}\s*\)\s*'
    rf'\d+\s*[:：]\s*{_PAGE_RANGE}\s*\.?$')


_PMID_RE = re.compile(r'\b(?:PMID|PMCID)\s*[:：]\s*[\w\-]+', re.I)
_DOI_LABEL_RE = re.compile(r'\bDOI\s*[:：]\s*10\.\d{4,9}/\S+', re.I)


def _drop_inline_furniture(body: str) -> str:
    """清理已经和正文粘成一行的页脚/页眉（粘贴或旧导出留下的）。"""
    # PubMed 导出常把 "PMID: 29481436" 跟在条目末尾，它会让尾部语法对不上，
    # 刊名/卷/页整列丢失（双栏语料里 6 条有 2 条）。这些是纯索引号，删掉不影响引文。
    cleaned = _PMID_RE.sub(' ', body)
    cleaned = _DOI_LABEL_RE.sub(' ', cleaned)
    cleaned = _INLINE_PAGE_RE.sub(' ', cleaned)
    while True:
        trimmed = _INLINE_HEAD_RE.sub('', cleaned).strip()
        if trimmed == cleaned.strip():
            break
        cleaned = trimmed
    return re.sub(r'\s+', ' ', cleaned).strip()


# 作者块里的"姓"：允许小写冠词（van der Oost）、多词姓（Perez Rico）、连字符（Al-Shayeb）、
# PDF 去连字符后粘连的（AltaeTran）。必须带缩写，否则 Title Case 的标题会被误认成作者。
_AB_SURNAME = r"(?:(?:[a-z][\w’'\-]*\s+){0,3}[A-Z][\w’'\-]*(?:\s+[A-Z][\w’'\-]*){0,2})"
_AB_INITIALS = r"(?:[A-Z]\.?){1,4}"
_AB_CHUNK = re.compile(rf"^{_AB_SURNAME}\s+{_AB_INITIALS}$")
_AB_ETAL = re.compile(r'^et\s+al\.?$', re.I)


def _is_author_chunk(text: str) -> bool:
    return bool(_AB_CHUNK.match(text.strip()) or _AB_ETAL.match(text.strip()))


def _split_author_block(head: str) -> tuple[str, str] | None:
    """把 "作者块. 标题" 拆成 (作者, 标题)；不像作者块则返回 None。

    针对 `van der Oost J, Westra ER, … , et al. 标题.` 这类 Vancouver 串：
    现有的 VANCOUVER_LEAD_RE 只认单段大写姓氏，_NLM_LEAD_RE 只认逗号+缩写，
    两者都不中，于是作者为空、标题又被清空，整条无法查询。

    每个逗号段都必须"姓 + 缩写"，所以 Title Case 的标题不会被误当作者。
    """
    text = (head or '').strip()
    if len(text) < 20 or len(text) > 400:
        return None
    for match in re.finditer(r'\.\s+', text):
        left, right = text[:match.start()].strip(' ,'), text[match.end():].strip()
        if len(left) > 220 or len(right) < 10 or not right[:1].isupper():
            continue
        parts = [part.strip() for part in left.split(',') if part.strip()]
        if len(parts) < 2:
            continue
        # 允许末段是 et al.
        body_parts = parts[:-1] if _AB_ETAL.match(parts[-1]) else parts
        if len(body_parts) < 2:
            continue
        if not all(_is_author_chunk(part) for part in body_parts):
            continue
        authors = left if _AB_ETAL.match(parts[-1]) else left
        return authors, right
    return None


# --- 「名在前」体例 -------------------------------------------------------
#   A. Bykhovskaya and V. Gorin. Cointegration in large VARs. Annals of Statistics, 50(3): 1593-1617, 2022.
# 数学 / 统计 / 经济学期刊常见：行首是缩写，末尾是「刊名, 卷(期): 页, 年」。
# 原有 APA / Vancouver / NAME_YEAR / NLM 四条路都以姓氏打头，这类整条都识别不了，
# 表现为「67 条只切出 2 条、标题全空」。这里用「作者块文法 + 尾部结构」一次解完。
# 必须有缩写打头（≥1 个）：否则 "White. Available online at: …" 这类纯姓氏行会被误认成新条目
_IF_AUTHOR = r"(?:(?:[A-Z]\.\s*){1,4}[A-Z][a-z\u00c0-\u024f’'\-]{1,})"
_INITIALS_FIRST_AUTHORS_RE = re.compile(
    # 作者块可以在行尾结束（PDF 把标题折到下一行）："A. Bykhovskaya and V. Gorin."
    rf'^(?P<authors>{_IF_AUTHOR}(?:\s*(?:,\s*(?:and\s+)?|and\s+|&\s*){_IF_AUTHOR})*)'
    r'\s*\.(?:\s+|$)')
_IF_TAIL_VOL_RE = re.compile(
    r'^(?P<journal>[A-Z][^,;]{1,80}?),\s*(?P<volume>\d{1,4})'
    r'(?:\((?P<issue>[^)]{1,10})\))?\s*:\s*'
    r'(?P<pages>[A-Za-z0-9]+(?:[-–—][A-Za-z0-9]+)?)'
    r'\s*,\s*(?P<year>(?:1[89]|20)\d{2})[a-z]?\.?$')
# 期刊只给卷期、不给页码：Annals of Statistics, 48(3), 2020.
_IF_TAIL_VOL_ONLY_RE = re.compile(
    r'^(?P<journal>[A-Z][^,;]{1,80}?),\s*(?P<volume>\d{1,4})'
    r'(?:\((?P<issue>[^)]{1,10})\))?\s*,\s*(?P<year>(?:1[89]|20)\d{2})[a-z]?\.?$')
_IF_TAIL_ARXIV_RE = re.compile(
    r'^(?P<journal>(?:arXiv\s+)?preprint[\s:]*arXiv|arXiv\s*preprint|arXiv)\s*:?\s*'
    r'(?P<arxiv>[\d]{4}\.[\d]{4,5})[a-z]?\s*,?\s*'
    r'(?P<year>(?:1[89]|20)\d{2})[a-z]?\.?$', re.I)
_IF_TAIL_YEAR_RE = re.compile(
    r'^(?P<journal>[A-Z][^,;]{1,80}?),\s*'
    r'(?:(?:to\s+appear|in\s+press|forthcoming),?\s*)?'
    r'(?P<year>(?:1[89]|20)\d{2})[a-z]?\.?$')


def initials_first_fields(body: str) -> dict | None:
    """整体解析「名在前」体例；不匹配返回 None（不影响既有分支）。"""
    lead = _INITIALS_FIRST_AUTHORS_RE.match(body)
    if not lead:
        return None
    rest = body[lead.end():].strip()
    if len(rest) < 12:
        return None
    segments = [seg for seg in rest.split('. ') if seg.strip()]
    # 从尾部往前找可整段匹配的出处；至少留一段给标题
    for cut in range(len(segments) - 1, 0, -1):
        tail_text = '. '.join(segments[cut:]).strip()
        m = (_IF_TAIL_VOL_RE.match(tail_text) or _IF_TAIL_VOL_ONLY_RE.match(tail_text)
             or _IF_TAIL_ARXIV_RE.match(tail_text) or _IF_TAIL_YEAR_RE.match(tail_text))
        if not m:
            continue
        title = '. '.join(segments[:cut]).strip(' .,;:')
        if len(title) < 8:
            continue
        journal = m.group('journal').strip(' ,;')
        if m.groupdict().get('arxiv'):          # 预印本：把编号留在刊名里，避免当成卷号
            journal = f'{journal} arXiv:{m.group("arxiv")}'
        # 缩写刊名会被 ". " 切碎（Proc. Natl. Acad. Sci. USA）：把紧邻的缩写段接回来
        if cut - 1 >= 1 and re.fullmatch(r'[A-Z][A-Za-z]{0,5}', segments[cut - 1].strip()):
            journal = f'{segments[cut - 1].strip()}. {journal}'
            title = '. '.join(segments[:cut - 1]).strip(' .,;:') or title
        gd = m.groupdict()
        return dict(title=title[:320], authors=lead.group('authors').strip(' ,'),
                    year=int(m.group('year')), journal=journal[:120],
                    volume=gd.get('volume') or '', issue=gd.get('issue') or '',
                    pages=(gd.get('pages') or '').rstrip('.'))
    return None


# ACS / MDPI 体例：作者用 "Surname, I. I.; Surname, I." 分号分隔，出处写成
# "Journal Year, Volume, Pages."（年份后是逗号，不是分号）。
#   Aryan, P.; Sampath, S.; Sohn, H. An overview of ... Sensors 2018, 18, 1981.
#   Murray, B. E. N. Engl. J. Med. 2000, 342, 710.          ← 无标题
_ACS_ONE_AUTHOR_RE = re.compile(
    r"[A-Z][\w’'\-]+(?:\s+[A-Z][\w’'\-]+)?,\s*(?:[A-Z]\.)(?:\s*[A-Z]\.){0,3}")
_ACS_TAIL_RE = re.compile(
    r"(?P<year>(?:18|19|20)\d{2}),\s*(?P<volume>\d{1,5}),\s*"
    r"(?P<pages>[A-Za-z]?\d{1,7}(?:\s*[-–]\s*[A-Za-z]?\d{1,7})?)\.?\s*$")


def _acs_authors(text: str) -> tuple[str, int] | None:
    """拆 ACS/MDPI 的分号作者块，返回 ``(作者串, 作者块结束位置)``。

    ``Aryan, P.; Sampath, S.; Sohn, H. `` → 三作者；作者块以空格收尾，
    后面才是题名（或直接是刊名，即无标题体例）。
    """
    lead = _ACS_ONE_AUTHOR_RE.match(text)
    if not lead:
        return None
    authors = [lead.group(0).strip()]
    pos = lead.end()
    while text[pos:pos + 1] == ';':
        rest = text[pos + 1:].lstrip()
        nxt = _ACS_ONE_AUTHOR_RE.match(rest)
        if not nxt:
            return None
        authors.append(nxt.group(0).strip())
        pos = pos + 1 + (len(text[pos + 1:]) - len(rest)) + nxt.end()
    if text[pos:pos + 1] != ' ':
        return None
    return '; '.join(authors), pos + 1


def _split_acs_head(head: str) -> tuple[str, str]:
    """把"年份锚点之前"的文本拆成 (题名, 刊名)。

    全由缩写词构成的（``N. Engl. J. Med.``）说明本条是无标题体例，整段都是刊名；
    否则按最后一个 ". " 切开——ACS 的题名总以句号收尾。
    """
    raw = head.strip()
    text = raw.strip(" .,;")
    if not text:
        return '', ''
    tokens = raw.split()
    if tokens and all(tok.endswith('.') and len(tok.strip('.')) <= 6 for tok in tokens):
        return '', raw          # 缩写链保留句点：'N. Engl. J. Med.' 才是正确刊名
    if '. ' in text:
        title, journal = text.rsplit('. ', 1)
        return title.strip(' .,;'), journal.strip(' .,;')
    if _looks_like_journal(text):
        return '', text
    return text, ''


def _rebalance_no_title(authors: str, journal: str) -> tuple[str, str]:
    """无标题体例里，作者末尾的缩写常常其实是刊名首词。

    ``Murray, B. E. N. Engl. J. Med. 2000, 342, 710.`` 会被切成作者
    ``Murray, B. E. N.`` + 刊名 ``Engl. J. Med.``；把那个孤立的 ``N.`` 还给刊名。
    只在"刊名整段都是缩写词"时做，避免把 ``Murray, B. E. Sensors`` 也改坏。
    """
    parts = journal.split()
    if not parts or not all(tok.endswith('.') and len(tok.strip('.')) <= 6 for tok in parts):
        return authors, journal
    tokens = authors.split()
    if len(tokens) < 2 or not re.fullmatch(r'[A-Z]\.', tokens[-1]):
        return authors, journal
    moved = ' '.join(tokens[:-1]).strip()
    if not moved or not moved.endswith('.'):
        return authors, journal
    return moved, tokens[-1] + ' ' + journal


def acs_fields(body: str) -> dict | None:
    """识别 ACS / MDPI 体例；不匹配返回 None（不影响既有分支）。"""
    parsed = _acs_authors(body)
    if not parsed:
        return None
    authors, start = parsed
    tail = _ACS_TAIL_RE.search(body, start)
    if not tail:
        return None
    title, journal = _split_acs_head(body[start:tail.start()])
    if not journal:
        return None
    if not title:
        authors, journal = _rebalance_no_title(authors, journal)
    return dict(authors=authors.strip(' ,'), title=title[:320], journal=journal[:120],
                year=int(tail.group('year')), volume=tail.group('volume') or '',
                pages=(tail.group('pages') or '').rstrip('.'))


_SCI_TAIL_RE = re.compile(
    r"^(?P<head>.+?)\s+(?P<volume>\d{1,5})(?:\s*\(\s*[\w\-/]+\s*\))?,\s*"
    r"(?P<pages>[A-Za-z]?\d{1,7}(?:\s*[-–]\s*[A-Za-z]?\d{1,7})?)\s*"
    r"\(\s*(?P<year>(?:18|19|20)\d{2})\s*\)\s*\.?$")
_SURNAME_FIRST_AUTHOR = re.compile(r"^[A-Z][\w’'\-]+(?:\s+(?:(?:[A-Z]\.?){1,4}|et\s+al\.?))?$")
_INITIALS_FIRST_AUTHOR = re.compile(r"^(?:[A-Z]\.?\s*){1,4}[A-Z][\w’'\-]+$")


def _looks_like_authors_block(text: str) -> bool:
    parts = [part.strip() for part in (text or '').split(',') if part.strip()]
    if not parts or len(parts) > 12:
        return False
    return all(_SURNAME_FIRST_AUTHOR.fullmatch(part) or _INITIALS_FIRST_AUTHOR.fullmatch(part)
               for part in parts)


def science_fields(body: str) -> dict | None:
    """Science / PNAS 体例（作者, 刊名缩写 卷, 页 (年)），可能是无标题条目。

    只有"年份锚点之前整段确实像作者块"才认——带标题的同体例条目会在这里返回
    None，继续交给 NLM 等既有分支，绝不吞掉题名。
    """
    m = _SCI_TAIL_RE.match(body)
    if not m:
        return None
    head = m.group('head').strip().rstrip(',')
    tokens = head.split()
    cut = len(tokens)
    while cut > 1 and tokens[cut - 1].endswith('.') and len(tokens[cut - 1].strip('.')) <= 6:
        cut -= 1
    journal = ' '.join(tokens[cut:]).strip(' ,')
    authors = ' '.join(tokens[:cut]).strip(' ,')
    if not (journal and authors and _looks_like_authors_block(authors)):
        return None
    return dict(authors=authors, title='', journal=journal[:120],
                year=int(m.group('year')), volume=m.group('volume'),
                pages=(m.group('pages') or '').rstrip('.'))


def make_reference(number: str, raw: str) -> Reference:
    clean = flatten_ref(raw)
    # 按"直接改写 raw"的口径：前端"原文"列与审计表都看到清理后的文本。
    clean = _drop_inline_furniture(clean)
    dois = extract_dois(clean)
    if DOI_ONLY_RE.fullmatch(clean.rstrip('.,; ')):
        return Reference(number, clean, '', '', None, dois)
    body = re.sub(r'https?://(?:dx\.)?doi\.org/\S+', ' ', clean, flags=re.I)
    body = DOI_RE.sub(' ', body)
    body = re.sub(r'https?://\S+', ' ', body)
    body = re.sub(r'\s+', ' ', body).strip()
    body = _drop_inline_furniture(body)
    author, year, title = '', None, ''
    journal, volume, pages = '', '', ''
    tail_source = ''
    # ACS / MDPI 体例先行：分号作者 + "Year, Volume, Pages." 的出处。
    # 放在 NLM 之前，是因为 NLM 的尾锚点要求"年份在最后"，对这类体例永远不匹配。
    acs = acs_fields(body)
    if acs:
        return Reference(number, clean, acs['title'], acs['authors'], acs['year'], dois,
                         acs['journal'], acs['volume'], acs['pages'])
    # Science / PNAS 的 "作者, 刊名 卷, 页 (年)"：可能是无标题条目。
    sci = science_fields(body)
    if sci:
        return Reference(number, clean, sci['title'], sci['authors'], sci['year'], dois,
                         sci['journal'], sci['volume'], sci['pages'])
    # NLM/Nature 风格优先：年份在句尾、作者块以 "Surname, I.I." 逗号分隔。
    nlm = nlm_fields(body)
    if nlm:
        return Reference(number, clean, nlm['title'], nlm['authors'], nlm['year'], dois,
                         nlm['journal'], nlm['volume'], nlm['pages'])
    initials = initials_first_fields(body)
    if initials:
        return Reference(number, clean, initials['title'], initials['authors'],
                         initials['year'], dois, initials['journal'],
                         initials['volume'], initials['pages'])
    # Handle "(In press)" distinctly: no bibliographic year is available.
    publication_markers = [(m.start(),m.end(),int(m.group(1))) for m in YEAR_RE.finditer(body)]
    publication_markers += [(m.start(),m.end(),None) for m in re.finditer(r'\(\s*(?:in press|forthcoming)\s*\)',body,re.I)]
    for start,end,yr in sorted(publication_markers):
        prefix = body[:start].strip().rstrip(' (').strip()
        if not _looks_like_author_header(prefix):
            continue
        if yr and VANCOUVER_LEAD_RE.match(body) and VANCOUVER_LEAD_RE.match(body).end() < start:
            continue
        if re.search(r'(?i)\b(retrieved|accessed|visited)\s+(?:on\s+)?$', prefix):
            continue
        author = re.sub(r'\s*\(Eds?\.?\)\.?\s*\(?$', '', prefix, flags=re.I).strip(' ,.;:()')
        year = yr
        rest = body[end:]
        rest = re.sub(r'^([a-z])(?=\s*[)\].])', '', rest, count=1)
        rest = rest.lstrip(' .,:;()[]')
        title,_ = _extract_title_and_type(rest)
        tail_source = rest
        break
    if not title:
        mla = re.match(rf'^({_SURNAME},\s*(?:[A-Z][\w’\'-]+|(?:[A-Z]\.\s*){{1,4}})'
                       r'(?:\s*,?\s*(?:and|&)\s+[A-Z][\w’\'-]+)?\.)\s+(.*)$', body)
        vancouver = VANCOUVER_LEAD_RE.match(body)
        colon = _COLON_AUTHOR_RE.match(body)
        nlm_lead = _NLM_LEAD_RE.match(body)
        if colon and _looks_like_author_list(colon.group('authors')):
            # Current Opinion 一类：作者块以冒号结尾
            author, remaining = colon.group('authors').strip(), colon.group('rest')
        elif mla:
            author, remaining = mla.group(1).strip(' .'), mla.group(2)
        elif vancouver:
            author, remaining = body[:vancouver.end()].strip(' .'), body[vancouver.end():]
        elif nlm_lead and (not author or len(author) > 120):
            # 作者块是 NLM 风格、但尾部没解析出来（DOI 被剥离后页码丢失等）。
            # nlm_fields 会因此返回 None，若不在这里兜住，publication_markers
            # 那条路径会把整句当成作者，标题只剩开头几个词。
            author = nlm_lead.group('authors').strip(' ,')
            # 注意用 end('authors')：整个匹配包含 rest 组，m.end() 会落在句尾。
            remaining = body[nlm_lead.end('authors'):].lstrip(' .;,')
        else:
            remaining = body
        # Vancouver 等写法同样以 "<刊名> <卷>, <页> (<年>)" 收尾：
        # 用同一个尾部锚点取刊名卷页，否则这一条既查不准、也无法做"三项硬证据"校验。
        tail = _NLM_TAIL_RE.match(remaining)
        if tail:
            tail_title, tail_journal = _split_title_journal(tail.group('head'))
            if len(tail_title) >= 6:
                title = tail_title[:320]
                journal, volume, pages = tail_journal[:120], tail.group('volume'), tail.group('pages')
                year = int(tail.group('year'))
        if not title:
            title,_ = _extract_title_and_type(remaining)
        years = [m for m in YEAR_RE.finditer(remaining) if 1800 <= int(m.group(1)) <= 2100]
        # A page number such as "Science 297, 1831 (2002)" must not become the year:
        # a parenthesised year wins, and otherwise the last plausible year does.
        paren = [m for m in years if remaining[:m.start()].rstrip().endswith('(')]
        if not year and paren:
            year = int(paren[-1].group(1))
        elif not year and years:
            year = int(years[-1].group(1))
        tail_source = remaining
        if not author:
            title = ''
    # A/C 两种 "刊名. 年;卷(期):页" / "刊名 卷(期):页" 尾部：
    # 只有在前面的分支没拿到卷页时才兜底，且不改动已识别的标题与作者。
    if not volume and tail_source:
        tail = tail_fields(tail_source)
        if tail:
            journal, volume, pages = tail['journal'], tail['volume'], tail['pages']
            if tail.get('year'):
                year = tail['year']
            # 标题若把刊名也吞了（冒号式作者块的常见后果），用尾部切出的 head 修正
            if tail.get('head') and tail['journal'] and \
                    tail['journal'].lower() in (title or '').lower():
                title = tail['head'][:320]
            # 作者块同样没被前面的分支识别时，尾部会把 "作者. 标题" 整个吞进 head。
            # 在这里补拆：否则 "解析不到作者就清空标题" 会让整条永远发不出查询。
            if not author:
                split = _split_author_block(tail.get('head', ''))
                if split:
                    author, title = split[0], split[1][:320]
    return Reference(number, clean, title, author, year, dois, journal, volume, pages)


def _is_pure_doi(line: str) -> bool:
    return bool(DOI_ONLY_RE.fullmatch(line.strip().rstrip('.,; ')))


_TAIL_LINE_RE = re.compile(
    r'^[A-Z][A-Za-z&.\- ]{2,45}\s+(?:1[89]|20)\d{2}\s*[;,]\s*\d{1,4}\s*(?:\(\s*[\w\-–]+\s*\))?\s*'
    r'[:：]\s*[\w\-–.]+\s*\.?$')


def _start_confidence(lines: list[str], i: int) -> int:
    """高分意味着这一物理行很可能是*一条新的*参考文献开头。"""
    line = lines[i].strip()
    if not line or line.startswith(('https://', 'http://', 'doi:', 'DOI:')):
        return 0
    if re.match(r'(?i)^(?:in|pp\.|vol\.|volume|issue|no\.|retrieved|available|new york|london)\b', line):
        return 0
    # "<刊名> <年>;<卷>(<期>):<页>" 是条目的**尾部**，不是新条目的开头。
    # 不分出来，双栏语料里 "Korean Stat Soc 2013; 42(3): 323-8." 会被当成一条新文献，
    # 标题取成 "42(3): 323-8"（用户截图里那条）。
    if _TAIL_LINE_RE.match(line):
        return 0
    probe = ' '.join(x.strip() for x in lines[i:i+4] if x.strip())[:300]
    # 判断年份时不跨越其他空行，以免把下一条的年份错认成这一条。
    first_blank = next((j for j, s in enumerate(lines[i:i+4]) if j and not s.strip()), None)
    if first_blank is not None:
        probe = ' '.join(x.strip() for x in lines[i:i+first_blank])[:300]
    year = YEAR_RE.search(probe)
    # An author-like publisher continuation (e.g. 'Haven, Yale University Press)')
    # must not borrow the NEXT reference's year as its own start marker.
    near_year = bool(year and year.start() <= 220 and
                     _looks_like_author_header(probe[:year.start()].strip().rstrip(' (')))
    if re.search(r'\(\s*(?:in press|forthcoming)\s*\)', probe, re.I) and \
            _looks_like_author_header(re.split(r'\(\s*(?:in press|forthcoming)\s*\)',probe, maxsplit=1, flags=re.I)[0].strip()):
        near_year = True
    apa = APA_LEAD_RE.match(line)
    vancouver = VANCOUVER_LEAD_RE.match(line)
    name_year = NAME_YEAR_RE.match(probe)
    if apa:
        # APA、Harvard：有年份可高置信分段；MLA 没有邻近年份则权重低一些。
        return 9 if near_year else (7 if re.match(r'^.{4,90}\.\s+[“"\u201c]', line) else 5)
    if name_year:
        return 9
    if vancouver:
        return 8 if near_year else 6
    # 缩写打头的作者块（名在前）：作者块必须以 ". " 或行尾收尾，探针里还要真有年份。
    # 用严格版而不是宽松版，否则 "In H. S. Alim & J. Baugh (Eds.), …" 这种
    # 章节编辑者续行会被当成新条目的开头（会把一条 APA 文献切成两条）。
    if _INITIALS_FIRST_AUTHORS_RE.match(line) and YEAR_RE.search(probe[:260]):
        return 8
    # 机构作者 + 年份，如 ACM. (2017).，不要求个人姓氏。
    if re.match(r'^[A-Z][A-Za-z&/ .-]{1,60}\.?\s*\(\s*(?:18|19|20)\d{2}[a-z]?\s*\)', probe):
        return 8
    return 0


def _stitch_wrapped_author_headers(lines: list[str]) -> list[str]:
    """Join *only* unmistakably fragmented author/year headers from PDF extraction.

    E.g. 'Muller,\nJ.\n&\nGamble,\nJ.\n(forthcoming)'. Ordinary
    continuation lines (including publisher names and journal titles) are untouched.
    """
    surname = re.compile(r"^(?:(?:de|van|von|da|del|la|le)\s+)?[A-ZÀ-ÖØ-Þ][\w’'-]+,\s*$")
    initials = re.compile(r"^(?:[A-Z]\.\s*){1,5}$")
    marker = re.compile(r"^\(\s*(?:(?:18|19|20)\d{2}[a-z]?|forthcoming|in press)\s*\)", re.I)
    result = []
    i = 0
    while i < len(lines):
        start = lines[i].strip()
        if not surname.fullmatch(start) or i + 1 >= len(lines) or not initials.fullmatch(lines[i+1].strip()):
            result.append(lines[i]); i += 1; continue
        bits = [start,lines[i+1].strip()]
        j = i + 2
        while j < len(lines) and len(bits) < 15:
            part = lines[j].strip()
            if marker.match(part):
                result.append(' '.join(bits + [part])); i = j+1; break
            if part in ('&', 'and') and j + 2 < len(lines) and surname.fullmatch(lines[j+1].strip()) and initials.fullmatch(lines[j+2].strip()):
                bits.extend([part,lines[j+1].strip(),lines[j+2].strip()]);j += 3;continue
            break
        else:
            # No complete header encountered.
            pass
        if i == j+1:  # successfully consumed the marker
            continue
        result.append(lines[i]);i += 1
    return result


_SENTENCE_END = ('.', '?', '!', '。', '？', '！')


def _drop_mid_entry_markers(lines: list[str]) -> tuple[list[str], int]:
    """删掉"排在条目中间"的编号标记，返回 (新行, 删除数)。

    双栏 PDF 里 [3] 常常被排到条目第二行（上一行是标题前半句），于是编号比条目
    "晚一行"出现。照编号切会把每条切成两半：前半段没有标题、后半段以句子中段开头
    （实测这批 25 条全部解析失败，标题全空、类型被判成"网页"）。

    只在**系统性偏移**时动手：单独成行的标记里过半数前一行没有句末标点，才认定
    编号整体错位、全部删掉，让分段回落到"作者起始"模式。偶发一条缺句点不触发。
    """
    standalone, misplaced = [], []
    prev_text = ''
    for index, line in enumerate(lines):
        stripped = line.strip()
        match = NUMBERED_LINE_RE.match(line)
        if match and not stripped[match.end():].strip():
            standalone.append(index)
            if prev_text and not prev_text.endswith(_SENTENCE_END):
                misplaced.append(index)
        if stripped:
            prev_text = stripped
    if len(standalone) < 2 or len(misplaced) * 2 < len(standalone):
        return lines, 0
    drop = set(misplaced)
    return [line for i, line in enumerate(lines) if i not in drop], len(drop)


def _trusted_numbered_markers(lines: list[str], style: str):
    """Reject isolated years and pagination masquerading as numbered entries.

    In auto mode, numbering must begin near the bibliography start. A single
    [1] at the beginning is still valid (legacy behavior); a stray (2008)
    deep inside an unnumbered bibliography is not.
    """
    marks = []
    for i, line in enumerate(lines):
        m = NUMBERED_LINE_RE.match(line)
        if m:
            number = int(next(x for x in m.groups() if x is not None))
            if number > 999:  # (2008) is a year, never an item number.
                continue
            marks.append((i,m))
    if style == 'numbered':
        return marks
    if not marks:
        return []
    # No silent loss of a long bibliography before a stray numbered fragment.
    prefix = '\n'.join(lines[:marks[0][0]]).strip()
    if len(prefix) > 150:
        return []
    if len(marks) == 1:
        i,m = marks[0]
        return marks if not prefix and lines[i].lstrip().startswith('[') else []
    numbers = [int(next(x for x in m.groups() if x is not None)) for _,m in marks]
    # Many legitimate lists have gaps, but not reversed/mixed page numbering.
    if not all(b > a for a,b in zip(numbers,numbers[1:])):
        return []
    return marks


def _chunks_by_blank_lines(lines: list[str]) -> list[list[str]]:
    chunks, current = [], []
    for line in lines:
        if not line.strip():
            if current:
                chunks.append(current)
                current = []
        else:
            current.append(line)
    if current:
        chunks.append(current)
    return chunks


def split_reference_entries(text: str, style: str = 'auto') -> tuple[list[tuple[str, str]], list[str], str]:
    """返回 (编号,原始正文) 条目、解析警告、采用的分段策略。完全离线。"""
    text = normalize_input(text)
    text, furniture = strip_page_furniture(text)
    original_lines = [ln for ln in text.splitlines() if not HEADERS.fullmatch(ln.strip())]
    # PDF 双页页眉/页脚必须一起识别；不得按近邻页码删除文献续行。
    # 页码只在紧贴版权行时认定，避免意外丢弃单独成行的引用年份。
    noise = set()
    for i,ln in enumerate(original_lines):
        st = ln.strip()
        if st.startswith('©') and re.search(r'\d{4}',st):
            noise.add(i)
            nearby = range(max(0,i-2),min(len(original_lines),i+2))
            for j in nearby:
                if re.fullmatch(r'\d{1,3}',original_lines[j].strip()):
                    noise.add(j)
                    # Page header: immediately before page number or between page and copyright.
                    # copyright may follow page directly or after a running header.
                    # Never erase a numeric page range such as '97–125.' above the footer.
                    neighbor = j+1 if i-j == 2 else j-1 if i-j == 1 else -1
                    if 0 <= neighbor < len(original_lines):
                        val=original_lines[neighbor].strip()
                        if (val and len(val)<85 and not re.match(r'^\d',val)
                            and not val.endswith(('.',')',':'))
                            and not _start_confidence([val],0)):
                            noise.add(neighbor)
    lines = _stitch_wrapped_author_headers(
        [ln for i,ln in enumerate(original_lines) if i not in noise])
    lines, misplaced = _drop_mid_entry_markers(lines)
    warnings = []
    if misplaced:
        warnings.append(f'编号标记排在条目中间（双栏排版），已忽略 {misplaced} 个标记并按作者起始分段')
    if furniture:
        warnings.append(f'已剔除 {furniture} 行页脚/页眉（页码、版权行或期刊页眉）')
    if not any(line.strip() for line in lines):
        return [], warnings, 'empty'
    populated = [ln.strip() for ln in lines if ln.strip()]
    if style in ('auto', 'line') and populated and all(_is_pure_doi(x) for x in populated):
        return [(str(i), x) for i, x in enumerate(populated, 1)], warnings, 'doi-lines'

    if style in ('auto', 'numbered'):
        marks = _trusted_numbered_markers(lines, style)
        if marks:
            entries = []
            for j, (idx, match) in enumerate(marks):
                number = next(g for g in match.groups() if g is not None)
                end = marks[j+1][0] if j+1 < len(marks) else len(lines)
                chunk = [lines[idx][match.end():]] + lines[idx+1:end]
                if any(x.strip() for x in chunk):
                    entries.append((number, '\n'.join(chunk)))
            prefix = '\n'.join(lines[:marks[0][0]]).strip()
            if prefix:
                warnings.append(f'编号 [1] 前存在未分配文本 ({len(prefix)} 字符)，请检查是否遗漏条目。')
            numbers = [int(num) for num, _ in entries]
            if any(b != a + 1 for a, b in zip(numbers, numbers[1:])):
                warnings.append('编号不连续（可能是原始编号跳跃、漏项或排版异常），请检查分段。')
            return entries, warnings, 'numbered'
        if style == 'numbered':
            warnings.append('指定了编号模式，但没有发现可信的编号标记。')

    if style == 'line':
        return [(str(i), x) for i, x in enumerate(populated, 1)], warnings, 'line'

    if style == 'paragraph':
        chunks = _chunks_by_blank_lines(lines)
        if len(chunks) <= 1:
            warnings.append('输入中没有多段空行，段落模式无法可靠区分多条文献。')
        return [(str(i), '\n'.join(c)) for i, c in enumerate(chunks, 1)], warnings, 'paragraph'

    starts = []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        confidence = _start_confidence(lines, i)
        if confidence == 0:
            continue
        # 作者名单可能跨行，不能把第二位作者错当成新条目。
        previous = next((lines[j].strip() for j in range(i-1, -1, -1) if lines[j].strip()), '')
        blank_before = i == 0 or (i > 0 and not lines[i-1].strip())
        if not blank_before and re.search(r'(?:[,;&]|\b(?:and|et))\s*$', previous, re.I):
            continue
        if confidence >= 8 or (confidence >= 6 and (blank_before or len(starts) >= 1)):
            starts.append(i)

    # 如果用户每条引文之间留了空行，允许以段落为准识别 MLA 等非作者-年份体例。
    chunks = _chunks_by_blank_lines(lines)
    if len(chunks) >= 2 and len(starts) < 2:
        if all(len(' '.join(c).strip()) >= 12 for c in chunks):
            warnings.append('未找到足够多的明确作者-年份起点；按空行分段，建议使用 --parse-only 核对。')
            return [(str(i), '\n'.join(c)) for i, c in enumerate(chunks, 1)], warnings, 'paragraph-fallback'

    if len(starts) >= 2:
        entries = []
        for j, a in enumerate(starts):
            b = starts[j+1] if j+1 < len(starts) else len(lines)
            entries.append((str(j+1), '\n'.join(lines[a:b])))
        if any(line.strip() for line in lines[:starts[0]]):
            prefix = '\n'.join(lines[:starts[0]]).strip()
            # 前缀既可能是排版噪声，也可能是未识别的第一篇：绝不静默丢弃。
            entries[0] = (entries[0][0], prefix + '\n' + entries[0][1])
            warnings.append('首个已识别的作者起点之前存在文本，已并入第一条；请检查是否需要单独切分。')
        return entries, warnings, 'author-start'

    if len(chunks) >= 2:
        warnings.append('作者起点不足，已按空行切分；请检查每个段落是否就是一篇文献。')
        return [(str(i), '\n'.join(c)) for i, c in enumerate(chunks, 1)], warnings, 'paragraph-fallback'

    if len(starts) == 1 and starts[0] > 0:
        warnings.append('首个参考文献起点前有无法归类的文字，已合并至同一条。')
    if len(populated) >= 2:
        warnings.append('无法可靠识别多条文献的边界，目前只得到一条；请用 --parse-only 检查，或按每条插入空行。')
    return [('1', '\n'.join(lines))], warnings, 'single-fallback'


def parse_references(text: str, style: str = 'auto') -> list[Reference]:
    entries, _, _ = split_reference_entries(text, style)
    return [make_reference(num, raw) for num, raw in entries]


def inspect_parsing(text: str, args) -> None:
    entries, warnings, strategy = split_reference_entries(text, args.reference_style)
    refs = [make_reference(num, raw) for num, raw in entries]
    if getattr(args, 'limit', 0):
        refs = refs[:args.limit]
    print(f'\n识别到 {len(refs)} 条参考文献 | 分段方式：{strategy} | 纯离线，不联网\n')
    for ref in refs:
        print(f'[{ref.number}] 年份: {ref.year or "?"} | 类型: {infer_reference_kind(ref.raw)} | 作者: {ref.author[:90] or "?"}')
        print(f'    标题: {ref.title[:180] or "?"}')
        print(f'    原文: {ref.raw[:240]}')
        if not ref.title and not ref.embedded_dois:
            print('    [注意] 无法提取可靠标题；此条不会自动确认 DOI。')
    for w in warnings:
        print('\n[分段提示] ' + w)
    if args.out_prefix:
        path = Path(args.out_prefix).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        audit = path.parent / (path.name + '_parsed.csv')
        with audit.open('w', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=['number', 'raw', 'author', 'year', 'title',
                                                   'journal', 'volume', 'pages',
                                                   'reference_type', 'embedded_dois'])
            writer.writeheader()
            for ref in refs:
                writer.writerow(dict(number=ref.number, raw=ref.raw, author=ref.author,
                                     year=ref.year or '', title=ref.title,
                                     journal=ref.journal, volume=ref.volume, pages=ref.pages,
                                     reference_type=infer_reference_kind(ref.raw),
                                     embedded_dois='; '.join(ref.embedded_dois)))
        print(f'\n已保存可人工检查的分段表：{audit}')


_GREEK_NAMES = {
    'α': 'alpha', 'β': 'beta', 'γ': 'gamma', 'δ': 'delta', 'ε': 'epsilon',
    'ζ': 'zeta', 'η': 'eta', 'θ': 'theta', 'ι': 'iota', 'κ': 'kappa',
    'λ': 'lambda', 'μ': 'mu', 'ν': 'nu', 'ξ': 'xi', 'ο': 'omicron',
    'π': 'pi', 'ρ': 'rho', 'σ': 'sigma', 'ς': 'sigma', 'τ': 'tau',
    'υ': 'upsilon', 'φ': 'phi', 'χ': 'chi', 'ψ': 'psi', 'ω': 'omega',
}
# 破折号/软连字符/私有区字符（ACS 的 PUA 连字符）统一当分隔符。
_DASH_VARIANTS = re.compile(r'[\u2010-\u2015\u2212\u00ad\ue000-\uf8ff]+')


def norm(s: str) -> str:
    """归一化到「可比较的拉丁小写词串」。

    V3.0 补三处实测漏配：希腊字母（α→alpha）、变音符号（NFKD 去组合音标）、
    破折号与私有区字符（否则 ``Chemistry\\ue0d5Modeling`` 与 ``Chemistry-Modeling``
    永远比不上）。
    """
    text = unicodedata.normalize('NFKD', str(s or '')).casefold()
    text = _DASH_VARIANTS.sub(' ', text)
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    text = ''.join(_GREEK_NAMES.get(ch, ch) for ch in text)
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9]+', ' ', text)).strip()


def title_similarity(a: str, b: str) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    char = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
    at, bt = set(a.split()), set(b.split())
    token = 2 * len(at & bt) / (len(at) + len(bt))
    return 0.55 * char + 0.45 * token


def _initials_only(token: str) -> bool:
    """判断一个词是否是姓名缩写："E."、"EV"、"E.V."、"J-P." 是，"Dolja" 不是。"""
    core_text = token.strip().strip(',;').rstrip('.')
    if not core_text:
        return False
    squeezed = core_text.replace('.', '').replace('-', '')
    if not (1 <= len(squeezed) <= 4 and squeezed.isalpha() and squeezed.isupper()):
        return False
    # 全大写的姓氏会伪装成缩写：Elsevier / Cambridge 的老记录把 family 存成
    # "BASS"、"CHEN"，去掉它 surname_tokens 只剩名字，作者比对必然失败。
    # 因此 3–4 个字母且含元音的，按名字处理。
    if len(squeezed) >= 3 and any(ch in 'AEIOUY' for ch in squeezed):
        return False
    return True


def surname_tokens(text: str) -> tuple[str, ...]:
    """第一作者姓氏的词元，各种写法给出同一结果。

    "Camara-Wilpert, S." / "Camara-Wilpert S"  → ('camara', 'wilpert')
    "Sarah Camara-Wilpert"                     → ('sarah', 'camara', 'wilpert')
    "Koonin EV, Dolja VV"                      → ('koonin',)      只取第一位作者
    "van der Oost J, Westra ER"                → ('van', 'der', 'oost')

    v7.4.1 修正：上一版把 "Koonin EV, Dolja VV" 当成一个名字，词元里混进了第二位
    作者的姓，导致 28 个本该确认的候选被判"作者不一致"。
    """
    if not text:
        return ()
    part = re.split(r'\s+and\s+|\s*&\s*|;', str(text), maxsplit=1, flags=re.I)[0].strip()
    # 形式一：Surname, I.I. —— 逗号紧跟首词，后面是缩写
    lead = re.match(r"^([^,]{1,80}),\s*(?:[A-Z]\.\s*){1,4}", part)
    if lead:
        surname = lead.group(1)
    else:
        # 形式二：Surname II, Surname II, ... —— 逗号是作者分隔符，只取第一段
        surname = part
        for chunk in part.split(','):
            words = chunk.split()
            while len(words) > 1 and _initials_only(words[-1]):
                words.pop()
            if words:
                surname = ' '.join(words)
                break
    return tuple(tok for tok in norm(surname).split() if len(tok) > 1)


def author_matches(ref_author: str, candidate_authors: list[str]) -> bool | None:
    ref = surname_tokens(ref_author)
    if not ref or not candidate_authors:
        return None
    first = candidate_authors[0]
    # 有些论文的第一"作者"是机构（Crossref 里写作 "GTEx Consortium"），
    # 人类作者排在它后面。只比对第一位会把这类论文判成"作者不一致"——
    # 例：Nature 550, 249 (2017) 是 GTEx Consortium 与 Tan MH 等共同署名。
    if corporate_authors([first]):
        for alt in candidate_authors[1:11]:
            if _match_surnames(ref, surname_tokens(alt)):
                return True
    return _match_surnames(ref, surname_tokens(first))


def _match_surnames(ref: tuple, cand: tuple) -> bool | None:
    if not cand:
        return None
    if ref == cand:
        return True
    if len(ref) >= 2 and len(cand) >= 2:
        # 复合姓：允许一侧多出名字前缀（Sarah Camara-Wilpert / Xiao Li），末尾必须对齐。
        short, longer = (ref, cand) if len(ref) <= len(cand) else (cand, ref)
        if longer[-len(short):] == short:
            return True
    elif ref[-1] == cand[-1]:
        # 至少一侧是单字姓：只比较末词，避免 "Li, X." 误配 "Li Wei"。
        return True
    return _joined_suffix_match(ref, cand)


def _joined_suffix_match(ref: tuple, cand: tuple) -> bool:
    """连字符被 PDF 换行吞掉时的兜底：AltaeTran ↔ Altae-Tran。

    PDF 在行末断词会把 "Altae-Tran" 变成 "AltaeTran"，词元从
    ('altae','tran') 缩成 ('altaetran',)，逐词比较必然不等。
    这里比较"从某个词开始拼到最后"的整串，要求**完全相等**而不是尾部包含——
    所以 Anderson 与 Sanderson 不会被误配。单字姓（'li'）不参与，长度下限 6。
    """
    if not ref or not cand:
        return False
    ref_joins = {''.join(ref[index:]) for index in range(len(ref))}
    cand_joins = {''.join(cand[index:]) for index in range(len(cand))}
    return any(len(joined) >= 6 for joined in ref_joins & cand_joins)


def first_surname(authors: str) -> str:
    if not authors:
        return ''
    first = re.split(r'\s+and\s+|\s*&\s*|;', authors, maxsplit=1, flags=re.I)[0]
    # APA 写法: Surname, F. M.；标准姓名: First M. Surname
    if ',' in first:
        pieces = first.split(',')
        if len(pieces[0].split()) <= 3:
            first = pieces[0]
    else:
        first = first.split(',')[0]
    # Vancouver: “Smith AB, Jones CD”中的 AB 是姓名缩写，不是姓氏。
    vancouver = re.fullmatch(r"([A-Za-zÀ-ÿ][A-Za-zÀ-ÿ’'-]+)\s+([A-Z]{1,4})", first.strip())
    if vancouver:
        return norm(vancouver.group(1))
    words = norm(first).split()
    return words[-1] if words else ''




_CROSSREF_SELECT = ('DOI,title,author,published,published-print,published-online,'
                    'issued,type,container-title,short-container-title,publisher,'
                    'volume,issue,page')
_CROSSREF_TYPE_FILTER = {'journal-article': 'journal-article',
                         'book-chapter': 'book-chapter',
                         'book': 'book'}
_LUCENE_BAD = re.compile(r'["\\:()\[\]{}^~*?]')

def _lucene_escape(text: str) -> str:
    return re.sub(r'\s+', ' ', _LUCENE_BAD.sub(' ', text or '')).strip()

def _openalex_escape(text: str) -> str:
    return re.sub(r'\s+', ' ', re.sub(r'[,:"()]', ' ', text or '')).strip()


# Crossref 的刊名/标题里既有 HTML 实体也有排版用的不换行空格：`Journal of&nbsp;Ecology`、
# `Simurv\xa04.1`。`html.unescape` 只把 `&nbsp;` 换成 U+00A0，仍是"非 ASCII 空格"，
# 直接进刊名键会让包含/缩写判定看到两个不同的字符串，进标题则会污染 _words()。
_INVISIBLE_SPACES = {0x00a0: " ", 0x2007: " ", 0x2009: " ", 0x202f: " ", 0x200b: ""}


def _clean_text(value) -> str:
    """去标签 + HTML 反转义 + 不可断空格归一 + 折叠空白。"""
    text = html.unescape(re.sub(r'<[^>]*>', ' ', str(value or '')))
    return re.sub(r'\s+', ' ', text.translate(_INVISIBLE_SPACES)).strip()


def _clean_venue(value) -> str:
    return _clean_text(value)


def crossref_to_candidate(item: dict) -> dict:
    years = []
    for field in ('published', 'published-print', 'published-online', 'issued'):
        parts = (item.get(field) or {}).get('date-parts') or []
        if parts and parts[0] and isinstance(parts[0][0], int):
            years.append(parts[0][0])
    authors = [(x.get('name') or f"{x.get('given', '')} {x.get('family', '')}").strip() for x in item.get('author', [])]
    title = (item.get('title') or [''])[0]
    short = item.get('short-container-title') or []
    if isinstance(short, str):
        short = [short]
    # V2.6.1：Crossref 的刊名里带 HTML 实体（`Journal of&nbsp;Ecology`、
    # `Geophysical Research Letters &amp; ...`）。不反转义的话，norm() 之后
    # 会残留 `&amp;` 之类的噪声词，journal_matches 的包含/缩写判定直接失效。
    venue = _clean_venue((item.get('container-title') or [''])[0])
    short_venue = _clean_venue(short[0] if short else '')
    return dict(doi=tidy_doi(item.get('DOI', '')),
                title=_clean_text(title),
                year=years[0] if years else None, years=sorted(set(years)),
                authors=authors, source='Crossref', kind=item.get('type', ''),
                venue=venue,
                short_venue=short_venue,
                publisher=item.get('publisher', ''),
                volume=item.get('volume',''), issue=item.get('issue',''), page=item.get('page',''))


def europepmc_to_candidate(item: dict) -> dict:
    year = item.get('pubYear')
    try:
        year = int(str(year)[:4]) if year not in (None, '') else None
    except (TypeError, ValueError):
        year = None
    authors = [a.strip() for a in (item.get('authorString') or '').split(',') if a.strip()]
    title = _clean_text(item.get('title')).rstrip('.')
    return dict(doi=tidy_doi(item.get('doi') or ''), title=title,
                year=year, years=[year] if year else [], authors=authors,
                source='Europe PMC', kind='journal-article',
                venue=item.get('journalTitle') or '',
                short_venue=item.get('journalTitle') or '',
                publisher=item.get('publisher') or '',
                volume=item.get('journalVolume') or '', issue=item.get('issue') or '',
                page=item.get('pageInfo') or '')


def openalex_to_candidate(item: dict) -> dict:
    raw_doi = str(item.get('doi') or '')
    for prefix in ('https://doi.org/', 'http://doi.org/', 'https://dx.doi.org/'):
        if raw_doi.lower().startswith(prefix):
            raw_doi = raw_doi[len(prefix):]
            break
    year = item.get('publication_year')
    authors = [((a.get('author') or {}).get('display_name') or '').strip()
               for a in (item.get('authorships') or []) if isinstance(a, dict)]
    venue = ((item.get('primary_location') or {}).get('source') or {}).get('display_name') or ''
    # V2.6.1：OpenAlex 的卷/期/页在结构化字段 `biblio` 里（不是顶层），
    # 不取出来的话无标题书目定位的 volume_page_match 永远返回 False。
    biblio = item.get('biblio') if isinstance(item.get('biblio'), dict) else {}
    volume = str(biblio.get('volume') or '').strip()
    issue = str(biblio.get('issue') or '').strip()
    first_page = str(biblio.get('first_page') or '').strip()
    last_page = str(biblio.get('last_page') or '').strip()
    if first_page and last_page and first_page != last_page:
        page = f'{first_page}-{last_page}'
    else:
        page = first_page or last_page
    return dict(doi=tidy_doi(raw_doi),
                title=_clean_text(item.get('title')).rstrip('.'),
                year=year, years=[year] if isinstance(year, int) else [],
                authors=[a for a in authors if a], source='OpenAlex',
                kind=item.get('type') or '', venue=venue, publisher='',
                volume=volume, issue=issue, page=page)


def semantic_scholar_to_candidate(item: dict) -> dict:
    """Semantic Scholar Graph API 的一条 paper → 统一候选结构。

    它的 DOI 藏在 externalIds 里；没有 DOI 的记录直接给空串，后续 assess 会过滤掉。
    """
    ext = item.get('externalIds') or {}
    year = item.get('year')
    authors = [(a.get('name') or '').strip()
               for a in (item.get('authors') or []) if isinstance(a, dict)]
    return dict(doi=tidy_doi(ext.get('DOI') or ''),
                title=_clean_text(item.get('title')).rstrip('.'),
                year=year, years=[year] if isinstance(year, int) else [],
                authors=[a for a in authors if a], source='Semantic Scholar',
                kind=','.join(item.get('publicationTypes') or []), venue=item.get('venue') or '',
                publisher='', volume='', issue='', page='')


def datacite_to_candidate(item: dict) -> dict:
    a = item.get('attributes', {})
    titles = a.get('titles') or []
    authors = [(x.get('name') or f"{x.get('givenName', '')} {x.get('familyName', '')}").strip()
               for x in a.get('creators', [])]
    year = a.get('publicationYear')
    return dict(doi=tidy_doi(a.get('doi') or item.get('id', '')),
                title=(titles[0].get('title', '') if titles else ''),
                year=year, years=[year] if year else [], authors=authors,
                source='DataCite', kind=(a.get('types') or {}).get('resourceTypeGeneral', ''),
                venue='', publisher=a.get('publisher', ''), volume='', issue='', page='')


_CORPORATE_AUTHOR_RE = re.compile(
    r'\b(?:consortium|collaboration|collaborative|group|team|network|initiative|'
    r'project|committee|society|organisation|organization|foundation|institute)\b', re.I)

def corporate_authors(authors: list[str]) -> bool:
    """作者列表是否只有机构名（如 "The ENCODE Project Consortium"）。"""
    names = [a for a in (authors or []) if isinstance(a, str) and a.strip()]
    if not names:
        return False
    return all(_CORPORATE_AUTHOR_RE.search(a) for a in names[:3])


def first_page(value: str) -> str:
    return re.split(r'[–\-]', str(value or '').strip())[0].strip()


# 期刊名缩写比对时忽略的虚词：它们在全称里出现、在缩写里被吃掉是常态。
_JOURNAL_STOPWORDS = {'of', 'the', 'and', 'in', 'for', 'on', 'a', 'an', 'de', 'la',
                      'le', 'der', 'du', '&'}


def _journal_tokens(text: str) -> list[str]:
    return [tok for tok in re.split(r"[^0-9A-Za-zÀ-ÿ]+", norm(text))
            if tok and tok.casefold() not in _JOURNAL_STOPWORDS]


def _acronym(tokens: list[str]) -> str:
    return ''.join(tok[0] for tok in tokens).upper()


def journal_matches(ref_journal: str, candidate: dict) -> bool:
    """引文刊名 ↔ 候选刊名（含缩写）：精确 / 包含 / 高相似 / 缩写词首匹配。

    缩写匹配用"实词首字母串"判定：``Nat. Geosci.`` → ``NG``，
    ``Nature Geoscience`` → ``NG``；``Proc. Natl. Acad. Sci. U.S.A.`` → ``PNASUSA``
    以 ``PNAS`` 开头，也算命中。这是期刊缩写最常见的成形规则，比编辑距离稳。
    """
    left = norm(ref_journal)
    if not left:
        return False
    for key in ('venue', 'short_venue'):
        right = norm(candidate.get(key) or '')
        if not right:
            continue
        if left == right or left in right or right in left:
            return True
        if title_similarity(left, right) >= 0.85:
            return True
        a, b = _journal_tokens(left), _journal_tokens(right)
        if not a or not b:
            continue
        acr_a, acr_b = _acronym(a), _acronym(b)
        if len(acr_a) >= 2 and len(acr_b) >= 2 and (
                acr_a.startswith(acr_b) or acr_b.startswith(acr_a)):
            return True
        if len(a) == 1 and len(b) == 1:
            short, full = (a[0].casefold(), b[0].casefold())
            if short == full:
                return True
            if len(short) >= 4 and (full.startswith(short) or short.startswith(full)):
                return True
    return False


def has_bib_locator(ref: Reference) -> bool:
    """是否具备"无标题也能查"的书目坐标：作者 + 刊名 + 年 + 卷 + 起止页。"""
    return bool(ref.author and ref.journal and ref.year and ref.volume and ref.pages)


def _kind_matches(expected: str, kind: str) -> bool:
    """文献类型是否相符（assess 与书目定位共用同一口径）。"""
    kind = norm(kind).replace(' ', '-')
    if expected == 'book':
        return kind in {'book', 'monograph', 'edited-book', 'reference-book', 'book-series'}
    if expected == 'book-chapter':
        return kind in {'book-chapter', 'book-part', 'reference-entry'}
    if expected == 'journal-article':
        return kind in {'journal-article', 'article', 'journalarticle'}
    return kind not in {'dataset', 'software', 'image', 'sound', 'audiovisual',
                        'physicalobject', 'interactiveresource', 'workflow'}


def _assess_no_title(ref: Reference, candidate: dict) -> dict:
    """无标题条目的评估：只能靠书目坐标，四项硬证据缺一不可。

    与有标题路径完全隔离——标题相似度在这里恒为 0，永远不会"凭相似度"确认。
    """
    aok = author_matches(ref.author, candidate.get('authors', []))
    corporate = corporate_authors(candidate.get('authors') or [])
    if corporate and aok is False:
        aok = None
    years = []
    for yr in (candidate.get('years') or [candidate.get('year')]):
        try:
            years.append(int(yr))
        except (TypeError, ValueError):
            continue
    year_gap = min((abs(ref.year - yr) for yr in years), default=None) if ref.year else None
    year_val = 1 if year_gap == 0 else (0.5 if year_gap == 1 else 0)
    author_val = 1 if aok is True else (0 if aok is False else 0.2)
    expected = infer_reference_kind(ref.raw)
    type_ok = _kind_matches(expected, candidate.get('kind', ''))
    volume_ok = volume_page_match(ref, candidate)
    journal_ok = journal_matches(ref.journal, candidate)
    score = round(100 * (0.0 + 0.12 * author_val + 0.10 * year_val), 1)
    confirmed = bool(is_doi(candidate.get('doi', '')) and aok is True
                     and year_gap is not None and year_gap <= 1
                     and volume_ok and journal_ok and type_ok)
    if candidate.get('verified') is False:
        confirmed = False
    return {**candidate, 'score': score, 'title_score': 0.0, 'author_ok': aok,
            'year_gap': year_gap, 'type_ok': type_ok, 'expected_type': expected,
            'confirmed': confirmed, 'corporate_authors': corporate,
            'publication_ok': journal_ok, 'volume_page_ok': volume_ok,
            'journal_ok': journal_ok,
            'match_note': '书目坐标（作者、期刊、卷页、年份）四项硬匹配' if confirmed else ''}

def volume_page_match(ref: Reference, candidate: dict) -> bool:
    """卷号 + 起始页一致：对期刊论文来说等价于唯一键，比刊名缩写更可靠。"""
    volume = str(candidate.get('volume') or '').strip()
    page = str(candidate.get('page') or '').strip()
    if not (ref.volume and ref.pages and volume and page):
        return False
    if norm(ref.volume) != norm(volume):
        return False
    return norm(first_page(ref.pages)) == norm(first_page(page))


def publication_match(ref: Reference, candidate: dict) -> bool:
    """Independent publisher / journal evidence for unusually short titles.

    Short title alone is unsafe (e.g., a book review with the same title). Only
    enable auto-confirmation when work type, author, year and publication source
    independently agree as well.
    """
    source = ''
    expected = infer_reference_kind(ref.raw)
    if expected == 'journal-article':
        if volume_page_match(ref, candidate):
            return True
        journal = str(candidate.get('venue') or '').strip()
        if ref.journal and journal:
            a, b = norm(ref.journal), norm(journal)
            if a and b and (a == b or a in b or b in a or title_similarity(a, b) >= 0.85):
                return True
        # Journal name generally follows the title and precedes volume / issue.
        # Journal name generally follows the title and precedes volume / issue.
        tail = _JOURNAL_TAIL.search(ref.raw)
        if tail:
            prefix = ref.raw[:tail.start()]
            journal = str(candidate.get('venue') or '').strip()
            if journal and norm(journal) and norm(journal) in norm(prefix):
                return True
        return False
    if expected == 'book':
        publisher = str(candidate.get('publisher') or '')
        if not publisher:
            return False
        # The last segment in a parenthesized publisher statement excludes city.
        m = re.search(r'\(([^()]+)\)\s*\.?$', ref.raw)
        if not m:
            return False
        imprint = m.group(1).rsplit(',', 1)[-1].strip()
        a, b = norm(imprint), norm(publisher)
        if not a or not b:
            return False
        # Minor differences in punctuation and 'University' vs 'Univ'.
        a = re.sub(r'\buniv\b', 'university', a)
        b = re.sub(r'\buniv\b', 'university', b)
        return a in b or b in a or title_similarity(a, b) >= 0.85
    return False


def _norm_with_map(text: str) -> tuple[str, list[int]]:
    """:func:`norm` 的逐字符版本，附带「输出字符 → 原文下标」映射。

    用来把"规范化后的题名"在"规范化后的原文"里定位，再把位置映射回原串切前缀。
    """
    raw = str(text or '')
    out: list[str] = []
    index: list[int] = []
    pending_space = False
    for position, char in enumerate(raw):
        piece = norm(char)
        if not piece:
            pending_space = bool(out)
            continue
        if pending_space:
            out.append(' ')
            index.append(max(0, position - 1))
            pending_space = False
        for chunk in piece:
            out.append(chunk)
            index.append(position)
    return ''.join(out), index


def author_prefix(ref: Reference) -> str:
    """``ref.raw`` 里位于题名之前的作者前缀段（GROBID/切分器截断时唯一的作者证据）。

    先按规范化文本找题名起点；找不到（OCR 把题名改了字）就退回"前 140 字符里
    第一个年份或第一个句号之前"的部分。
    """
    raw = str(getattr(ref, 'raw', '') or '')
    if not raw:
        return ''
    needle = norm(getattr(ref, 'title', '') or '')
    if needle:
        haystack, mapping = _norm_with_map(raw)
        position = haystack.find(needle)
        if 0 < position < len(mapping):
            return raw[:mapping[position]]
    head = raw[:140]
    stop = head.find('.')
    if stop < 0:
        stop = len(head)
    year = re.search(r'\b(?:19|20)\d{2}\b', head)
    if year and year.start() < stop:
        stop = year.start()
    return head[:stop]


def _first_family_token(name) -> str:
    """候选第一位作者的「姓」：``"Charles R Hargraves"`` / ``"Hargraves CR"`` 都给 hargraves。"""
    text = str(name or '').strip()
    if not text:
        return ''
    if ',' in text:
        text = text.split(',', 1)[0]
    words = [word for word in re.split(r'\s+', text) if word]
    while len(words) > 1 and _initials_only(words[-1]):
        words.pop()
    tokens = [token for token in norm(' '.join(words)).split() if len(token) > 1]
    return tokens[-1] if tokens else ''


def prefix_author_evidence(ref: Reference, candidate: dict) -> bool:
    """原文作者前缀里出现候选第一作者姓氏 → 作者证据成立（零误报口径）。

    只在 ``author_matches`` 返回 False/None 时启用。姓氏须 >= 3 个字符并以
    **完整词边界**出现在前缀里；书评（``Axten 1973`` 评 ``Newell & Simon 1972``）
    的候选作者不会出现在前缀中，因此仍然被拒。
    """
    authors = candidate.get('authors') or []
    if not authors:
        return False
    family = _first_family_token(authors[0])
    if len(family) < 3:
        return False
    prefix = norm(author_prefix(ref))
    if not prefix:
        return False
    return re.search(r'\b' + re.escape(family) + r'\b', prefix) is not None


def assess(ref: Reference, candidate: dict) -> dict:
    # 无标题体例（Science / ACS / EMBO J / PNAS 的 "Author, Journal Vol, page (Year)"）
    # 走独立分支：那里没有标题可比，只认书目坐标四项硬证据。
    if not ref.title and has_bib_locator(ref):
        return _assess_no_title(ref, candidate)
    sim = title_similarity(ref.title, candidate.get('title', ''))
    aok = author_matches(ref.author, candidate.get('authors', []))
    # 机构署名的论文（ENCODE、FANTOM 等）在注册库里没有个人作者，
    # 此时"作者对不上"不是反证，而是证据缺失；由卷号+起始页顶替作者证据。
    corporate = corporate_authors(candidate.get('authors') or [])
    if corporate and aok is False:
        aok = None
    # GROBID 会把 "Charles R Hargraves" 截成 "Charles R"、把多作者只留第一位，
    # 于是 Crossref 明明返回了正确 DOI 却被判"作者不一致"。作者前缀是同一段
    # 原始文字的副本，候选人姓氏在其中按词边界出现即可作为独立佐证。
    prefix_ok = False
    if aok is not True and prefix_author_evidence(ref, candidate):
        aok = True
        prefix_ok = True
    years = []
    for yr in (candidate.get('years') or [candidate.get('year')]):
        try:
            years.append(int(yr))
        except (TypeError,ValueError):
            continue
    year_gap = min((abs(ref.year-yr) for yr in years),default=None) if ref.year else None
    year_val = 1 if year_gap == 0 else (0.5 if year_gap == 1 else 0)
    author_val = 1 if aok is True else (0 if aok is False else 0.2)
    score = round(100*(0.78*sim+0.12*author_val+0.10*year_val),1)
    doi = candidate.get('doi','')
    # Book-review DOIs are NOT the same as the reviewed books; similarly, a
    # chapter, preprint, thesis or dataset must not masquerade as its source article.
    expected = infer_reference_kind(ref.raw)
    type_ok = _kind_matches(expected, candidate.get('kind', ''))
    pub_ok = publication_match(ref, candidate)
    # 作者证据可以是"个人作者命中"，也可以是"机构署名 + 卷号/起始页独立命中"。
    # 机构署名时只认卷页，不认刊名：刊名相同太容易撞。
    author_evidence = aok is True or (aok is None and corporate and volume_page_match(ref, candidate))
    located = volume_page_match(ref, candidate)
    normalised_title = norm(ref.title)
    title_words = normalised_title.split()
    safe_title = len(normalised_title) >= 16 and len(title_words) >= 3
    # Short exact titles need an independent journal or publisher match.
    # Never confirm a short book title based only on title + author + year.
    if not safe_title and len(normalised_title) >= 7 and sim >= 0.985:
        safe_title = pub_ok
    # V3.0 Wave 2：两词精准题名（"Certified Grasping"）被「≥3 词」这道坎拦住，
    # 实测 sim=1.00 + 同作者 + 同年 + 类型对，证据已经成链。放行条件必须同时
    # 具备注册/出版证据（原文自带 DOI，或 arXiv 的官方 DOI），这样普通书名
    # （无任何出版证据）照旧进不来。卷页/刊名吻合的情形由上面那条
    # ``pub_ok`` 分支提前处理，这里不必重复。
    short_title_lift = False
    if (not safe_title and len(normalised_title) >= 14 and len(title_words) >= 2
            and sim >= 0.99 and author_evidence and year_gap == 0 and type_ok):
        if (ref.embedded_dois
                or str(doi or '').casefold().startswith('10.48550/arxiv.')):
            safe_title = True
            short_title_lift = True
    strict = bool(safe_title and sim >= 0.93 and author_evidence
                  and year_gap is not None and year_gap <= 1 and type_ok)
    # V3.0 联合证据：作者 + 同年 + 同卷 + 同首页 + 标题 ≥0.85，比"纯标题 0.93"
    # 强得多（OCR 把长标题吃掉几个词时，0.93 那道坎永远过不去）。
    joint = bool(sim >= 0.85 and author_evidence and year_gap == 0
                 and located and type_ok)
    # 标题被 OCR 截断/换行撕坏（sim < 0.85）但四项书目坐标全部精确命中：
    # 作者、年份、卷+首页、刊名都独立吻合时，坐标本身就是唯一键。
    # 但仍要求标题**看得出是同一篇**（sim ≥ 0.40）：一条与原文毫不相干的标题
    # 即使卷页撞上，也只能是"恰好同卷同页的另一篇文章"，不能凭坐标吞掉。
    coordinate = bool(sim >= 0.40 and aok is True and year_gap == 0 and located
                      and journal_matches(ref.journal, candidate) and type_ok)
    link_ok = bool(is_doi(doi))
    confirmed = bool(link_ok and (strict or joint or (sim < 0.85 and coordinate)))
    # A candidate whose metadata was proposed by an LLM was never checked against
    # a registration agency, so it can never be auto-confirmed — only reviewed.
    if candidate.get('verified') is False:
        confirmed = False
    return {**candidate,'score':score,'title_score':round(sim,3),
            'author_ok':aok,'year_gap':year_gap,'type_ok':type_ok,
            'expected_type':expected,'confirmed':confirmed,
            'corporate_authors':corporate,
            'author_prefix_ok':prefix_ok,
            'short_title_lift':short_title_lift,
            'publication_ok':pub_ok}


_DOI_SEGMENT_BAD = {'', '.', '..'}

def doi_url_path(doi: str) -> str:
    """Percent-encode a DOI for use as a URL path, refusing traversal segments.

    quote(..., safe='/') keeps '..' intact, so a reference containing
    '10.1234/../../v1/messages' would otherwise be requested verbatim against
    api.crossref.org and land on a different endpoint of the same host.
    """
    parts = doi.split('/')
    if len(parts) < 2 or any(part in _DOI_SEGMENT_BAD for part in parts):
        raise ValueError(f'DOI 含非法路径段：{doi[:80]}')
    return quote(doi, safe='/')


class RateGate:
    """跨线程共享的发起请求间隔限制；HTTP 429 后可全线程共同退避。"""

    def __init__(self, interval: float):
        self.interval = interval
        self.lock = threading.Lock()
        self.next_call = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            scheduled = max(now, self.next_call)
            self.next_call = scheduled + self.interval
            remaining = scheduled - now
        if remaining > 0:
            time.sleep(remaining)

    def cooldown(self, seconds: float):
        with self.lock:
            self.next_call = max(self.next_call, time.monotonic() + seconds)


def _openalex_headers() -> dict | None:
    """OpenAlex 付费池凭据：只在有 ``OPENALEX_API_KEY`` 时加 Authorization 头。

    Key 绝不拼进 URL（会进缓存键、日志、作业记录），也不写进任何落盘文件。
    """
    key = os.environ.get('OPENALEX_API_KEY', '').strip()
    return {'Authorization': 'Bearer ' + key} if key else None


class ApiClient:
    def __init__(self, email: str, delay: float, timeout: float, cache: Path,
                 max_mib: int = 50, ttl_days: int = 30, proxy_url: str | None = None):
        self.email, self.delay, self.timeout, self.cache_path = email, delay, timeout, cache
        # 共享代理（Q11）：给了 proxy_url 就只对本客户端的请求走代理；不给则沿用
        # 系统默认（含系统代理 / Mihomo TUN）。TLS 证书校验始终是默认级别——
        # 这里不装 ssl._create_unverified_context，也不改任何系统路由设置。
        self.proxy_url = proxy_url or None
        self.opener = self._build_opener(self.proxy_url)
        # 记住默认 opener：只有它才允许走 Keep-Alive 池。测试/外部把 self.opener
        # 换成 mock 或自定义 opener 时，行为必须与旧版逐字节一致。
        self._default_opener = self.opener
        self._keepalive = KeepAlivePool(proxy_url=self.proxy_url)
        # 模糊检索的响应体大、失败率也更集中：给它更短的超时和更少的重试，
        # 免得一条查不到的文献动用 3×12s + 退避。DOI 直查仍走完整超时。
        # V2.6：冷 TLS 握手实测 7.8–9.0s，6s 的搜索超时等于每次都在握手中途判死；
        # 建立连接后同一 Keep-Alive 连接只要 0.39–1.19s，放宽到 10s 才是正确取舍。
        self.search_timeout = min(float(timeout), 10.0)
        self.search_attempts = 2
        # v7: only public, whitelisted bibliographic fields are persisted.
        from .doi_storage import MetadataCache
        self.cache = MetadataCache(cache, max_mib=max_mib, ttl_days=ttl_days)
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.counts = {'network': 0, 'cache': 0, 'success': 0}
        # 数据源开关由任务层写入，避免改动 resolve() 的调用约定。
        self.source_flags = {'europepmc': True, 'openalex': True,
                             'semantic_scholar': True, 'llm': False}
        self.failed_messages = []
        # Crossref 2026 公共池检索为 1 次/秒、并发 1；polite 池为 3 次/秒、并发 3。
        # DOI 单条直查可更快，但与 Crossref 搜索共用并发限制。
        self.crossref_slots = threading.BoundedSemaphore(3 if email else 1)
        self.datacite_slots = threading.BoundedSemaphore(3)
        self.gates = {
            'crossref_list': RateGate(max(delay, 0.38 if email else 1.10)),
            'crossref_single': RateGate(max(delay, 0.12 if email else 0.23)),
            # DataCite: identified 1000/5 min; anonymous 500/5 min。
            'datacite': RateGate(max(delay, 0.36 if email else 0.68)),
            # Europe PMC 无公开硬限流，保持礼貌间隔。
            'europepmc': RateGate(max(delay, 0.20)),
            # OpenAlex polite pool: 10 req/s；匿名也足够宽松。
            'openalex': RateGate(max(delay, 0.15)),
            # Semantic Scholar 官方限制 1 req/s（按 key 累计）。实测 1.05s 仍会撞 429，
            # 留出抖动余量取 1.30s；只影响书章那条短链，占比很小。
            'semanticscholar': RateGate(max(delay, 1.30)),
        }

    def save(self):
        return self.cache.save()

    @staticmethod
    def _build_opener(proxy_url: str | None = None):
        """构造 opener：有代理就挂 ProxyHandler，否则用系统默认。

        显式拒绝非 http/https 的代理串，避免把 socks/file 之类塞进 urllib 后
        静默失效；同时保持默认 HTTPSHandler，证书校验不被削弱。
        """
        if not proxy_url:
            return build_opener()
        scheme = proxy_url.split('://', 1)[0].lower()
        if scheme not in ('http', 'https'):
            raise ValueError('代理地址只支持 http:// 或 https://')
        return build_opener(ProxyHandler({'http': proxy_url, 'https': proxy_url}))

    def _rate_scope(self, base: str):
        if base.startswith('https://api.crossref.org/'):
            key = 'crossref_list' if base.rstrip('/') == 'https://api.crossref.org/works' else 'crossref_single'
            return self.crossref_slots, self.gates[key]
        # Europe PMC / OpenAlex / DataCite 共用同一个 3 并发上限。
        if base.startswith('https://www.ebi.ac.uk/'):
            return self.datacite_slots, self.gates['europepmc']
        if base.startswith('https://api.openalex.org/'):
            return self.datacite_slots, self.gates['openalex']
        if base.startswith('https://api.semanticscholar.org/'):
            return self.datacite_slots, self.gates['semanticscholar']
        return self.datacite_slots, self.gates['datacite']

    def get(self, base: str, params: dict | None = None, *,
            timeout: float | None = None, attempts: int | None = None,
            headers_extra: dict | None = None) -> dict:
        """timeout/attempts 可按调用覆盖：搜索结果不值得等满 12s×3 次。"""
        timeout = self.timeout if timeout is None else timeout
        max_attempts = 3 if attempts is None else max(1, int(attempts))
        url = base + ('?' + urlencode(params) if params else '')
        # 缓存键去掉 mailto：UNPAYWALL_EMAIL 是个人身份信息，绝不能落进
        # dofe_metadata.json（也避免"同一查询因邮箱不同而重复缓存"）。
        cache_params = {k: v for k, v in (params or {}).items() if k.lower() != 'mailto'}
        cache_url = base + ('?' + urlencode(cache_params) if cache_params else '')
        entry = self.cache.get(cache_url)
        if entry is not None:
            with self.lock:
                self.counts['cache'] += 1
            return entry
        if self.cancel.is_set():
            raise RuntimeError('任务已停止')
        headers = {'User-Agent': 'DOIFinderCLI/6.0 (educational bibliographic verification' +
                   (f'; mailto:{self.email}' if self.email else '') + ')',
                   'Accept': 'application/json'}
        if headers_extra:
            headers.update(headers_extra)
        sem, gate = self._rate_scope(base)
        last_error = None
        for attempt in range(max_attempts):
            try:
                if self.cancel.is_set():
                    raise RuntimeError('任务已停止')
                with sem:
                    gate.wait()
                    if self.cancel.is_set():
                        raise RuntimeError('任务已停止')
                    with self.lock:
                        self.counts['network'] += 1
                    if self.opener is self._default_opener:
                        data = self._keepalive_json(url, headers, timeout)
                    else:
                        with self.opener.open(Request(url, headers=headers), timeout=timeout) as resp:
                            data = json.load(resp)
                # The cache has its own lock; serialising it under self.lock made
                # every worker thread queue behind one full JSON encode.
                self.cache.put(cache_url, data)
                with self.lock:
                    self.counts['success'] += 1
                return data
            except HTTPError as e:
                if e.code == 404:
                    # Negative entries get a one-day TTL, not the full cache TTL:
                    # a DOI registered tomorrow must not stay "not found" for 30 days.
                    self.cache.put(cache_url, {}, negative=True)
                    return {}
                last_error = f'HTTP {e.code} ({base.split("/")[2]})'
                if e.code not in (429, 500, 502, 503, 504):
                    break
                try:
                    retry_value = (e.headers or {}).get('Retry-After', '0')
                    try:
                        retry_after = float(retry_value)
                    except ValueError:
                        from datetime import timezone
                        retry_after = (parsedate_to_datetime(retry_value) - datetime.now(timezone.utc)).total_seconds()
                    retry_after = max(0, min(30, retry_after))
                except (TypeError, ValueError, OverflowError):
                    retry_after = 0
                pause = max(retry_after, 1.5 * (2 ** attempt))
                if e.code == 429:
                    gate.cooldown(pause)
                if attempt < max_attempts - 1:
                    if self.cancel.wait(pause):
                        raise RuntimeError('任务已停止')
            except (URLError, TimeoutError, OSError, ValueError) as e:
                last_error = f'{type(e).__name__}: {str(e)[:100]}'
                # 网络层失败（超时/DNS/TLS）一次重试足够：再等 3 秒几乎不会自愈，
                # 却会让"找不到的文献"把整批任务拖到几分钟。
                # V2.5：首次重试只等 0.5s（SSL 抖动多为瞬时，1.5s 是纯粹的空等）。
                if attempt < 1 and attempt < max_attempts - 1:
                    if self.cancel.wait(0.5 * (2 ** attempt)):
                        raise RuntimeError('任务已停止')
        raise RuntimeError(last_error or '未知网络错误')

    def _keepalive_json(self, url: str, headers: dict, timeout: float) -> dict:
        """走 Keep-Alive 池取 JSON。

        非 2xx 一律转成 ``HTTPError``，让 404 负缓存、429 退避、Retry-After
        这些既有分支原样复用——池只负责"复用连接"，不负责"改判语义"。
        """
        status, resp_headers, raw = self._keepalive.request(url, headers=headers, timeout=timeout)
        if not 200 <= status < 300:
            raise HTTPError(url, status, 'HTTP %d' % status, resp_headers, io.BytesIO(raw))
        try:
            return json.loads(raw.decode('utf-8', 'replace') or '{}')
        except ValueError as exc:
            raise ValueError('响应不是合法 JSON：%s' % exc) from exc

    def close(self) -> None:
        """释放池里的空闲连接（作业结束时调用；重复调用无害）。"""
        pool = getattr(self, '_keepalive', None)
        if pool is not None:
            pool.close()

    def crossref_search(self, ref: Reference, fallback: bool = False) -> list[dict]:
        # 旧的单串查询，保留原签名与语义：外部客户端与既有测试依赖它。
        search = ref.title[:280]
        if not fallback:
            search += ' ' + first_surname(ref.author) + (' ' + str(ref.year) if ref.year else '')
        params = {'query.bibliographic': search.strip(), 'rows': 20,
                  'select': _CROSSREF_SELECT}
        if self.email:
            params['mailto'] = self.email
        data = self.get('https://api.crossref.org/works', params, timeout=self.search_timeout, attempts=self.search_attempts)
        return [crossref_to_candidate(x) for x in data.get('message', {}).get('items', [])]

    def crossref_search_variant(self, ref: Reference, variant: str = 'title') -> list[dict]:
        """结构化查询式：把标题/作者/刊名/年份各归其位，而不是塞进一个字符串。

        title     —— query.title + 年份窗口（作者解析失败时不受牵连）
        author    —— 再加 query.author（作者可信时精度最高）
        journal   —— 再加 query.container-title（同名标题歧义时最有效）
        """
        if not ref.title:
            return []
        if variant == 'journal' and not ref.journal:
            return []
        params = {'query.title': ref.title[:280], 'rows': 20, 'select': _CROSSREF_SELECT}
        surname = first_surname(ref.author)
        if variant == 'author' and surname:
            params['query.author'] = surname
        elif variant == 'journal':
            params['query.container-title'] = ref.journal[:120]
        filters = []
        if ref.year:
            filters.append(f'from-pub-date:{ref.year - 1}-01-01,'
                           f'until-pub-date:{ref.year + 1}-12-31')
        expected = infer_reference_kind(ref.raw)
        if expected in _CROSSREF_TYPE_FILTER:
            filters.append('type:' + _CROSSREF_TYPE_FILTER[expected])
        if filters:
            params['filter'] = ','.join(filters)
        if self.email:
            params['mailto'] = self.email
        data = self.get('https://api.crossref.org/works', params, timeout=self.search_timeout, attempts=self.search_attempts)
        return [crossref_to_candidate(x) for x in data.get('message', {}).get('items', [])]

    def crossref_bibliographic_locator(self, ref: Reference) -> list[dict]:
        """无标题条目的 Crossref 书目定位：作者姓 + 刊名 + 卷 + 起始页 + 年。

        这是"精确坐标查询"，不是标题模糊检索——查回来的候选还要过 assess 的
        四项硬证据（作者/年份/卷页/刊名），不达标一律进人工核对。
        """
        surname = first_surname(ref.author)
        pieces = [surname, ref.journal, ref.volume,
                  first_page(ref.pages), str(ref.year) if ref.year else '']
        query = ' '.join(piece for piece in pieces if piece).strip()
        if not query:
            return []
        params = {'query.bibliographic': query[:300], 'rows': 15, 'select': _CROSSREF_SELECT}
        if surname:
            params['query.author'] = surname
        if self.email:
            params['mailto'] = self.email
        data = self.get('https://api.crossref.org/works', params,
                        timeout=self.search_timeout, attempts=self.search_attempts)
        return [crossref_to_candidate(x) for x in data.get('message', {}).get('items', [])]

    def europepmc_bibliographic_locator(self, ref: Reference) -> list[dict]:
        """无标题条目的 Europe PMC 书目定位：卷 + 起始页 + 年 + 作者 + 刊名。"""
        terms = []
        if ref.volume:
            terms.append(f'VOLUME:"{_lucene_escape(ref.volume)}"')
        if ref.pages:
            terms.append(f'PAGE_INFO:"{_lucene_escape(first_page(ref.pages))}"')
        if ref.year:
            terms.append(f'PUB_YEAR:{int(ref.year)}')
        surname = first_surname(ref.author)
        if surname:
            terms.append(f'AUTH:"{_lucene_escape(surname)}"')
        if ref.journal:
            terms.append(f'JOURNAL:"{_lucene_escape(ref.journal[:60])}"')
        if len(terms) < 3:                 # 证据太少时宁可不查，避免噪声候选
            return []
        params = {'query': ' AND '.join(terms), 'format': 'json', 'pageSize': 10,
                  'resultType': 'lite'}
        data = self.get('https://www.ebi.ac.uk/europepmc/webservices/rest/search', params,
                        timeout=self.search_timeout, attempts=self.search_attempts)
        items = (data.get('resultList') or {}).get('result') or []
        return [europepmc_to_candidate(x) for x in items if isinstance(x, dict)]

    def europepmc_search(self, ref: Reference) -> list[dict]:
        """Europe PMC 字段级检索：TITLE / AUTH / JOURNAL / PUB_YEAR 各自独立。"""
        terms = []
        if ref.title:
            terms.append(f'TITLE:"{_lucene_escape(ref.title[:200])}"')
        surname = first_surname(ref.author)
        if surname:
            terms.append(f'AUTH:"{_lucene_escape(surname)}"')
        if ref.journal:
            terms.append(f'JOURNAL:"{_lucene_escape(ref.journal[:60])}"')
        if ref.year:
            terms.append(f'PUB_YEAR:{int(ref.year)}')
        if not terms:
            return []
        params = {'query': ' AND '.join(terms), 'format': 'json', 'pageSize': 10,
                  'resultType': 'lite'}
        data = self.get('https://www.ebi.ac.uk/europepmc/webservices/rest/search', params, timeout=self.search_timeout, attempts=self.search_attempts)
        items = (data.get('resultList') or {}).get('result') or []
        return [europepmc_to_candidate(x) for x in items if isinstance(x, dict)]

    def openalex_search(self, ref: Reference) -> list[dict]:
        """OpenAlex：通用索引，对图书/章节/跨学科覆盖更好。"""
        if not ref.title:
            return []
        filters = ['title.search:' + _openalex_escape(ref.title[:200])]
        if ref.year:
            filters.append(f'publication_year:{int(ref.year) - 1}|{int(ref.year)}|{int(ref.year) + 1}')
        params = {'filter': ','.join(filters), 'per-page': 10,
                  'select': 'doi,title,publication_year,type,authorships,primary_location,biblio'}
        if self.email:
            params['mailto'] = self.email
        data = self.get('https://api.openalex.org/works', params, timeout=self.search_timeout,
                        attempts=self.search_attempts,
                        headers_extra=_openalex_headers())
        return [openalex_to_candidate(x) for x in data.get('results') or [] if isinstance(x, dict)]

    def openalex_bibliographic_locator(self, ref: Reference) -> list[dict]:
        """无标题条目的 OpenAlex 结构化书目定位（卷 + 起始页 + 年份窗口）。

        这条路径比 Crossref 的 `query.bibliographic` 自由文本检索精确得多：
        `biblio.volume` / `biblio.first_page` 是**字段级过滤**，不是相关度打分，
        卷 + 起始页在期刊内几乎唯一，配 ±1 年窗口后误召率极低，且不需要标题。
        """
        if not (ref.volume and ref.pages):
            return []
        volume = _openalex_escape(str(ref.volume))
        page = _openalex_escape(str(first_page(ref.pages)))
        if not volume or not page:
            return []
        filters = [f'biblio.volume:{volume}', f'biblio.first_page:{page}']
        if ref.year:
            year = int(ref.year)
            filters.append(f'publication_year:{year - 1}|{year}|{year + 1}')
        params = {'filter': ','.join(filters), 'per-page': 25,
                  'select': 'doi,title,publication_year,type,authorships,primary_location,biblio'}
        if self.email:
            params['mailto'] = self.email
        data = self.get('https://api.openalex.org/works', params,
                        timeout=self.search_timeout, attempts=self.search_attempts,
                        headers_extra=_openalex_headers())
        return [openalex_to_candidate(x) for x in data.get('results') or [] if isinstance(x, dict)]

    @property
    def semantic_enabled(self) -> bool:
        """无 key 时不启用：匿名共享池对本机出口 IP 一直回 429（代理/直连都试过）。"""
        return bool(os.environ.get('DOFE_S2_KEY', '').strip())

    def semantic_scholar_search(self, ref: Reference) -> list[dict]:
        """Semantic Scholar：对 arXiv/会议论文与 CS/ML 覆盖比 Crossref 好。

        设置环境变量 DOFE_S2_KEY 才会被调用；请求头带 x-api-key 才稳定。
        """
        if not ref.title or not self.semantic_enabled:
            return []
        params = {'query': ref.title[:200], 'limit': 10,
                  'fields': 'title,year,externalIds,authors,venue,publicationTypes'}
        data = self.get('https://api.semanticscholar.org/graph/v1/paper/search', params,
                        timeout=self.search_timeout, attempts=3,   # 429 多为瞬时，多给一次重试
                        headers_extra={'x-api-key': os.environ.get('DOFE_S2_KEY', '').strip()})
        return [semantic_scholar_to_candidate(x) for x in data.get('data') or []
                if isinstance(x, dict)]

    def llm_search(self, ref: Reference) -> list[dict]:
        """LLM 只产生候选，标记 verified=False，永不参与自动确认。"""
        from . import doi_llm
        if not doi_llm.enabled():
            return []
        return doi_llm.propose(ref)

    def datacite_search(self, ref: Reference) -> list[dict]:
        # DataCite 对 titles.title 的字段检索；移除 Lucene 控制字符。
        terms = norm(ref.title).split()[:18]
        query = 'titles.title:(' + ' '.join(terms) + ')'
        data = self.get('https://api.datacite.org/dois',
                        {'query': query, 'page[size]': 6, 'disable-facets': 'true',
                         'fields[dois]': 'doi,titles,publicationYear,creators,types'},
                        timeout=self.search_timeout, attempts=self.search_attempts)
        return [datacite_to_candidate(x) for x in data.get('data', [])]

    def lookup_doi(self, doi: str) -> list[dict]:
        encoded = doi_url_path(doi)
        records = []
        params = {'mailto': self.email} if self.email else None
        data = self.get('https://api.crossref.org/works/' + encoded, params)
        if data.get('message') and data.get('message-type') != 'work-list':
            records.append(crossref_to_candidate(data['message']))
        if not records:
            data = self.get('https://api.datacite.org/dois/' + encoded)
            if data.get('data'):
                records.append(datacite_to_candidate(data['data']))
        return records


_CLIENTS: dict[tuple, ApiClient] = {}
_CLIENTS_LOCK = threading.Lock()
# 单条文献最多花多久去换来源（秒）。网络异常时不让一条文献拖垮整批。
# v7.10：实测 17% 的条目吃掉了 72% 的检索时间（中位 55–67s），且这些条目几乎都
# 查不到；把单条预算从 120s 收到 30s，命中率不变、总时间减半。
MAX_RESOLVE_SECONDS = 30

def client_for(email: str, delay: float, timeout: float, cache,
               max_mib: int = 50, ttl_days: int = 30,
               proxy_url: str | None = None) -> ApiClient:
    """One client per configuration for the whole process.

    A configured cache can reach 50 MiB; decoding and trimming it once per
    search job cost ~0.2 s before anything was even sent to the network.
    """
    key = (str(email), float(delay), float(timeout), str(cache), int(max_mib), int(ttl_days),
           str(proxy_url or ''))
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(key)
        if client is None:
            client = ApiClient(email, delay, timeout, cache, max_mib, ttl_days, proxy_url)
            _CLIENTS[key] = client
        return client


@dataclass
class Result:
    number: str
    status: str
    doi: str
    score: float | None
    source: str
    title: str
    matched_title: str
    comment: str
    original: str


def _same_work(a: dict, b: dict) -> bool:
    """同一篇论文的不同注册记录：标题、年份、第一作者都相同。"""
    if norm(a.get('title', '')) != norm(b.get('title', '')):
        return False
    if a.get('year') and b.get('year') and a['year'] != b['year']:
        return False
    a0 = (a.get('authors') or [''])[0]
    b0 = (b.get('authors') or [''])[0]
    return surname_tokens(a0) == surname_tokens(b0)


def _candidate_sources(ref: Reference, client: ApiClient, use_datacite: bool = True,
                       use_europepmc: bool = True, use_openalex: bool = True,
                       use_llm: bool = False, use_semantic: bool = True):
    """按性价比排序的候选来源。每一步都在"还没有确认"时才执行。

    书 / 书章 / 学位论文走精简链：Crossref 标题检索对它们几乎无效（实测 6 条书章
    中位 33s、命中 0），这类文献的 DOI 主要登记在 DataCite 与 Semantic Scholar。
    """
    # 只有「类型是书/章/学位论文，且没有期刊卷页证据」才走精简链：
    # 实测有 235 条被误判成 book 的期刊论文，走精简链会丢掉 Crossref 的命中。
    kind = (getattr(ref, 'kind', '') or '').lower()
    has_journal_evidence = bool(getattr(ref, 'journal', '')) and bool(
        getattr(ref, 'volume', '') or getattr(ref, 'pages', ''))
    if kind in ('book', 'chapter', 'thesis') and not has_journal_evidence:
        if use_semantic and hasattr(client, 'semantic_scholar_search'):
            ok = getattr(client, 'semantic_enabled', None)
            if ok is None or ok:
                yield 'Semantic Scholar', lambda: client.semantic_scholar_search(ref)
        if use_datacite and hasattr(client, 'datacite_search'):
            yield 'DataCite', lambda: client.datacite_search(ref)
        if use_llm and hasattr(client, 'llm_search'):
            yield 'LLM', lambda: client.llm_search(ref)
        return

    # 这里用能力探测而不是硬调用：只实现旧接口的客户端（外部适配器、测试替身）
    # 仍然只走旧的单串查询，不会因为缺少新方法而报错。
    variant = getattr(client, 'crossref_search_variant', None)
    if callable(variant):
        yield 'Crossref 标题', lambda: variant(ref, 'title')
    else:
        yield 'Crossref', lambda: client.crossref_search(ref)
    # Europe PMC / OpenAlex 必须紧跟第一次 Crossref 查询，不能排在四个 Crossref 变体之后。
    # 旧顺序下，并发一高，5 次 Crossref 就把单条预算（120s）吃光，后面的源一次都没轮到——
    # v7.7 那批 468 个候选里 466 个来自 Crossref、EPMC/OpenAlex 零命中，就是这么来的。
    if use_europepmc and hasattr(client, 'europepmc_search'):
        yield 'Europe PMC', lambda: client.europepmc_search(ref)
    if use_openalex and hasattr(client, 'openalex_search'):
        yield 'OpenAlex', lambda: client.openalex_search(ref)
    # Semantic Scholar 排在 Crossref 的结构化变体之前：它对 arXiv/会议论文覆盖更好，
    # 而 Crossref 的 title+author 变体在标题已确认失败时很难翻盘。
    semantic_ok = getattr(client, 'semantic_enabled', None)
    if use_semantic and hasattr(client, 'semantic_scholar_search') and (semantic_ok is None or semantic_ok):
        yield 'Semantic Scholar', lambda: client.semantic_scholar_search(ref)
    if callable(variant):
        yield 'Crossref 标题+作者', lambda: variant(ref, 'author')
        if ref.journal:
            yield 'Crossref 标题+刊名', lambda: variant(ref, 'journal')
        # 只实现旧接口的客户端，第一次 yield 就是同一条查询，不必再重复一遍。
        yield 'Crossref 书目串', lambda: client.crossref_search(ref)
    yield 'Crossref 纯标题串', lambda: client.crossref_search(ref, fallback=True)
    if use_datacite and hasattr(client, 'datacite_search'):
        yield 'DataCite', lambda: client.datacite_search(ref)
    if use_llm and hasattr(client, 'llm_search'):
        yield 'LLM', lambda: client.llm_search(ref)


def _resolve_bibliographic(ref: Reference, client: ApiClient,
                           candidate_callback=None) -> Result:
    """无标题条目：用"作者 + 期刊 + 卷 + 起始页 + 年"坐标查 OpenAlex / Crossref / Europe PMC。

    只做定向坐标查询，不做模糊标题检索——没有标题就没有模糊检索的输入。
    OpenAlex 排第一：它对卷/首页是**字段级 filter**（不是相关度打分），
    命中即高置信；Crossref / Europe PMC 作为回退。
    """
    errors: list[str] = []
    rated: list[dict] = []
    sources = (
        ('OpenAlex 书目定位', getattr(client, 'openalex_bibliographic_locator', None)),
        ('Crossref 书目定位', getattr(client, 'crossref_bibliographic_locator', None)),
        ('Europe PMC 书目定位', getattr(client, 'europepmc_bibliographic_locator', None)),
    )
    for label, fetch in sources:
        if not callable(fetch):
            continue
        if any(x['confirmed'] for x in rated):
            break
        try:
            found = fetch(ref) or []
        except Exception as exc:                       # noqa: BLE001 - 单源失败不放弃整条
            errors.append(f'{label}：{type(exc).__name__}')
            continue
        rated.extend(assess(ref, cand) for cand in found if cand.get('doi'))
    seen, unique = set(), []
    for item in rated:
        key = item['doi'].casefold()
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    rated = unique
    if candidate_callback:
        candidate_callback(ref.number, rated[:8])
    confirmed = [x for x in rated if x['confirmed']]
    if confirmed:
        best = max(confirmed, key=lambda x: x['score'])
        return Result(ref.number, '已确认', best['doi'], best['score'], best['source'],
                      best['title'], best['title'],
                      '书目坐标（作者、期刊、卷页、年份）四项硬匹配', ref.raw)
    if rated:
        best = max(rated, key=lambda x: (x['volume_page_ok'], x['journal_ok'], x['score']))
        possible = best['doi'] if (best['volume_page_ok'] and best['journal_ok']) else ''
        note = '无标题条目：书目坐标只命中部分证据，需人工核对'
        if errors:
            note += '；部分 API 请求失败：' + '; '.join(errors)
        return Result(ref.number, '待核查', possible, best['score'] if possible else None,
                      best['source'] if possible else '', best['title'] if possible else '',
                      best['title'] if possible else '', note, ref.raw)
    if errors:
        return Result(ref.number, '查询失败', '', None, '', '', '', '; '.join(errors), ref.raw)
    return Result(ref.number, '未找到', '', None, '', '', '',
                  '所查数据库暂无可靠候选；不表示一定没有 DOI', ref.raw)


def resolve(ref: Reference, client: ApiClient, use_datacite: bool = True,
            candidate_callback=None, use_europepmc: bool = True,
            use_openalex: bool = True, use_llm: bool = False) -> Result:
    # 任务层可通过 client.source_flags 覆盖开关，而无需改变本函数的调用方式。
    flags = getattr(client, 'source_flags', None) or {}
    use_europepmc = bool(flags.get('europepmc', use_europepmc))
    use_openalex = bool(flags.get('openalex', use_openalex))
    use_llm = bool(flags.get('llm', use_llm))
    use_semantic = bool(flags.get('semantic_scholar', True))
    results, errors, explicit_notes = [], [], []
    for doi in ref.embedded_dois[:3]:
        try:
            direct = client.lookup_doi(doi)
            if not ref.title:  # 输入仅包含 DOI：只证明有注册记录
                if direct:
                    item = direct[0]
                    return Result(ref.number, '仅验证登记', doi, None, item['source'], '',
                                  item['title'], '无参考文献元数据，不能验证 DOI 与特定文献对应', ref.raw)
                return Result(ref.number, '待核查', doi, None, '', '', '', 'DOI 未在所查两个注册机构中找到记录', ref.raw)
            results.extend(direct)
            if not direct:
                explicit_notes.append(f'原文 DOI {doi} 未查到注册记录')
        except RuntimeError as e:
            errors.append(f'DOI 直查：{e}')
    if not ref.title:
        if has_bib_locator(ref):
            return _resolve_bibliographic(ref, client, candidate_callback)
        return Result(ref.number, '待核查', '', None, '', '', '', '缺少可识别的标题', ref.raw)
    if len(norm(ref.title)) < 8:
        return Result(ref.number, '待核查', '', None, '', ref.title, '', '标题太短，无法安全检索', ref.raw)
    # 已提供 DOI 且直接核验通过，不必进行额外的模糊检索。
    rated = [assess(ref, cand) for cand in results if cand.get('doi')]
    # 原文自己写着的 DOI 直接查回来的注册记录：作者 + 年份（±1）+ 类型都对、
    # 标题 ≥0.75 就足以确认。这不是模糊检索的猜测，而是"原文指定 + 注册库印证"。
    from_embedded = [x for x in rated
                     if x['author_ok'] is True and x['year_gap'] is not None
                     and x['year_gap'] <= 1 and x['type_ok']
                     and x['title_score'] >= 0.75]
    confirmed_direct = [x for x in rated if x['confirmed']] or from_embedded
    if confirmed_direct:
        x = max(confirmed_direct, key=lambda x: x['score'])
        if candidate_callback:
            candidate_callback(ref.number, rated)
        return Result(ref.number, '已确认', x['doi'], x['score'], x['source'], ref.title,
                      x['title'], '原文提供 DOI，且元数据匹配', ref.raw)
    # 逐级升级：任一来源确认即停，避免为一条文献打满所有 API。
    seen_dois = {c['doi'].casefold() for c in results if c.get('doi')}
    deadline = time.monotonic() + MAX_RESOLVE_SECONDS
    for label, fetch in _candidate_sources(ref, client, use_datacite,
                                           use_europepmc, use_openalex, use_llm,
                                           use_semantic):
        if any(x['confirmed'] for x in rated):
            break
        if time.monotonic() > deadline:
            errors.append('单条检索超过时间预算，已停止扩展来源')
            break
        try:
            found = fetch()
        except RuntimeError as e:
            errors.append(f'{label}：{e}')
            continue
        except Exception as e:  # 单个适配器故障不能中断整批任务
            errors.append(f'{label}：{type(e).__name__}')
            continue
        fresh = [c for c in found
                 if c.get('doi') and c['doi'].casefold() not in seen_dois]
        if not fresh:
            continue
        seen_dois.update(c['doi'].casefold() for c in fresh)
        results.extend(fresh)
        rated = [assess(ref, cand) for cand in results if cand.get('doi')]
    # Prefer candidates matching the *resource type* and actual author.
    # A highly similar book review must never outrank an exact book candidate.
    rated.sort(key=lambda x: (x['confirmed'], x['type_ok'], x['title_score'],
                              x['author_ok'] is True,
                              x['year_gap'] is not None and x['year_gap'] <= 1,
                              x['score'], -len(x['doi'])), reverse=True)
    # DOI 去重；相同注册记录无需参与歧义判断。
    unique, found = [], set()
    for x in rated:
        if x['doi'].casefold() not in found:
            unique.append(x)
            found.add(x['doi'].casefold())
    rated = unique
    if candidate_callback:
        candidate_callback(ref.number, rated[:8])
    # 标题检索没确认、但原文带得住书目坐标（作者/刊/卷/页/年）时，再走一次
    # 坐标定位：老文献的标题常被 OCR 撕碎，坐标反而没坏。
    if not any(x['confirmed'] for x in rated) and has_bib_locator(ref):
        try:
            by_locator = _resolve_bibliographic(ref, client, candidate_callback)
        except Exception:  # noqa: BLE001 - 兜底路径失败就按原结果给结论
            by_locator = None
        if by_locator is not None and getattr(by_locator, 'status', '') == '已确认':
            return by_locator
    if not rated:
        if errors:
            return Result(ref.number, '查询失败', '', None, '', ref.title, '', '; '.join(errors), ref.raw)
        return Result(ref.number, '未找到', '', None, '', ref.title, '', '所查数据库暂无可靠候选；不表示一定没有 DOI', ref.raw)
    best = rated[0]
    # 如果另一个候选也能过自动确认条件且分数接近，则不确定归属。
    # 同一篇论文的重复注册（如 mcb.13.8.4578 与 mcb.13.8.4578-4587.1993）不算歧义。
    other_close = any(x['confirmed'] and not _same_work(x, best)
                      and x['score'] >= best['score'] - 2.5
                      for x in rated[1:])
    if best['confirmed'] and not other_close:
        note = '标题、作者、出版年份匹配'
        if ref.embedded_dois and best['doi'].casefold() not in [d.casefold() for d in ref.embedded_dois]:
            note += '；注意原文列出的 DOI 与本结果不一致'
        return Result(ref.number, '已确认', best['doi'], best['score'], best['source'],
                      ref.title, best['title'], note, ref.raw)
    # 不把低相关结果暴露为看似真实的“建议 DOI”
    possible = best['doi'] if best['title_score'] >= 0.80 else ''
    reasons = []
    if best['author_ok'] is False:
        reasons.append('作者不一致')
    if best['year_gap'] is None:
        reasons.append('缺少年份证据')
    elif best['year_gap']>1:
        reasons.append('出版年份不一致')
    if not best['type_ok']:
        reasons.append(f'类型不符（原文：{best["expected_type"]}；候选：{best.get("kind", "未知")}）')
    if best['title_score']<0.93:
        reasons.append(f'标题相似度 {best["title_score"]:.2f} 低于确认阈值')
    note = '；'.join(reasons) or '没有足够证据自动确认'
    if best.get('verified') is False:
        note = '候选由 LLM 生成、未经注册机构校验；' + note
    if other_close:
        note = '多个高相似度候选存在歧义'
    if explicit_notes:
        note += '；' + '；'.join(explicit_notes)
    if errors:
        note += '；部分 API 请求失败：' + '; '.join(errors)
    status = '待核查' if possible or ref.embedded_dois else ('查询失败' if errors else '未找到')
    return Result(ref.number, status, possible, best['score'] if possible else None,
                  best['source'] if possible else '', ref.title, best['title'] if possible else '', note, ref.raw)


def print_dois(dois: list[str], label: str = '已确认'):
    print(f'\n========== 纯 DOI 列表（{label}） ==========')
    print('\n'.join(dois) if dois else '（无已确认 DOI）')
    print('=========================================\n')


def read_text(path: str) -> str:
    p = Path(path).expanduser()
    if os.name == 'nt' and str(p).startswith(('\\\\', '//')):
        # Opening \\host\share makes Windows authenticate to that host, which
        # leaks the NTLM hash; a pasted path must not be able to trigger it.
        raise ValueError('拒绝从网络共享（UNC）路径读取文件')
    for enc in ('utf-8-sig', 'utf-16', 'gb18030'):
        try:
            return p.read_text(encoding=enc)
        except UnicodeError:
            continue
    return p.read_text(encoding='utf-8', errors='replace')


CSV_FORMULA_LEAD = ('=', '+', '-', '@', '\t', '\r')
_PLAIN_NUMBER_RE = re.compile(r'[-+]?\d+(?:\.\d+)?')

def csv_safe(value):
    """Neutralise spreadsheet formula injection.

    Candidate titles, venues and author names come from Crossref/DataCite, i.e.
    from whoever registered the DOI. Excel and LibreOffice evaluate a cell that
    starts with = + - @ as a formula, including DDE payloads, so untrusted text
    is prefixed with an apostrophe.
    """
    if not isinstance(value, str) or not value:
        return value
    if value[0] not in CSV_FORMULA_LEAD:
        return value
    if _PLAIN_NUMBER_RE.fullmatch(value):
        return value
    return "'" + value

def csv_row(mapping: dict) -> dict:
    return {key: csv_safe(value) for key, value in mapping.items()}

def csv_safe_row(values) -> list:
    return [csv_safe(value) for value in values]


def export(prefix: str, results: list[Result], dois: list[str], quiet: bool = False) -> None:
    base = Path(prefix).expanduser()
    base.parent.mkdir(parents=True, exist_ok=True)
    plain = base.parent / (base.name + '_dois.txt')
    audit = base.parent / (base.name + '_audit.csv')
    plain.write_text('\n'.join(dois) + ('\n' if dois else ''), encoding='utf-8-sig')
    with audit.open('w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=list(Result.__dataclass_fields__.keys()))
        writer.writeheader()
        for item in results:
            writer.writerow(csv_row(asdict(item)))
    if not quiet:
        print(f'已保存纯 DOI：{plain}\n已保存逐条核查记录：{audit}')


def export_review(prefix: str, results: list[Result], candidates: dict[str,list[dict]], quiet: bool = False) -> None:
    """Export actionable candidate audit; never mixes suggestions into confirmed DOI list."""
    base = Path(prefix).expanduser()
    candidate_file = base.parent / (base.name + '_candidates.csv')
    queue_file = base.parent / (base.name + '_review_queue.csv')
    fields = ['number','rank','confirmed_candidate','doi','doi_url','score','title_score',
              'author_ok','year_gap','type_ok','publication_ok','kind','source',
              'candidate_title','venue','publisher','candidate_year','reference_title']
    by_number = {r.number: r for r in results}
    with candidate_file.open('w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for ref_result in results:
            number = ref_result.number
            items = candidates.get(number, [])
            for i, x in enumerate(items[:8], 1):
                doi = x.get('doi','')
                writer.writerow(csv_row(dict(number=number, rank=i, confirmed_candidate=x.get('confirmed',False),
                    doi=doi, doi_url=('https://doi.org/' + doi if doi else ''),
                    score=x.get('score'), title_score=x.get('title_score'), author_ok=x.get('author_ok'),
                    year_gap=x.get('year_gap'), type_ok=x.get('type_ok'),
                    publication_ok=x.get('publication_ok'), kind=x.get('kind'),
                    source=x.get('source'), candidate_title=x.get('title'), venue=x.get('venue'),
                    publisher=x.get('publisher'), candidate_year=x.get('year'),
                    reference_title=by_number.get(number).title if number in by_number else '')))
    with queue_file.open('w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=['number','status','reference_title','original','top_candidate_doi',
                                               'top_candidate_url','top_candidate_title','reason'])
        writer.writeheader()
        for r in results:
            if r.status == '已确认':
                continue
            choices = candidates.get(r.number) or []
            best = choices[0] if choices else {}
            doi = best.get('doi','')
            writer.writerow(csv_row(dict(number=r.number, status=r.status, reference_title=r.title,
                                 original=r.original, top_candidate_doi=doi,
                                 top_candidate_url=('https://doi.org/' + doi if doi else ''),
                                 top_candidate_title=best.get('title',''), reason=r.comment)))
    if not quiet:
        print(f'候选核验表：{candidate_file}\n人工复核队列：{queue_file}')



def run(text: str, args, client: ApiClient | None) -> None:
    if args.extract:
        dois = extract_dois(text)
        print_dois(dois, '仅提取，未经核验')
        print(f'离线提取：{len(dois)} 个；未校验 DOI 是否真实存在。')
        if args.out_prefix:
            export(args.out_prefix, [], dois)
        return
    if args.parse_only:
        inspect_parsing(text, args)
        return
    entries, warnings, strategy = split_reference_entries(text, args.reference_style)
    refs = [make_reference(num, raw) for num, raw in entries]
    print(f'分段模式：{strategy}')
    for warning in warnings:
        print(f'[分段提示] {warning}')
    if args.limit:
        refs = refs[:args.limit]
    workers = getattr(args, 'workers', 4)
    print(f'识别到 {len(refs)} 条参考文献；并发线程 {workers}；结果按完成顺序显示。\n')
    before = dict(client.counts)
    completed = {}
    candidates = {}
    def store_candidates(number, items):
        candidates[number] = items
    consecutive_errors = 0
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {
        pool.submit(resolve, ref, client, not args.no_datacite, store_candidates): (i, ref)
        for i, ref in enumerate(refs)
    }
    aborted = False
    try:
        for future in as_completed(futures):
            i, ref = futures[future]
            try:
                result = future.result()
            except Exception as e:
                result = Result(ref.number, '查询失败', '', None, '', ref.title, '',
                                f'未预期异常：{type(e).__name__}: {e}', ref.raw)
            completed[i] = result
            print(f'[{len(completed)}/{len(refs)}] 原编号 [{ref.number}] {result.status} | '
                  f'{result.doi or "-"} | {ref.title[:65]}', flush=True)
            if result.status in ('待核查', '查询失败'):
                print(f'    原因：{result.comment[:160]}', flush=True)
                if result.matched_title:
                    print(f'    候选标题：{result.matched_title[:120]}', flush=True)
            consecutive_errors = consecutive_errors + 1 if result.status == '查询失败' else 0
            if consecutive_errors >= 3:
                print('\n连续 3 项任务查询失败，已停止提交等待，并取消未启动的任务。')
                aborted = True
                break
    except KeyboardInterrupt:
        print('\n用户已中断；保留已经完成的结果。')
        aborted = True
    finally:
        if aborted:
            for fut in futures:
                fut.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
        else:
            pool.shutdown(wait=True)
    # 无论并发完成顺序如何，导出的结果都与原始参考文献顺序一致。
    results = [completed[i] for i in sorted(completed)]
    seen, confirmed = set(), []
    for item in results:
        if item.status == '已确认' and item.doi.casefold() not in seen:
            seen.add(item.doi.casefold())
            confirmed.append(item.doi)
    print('\n统计：' + '；'.join(f'{k} {sum(x.status == k for x in results)}'
                             for k in ('已确认', '待核查', '未找到', '查询失败', '仅验证登记')))
    print_dois(confirmed)
    registered, registered_seen = [], set()
    for item in results:
        if item.status == '仅验证登记' and item.doi.casefold() not in registered_seen:
            registered.append(item.doi)
            registered_seen.add(item.doi.casefold())
    if registered:
        print('========== 仅确认存在注册记录的 DOI（未做文献匹配） ==========')
        print('\n'.join(registered))
        print('=============================================================\n')
    if args.out_prefix:
        export(args.out_prefix, results, confirmed)
        export_review(args.out_prefix, results, candidates)
        if registered:
            p = Path(args.out_prefix).expanduser()
            registered_file = p.parent / (p.name + '_registered_only.txt')
            registered_file.write_text('\n'.join(registered) + '\n', encoding='utf-8-sig')
            print(f'另存仅验证登记的 DOI：{registered_file}')
    if client:
        # 中断时可能仍有进行中的网络请求，此处不等待在途请求停止。
        if not aborted:
            client.save()
        else:
            print('本轮任务提前结束；在途请求可能仍在完成，稍后退出可自动保存缓存。')
        print(f'本轮网络请求 {client.counts["network"] - before["network"]}，'
              f'缓存命中 {client.counts["cache"] - before["cache"]}。')
    else:
        print('注意：未连接数据库，无法进行在线核验。')


def _default_cache_path():
    """命令行默认缓存位置：跟随当前绑定的便携根，而不是模块所在目录。"""
    from . import doi_storage
    return doi_storage.cache_file()


def command_line():
    parser = argparse.ArgumentParser(description='批量 DOI 检索 + 核验。无第三方依赖。')
    parser.add_argument('file', nargs='?', help='输入 TXT 文件；不提供时进入 CMD/PowerShell 交互模式')
    parser.add_argument('--email', default='', help='你的真实联系邮箱；Crossref 推荐使用 polite pool')
    parser.add_argument('--extract', action='store_true', help='仅离线提取原文已有 DOI，不发网络请求')
    parser.add_argument('--parse-only', action='store_true', help='只识别文献边界/标题/作者/年份，不联网；推荐先使用')
    parser.add_argument('--reference-style', default='auto',
                        choices=['auto', 'numbered', 'paragraph', 'line'],
                        help='条目分段策略：自动、编号、空行分段、每行一条')
    parser.add_argument('--no-datacite', action='store_true', help='只检索 Crossref')
    parser.add_argument('--out-prefix', default='', help='导出 DOI、核验记录、候选表和人工复核队列')
    parser.add_argument('--limit', type=int, default=0, help='仅处理前 N 条，方便先小批测试')
    parser.add_argument('--workers', type=int, default=4, help='并发处理参考文献数量，默认 4；建议 3~5')
    parser.add_argument('--delay', type=float, default=0, help='额外的最小请求间隔秒数；默认按数据库限速自动控制')
    parser.add_argument('--timeout', type=float, default=12, help='HTTP 请求超时秒数，默认 12')
    parser.add_argument('--cache', default=str(_default_cache_path()),
                        help='API 查询缓存位置')
    args = parser.parse_args()
    if args.delay < 0 or args.timeout <= 0 or args.limit < 0 or not 1 <= args.workers <= 12:
        parser.error('--delay、--limit 不能为负；--timeout 必须大于 0；--workers 应在 1~12 之间')
    try:
        sys.stdout.reconfigure(errors='replace')
    except AttributeError:
        pass
    client = None if (args.extract or args.parse_only) else ApiClient(args.email, args.delay, args.timeout, Path(args.cache))
    if args.file:
        try:
            run(read_text(args.file), args, client)
        except OSError as e:
            parser.error(f'无法读取输入文件：{e}')
        return
    print('DOI Finder v6 · 多格式文献识别 + DOI 检索 / 核验（Python 3.10+）')
    print('直接粘贴多行文献，单独输入 :end 结束本轮。')
    print('命令：:file 文件路径 | :parse 离线检查分段 | :extract 仅提取 DOI | :search 在线检索 | :quit 退出')
    print('建议先用 --parse-only 检查每条文献的分段；可加 --out-prefix 导出。\n')
    while True:
        try:
            print('请粘贴文本（结束请单独输入 :end）：')
            lines = []
            while True:
                s = input()
                cmd = s.strip().lower()
                if not lines and cmd in (':quit', ':q', ':exit'):
                    print('再见。')
                    return
                if not lines and cmd == ':parse':
                    args.parse_only = True
                    args.extract = False
                    print('已切换为离线分段检查模式。')
                    break
                if not lines and cmd == ':extract':
                    args.parse_only = False
                    args.extract = True
                    print('已切换为离线提取模式。')
                    break
                if not lines and cmd == ':search':
                    args.parse_only = False
                    args.extract = False
                    if client is None:
                        client = ApiClient(args.email, args.delay, args.timeout, Path(args.cache))
                    print('已切换为在线检索模式。')
                    break
                if not lines and cmd.startswith(':file '):
                    name = s.strip()[6:].strip().strip('"\'')
                    try:
                        run(read_text(name), args, client)
                    except OSError as e:
                        print(f'无法读取文件：{e}')
                    break
                if cmd == ':end':
                    if lines:
                        run('\n'.join(lines), args, client)
                    else:
                        print('未输入文本。')
                    break
                lines.append(s)
        except EOFError:
            if lines:
                run('\n'.join(lines), args, client)
            return
        except KeyboardInterrupt:
            print('\n已结束。')
            if client:
                client.save()
            return


if __name__ == '__main__':
    command_line()
