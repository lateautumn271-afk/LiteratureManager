"""GROBID 文本端点客户端（只用 processCitationList，不吃 PDF）。

字段名是 `citations`（可重复），不是 `citation`；页码在 biblScope 的 from/to 属性里。
"""
from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

NS = {'tei': 'http://www.tei-c.org/ns/1.0'}
# 127.0.0.1 而不是 localhost：Windows 上 localhost 可能先解析到 IPv6 ::1，
# 连接失败还要回退到 IPv4，白白多出一次超时。
DEFAULT_BASE = 'http://127.0.0.1:8070'

_LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1', '0:0:0:0:0:0:0:1', '[::1]'}
# 空 ProxyHandler：回环请求绝不经过系统代理或 Mihomo TUN。
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _target_url(target) -> str:
    return target.full_url if isinstance(target, urllib.request.Request) else str(target)


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or '').strip().casefold()
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def _open_grobid(target, timeout: float):
    """本地回环走直连 opener；远端地址维持默认行为（含系统代理设置）。"""
    if _is_loopback_url(_target_url(target)):
        return _DIRECT_OPENER.open(target, timeout=timeout)
    return urllib.request.urlopen(target, timeout=timeout)


def is_alive(base: str = DEFAULT_BASE, timeout: float = 3.0) -> bool:
    try:
        with _open_grobid(f'{base.rstrip("/")}/api/isalive', timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _text(node, path: str) -> str:
    found = node.find(path, NS)
    if found is None:
        return ''
    return ' '.join(''.join(found.itertext()).split())


def _pages(bibl) -> str:
    node = bibl.find('.//tei:imprint/tei:biblScope[@unit="page"]', NS)
    if node is None:
        return ''
    start = node.get('from') or ''
    end = node.get('to') or ''
    if not start:
        return ' '.join((node.text or '').split())
    return f'{start}-{end}' if end and end != start else start


_INITIALS_TOKEN_RE = re.compile(r'^[A-Z]\.?(?:[- ]?[A-Z]\.?)*$')


def _looks_like_initials(word: str) -> bool:
    """``J`` / ``CR`` / ``J.R.`` 是缩写；``Li`` / ``Liu`` 是姓（长度或元音判定）。"""
    core_text = str(word or '').strip().strip(',;').rstrip('.')
    if not core_text or len(core_text) > 4 or not core_text.isalpha():
        return False
    if not _INITIALS_TOKEN_RE.match(core_text) and not core_text.isupper():
        return False
    # 全大写的真姓（LI / WU / BASS）不该被当成缩写：含元音的 3–4 字母按姓名处理。
    if len(core_text) >= 3 and any(ch in 'AEIOUY' for ch in core_text.upper()):
        return False
    return True


def _authors(bibl) -> list[str]:
    out: list[str] = []
    nodes = bibl.findall('.//tei:analytic/tei:author', NS)
    if not nodes:
        # ICML / ML 会议 / 图书 / 技术报告的引文把题名和作者全写在 <monogr> 下，
        # <analytic> 为空。只看 analytic 会让这类条目整条丢作者（实测 72% 落到 C 档）。
        nodes = bibl.findall('.//tei:monogr/tei:author', NS)
    for author in nodes:
        surname = _text(author, 'tei:persName/tei:surname')
        forenames = [(_text(f, '.') or '') for f in author.findall('tei:persName/tei:forename', NS)]
        forenames = [name for name in (str(f).strip() for f in forenames) if name]
        if surname:
            surname = surname.strip()
            initials = ''.join(f[:1] for f in forenames if f)
            if len(surname) <= 1:
                # GROBID 有时把名字缩写当成姓氏（"C. Karen Liu" → surname="C"），
                # 留着一个单字母"surname"会让 author_matches 拿一个字母去比对，
                # 把本来正确的候选判成"作者不一致"。真姓通常还在 forename 里。
                rescued = [name for name in forenames if not _looks_like_initials(name)]
                if not rescued:
                    continue                      # 纯脏记录：丢掉比留着有用
                surname = rescued[-1].split()[-1]
                initials = ''.join(f[:1] for f in forenames[:forenames.index(rescued[-1])])
            out.append(f'{surname} {initials}'.strip())
            continue
        org = _text(author, 'tei:orgName') or ' '.join(''.join(author.itertext()).split())
        if org:
            out.append(org)
    return out


_CHAPTER_RE = re.compile(r'\bIn\s*:\s*|\(eds?\.?\)|\beds?\.\s', re.I)
_BOOK_HINT_RE = re.compile(r'\bpp?\.\s*\d|Press|Publisher|Springer|Elsevier|Wiley|'
                           r'Academic Press|CRC|Sinauer|Univ\.?\s*Press', re.I)
_THESIS_RE = re.compile(r'\b(?:Ph\.?\s?D\.?|master|doctoral)\s+(?:thesis|dissertation)|'
                        r'\bdissertation\b|\bthesis\b', re.I)
_PREPRINT_RE = re.compile(r'\b(?:arXiv|bioRxiv|medRxiv|ChemRxiv|Preprint|Research\s+Square)\b', re.I)
_CONF_RE = re.compile(r'\b(?:Proceedings|Conference|Symposium|Workshop|Annual\s+Meeting)\b', re.I)


def classify_kind(raw: str, tei_kind: str = 'other') -> str:
    """文献类型：article / preprint / conference / chapter / book / thesis / other。

    GROBID 的 TEI 只按 monogr 的 level 判断，遇到「In: 某书, Publisher, pp.113-151」
    会把书名当刊名，所以还要看原文里的出版线索。
    """
    text = raw or ''
    if _THESIS_RE.search(text):
        return 'thesis'
    if _PREPRINT_RE.search(text):
        return 'preprint'
    if _CONF_RE.search(text) and not re.search(r'\b\d+\s*\(\d+\)', text):
        return 'conference'
    if tei_kind == 'book':
        # TEI 说 book 只说明"没解析出期刊名"，很多期刊论文都这样；
        # 必须原文也像书（出版社/pp./ISBN）或完全没有「年;卷:页」尾巴，才判 book
        if _BOOK_HINT_RE.search(text) or not re.search(r'\b(?:19|20)\d{2}\s*[;:,)]', text):
            return 'book'
        return 'article'
    if _CHAPTER_RE.search(text) and _BOOK_HINT_RE.search(text):
        return 'chapter'
    if tei_kind in ('article', 'chapter'):
        return tei_kind
    # 没有 TEI 结构时（离线复用），靠「年;卷(期):页」这种期刊型尾部兜底判 article
    if re.search(r'\b(?:19|20)\d{2}\s*[;:,]?\s*\d+\s*[:(]', text):
        return 'article'
    if re.search(r'\b(?:19|20)\d{2}\s*;\s*\d+', text):
        return 'article'
    return tei_kind or 'other'


def _tei_kind(bibl) -> str:
    analytic = bibl.find('.//tei:analytic', NS)
    journal = bibl.find('.//tei:monogr/tei:title[@level="j"]', NS)
    book = bibl.find('.//tei:monogr/tei:title[@level="m"]', NS)
    monogr = bibl.find('.//tei:monogr', NS)
    if journal is not None:
        return 'article'
    if analytic is not None and book is not None:
        return 'chapter'
    if analytic is None and monogr is not None:
        return 'book'
    return 'other'


# 题名尾巴上粘连的预印本噪声：``. CoRR, abs/1409.0473`` / ``arXiv:1409.0473``。
# 只认带标记的形式——光秃秃的 "1409.0473" 不足以判定是编号还是标题里的数字。
_ARXIV_TAIL_RE = re.compile(
    r'(?:\s*[.,;:]\s*)?(?:CoRR\s*,?\s*abs/|arXiv\s*:\s*|arxiv\.org/abs/)'
    r'(\d{4}\.\d{4,5})(?:v\d+)?\s*$', re.I)


def _clean_title_tail(title: str) -> str:
    """去掉题名尾部粘连的 arXiv / CoRR 编号（最多清两层，防脏数据叠两遍）。"""
    text = title or ''
    for _ in range(2):
        cleaned = _ARXIV_TAIL_RE.sub('', text).strip()
        if cleaned == text:
            break
        text = cleaned
    return text


def _same_text(left: str, right: str) -> bool:
    """两段文本是否只是大小写/空白差异（用来判断 journal 是不是题名的重复）。"""
    return ' '.join((left or '').split()).casefold() == ' '.join((right or '').split()).casefold()


def _bibl_to_ref(bibl) -> dict:
    date = bibl.find('.//tei:imprint/tei:date', NS)
    year = (date.get('when') if date is not None else '') or \
        (' '.join(''.join(date.itertext()).split()) if date is not None else '')
    digits = ''.join(ch for ch in year if ch.isdigit())[:4]
    doi = ''
    for idno in bibl.findall('.//tei:idno', NS):
        if (idno.get('type') or '').lower() == 'doi':
            doi = (idno.text or '').strip().lower()   # DOI 大小写不敏感，统一小写
            break
    raw = ''
    for note in bibl.findall('.//tei:note', NS):
        if (note.get('type') or '') == 'raw_reference':
            raw = ' '.join(''.join(note.itertext()).split())
            break
    if not raw:                      # 没有原始串时用标题拼一个，至少能判类型
        raw = _text(bibl, './/tei:analytic/tei:title') or _text(bibl, './/tei:monogr/tei:title')
    # 题名：analytic 优先；为空时回退 monogr（会议论文/书/技术报告都把题名放这里）。
    # 一旦题名取自 monogr，journal 就不能再填同一个书名——那会让下游把书名当刊名，
    # 拼出"书名 + 书名"的检索式。
    title = _text(bibl, './/tei:analytic/tei:title[@level="a"]') or \
        _text(bibl, './/tei:analytic/tei:title')
    journal = _text(bibl, './/tei:monogr/tei:title[@level="j"]')
    if not title:
        # 只认 @level="m"（书/会议/报告名）或不带 level 的 monogr 题名：
        # 期刊名（@level="j"）绝不能当成题名，否则无标题体例的 Science/ACS/EMBO J
        # 条目会把刊名当标题去检索，全部落 C 档。
        for node in bibl.findall('.//tei:monogr/tei:title', NS):
            if (node.get('level') or '').casefold() == 'j':
                continue
            candidate_title = _clean_title_tail(' '.join(''.join(node.itertext()).split()))
            if candidate_title:
                title = candidate_title
                break
    if not journal:
        # 兜底刊名同样要清 arXiv 尾巴，否则"题名已清、刊名还脏"会拼出重复检索式。
        monogr_title = _clean_title_tail(_text(bibl, './/tei:monogr/tei:title'))
        journal = '' if _same_text(monogr_title, title) else monogr_title
    elif _same_text(journal, title):
        journal = ''
    return dict(
        kind=classify_kind(raw, _tei_kind(bibl)),
        authors=_authors(bibl),
        title=title,
        journal=journal,
        year=int(digits) if digits else None,
        volume=_text(bibl, './/tei:imprint/tei:biblScope[@unit="volume"]'),
        issue=_text(bibl, './/tei:imprint/tei:biblScope[@unit="issue"]'),
        pages=_pages(bibl),
        doi=doi,
        raw=raw,
    )


_CTRL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def sanitize(text: str) -> str:
    """GROBID 的 XML 输出会被控制字符打断（ParseError: invalid token），先清掉。"""
    return _CTRL_RE.sub(' ', text or '')


def parse_citations(citations: list[str], base: str = DEFAULT_BASE,
                    timeout: float = 300.0) -> list[dict]:
    """把若干条「已切好的」引文字符串交给 GROBID 做字段解析。"""
    if not citations:
        return []
    citations = [sanitize(c) for c in citations]
    body = urllib.parse.urlencode(
        [('citations', c) for c in citations] + [('includeRawCitations', '1')]
    ).encode('utf-8')
    request = urllib.request.Request(
        f'{base.rstrip("/")}/api/processCitationList', data=body,
        headers={'Content-Type': 'application/x-www-form-urlencoded',
                 'Accept': 'application/xml'})
    payload = b''
    last_error = None
    for attempt in (0, 1):                 # 500 多为偶发的模型侧异常，重试一次即可
        try:
            with _open_grobid(request, timeout) as response:
                payload = response.read()
            last_error = None
            break
        except urllib.error.HTTPError as exc:
            last_error = f'GROBID 返回 {exc.code}: {exc.read()[:200]!r}'
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f'连不上本地 GROBID（{base}），请确认本地 GROBID 服务已启动'
                f'（详见 设置→帮助与关于 的 GROBID 教程）：{exc}') from exc
        if attempt == 0:
            time.sleep(1.5)
    if last_error:
        raise RuntimeError(last_error)
    if not payload:
        return [dict(authors=[], title='', journal='', year=None, volume='', issue='',
                     pages='', doi='', raw=c) for c in citations]
    root = ET.fromstring(payload)
    refs = [_bibl_to_ref(b) for b in root.findall('.//tei:listBibl/tei:biblStruct', NS)]
    while len(refs) < len(citations):          # 个别条目 GROBID 会吞掉，保持一一对应
        refs.append(dict(authors=[], title='', journal='', year=None, volume='', issue='',
                         pages='', doi='', raw=citations[len(refs)]))
    return refs
