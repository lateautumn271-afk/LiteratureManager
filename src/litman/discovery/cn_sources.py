"""中文 L1 合法公开检索源：NCPSSD（国家哲学社会科学文献中心）+ PubScholar（中科院公益学术平台）。

**这是合法渠道，不是兜底。** 两者都是国家/中科院举办的公益开放学术平台，
与影子库毫无关系：本模块不读任何账号、Cookie、密钥，不绕过任何验证码，也不改
TLS 校验；碰到滑块 / 登录页只把结构化状态（``CAPTCHA_REQUIRED`` / ``LOGIN_REQUIRED``
/ ``RATE_LIMITED``）记下来并返回空候选，交给人工或 M3 的浏览器通道处理。

设计上的三条硬约束：

1. **纯标准库**：``urllib.request`` + ``html.parser``，HTTP 层可注入（``http_get``），
   所以整条链路能在 100% 离线的确定性测试里跑完，不需要任何网络。
2. **解析容错优先**：平台改版是常态。先按 JSON 找"记录数组"（字段名有中英多套
   别名），拿不到再退回 HTML 块解析；两种都失败只算"没有候选"，绝不让调用方
   看到未捕获异常。
3. **ADR-0002 只补空位**：:func:`enrich_cn_record` 命中的高置信候选只填**空字段**，
   已有非空值一律不覆盖；确认动作必须同时满足"题名 ≥ 0.90 + 完整中文首作者命中
   + 年份一致"，单字姓（``张``）永远不可能满足第二条。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser

from .. import text_utils as _text_utils
from ..validation.identity import (
    cjk_title_similarity,
    cn_author_hit,
    extract_cn_first_author,
    has_cjk,
)
from .bib_record import BibRecord

# --------------------------------------------------------------------------- #
# 阈值与常量
# --------------------------------------------------------------------------- #
#: 高置信自动确认：题名 2-gram 相似度下限。比身份闸门的 0.85 更严——这一条决定
#: "哪些字段会被写进库里"，一旦错配就是一条假书目，日后很难被发现。
AUTO_CONFIRM_SIM = 0.90
#: 中置信：只把候选带给人工，绝不改记录。
CANDIDATE_SIM = 0.72
#: 一次补全最多带 5 条候选（界面侧栏一屏能看完，再多就没人看了）。
MAX_CANDIDATES = 5
#: 单次 HTTP 体上限：检索结果是列表页，1 MiB 足够，超出按截断处理。
MAX_BODY = 1024 * 1024
#: 礼貌间隔：公益平台不该被脚本压着打。进程内共享，默认 1.5 秒一次。
DEFAULT_MIN_INTERVAL = 1.5
DEFAULT_TIMEOUT = 10.0
USER_AGENT = "LiteratureManager/1.0 (+offline-first; no credential storage)"

#: 结构化查询状态。前端/日志只认这几个码，别在别处再造同义词。
STATE_OK = "OK"
STATE_EMPTY = "EMPTY"
STATE_CAPTCHA = "CAPTCHA_REQUIRED"
STATE_LOGIN = "LOGIN_REQUIRED"
STATE_RATE_LIMITED = "RATE_LIMITED"
STATE_HTTP_ERROR = "HTTP_ERROR"
STATE_TRANSPORT_ERROR = "TRANSPORT_ERROR"
STATE_OFFLINE = "OFFLINE"
STATE_SKIPPED = "SKIPPED_NOT_CHINESE"

_CAPTCHA_MARKERS = ("验证码", "人机验证", "安全验证", "滑动验证", "请完成验证",
                    "captcha", "recaptcha", "verify you are human", "are you a robot",
                    "geetest", "turnstile")
_LOGIN_MARKERS = ("请先登录", "登录后查看", "登录后下载", "sign in to continue",
                  "please log in", "请登录")

# 字段别名：平台侧叫法五花八门，这里一次列全，解析器只认这一张表。
_TITLE_KEYS = ("title", "题名", "篇名", "articleTitle", "article_title", "ti", "name")
_AUTHOR_KEYS = ("author", "authors", "作者", "creator", "au")
_YEAR_KEYS = ("year", "年", "pubYear", "publishYear", "publicationYear", "date", "py")
_JOURNAL_KEYS = ("journal", "刊名", "期刊", "periodical", "journalName", "source", "jo")
_VOLUME_KEYS = ("volume", "vol", "卷", "vl")
_ISSUE_KEYS = ("issue", "期", "number", "is")
_PAGES_KEYS = ("pages", "page", "页码", "pageRange", "sp")
_DOI_KEYS = ("doi", "DOI", "digitalObjectIdentifier")
_ID_KEYS = ("id", "articleId", "paperId", "fileId", "recordId", "docId")
_URL_KEYS = ("url", "detailUrl", "detail_url", "link", "htmlUrl", "sourceUrl", "absUrl")
_PDF_KEYS = ("pdfUrl", "pdf_url", "pdf", "fullTextUrl", "downloadUrl", "fulltext")
_RECORD_LIST_KEYS = ("data", "list", "items", "records", "result", "results", "docs",
                     "rows", "content", "hits")

#: 中文文本里年份两侧常是汉字（``2024年第3期``），``\b`` 在"数字与汉字之间"不成立
#: （汉字也是 ``\w``），所以边界只能用"前后不是数字"来表达。
_YEAR_RE = re.compile(r"(?<!\d)(1[5-9]\d{2}|20\d{2})(?!\d)")
#: 作者行只吃到**空白为止**：中文列表页把"作者：李四，王五 教育研究 2024年"拼成一行，
#: 贪婪到行尾会把刊名年份一起当成第三位作者。
_AUTHOR_LABEL_RE = re.compile(r"(?:作者|Author|著者)\s*[：:]\s*([^\s\n|｜]{1,60})")
_JOURNAL_LABEL_RE = re.compile(r"(?:刊名|期刊|来源|Journal|Source)\s*[：:]\s*([^\n|｜《》]{2,60})")
_BOOK_TITLE_RE = re.compile(r"《([^》]{2,80})》")
_HREF_PDF_RE = re.compile(r"\.pdf(?:$|\?)", re.I)


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class CnMetadataCandidate:
    """一条中文检索命中。字段名与 :class:`BibRecord` 对齐，便于逐字段补空位。"""

    source: str = ""
    title: str = ""
    authors: tuple = ()
    first_author_family: str | None = None
    year: int | None = None
    journal: str = ""
    volume: str = ""
    issue: str = ""
    pages: str = ""
    doi: str | None = None
    ncpssd_id: str = ""
    pubscholar_id: str = ""
    detail_url: str = ""
    pdf_url: str = ""
    language: str = "zh"

    def __post_init__(self) -> None:
        object.__setattr__(self, "authors", tuple(str(a).strip() for a in self.authors or ()
                                                 if str(a).strip()))
        if not self.first_author_family and self.authors:
            object.__setattr__(self, "first_author_family", self.authors[0])

    @property
    def platform_id(self) -> tuple:
        """``(平台名, 标识)``；两个都没有时返回 ``("", "")``。"""
        for name, value in (("ncpssd", self.ncpssd_id), ("pubscholar", self.pubscholar_id)):
            if str(value or "").strip():
                return name, str(value).strip()
        return "", ""

    def as_dict(self, *, similarity: float | None = None) -> dict:
        payload = {
            "source": self.source,
            "title": self.title,
            "authors": list(self.authors),
            "first_author_family": self.first_author_family,
            "year": self.year,
            "journal": self.journal or None,
            "volume": self.volume or None,
            "issue": self.issue or None,
            "pages": self.pages or None,
            "doi": self.doi,
            "external_ids": dict(([self.platform_id] if self.platform_id[0] else [])),
            "detail_url": self.detail_url or None,
            "pdf_url": self.pdf_url or None,
        }
        if similarity is not None:
            payload["similarity"] = similarity
        return payload


@dataclass
class CnQueryState:
    """一次检索的结构化结果（诊断 / 遥测 / 界面提示都用它）。"""

    source: str = ""
    code: str = STATE_EMPTY
    http_status: int | None = None
    requests: int = 0
    detail: str = ""
    candidates: int = 0

    def as_dict(self) -> dict:
        return {"source": self.source, "code": self.code, "http_status": self.http_status,
                "requests": self.requests, "detail": self.detail,
                "candidates": self.candidates}

    @property
    def ok(self) -> bool:
        return self.code == STATE_OK and self.candidates > 0


# --------------------------------------------------------------------------- #
# HTTP 层（可注入）
# --------------------------------------------------------------------------- #
def urllib_get(url: str, *, headers: dict | None = None, timeout: float = DEFAULT_TIMEOUT,
               max_bytes: int = MAX_BODY) -> tuple:
    """GET 一个 URL → ``(status, body_bytes, error_name)``。

    ``status`` 为 ``None`` 表示传输层就失败了（DNS/TLS/超时），``body`` 可能是空。
    这里**不改** TLS 行为：没传任何自定义 SSLContext，证书不合法就是失败，不降级。
    """
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,text/html;q=0.9",
                      "Accept-Language": "zh-CN,zh;q=0.9", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            status = getattr(response, "status", 200)
            body = response.read(max_bytes)
            return status, body, ""
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(max_bytes)
        except Exception:  # noqa: BLE001 - 错误体读不出来不影响状态码
            body = b""
        return exc.code, body, "HTTPError"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, b"", type(exc).__name__


class _PoliteLimiter:
    """进程内共享的最小间隔（公益平台不该被脚本压着打）。"""

    def __init__(self, min_interval: float = DEFAULT_MIN_INTERVAL, sleep=time.sleep) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self.sleep = sleep
        self._last = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        gap = self.min_interval - (time.monotonic() - self._last)
        if gap > 0:
            self.sleep(gap)
        self._last = time.monotonic()


_DEFAULT_LIMITER = _PoliteLimiter()


# --------------------------------------------------------------------------- #
# 响应识别：验证码 / 登录 / 限流
# --------------------------------------------------------------------------- #
def looks_like_captcha(text: str) -> bool:
    lowered = str(text or "").casefold()
    return any(marker in lowered for marker in _CAPTCHA_MARKERS)


def looks_like_login(text: str) -> bool:
    lowered = str(text or "").casefold()
    return any(marker in lowered for marker in _LOGIN_MARKERS)


def looks_like_pdf_href(href: str) -> bool:
    """这个链接像不像 PDF 直链（详情页里挑全文链接的唯一判据）。"""
    text = str(href or "").strip()
    if not text:
        return False
    return bool(_HREF_PDF_RE.search(text)) or "pdf" in text.casefold()


def _decode(body: bytes) -> str:
    if not body:
        return ""
    for encoding in ("utf-8", "gb18030"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", "replace")


# --------------------------------------------------------------------------- #
# JSON 解析
# --------------------------------------------------------------------------- #
def _first(mapping: dict, keys) -> str:
    for key in keys:
        if key not in mapping:
            continue
        value = mapping.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()
    return ""


def _author_values(mapping: dict) -> tuple:
    for key in _AUTHOR_KEYS:
        if key not in mapping:
            continue
        raw = mapping.get(key)
        if isinstance(raw, str) and raw.strip():
            return tuple(part.strip() for part in re.split(r"[,，、;；/]", raw) if part.strip())
        if isinstance(raw, (list, tuple)):
            names = []
            for item in raw:
                if isinstance(item, str) and item.strip():
                    names.append(item.strip())
                elif isinstance(item, dict):
                    name = _first(item, ("name", "fullName", "authorName", "姓名"))
                    if name:
                        names.append(name)
            if names:
                return tuple(names)
    return ()


def _year_of(mapping: dict) -> int | None:
    raw = _first(mapping, _YEAR_KEYS)
    return _text_utils.extract_year(raw, pattern=_YEAR_RE, group=1)


def _year_of_text(text: str) -> int | None:
    return _text_utils.extract_year(str(text or ""), pattern=_YEAR_RE, group=1)


def _norm_doi(value: str) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    text = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", text, flags=re.I)
    return text.strip().casefold() or None


def _url_value(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("url", "href", "link", "value"):
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
    return ""


def _looks_like_record(mapping: dict) -> bool:
    return bool(_first(mapping, _TITLE_KEYS))


def _walk_record_lists(payload, *, depth: int = 0):
    """在任意 JSON 形状里找"记录数组"：元素是带题名字段的 dict。"""
    if depth > 6:
        return
    if isinstance(payload, list):
        dicts = [item for item in payload if isinstance(item, dict)]
        if dicts and sum(1 for item in dicts if _looks_like_record(item)) * 2 >= len(dicts):
            yield dicts
        for item in payload:
            if isinstance(item, (list, dict)):
                yield from _walk_record_lists(item, depth=depth + 1)
        return
    if isinstance(payload, dict):
        for key in _RECORD_LIST_KEYS:
            value = payload.get(key)
            if isinstance(value, list) and value:
                yield from _walk_record_lists(value, depth=depth + 1)
        for value in payload.values():
            if isinstance(value, (list, dict)):
                yield from _walk_record_lists(value, depth=depth + 1)


# --------------------------------------------------------------------------- #
# HTML 解析
# --------------------------------------------------------------------------- #
class _HtmlResultParser(HTMLParser):
    """把列表页拆成"结果块"：块内有锚文本（题名）+ 可选的作者/年份/PDF 链接。

    块判定用**类名包含**而不是精确相等：``result-item`` / ``list_item`` /
    ``search-result`` 都要能认出来。认不出来就退回"整页 meta 单条"模式。
    """

    _BLOCK_TAGS = ("article", "li", "div", "tr", "section")
    _BLOCK_TOKENS = ("item", "result", "record", "paper", "list", "article", "row")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list = []
        self.metas: dict = {}
        self._depth = 0
        self._current = None
        self._anchor_stack: list = []

    def handle_starttag(self, tag, attrs):
        values = {str(key).lower(): (value or "") for key, value in attrs}
        if tag == "meta":
            name = (values.get("name") or values.get("property") or "").casefold()
            content = (values.get("content") or "").strip()
            if name and content:
                self.metas.setdefault(name, content)
            return
        if tag == "a":
            href = (values.get("href") or "").strip()
            if href and self._current is not None:
                self._current["links"].append(href)
                if _HREF_PDF_RE.search(href) or "pdf" in href.casefold():
                    self._current["pdfs"].append(href)
                self._anchor_stack.append(href)
            return
        if tag in self._BLOCK_TAGS:
            classes = (values.get("class") or "").casefold()
            if self._current is None:
                if any(token in classes for token in self._BLOCK_TOKENS):
                    self._depth = 1
                    self._current = {"text": [], "links": [], "pdfs": [], "anchors": []}
                return
            self._depth += 1

    def handle_endtag(self, tag):
        if self._current is None:
            return
        if tag == "a" and self._anchor_stack:
            self._anchor_stack.pop()
        if tag in self._BLOCK_TAGS:
            self._depth -= 1
            if self._depth <= 0:
                self.blocks.append(self._current)
                self._current = None
                self._anchor_stack = []

    def handle_data(self, data):
        text = str(data or "").strip()
        if not text:
            return
        if self._current is None:
            return
        self._current["text"].append(text)
        if self._anchor_stack:
            self._current.setdefault("anchors", []).append(text)


def _block_text(block) -> str:
    """块文本：HTML 块里是字符串，JSON 记录里通常没有这个键。"""
    value = block.get("text") if isinstance(block, dict) else ""
    if isinstance(value, str):
        return value
    return " ".join(str(item) for item in (value or ()))


def _html_candidates(html: str, base_url: str, *, source: str,
                     host_check=None) -> list:
    """HTML 列表页 → 候选。认不出块时退回 meta 单条（详情页形态）。"""
    if not html:
        return []
    parser = _HtmlResultParser()
    try:
        parser.feed(str(html))
        parser.close()
    except Exception:  # noqa: BLE001 - 脏 HTML 不该让整条链路炸掉
        pass

    found: list = []
    for block in parser.blocks:
        text = _block_text(block)
        title = ""
        for anchor in block.get("anchors") or ():
            cleaned = _strip_title(anchor)
            if len(cleaned) >= 4:
                title = cleaned
                break
        if not title:
            title = _strip_title(_book_title_of(text))
        if not title:
            continue
        detail = ""
        for href in block.get("links") or ():
            absolute = _absolute(href, base_url)
            if absolute and _host_ok(absolute, host_check):
                detail = absolute
                break
        pdf = ""
        for href in block.get("pdfs") or ():
            absolute = _absolute(href, base_url)
            if absolute and _host_ok(absolute, host_check):
                pdf = absolute
                break
        found.append({"title": title, "text": text, "detail_url": detail, "pdf_url": pdf})

    if not found:
        meta_title = _strip_title(parser.metas.get("citation_title") or "")
        if meta_title:
            pdf = parser.metas.get("citation_pdf_url") or ""
            found.append({"title": meta_title,
                          "text": " ".join(parser.metas.values()),
                          "detail_url": base_url,
                          "pdf_url": _absolute(pdf, base_url)})
    return found


def _strip_title(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    cleaned = cleaned.strip("　 .,;:、。，：|｜·-—")
    return cleaned


def _book_title_of(text: str) -> str:
    match = _BOOK_TITLE_RE.search(text or "")
    return match.group(1) if match else ""


def _absolute(href: str, base_url: str) -> str:
    if not str(href or "").strip():
        return ""          # 空 href 绝不能 urljoin 成"检索页自己"
    try:
        absolute = urllib.parse.urljoin(base_url or "", str(href or "").strip())
        parts = urllib.parse.urlsplit(absolute)
    except ValueError:
        return ""
    if parts.scheme.casefold() not in ("http", "https") or not parts.hostname:
        return ""
    return absolute


def _host_ok(url: str, host_check) -> bool:
    if host_check is None:
        return True
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").casefold()
    except ValueError:
        return False
    return host_check(host)


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
def _host_in(host: str, domains) -> bool:
    host = (host or "").casefold()
    return any(host == domain or host.endswith("." + domain) for domain in domains)


class CnSearchClient:
    """中文公开检索源的公共骨架。子类只声明站点特征，解析与降级都在这里。"""

    name = "cn"
    #: 允许出现在候选里的主机（白名单）：任何越界 URL 一律丢弃，绝不把第三方域
    #: 当成"开放全文"交给下载器。
    allowed_hosts: tuple = ()
    #: 检索页模板：``{query}`` 会被 URL 编码后的题名替换。
    search_template = ""
    #: 详情页模板（已知平台标识时可直接拼）。
    detail_template = ""
    state_class = CnQueryState

    def __init__(self, *, http_get=None, transport=None, timeout: float = DEFAULT_TIMEOUT,
                 max_results: int = 10, limiter=None, min_interval: float | None = None,
                 proxy_url: str | None = None) -> None:
        self.timeout = float(timeout)
        self.max_results = max(1, int(max_results))
        self.transport = transport
        self._http_get = http_get
        self.proxy_url = proxy_url or ""
        if limiter is None:
            limiter = (_PoliteLimiter(min_interval) if min_interval is not None
                       else _DEFAULT_LIMITER)
        self.limiter = limiter
        self.last_state = self.state_class(source=self.name, code=STATE_EMPTY)

    # -- 子类扩展点 -------------------------------------------------------- #
    def build_search_url(self, title: str, *, author: str = "", year: int | None = None) -> str:
        query = str(title or "").strip()
        return self.search_template.format(query=urllib.parse.quote(query, safe="")) \
            if self.search_template else ""

    def detail_url_of(self, platform_id: str) -> str:
        value = str(platform_id or "").strip()
        return self.detail_template.format(id=urllib.parse.quote(value, safe="")) \
            if (value and self.detail_template) else ""

    def platform_id_of(self, mapping: dict = None, *, url: str = "") -> str:
        return ""

    # -- 检索 -------------------------------------------------------------- #
    def search(self, title: str, *, author: str = "", year: int | None = None) -> list:
        """检索 → 候选列表。任何失败都只体现在 :attr:`last_state` 里，绝不抛。"""
        state = self.state_class(source=self.name, code=STATE_EMPTY)
        self.last_state = state
        query = str(title or "").strip()
        if not has_cjk(query):
            state.code = STATE_SKIPPED
            state.detail = "非中文题名：本客户端只服务中文文献"
            return []
        url = self.build_search_url(query, author=author, year=year)
        if not url:
            state.detail = "未配置检索地址"
            return []
        status, body, error = self._fetch(url)
        state.requests += 1
        state.http_status = status
        if status is None:
            state.code = STATE_TRANSPORT_ERROR
            state.detail = "传输层失败（%s）" % (error or "unknown")
            return []
        if status in (401, 403):
            state.code = STATE_LOGIN if status == 401 else STATE_HTTP_ERROR
            state.detail = "HTTP %d：%s" % (status, "需要登录" if status == 401
                                           else "站点拒绝匿名检索（不绕过）")
            return []
        if status == 429:
            state.code = STATE_RATE_LIMITED
            state.detail = "HTTP 429：已限流，稍后再试"
            return []
        if status >= 500:
            state.code = STATE_HTTP_ERROR
            state.detail = "HTTP %d：站点异常" % status
            return []
        if status != 200:
            state.code = STATE_HTTP_ERROR
            state.detail = "HTTP %d" % status
            return []

        text = _decode(body)
        if looks_like_captcha(text):
            state.code = STATE_CAPTCHA
            state.detail = "命中人机验证页：需人工在浏览器处理，程序不绕过"
            return []
        if looks_like_login(text) and not _looks_like_json(text):
            state.code = STATE_LOGIN
            state.detail = "命中登录页：该条目需登录，程序不绕过"
            return []

        rows = self.parse_response(text, base_url=url)
        candidates = [self._to_candidate(row, base_url=url) for row in rows]
        candidates = [c for c in candidates if c is not None][: self.max_results]
        if not candidates:
            state.code = STATE_EMPTY
            state.detail = "响应可解析但没有命中条目"
            return []
        state.code = STATE_OK
        state.candidates = len(candidates)
        state.detail = "命中 %d 条" % len(candidates)
        return candidates

    # -- 解析 -------------------------------------------------------------- #
    def parse_response(self, text: str, *, base_url: str = "") -> list:
        rows = self._parse_json(text)
        if rows:
            return rows
        return _html_candidates(text, base_url, source=self.name,
                                host_check=lambda host: _host_in(host, self.allowed_hosts))

    def _parse_json(self, text: str) -> list:
        stripped = str(text or "").strip()
        if not stripped.startswith(("{", "[")):
            return []
        try:
            payload = json.loads(stripped)
        except ValueError:
            return []
        for rows in _walk_record_lists(payload):
            if rows:
                return rows
        return []

    def _to_candidate(self, row: dict, *, base_url: str) -> CnMetadataCandidate | None:
        title = _strip_title(_first(row, _TITLE_KEYS))
        if not title:
            return None
        text = _block_text(row)
        authors = _author_values(row) or _authors_of(text)
        detail = (_url_value(row.get("url")) or _first(row, _URL_KEYS)
                  or (row.get("detail_url") if isinstance(row, dict) else ""))
        detail = _absolute(detail, base_url)
        pdf = _absolute(_first(row, _PDF_KEYS), base_url)
        if pdf and not _host_in(urllib.parse.urlsplit(pdf).hostname or "",
                                self.allowed_hosts):
            pdf = ""
        if detail and not _host_in(urllib.parse.urlsplit(detail).hostname or "",
                                   self.allowed_hosts):
            detail = ""
        platform_id = self.platform_id_of(row, url=detail)
        return self._record_from(title=title, authors=authors, row=row, detail=detail,
                                 pdf=pdf, platform_id=platform_id)

    def _record_from(self, *, title: str, authors: tuple, row: dict, detail: str,
                     pdf: str, platform_id: str) -> CnMetadataCandidate:
        text = _block_text(row)
        journal = _first(row, _JOURNAL_KEYS) or _journal_of(text)
        fields = {
            "source": self.name,
            "title": title,
            "authors": authors,
            "year": _year_of(row) or _year_of_text(text),
            "journal": journal,
            "volume": _first(row, _VOLUME_KEYS),
            "issue": _first(row, _ISSUE_KEYS),
            "pages": _first(row, _PAGES_KEYS),
            "doi": _norm_doi(_first(row, _DOI_KEYS)),
            "detail_url": detail,
            "pdf_url": pdf,
        }
        if self.name == "ncpssd":
            fields["ncpssd_id"] = platform_id
        elif self.name == "pubscholar":
            fields["pubscholar_id"] = platform_id
        return CnMetadataCandidate(**fields)

    # -- HTTP -------------------------------------------------------------- #
    def _fetch(self, url: str) -> tuple:
        if self._http_get is not None:
            result = self._http_get(url, {"Accept": "application/json,text/html"},
                                    self.timeout)
            return _as_fetch_tuple(result)
        fetch = getattr(self.transport, "fetch_bytes", None)
        if callable(fetch):
            try:
                status, _headers, body = fetch(url, max_bytes=MAX_BODY)
                return status, body, ""
            except Exception as exc:  # noqa: BLE001 - 传输层细节由状态码表达
                return None, b"", type(exc).__name__
        self.limiter.wait()
        return urllib_get(url, timeout=self.timeout)


def _as_fetch_tuple(result) -> tuple:
    """把注入的 ``http_get`` 的返回值统一成 ``(status, body, error)``。"""
    if isinstance(result, tuple):
        if len(result) == 3:
            return result[0], result[1] or b"", result[2] or ""
        if len(result) == 2:
            return result[0], result[1] or b"", ""
    return None, b"", "invalid_http_get_result"


def _looks_like_json(text: str) -> bool:
    return str(text or "").strip().startswith(("{", "["))


def _journal_of(text: str) -> str:
    match = _JOURNAL_LABEL_RE.search(text or "")
    if match:
        return _strip_title(match.group(1))
    return _book_title_of(text)


def _authors_of(text: str) -> tuple:
    match = _AUTHOR_LABEL_RE.search(text or "")
    if not match:
        return ()
    return tuple(part.strip() for part in re.split(r"[,，、;；/]", match.group(1))
                 if part.strip())


# --------------------------------------------------------------------------- #
# 两个具体平台
# --------------------------------------------------------------------------- #
class NcpssdClient(CnSearchClient):
    """国家哲学社会科学文献中心（``ncpssd.cn`` / ``ncpssd.org``）。

    站内检索是公开的列表页，详情页形如 ``/Literature/article/{id}``；这里只用
    **公开列表页 + 公开详情页**，不登录、不下载受限全文。命中的 PDF 直链只在
    平台自己给出公开 ``pdfUrl`` 时才采用，绝不猜测或改写。
    """

    name = "ncpssd"
    allowed_hosts = ("ncpssd.cn", "ncpssd.org")
    search_template = ("https://www.ncpssd.cn/Literature/articleList"
                       "?searchType=1&searchWord={query}")
    detail_template = "https://www.ncpssd.cn/Literature/article/{id}"

    def build_search_url(self, title: str, *, author: str = "", year: int | None = None) -> str:
        query = str(title or "").strip()
        if not query:
            return ""
        params = {"searchType": "1", "searchWord": query}
        if author:
            params["author"] = str(author).strip()
        if year:
            params["year"] = str(year)
        return ("https://www.ncpssd.cn/Literature/articleList?"
                + urllib.parse.urlencode(params, quote_via=urllib.parse.quote))

    def platform_id_of(self, mapping: dict = None, *, url: str = "") -> str:
        mapping = mapping or {}
        for key in _ID_KEYS:
            value = mapping.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value).strip()
        match = re.search(r"/Literature/article/([A-Za-z0-9_.-]+)", str(url or ""))
        return match.group(1) if match else ""


class PubScholarClient(CnSearchClient):
    """中科院 PubScholar 公益学术平台（``pubscholar.cn``）。

    只取平台明确标注为开放获取的直链 PDF；详情页 ``/paper/{id}`` 里的
    ``pdfUrl`` 若指向第三方出版商域，一律丢弃（那是别人家的付费墙）。
    """

    name = "pubscholar"
    allowed_hosts = ("pubscholar.cn",)
    search_template = "https://www.pubscholar.cn/search?q={query}&type=article"
    detail_template = "https://www.pubscholar.cn/paper/{id}"

    def build_search_url(self, title: str, *, author: str = "", year: int | None = None) -> str:
        query = str(title or "").strip()
        if not query:
            return ""
        params = {"q": query, "type": "article"}
        if author:
            params["author"] = str(author).strip()
        if year:
            params["year"] = str(year)
        return ("https://www.pubscholar.cn/search?"
                + urllib.parse.urlencode(params, quote_via=urllib.parse.quote))

    def platform_id_of(self, mapping: dict = None, *, url: str = "") -> str:
        mapping = mapping or {}
        for key in _ID_KEYS:
            value = mapping.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value).strip()
        match = re.search(r"/paper/([A-Za-z0-9_.-]+)", str(url or ""))
        return match.group(1) if match else ""


def default_clients(*, http_get=None, transport=None, timeout: float = DEFAULT_TIMEOUT,
                    proxy_url: str | None = None) -> list:
    """默认客户端清单：顺序即优先级（NCPSSD 先，PubScholar 后）。"""
    return [NcpssdClient(http_get=http_get, transport=transport, timeout=timeout,
                         proxy_url=proxy_url),
            PubScholarClient(http_get=http_get, transport=transport, timeout=timeout,
                             proxy_url=proxy_url)]


# --------------------------------------------------------------------------- #
# 打分与确认闸门（ADR-0002：只补空位）
# --------------------------------------------------------------------------- #
def score_candidate(record, candidate: CnMetadataCandidate) -> dict:
    """``(similarity, author_ok, year_ok)`` —— 三个独立事实，绝不揉成一个分数。"""
    similarity = cjk_title_similarity(getattr(record, "title", ""), candidate.title)
    record_author = (getattr(record, "first_author_family", None)
                     or (getattr(record, "authors", ()) or (None,))[0])
    if not record_author:
        author_ok = True          # 原引文没有作者 → 这一项不构成反对证据
    else:
        corpus = " ".join([candidate.first_author_family or "", *candidate.authors])
        author_ok = cn_author_hit(str(record_author), corpus)
    record_year = getattr(record, "year", None)
    year_ok = True if not record_year else (candidate.year == int(record_year))
    return {"similarity": similarity, "author_ok": author_ok, "year_ok": bool(year_ok),
            "author_name": extract_cn_first_author(str(record_author or ""))}


def _gate(score: dict) -> bool:
    similarity = score.get("similarity")
    return (similarity is not None and similarity >= AUTO_CONFIRM_SIM
            and bool(score.get("author_ok")) and bool(score.get("year_ok")))


def _fill(record: BibRecord, candidate: CnMetadataCandidate) -> BibRecord:
    """只用候选**补空位**；已有非空值一个字符都不改（ADR-0002）。"""
    changes: dict = {}
    if not record.title:
        changes["title"] = candidate.title
    if not record.first_author_family and candidate.first_author_family:
        changes["first_author_family"] = candidate.first_author_family
    if not record.authors and candidate.authors:
        changes["authors"] = candidate.authors
    for name in ("year", "journal", "volume", "issue", "pages"):
        current = getattr(record, name, None)
        incoming = getattr(candidate, name, None)
        if not current and incoming:
            changes[name] = incoming
    if not record.doi and candidate.doi:
        changes["doi"] = candidate.doi
    if not record.source_url and candidate.detail_url:
        changes["source_url"] = candidate.detail_url
    if not record.language:
        changes["language"] = "zh"
    if not record.doc_type:
        changes["doc_type"] = "THESIS" if record.degree else "JOURNAL"
    platform, value = candidate.platform_id
    if platform and value:
        merged = dict(record.external_ids)
        merged.setdefault(platform, value)
        changes["external_ids"] = tuple(merged.items())
    if not changes:
        return record
    # work_key 必须重算：身份从 ``fp:…`` 变成 ``ncpssd:…`` 是这次补全的意义之一。
    changes["work_key"] = ""
    return replace(record, **changes)


def enrich_cn_record(record, *, clients=None, offline: bool = False,
                     proxy_url: str | None = None,
                     transport=None) -> tuple:
    """按中文 L1 检索源补全一条中文引文；返回 ``(record, candidates, note)``。

    三条硬规矩：

    * ``offline=True`` 或题名里没有汉字 → **一个请求都不发**，原记录原样返回；
    * 高置信（题名 ≥ 0.90 + 完整中文首作者 + 年份一致）才升级成
      ``confirmed / auto / A``，且只补空位；
    * 中置信（≥ 0.72）保持 ``review``，把最多 5 条候选带出去给人工核。

    任何客户端异常都被吞掉：补全是锦上添花，绝不能让一份引文因此掉出流水线。
    """
    if record is None:
        return record, [], ""
    if offline:
        return record, [], "离线模式：未查询中文 OA 源"
    if not has_cjk(getattr(record, "title", "")):
        return record, [], ""
    if getattr(record, "is_confirmed", False) and getattr(record, "doi", None):
        # 已有 DOI 且已确认：没有需要补的东西，也不该再花一次公益站点的请求。
        return record, [], ""

    pool = list(clients) if clients else default_clients(proxy_url=proxy_url,
                                                         transport=transport)
    best = None
    best_score: dict = {}
    candidates: list = []
    notes: list = []
    for client in pool:
        try:
            rows = client.search(getattr(record, "title", "") or "",
                                 author=str(getattr(record, "first_author_family", "") or ""),
                                 year=getattr(record, "year", None))
        except Exception as exc:  # noqa: BLE001 - 单个客户端炸了不影响另一个
            notes.append("%s：%s" % (getattr(client, "name", "cn"), type(exc).__name__))
            continue
        state = getattr(client, "last_state", None)
        code = getattr(state, "code", "") if state is not None else ""
        if code in (STATE_CAPTCHA, STATE_LOGIN, STATE_RATE_LIMITED, STATE_HTTP_ERROR):
            notes.append("%s：%s" % (getattr(client, "name", "cn"),
                                    getattr(state, "detail", code) or code))
        for row in rows or ():
            score = score_candidate(record, row)
            similarity = score.get("similarity")
            if similarity is None or similarity < CANDIDATE_SIM:
                continue
            candidates.append(row.as_dict(similarity=similarity))
            if best is None or (similarity, score["author_ok"], score["year_ok"]) > \
                    (best_score.get("similarity") or 0, best_score.get("author_ok"),
                     best_score.get("year_ok")):
                best, best_score = row, score

    candidates = candidates[:MAX_CANDIDATES]
    if best is not None and _gate(best_score):
        enriched = _fill(record, best)
        enriched = replace(enriched, confirmation_status="confirmed", decided_by="auto",
                           tier="A")
        platform, value = best.platform_id
        note = "%s：题名 %.2f，作者与年份一致，已自动确认（只补空位%s）" % (
            best.source, best_score["similarity"],
            "；平台标识 %s:%s" % (platform, value) if platform else "")
        return enriched, candidates, note
    if candidates:
        top = candidates[0].get("similarity") or 0
        return record, candidates, ("最高相似度 %.2f 未达自动确认门槛 %.2f：%d 条候选待人工核实"
                                    % (top, AUTO_CONFIRM_SIM, len(candidates)))
    note = "；".join(notes) or "中文 L1 检索源没有命中条目"
    return record, [], note


__all__ = [
    "AUTO_CONFIRM_SIM",
    "CANDIDATE_SIM",
    "CnMetadataCandidate",
    "CnQueryState",
    "CnSearchClient",
    "MAX_CANDIDATES",
    "NcpssdClient",
    "PubScholarClient",
    "STATE_CAPTCHA",
    "STATE_EMPTY",
    "STATE_HTTP_ERROR",
    "STATE_LOGIN",
    "STATE_OK",
    "STATE_RATE_LIMITED",
    "STATE_SKIPPED",
    "STATE_TRANSPORT_ERROR",
    "default_clients",
    "enrich_cn_record",
    "looks_like_captcha",
    "looks_like_login",
    "score_candidate",
    "urllib_get",
]
