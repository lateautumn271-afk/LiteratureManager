"""Stage-2 中文 L1 合法 OA 下载适配器：NCPSSD / PubScholar。

**两条硬红线，都写进代码而不是文档里：**

1. **零拖慢英文文献。** 两个适配器在 :meth:`query` 的第一件事就是
   :func:`is_chinese_target`；不是中文目标就立刻返回 ``SKIPPED_NOT_CHINESE``——
   **一个 HTTP 请求都不发**。英文 Stage-2 的源序、候选、遥测语义因此一位不变。
2. **绝不绕过任何门。** 命中验证码回 ``CAPTCHA_REQUIRED``、命中登录页回
   ``LOGIN_REQUIRED``、被限流回 ``RATE_LIMITED``，都不重试、不识别、不伪造
   Cookie。条目干净地落进 Stage-3 待补齐（M3 的浏览器通道或人工）。

两者都是 **L1**：``tier = "L1"``、``last_resort = False``、且名字不在
``portable.LAST_RESORT_SOURCES`` 里。L2 仍然恒排链尾（``SourceChain`` 保证）。

下载链只管"给我候选 PDF 直链"，身份核验仍由 ``validation.identity``（Wave 35A
加固过的 CJK 闸门）与 ``archive_verified`` 负责：候选命中不等于归档成功。
"""

from __future__ import annotations

import urllib.parse

from ..validation.identity import has_cjk
from .sources import Candidate, SourceResult

PLUGIN_API_VERSION = 1

#: 链上这两个源的名字（顺序即优先级）。
CN_SOURCE_NAMES = ("ncpssd", "pubscholar")

#: ``job_items.doi_key`` / ``works.fingerprint`` 里代表"中文平台身份"的前缀。
CHINESE_KEY_PREFIXES = ("cnki:", "wanfang:", "vip:", "cqvip:", "cstr:",
                        "ncpssd:", "pubscholar:")

#: 从检索命中直接当下载目标的门槛：比元数据自动确认的 0.90 略松一点，
#: 因为下载后还有 ``identity`` 的 CJK 闸门会把关——但 0.88 以下基本就是另一篇了。
DOWNLOAD_MIN_SIM = 0.88

#: 单次查询最多为几条命中各打一次详情页（每篇多一个往返，值得克制）。
MAX_DETAIL_FETCHES = 2
#: 单次查询最多返回几条候选（Stage-2 还有 MAX_MIRRORS 兜着）。
MAX_CANDIDATES = 6


def _manifest(name: str, display_name: str, description: str, homepage: str) -> dict:
    return {
        "api_version": PLUGIN_API_VERSION,
        "name": name,
        "display_name": display_name,
        "version": "1.0",
        "description": description,
        "required_env": [],
        "optional_env": [],
        "homepage": homepage,
    }


# --------------------------------------------------------------------------- #
# 中文目标判定（唯一的"要不要花一次请求"闸门）
# --------------------------------------------------------------------------- #
def _text_of(target, name: str) -> str:
    value = getattr(target, name, None)
    return str(value or "").strip()


def is_chinese_target(target) -> bool:
    """这条目标是不是中文文献？**非中文一律零请求跳过。**

    四个信号任一成立即算中文（顺序即成本：纯字符串判断，不碰网络）：

    * 题名里有汉字；
    * ``language == "zh"``；
    * ``doi`` / ``work_key`` 是中文平台命名空间键（``cnki:`` / ``ncpssd:`` …）；
    * ``external_ids`` 里有中文平台标识。
    """
    if target is None:
        return False
    if has_cjk(_text_of(target, "title")):
        return True
    if _text_of(target, "language").casefold() == "zh":
        return True
    for name in ("doi", "work_key", "item_key", "key"):
        key = _text_of(target, name).casefold()
        if key and key.startswith(CHINESE_KEY_PREFIXES):
            return True
    external = getattr(target, "external_ids", None)
    if isinstance(external, dict):
        if any(str(k or "").casefold() in ("cnki", "wanfang", "cqvip", "vip",
                                          "ncpssd", "pubscholar", "cstr")
               for k in external.keys()):
            return True
    elif isinstance(external, (list, tuple)):
        for item in external:
            name = ""
            if isinstance(item, (list, tuple)) and item:
                name = str(item[0] or "")
            if name.casefold() in ("cnki", "wanfang", "cqvip", "vip", "ncpssd",
                                   "pubscholar", "cstr"):
                return True
    return False


def external_id_of(target, name: str) -> str:
    """从 ``target.external_ids`` 取某个平台的标识（dict / 键值对列表都认）。"""
    external = getattr(target, "external_ids", None)
    wanted = str(name or "").casefold()
    aliases = {"cqvip": {"cqvip", "vip", "vip_id", "cqvip_id"},
               "vip": {"cqvip", "vip", "vip_id"},
               "ncpssd": {"ncpssd", "ncpssd_id"},
               "pubscholar": {"pubscholar", "pubscholar_id"}}
    accepted = aliases.get(wanted, {wanted})
    pairs = []
    if isinstance(external, dict):
        pairs = list(external.items())
    elif isinstance(external, (list, tuple)):
        for item in external:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                pairs.append((item[0], item[1]))
            elif isinstance(item, dict):
                pairs.extend(item.items())
    for key, value in pairs:
        if str(key or "").casefold() in accepted and str(value or "").strip():
            return str(value).strip()
    return ""


# --------------------------------------------------------------------------- #
# 适配器
# --------------------------------------------------------------------------- #
class _CnOaAdapter:
    """两个中文源共用的骨架：判定 → 已知标识直连 → 题名检索 → 候选封装。"""

    name = "cn_oa"
    tier = "L1"
    last_resort = False
    session_source = None          # 由子类填：cn_sources 里的客户端类名
    PLUGIN_MANIFEST: dict = {}

    def __init__(self, transport=None, *, client=None, enabled: bool = True,
                 timeout: float = 10.0, proxy_url: str | None = None) -> None:
        self.transport = transport
        self._client = client
        self.enabled = bool(enabled)
        self.timeout = float(timeout)
        self.proxy_url = proxy_url

    # -- 客户端（惰性：不用中文目标时连模块都不导入）------------------------- #
    @property
    def client(self):
        if self._client is None:
            from ..discovery import cn_sources as _cs

            cls = getattr(_cs, self.session_source or "")
            self._client = cls(transport=self.transport, timeout=self.timeout,
                               proxy_url=self.proxy_url)
        return self._client

    # -- SourceChain 契约 -------------------------------------------------- #
    def fetch(self, *, doi: str = "", target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        """链上调用入口：**只认中文平台命名空间键**，其余一律零请求跳过。

        真实的中文检索发生在 :meth:`query`（orchestrator 用 ``WorkTarget`` 调用），
        因为链契约只传 ``doi``，而中文条目往往连 DOI 都没有。
        """
        key = str(doi or "").strip()
        folded = key.casefold()
        if not folded or not folded.startswith(self.name + ":"):
            return SourceResult(self.name, "SKIPPED_NOT_CHINESE", [],
                                "非中文平台标识（%s）：零请求跳过" % (key or "空"),
                                skipped=True)
        platform_id = key.split(":", 1)[1].strip()
        if not platform_id:
            return SourceResult(self.name, "NO_CANDIDATE", [], "平台标识为空", skipped=True)
        rows = self._candidates_from_detail(self._detail_url(platform_id), platform_id)
        if not rows:
            state = getattr(self.client, "last_state", None)
            code = getattr(state, "code", "") if state is not None else ""
            return SourceResult(self.name, code or "NO_CANDIDATE", [],
                                getattr(state, "detail", "") or "详情页没有公开 PDF 直链",
                                http_status=getattr(state, "http_status", None))
        return SourceResult(self.name, "CANDIDATES", rows, "按平台标识命中公开全文")

    # -- orchestrator 契约 -------------------------------------------------- #
    def query(self, target) -> SourceResult:
        """按 ``WorkTarget`` 检索并给出候选 PDF。非中文目标：零请求。"""
        if not is_chinese_target(target):
            return SourceResult(self.name, "SKIPPED_NOT_CHINESE", [],
                                "非中文目标：不发请求（英文链路零拖慢）", skipped=True)
        if not getattr(self, "enabled", True):
            return SourceResult(self.name, "SKIPPED_DISABLED", [], "来源已停用", skipped=True)

        title = _text_of(target, "title")
        author = _text_of(target, "first_author_family")
        year = getattr(target, "year", None) or None

        rows: list = []
        # 路径 1：已知平台标识 → 直接开详情页（一次往返，不需要先检索）。
        known = external_id_of(target, self.name)
        if known:
            rows = self._candidates_from_detail(self._detail_url(known), known)
            if rows:
                return SourceResult(self.name, "CANDIDATES", rows,
                                    "按已知平台标识命中公开全文")

        # 路径 2：已给出的合法 OA 落地页（只认白名单域）。
        source_url = _text_of(target, "source_url")
        if source_url and self._allowed(source_url):
            rows = self._candidates_from_detail(source_url, "")
            if rows:
                return SourceResult(self.name, "CANDIDATES", rows,
                                    "按已有落地页命中公开全文")

        # 路径 3：按题名检索（唯一需要关键词的方案）。
        if not has_cjk(title):
            return SourceResult(self.name, "NO_CANDIDATE", [],
                                "缺少可检索的中文题名", skipped=True)
        try:
            hits = self.client.search(title, author=author, year=year)
        except Exception as exc:  # noqa: BLE001 - 单源异常绝不中断 Stage-2
            return SourceResult(self.name, "TRANSPORT_ERROR", [],
                                "检索异常：%s" % type(exc).__name__)
        state = getattr(self.client, "last_state", None)
        code = getattr(state, "code", "") if state is not None else ""
        if code in ("CAPTCHA_REQUIRED", "LOGIN_REQUIRED", "RATE_LIMITED",
                    "HTTP_ERROR", "TRANSPORT_ERROR"):
            return SourceResult(self.name, code, [], getattr(state, "detail", "") or code,
                                http_status=getattr(state, "http_status", None))

        rows = self._rows_from_hits(hits, target)
        if not rows:
            return SourceResult(self.name, "NO_CANDIDATE", [],
                                getattr(state, "detail", "") or "检索命中但没有可下载的公开全文",
                                http_status=getattr(state, "http_status", None))
        return SourceResult(self.name, "CANDIDATES", rows, "检索命中公开全文")

    # -- 匹配与封装 -------------------------------------------------------- #
    def _rows_from_hits(self, hits, target) -> list:
        from ..validation.identity import cjk_title_similarity, cn_author_hit

        title = _text_of(target, "title")
        author = _text_of(target, "first_author_family")
        year = getattr(target, "year", None) or None
        rows: list = []
        details = 0
        for hit in hits or ():
            similarity = cjk_title_similarity(title, getattr(hit, "title", ""))
            if similarity is None or similarity < DOWNLOAD_MIN_SIM:
                continue
            if author:
                names = list(getattr(hit, "authors", ()) or ())
                corpus = " ".join([str(getattr(hit, "first_author_family", "") or ""),
                                   *[str(name) for name in names]])
                if not cn_author_hit(author, corpus):
                    continue
            if year and getattr(hit, "year", None) and int(hit.year) != int(year):
                continue
            pdf = str(getattr(hit, "pdf_url", "") or "").strip()
            if not pdf and details < MAX_DETAIL_FETCHES:
                detail = str(getattr(hit, "detail_url", "") or "").strip()
                if detail and self._allowed(detail):
                    details += 1
                    rows.extend(self._candidates_from_detail(detail, ""))
                    continue
            if pdf and self._allowed(pdf):
                rows.append(Candidate(self.name, pdf, doi=None, note="cn_oa_pdf"))
            if len(rows) >= MAX_CANDIDATES:
                break
        return rows[: MAX_CANDIDATES]

    def _candidates_from_detail(self, url: str, platform_id: str) -> list:
        """打开一个公开详情页，取其中**明确指向 PDF** 的直链（白名单域）。"""
        page = str(url or "").strip()
        if not page or not self._allowed(page):
            return []
        html = self._fetch_text(page)
        if not html:
            return []
        return [Candidate(self.name, pdf, doi=None, note="cn_oa_pdf")
                for pdf in self._pdf_links(html, page)][:MAX_CANDIDATES]

    def _pdf_links(self, html: str, base_url: str) -> list:
        from html.parser import HTMLParser

        from ..discovery.cn_sources import looks_like_pdf_href

        found: list = []

        class _Links(HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)
                self.urls: list = []
                self.metas: list = []

            def handle_starttag(self, tag, attrs):
                values = {str(k).lower(): (v or "") for k, v in attrs}
                if tag == "a":
                    href = (values.get("href") or "").strip()
                    if href:
                        self.urls.append(href)
                elif tag == "meta":
                    name = (values.get("name") or values.get("property") or "").casefold()
                    if name == "citation_pdf_url":
                        self.metas.append((values.get("content") or "").strip())

        parser = _Links()
        try:
            parser.feed(str(html))
            parser.close()
        except Exception:  # noqa: BLE001 - 脏 HTML 不该让整条链路炸掉
            return []
        for raw in list(parser.metas) + list(parser.urls):
            if not raw:
                continue
            absolute = self._absolute(raw, base_url)
            if not absolute or not self._allowed(absolute):
                continue
            if not looks_like_pdf_href(absolute):
                continue
            if absolute not in found:
                found.append(absolute)
        return found

    # -- 工具 -------------------------------------------------------------- #
    def _allowed(self, url: str) -> bool:
        host = _host_of(url)
        return bool(host) and any(host == domain or host.endswith("." + domain)
                                  for domain in self.allowed_hosts)

    @staticmethod
    def _absolute(raw: str, base_url: str) -> str:
        if not str(raw or "").strip():
            return ""          # 空 href 绝不能 urljoin 成"详情页自己"
        try:
            absolute = urllib.parse.urljoin(base_url or "", str(raw or "").strip())
            parts = urllib.parse.urlsplit(absolute)
        except ValueError:
            return ""
        if parts.scheme.casefold() not in ("http", "https") or not parts.hostname:
            return ""
        return absolute

    def _detail_url(self, platform_id: str) -> str:
        try:
            return self.client.detail_url_of(platform_id)
        except Exception:  # noqa: BLE001 - 拼不出详情页只是"没这条路径"
            return ""

    def _fetch_text(self, url: str) -> str:
        fetch = getattr(self.transport, "fetch_bytes", None)
        if not callable(fetch):
            return ""
        try:
            status, _headers, body = fetch(url, max_bytes=1024 * 1024)
        except Exception:  # noqa: BLE001 - 详情页失败由 last_state 之外的方式表达
            return ""
        if status != 200 or not body:
            return ""
        for encoding in ("utf-8", "gb18030"):
            try:
                return bytes(body).decode(encoding)
            except UnicodeDecodeError:
                continue
        return bytes(body).decode("utf-8", "replace")


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(str(url or "")).hostname or "").casefold()
    except ValueError:
        return ""


class NcpssdAdapter(_CnOaAdapter):
    """国家哲学社会科学文献中心（``ncpssd.cn`` / ``ncpssd.org``），L1 合法公开渠道。"""

    name = "ncpssd"
    tier = "L1"
    session_source = "NcpssdClient"
    allowed_hosts = ("ncpssd.cn", "ncpssd.org")
    PLUGIN_MANIFEST = _manifest(
        "ncpssd", "国家哲学社会科学文献中心（NCPSSD）",
        "国家公益开放获取平台：按题名检索中文期刊与学位论文的公开元数据与公开全文直链。"
        "免 Key、免登录、不绕过验证码，属 L1 合法渠道。",
        "https://www.ncpssd.cn")


class PubScholarAdapter(_CnOaAdapter):
    """中科院 PubScholar 公益学术平台（``pubscholar.cn``），L1 合法公开渠道。"""

    name = "pubscholar"
    tier = "L1"
    session_source = "PubScholarClient"
    allowed_hosts = ("pubscholar.cn",)
    PLUGIN_MANIFEST = _manifest(
        "pubscholar", "中科院 PubScholar 公益学术平台",
        "中科院公益学术平台：按题名检索中文文献元数据与平台自有的开放获取全文直链。"
        "免 Key、免登录、不绕过验证码，属 L1 合法渠道。",
        "https://www.pubscholar.cn")


_ADAPTERS = {"ncpssd": NcpssdAdapter, "pubscholar": PubScholarAdapter}


def adapter_class(name: str):
    """按来源名取适配器类；不是中文源时返回 ``None``。"""
    return _ADAPTERS.get(str(name or "").strip().casefold())


# --------------------------------------------------------------------------- #
# orchestrator 用的收集入口（无 DOI 中文条目的 L1 查源）
# --------------------------------------------------------------------------- #
def _find_adapter(chain, name: str):
    order = getattr(chain, "order", None)
    if order is None and isinstance(chain, (list, tuple)):
        order = chain
    for adapter in order or ():
        if getattr(adapter, "name", "") == name:
            return adapter
    return None


def collect_cn_candidates(chain, target) -> tuple:
    """按链上的中文 L1 源收集候选，返回 ``(candidates, trail)``。

    与 ``SourceChain.collect_candidates`` 的分工：链契约只传 ``doi``，而中文条目
    往往连 DOI 都没有，检索靠的是 ``WorkTarget``（题名/作者/年份）。所以这条路径
    单独走，但**仍然只碰 L1**：L2 的候选只能由 ``collect_last_resort_candidates``
    在 L1 穷尽后取得，这里绝不涉及。
    """
    rows: list = []
    trail: list = []
    for name in CN_SOURCE_NAMES:
        adapter = _find_adapter(chain, name)
        if adapter is None:
            trail.append({"source": name, "code": "SKIPPED_DISABLED",
                          "detail": "链上没有该来源"})
            continue
        if not getattr(adapter, "enabled", True):
            trail.append({"source": name, "code": "SKIPPED_DISABLED"})
            continue
        query = getattr(adapter, "query", None)
        if not callable(query):
            trail.append({"source": name, "code": "NO_CANDIDATE",
                          "detail": "适配器没有 query 入口"})
            continue
        try:
            result = query(target)
        except Exception as exc:  # noqa: BLE001 - 单源异常照旧只写进 trail
            trail.append({"source": name, "code": "SOURCE_ERROR",
                          "detail": type(exc).__name__})
            continue
        trail.append({"source": name, "code": result.code,
                      "skipped": bool(getattr(result, "skipped", False)),
                      "http_status": getattr(result, "http_status", None),
                      "detail": (getattr(result, "detail", "") or "")[:160]})
        rows.extend(list(getattr(result, "candidates", ()) or ()))
    return rows, trail


def cn_sources_available(chain) -> bool:
    """链上是否有**已启用**的中文 L1 源（没有就完全不必费心查）。"""
    for name in CN_SOURCE_NAMES:
        adapter = _find_adapter(chain, name)
        if adapter is not None and getattr(adapter, "enabled", True):
            return True
    return False


__all__ = [
    "CN_SOURCE_NAMES",
    "CHINESE_KEY_PREFIXES",
    "DOWNLOAD_MIN_SIM",
    "NcpssdAdapter",
    "PubScholarAdapter",
    "adapter_class",
    "cn_sources_available",
    "collect_cn_candidates",
    "external_id_of",
    "is_chinese_target",
]
