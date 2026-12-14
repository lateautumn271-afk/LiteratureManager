"""知网（CNKI）确定性 CDP 引擎（V4.0 Wave 37A）。

三段能力，共用一个前提：**用户已经在校园网里的 Chrome 上打开了知网，并且已经
自己过了登录 / 机构认证**。本模块不碰登录、不碰验证码、不碰付费墙，只驱动那个
已经合法的标签页做"人本来会手动做的那几下点击"。

* :func:`capture_cnki_tab` —— 把当前知网检索结果页 / 详情页读成 ``BibRecord``
  并落进 ``DiscoverySessionStore``（能力 A）。
* :class:`CnkiEnrichManager` —— 对会话里缺元数据的中文条目做按需补查（能力 B）。
* :class:`CnkiStage3Manager` —— 对 Stage-3 未完成的中文条目逐条下 PDF、归档入库
  （能力 C）。

三条不可协商的边界：

1. **绝不绕过任何人机校验。** :func:`detect_cnki_block_signal` 只做识别：认出
   验证码 / 登录墙 / 限流 / 无权限就停下来，把原因交给界面，由人去点。没有任何
   "自动打码""自动登录""换个 UA 再试"的分支。
2. **绝不碰 L1/L2 获取链。** 这里不调用 ``SourceChain``、不查 Unpaywall、不碰
   影子库开关。知网是用户自己的校园订阅，走的是用户自己已认证的浏览器会话。
3. **绝不占着数据库锁下载。** 候选清单用 ``short_db`` 读一次就释放；下载期间
   ``.litman.lock`` 不在我们手里，归档那一刻才短暂重新取锁。

礼貌节流（``cnki_delay_min..cnki_delay_max``，硬地板 2 秒）不是性能参数：知网对
连续翻页与连续下载有频率风控，触发一次就得请人来过验证码，整批停摆。
"""

from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from litman.discovery.bib_record import (
    EXTERNAL_ID_PRIORITY,
    BibRecord,
    normalize_external_ids,
)
from litman.portable import (
    CNKI_DELAY_FLOOR,
    DEFAULT_CNKI_DELAY_MAX,
    DEFAULT_CNKI_DELAY_MIN,
    PortableConfig,
    PortableError,
    init_portable_root,
    load_config,
)
from litman.validation.identity import (
    cjk_title_similarity,
    extract_cn_first_author,
    has_cjk,
    title_similarity,
)

from .cdp_client import CdpClient, CdpError

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

#: 认得出"这是知网"的主机片段。``kns.cnki.net`` 是检索与详情，``cnki.net`` 是
#: 门户与机构登录，``cnki.com.cn`` 是部分老的期刊页。
CNKI_HOSTS = ("kns.cnki.net", "cnki.net", "cnki.com.cn")

#: 检索入口。``kw`` 是知网自己的查询参数名，直接拼标题比模拟"分类导航"稳。
CNKI_SEARCH_URL = "https://kns.cnki.net/kns8s/defaultresult/index?kw=%s"

#: 高置信门槛：中文题名 2-gram 相似度 ≥ 0.85（与 ``identity.py`` 的闸门同口径），
#: 且目标有中文作者时必须**完整姓名**命中。低于这个门槛一律不改行——补错一条
#: 元数据比不补更贵，它会让后面的归档认错文献。
TITLE_MATCH_THRESHOLD = 0.85

#: 暂停原因。界面拿这四个词做不同的提示语，所以它们是契约，不是日志。
BLOCK_CAPTCHA = "captcha"
BLOCK_LOGIN = "login"
BLOCK_RATE_LIMIT = "rate_limit"
BLOCK_PAYWALL = "paywall_no_access"

STAGING_DIRNAME = "staging_browser"
ENRICH_STAGING_NAME = "cnki_cdp"

#: 状态机（两个 Manager 共用）。``PAUSED_NEED_HUMAN`` 是唯一"能接着跑"的停法。
STATE_IDLE = "IDLE"
STATE_RUNNING = "RUNNING"
#: V4.3.1 Wave 42A：用户主动暂停。与 ``PAUSED_NEED_HUMAN`` 分开，因为两者对用户的
#: 含义完全不同——一个是"我在等你处理验证码"，一个是"是我自己按的暂停"。
STATE_USER_PAUSED = "PAUSED"
STATE_PAUSED = "PAUSED_NEED_HUMAN"
STATE_DONE = "DONE"
STATE_STOPPED = "STOPPED"
STATE_ERROR = "ERROR"

#: "占着任务、可以继续"的三个状态。用户暂停也算占着：否则同一时刻会有两个任务
#: 抢同一个标签页。
BUSY_STATES = (STATE_RUNNING, STATE_PAUSED, STATE_USER_PAUSED)

#: ``snapshot()["current_step"]`` 的取值。前端据此显示"第几篇卡在哪一步"，
#: 而不是只看到一个笼统的 RUNNING。
STEP_IDLE = "idle"
STEP_LOCATING = "locating"
STEP_WAITING_RENDER = "waiting_render"
STEP_CLICKING_PDF = "clicking_pdf"
STEP_WAITING_DOWNLOAD = "waiting_download"
STEP_ARCHIVING = "archiving"
STEP_WAITING_INTERVAL = "waiting_interval"
STEP_PAUSED = "paused"
STEP_PAUSED_NEED_HUMAN = "paused_need_human"
STEP_STOPPED = "stopped"
STEP_DONE = "done"

#: 异步渲染等待：0.25 秒看一次、最多 15 秒。知网的检索结果与详情按钮都是 XHR
#: 渲染的，``Page.loadEventFired`` 一到不代表 DOM 已经有内容——这正是旧实现
#: "页面在跳、一篇也没下"的根因。
RENDER_POLL = 0.25
RENDER_TIMEOUT = 15.0

#: 单条 PDF 的落盘等待上限。仍然由 :meth:`_wait_for_pdf` 切成 0.25 秒一片，
#: 所以"点了停止要等 45 秒"这件事不会再发生。
PDF_TIMEOUT = 45.0

#: 秒断粒度。任何等待都不许一次睡超过它。
INTERRUPT_SLICE = 0.1


class CnkiError(RuntimeError):
    """稳定错误码 + 人看的说明。所有对外失败都走它。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------- #
# 纯函数：阻断识别（只识别，绝不绕过）
# --------------------------------------------------------------------------- #

#: 人机验证。命中即停：我们不尝试过它，只把原因交给用户。
_CAPTCHA_TOKENS = (
    "验证码", "滑块", "拖动滑块", "安全验证", "人机验证", "滑动验证",
    # Wave 42A hotfix：新开的下载标签页被重定向到 bar.cnki.net/bar/verify 时，
    # 页面标题就是"拼图校验-中国知网"，不含任何一个旧 token。
    "拼图校验",
    "verify", "captcha", "tcaptcha", "geetest",
)
#: 登录墙。强的那些在任何位置出现都算；光秃秃的"登录"只在网址/标题里算——
#: 正常知网页面的导航栏里永远挂着"登录"两个字，把它当阻断会让抓取永远失败。
_LOGIN_STRONG = (
    "请先登录", "机构登录", "登录后", "用户登录", "登录知网", "校外访问",
    "login.cnki.net", "carsi", "sso.cnki.net", "统一身份认证",
)
_LOGIN_WEAK = ("登录",)
#: 限流。知网的措辞比出版商更口语化，这里收的是实际会看到的那几句。
_RATE_LIMIT_TOKENS = (
    "访问过于频繁", "操作过于频繁", "请求频率过高", "访问频率", "稍后再试",
    "请稍候再试", "限流", "too many requests", "rate limit",
)
#: 付费/权限。命中即该条无解，交给人判断要不要走馆际互借。
_PAYWALL_TOKENS = (
    "无下载权限", "机构未订购", "未订购", "余额不足", "立即购买", "购买后",
    "没有下载权限", "权限不足",
)


def _haystacks(url: str, title: str, body_text: str) -> tuple:
    return (str(url or ""), str(title or ""), str(body_text or ""))


def _first_hit(tokens, *texts) -> str:
    for token in tokens:
        needle = token.casefold()
        for text in texts:
            if needle in str(text or "").casefold():
                return token
    return ""


def detect_cnki_block_signal(url: str, title: str, body_text: str = "",
                             *, has_result_rows: bool = False,
                             has_detail_content: bool = False,
                             has_visible_overlay: bool = False,
                             overlay_kind: str = "",
                             overlay_text: str = "") -> tuple | None:
    """认出"这一页不能继续跑"的四类信号；返回 ``(reason, detail)`` 或 ``None``。

    顺序是**拦截优先级**：一张"请拖动滑块完成验证"的页面往往同时带着"登录"字样，
    先报验证码才能让人做对动作。检测到即返回，绝不尝试任何自动通过手段。

    **结果优先（Wave 38A 根治点）**：旧版只把整个 ``document.body`` 的文本扫一遍，
    而知网检索结果页的模板里塞着一个 ``display:none`` 的"安全验证"弹窗——正常列表页
    因此被误判成 ``CAPTCHA_REQUIRED``，整批停摆。现在三个可见性信号一起进来：

    * ``has_result_rows`` / ``has_detail_content`` —— 页面上**可见**的检索行或详情内容；
    * ``has_visible_overlay`` —— 页面上**可见**的验证码/登录遮罩、遮罩层或密码框；
    * ``overlay_kind`` / ``overlay_text`` —— 那个遮罩自己的种类与文字。

    判据因此变成：可见内容在、可见遮罩不在 → 隐藏节点里的任何"安全验证""登录"
    都是模板残留，直接放行；可见遮罩在 → 严格报验证码/登录，交给人处理。

    这一版依旧刻意**不**收录"登录"这个弱信号在正文里的出现：知网每张结果页的右上角
    都有"登录"，把它算进去等于让整条链路第一天就废掉。
    """
    page_url, page_title, body = _haystacks(url, title, body_text)
    overlay = str(overlay_text or "")
    kind = str(overlay_kind or "").strip().casefold()
    rendered = bool(has_result_rows or has_detail_content)

    if rendered and not has_visible_overlay:
        return None

    if has_visible_overlay:
        # 遮罩的种类由页面脚本给出，比在整页文字里猜准得多：一个可见遮罩里既可能
        # 写着"登录"也可能写着"安全验证"，先认种类，再认文字。
        if kind in ("captcha", "login"):
            tokens = _CAPTCHA_TOKENS if kind == "captcha" else _LOGIN_STRONG
            hit = _first_hit(tokens, overlay, page_url, page_title)
            if kind == "captcha":
                return (BLOCK_CAPTCHA,
                        "页面出现可见的验证码遮罩：%s" % (hit or overlay[:40] or "captcha"))
            return (BLOCK_LOGIN,
                    "页面出现可见的登录遮罩：%s" % (hit or overlay[:40] or "login"))
        hit = _first_hit(_CAPTCHA_TOKENS, overlay, page_url, page_title)
        if hit:
            return (BLOCK_CAPTCHA, "页面出现可见的验证码遮罩：%s" % hit)
        hit = _first_hit(_LOGIN_STRONG, overlay, page_url, page_title)
        if not hit:
            hit = _first_hit(_LOGIN_WEAK, overlay, page_url, page_title)
        if hit:
            return (BLOCK_LOGIN, "页面出现可见的登录遮罩：%s" % hit)
        # 遮罩看不出是什么（例如广告弹层）：只要页面上还有可见的检索结果就不拦；
        # 没有可见内容时继续按整页文字判，判不出也不假装"已通过验证码"。

    hit = _first_hit(_CAPTCHA_TOKENS, page_url, page_title, body)
    if hit:
        return (BLOCK_CAPTCHA, "页面要求人机验证：%s" % hit)

    hit = _first_hit(_LOGIN_STRONG, page_url, page_title, body)
    if not hit:
        hit = _first_hit(_LOGIN_WEAK, page_url, page_title)
    if hit:
        return (BLOCK_LOGIN, "页面要求登录或机构认证：%s" % hit)

    hit = _first_hit(_RATE_LIMIT_TOKENS, page_url, page_title, body)
    if hit:
        return (BLOCK_RATE_LIMIT, "访问被限流：%s" % hit)

    hit = _first_hit(_PAYWALL_TOKENS, page_url, page_title, body)
    if hit:
        return (BLOCK_PAYWALL, "该条没有下载权限：%s" % hit)
    return None


# --------------------------------------------------------------------------- #
# 纯函数：URL / 书目
# --------------------------------------------------------------------------- #

#: 知网数据库代号 → 文献细类。``CDFD/CMFD/CDMD`` 是学位论文库（博士/硕士/通用），
#: ``CPFD/IPFD`` 是会议，``CJFD/CCJD`` 是期刊，``CDFD`` 之外的 ``*BD`` 是辑刊。
_CNKI_DBCODES = {
    "CJFD": "JOURNAL", "CCJD": "JOURNAL", "CAJD": "JOURNAL",
    "CDMD": "THESIS", "CMFD": "THESIS", "CDFD": "THESIS",
    "CPFD": "CONFERENCE", "IPFD": "CONFERENCE",
}


def _dbcode_prefix(value: str) -> str:
    """``CDFD2023`` → ``CDFD``：``dbname`` 带着年份，``dbcode`` 不带。"""
    text = str(value or "").strip().upper()
    letters = ""
    for char in text:
        if not char.isalpha():
            break
        letters += char
    return letters or text


def parse_cnki_id_from_url(url: str) -> str:
    """从详情页 / 检索页 URL 里抽出规范知网号 ``CJFD:JYYJ202401002``。

    知网有三套参数写法（``dbcode`` + ``filename``、只有 ``dbname`` + ``filename``、
    以及 ``/kcms2/article/abstract?v=…`` 的短链），三套都要认：这几串标识是中文
    条目**唯一**的稳定身份，拿不到它就只能靠题名模糊匹配，那是另一回事。

    拿不到就返回空串——绝不编一个"看起来像"的号，那会污染去重键。
    """
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:  # pragma: no cover - urlsplit is very forgiving
        return ""
    query = parse_qs(parts.query)
    filename = (query.get("filename") or [""])[0].strip()
    if not filename:
        # 少数页面把编号写在路径里：``/kcms/detail/detail.aspx?...`` 之外还有
        # ``/article/abstract/CJFD202401002.htm`` 这种。
        tail = parts.path.rsplit("/", 1)[-1]
        if tail and "." in tail:
            stem = tail.rsplit(".", 1)[0]
            if stem and any(char.isdigit() for char in stem):
                filename = stem
    if not filename:
        return ""
    dbcode = (query.get("dbcode") or [""])[0].strip().upper()
    if not dbcode:
        dbname = (query.get("dbname") or [""])[0].strip().upper()
        dbcode = _dbcode_prefix(dbname)
    return ("%s:%s" % (dbcode, filename)) if dbcode else filename


def _int_or_none(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    digits = ""
    for char in text:
        if char.isdigit():
            digits += char
        elif digits:
            break
    if len(digits) < 4:
        return None
    try:
        year = int(digits[:4])
    except ValueError:  # pragma: no cover - digits only
        return None
    return year if 1000 <= year <= 2999 else None


def _text(value) -> str:
    return str(value or "").strip()


def _authors_of(raw: dict) -> tuple:
    """作者字段可能是列表、逗号串、分号串或"张三 等"。统一成元组。"""
    value = raw.get("authors")
    if isinstance(value, str):
        pieces = value
    elif isinstance(value, (list, tuple)):
        pieces = value
    else:
        pieces = ()
    out: list = []
    for item in pieces if isinstance(pieces, (list, tuple)) else [pieces]:
        for chunk in str(item or "").replace("；", ";").replace("，", ",").replace("、", ",").replace(";", ",").split(","):
            name = chunk.strip()
            if name and name not in out:
                out.append(name)
    return tuple(out)


def _thesis_degree(*texts) -> str:
    joined = " ".join(str(text or "") for text in texts)
    if "博士" in joined:
        return "博士"
    if "硕士" in joined:
        return "硕士"
    return ""


def _hint_from_database(value: str) -> str:
    """``td.data`` 的中文库名 → 文献细类。认不出就返回空串，绝不瞎猜。"""
    text = str(value or "")
    if not text:
        return ""
    if "学位论文" in text or "博士" in text or "硕士" in text:
        return "THESIS"
    if "会议" in text:
        return "CONFERENCE"
    if "期刊" in text or "辑刊" in text:
        return "JOURNAL"
    return ""


def cnki_item_to_bib_record(raw: dict) -> BibRecord:
    """DOM 提取结果 → 标准 :class:`BibRecord`（可直接入队的那一种）。

    ``is_queueable`` 由 ``BibRecord`` 自己判定，但这里的记录必须能过：抓取到的
    条目已经带着平台标识（``external_ids["cnki"]``），所以只要"标题 + 作者 +
    （知网号 或 年份）"齐全就升级成 ``confirmed``——这是**权威源直取**，比任何
    引文解析都强，与题录导入的 RefWorks 路径同一个置信档（``tier="A"``）。
    """
    if not isinstance(raw, dict):
        raise ValueError("知网条目必须是对象")
    title = _text(raw.get("title"))
    authors = _authors_of(raw)
    year = _int_or_none(raw.get("year")) or _int_or_none(raw.get("date"))
    url = _text(raw.get("url") or raw.get("source_url"))
    cnki_id = _text(raw.get("cnki_id")) or parse_cnki_id_from_url(url)
    source = _text(raw.get("source") or raw.get("journal"))
    institution = _text(raw.get("institution"))
    degree = _text(raw.get("degree"))
    hint = _text(raw.get("doc_type")).upper()
    if not hint:
        dbcode = _dbcode_prefix(raw.get("dbcode") or raw.get("dbname") or "")
        hint = _CNKI_DBCODES.get(dbcode, "")
        if not hint:
            # ``td.data`` 是"数据库"列的中文名（期刊/学位论文/会议…）：老页面没有
            # ``dbcode`` 参数时，这一列是唯一还能认出文献细类的证据。
            hint = _hint_from_database(_text(raw.get("database")))
        if not hint and (_thesis_degree(title, source, raw.get("doc_type_hint"))):
            hint = "THESIS"
    if hint == "THESIS" and not degree:
        # ``database`` 的中文库名（"中国博士学位论文全文数据库"）是学位层级最直接的
        # 证据：老页面没有 ``doc_type_hint`` 时，只有它能区分博士与硕士。
        degree = _thesis_degree(title, source, raw.get("doc_type_hint"),
                                raw.get("database"))

    external_ids = (("cnki", cnki_id),) if cnki_id else ()
    first = extract_cn_first_author(authors[0]) if authors else ""
    confirmed = bool(title and authors and (cnki_id or year))
    journal = "" if hint == "THESIS" else source
    if hint == "THESIS" and not institution:
        institution = source
    return BibRecord(
        title=title,
        authors=authors,
        first_author_family=first or (authors[0] if authors else None),
        year=year,
        journal=journal,
        pages=_text(raw.get("pages")),
        external_ids=external_ids,
        source_url=url,
        doc_type=hint,
        degree=degree,
        institution=institution,
        language=_text(raw.get("language")) or ("zh" if has_cjk(title) else ""),
        confirmation_status="confirmed" if confirmed else "review",
        decided_by="auto" if confirmed else "",
        tier="A" if confirmed else "C",
        source="cnki_cdp",
        issue=_text(raw.get("issue")),
        volume=_text(raw.get("volume")),
    )


def is_cnki_candidate_item(item: dict) -> bool:
    """Stage-3 未完成条目能不能交给知网引擎。

    四条正面证据（任一即可）：出版商提示是 ``cnki``、平台标识里有知网号、
    落地页是知网域名、或"中文题名且没有明确的外文出版商 DOI"。

    最后一条是有意放宽的：Stage-2 拿不到 PDF 的中文条目，往往是"没有 DOI 所以
    哪个源都查不到"，它的元数据里除了中文题名什么都没有。**但它们必须没有外文
    DOI**——有 DOI 的条目该走出版商链路，塞进知网只会白跑一趟。
    """
    if not isinstance(item, dict):
        return False
    if _text(item.get("publisher_hint")).casefold() == "cnki":
        return True
    ids = dict(normalize_external_ids(item.get("external_ids")))
    if ids.get("cnki"):
        return True
    urls = " ".join(_text(item.get(key)).casefold()
                    for key in ("landing_url", "source_url"))
    if any(host in urls for host in CNKI_HOSTS):
        return True
    doi = _text(item.get("doi")).casefold()
    language = _text(item.get("language")).casefold()
    title = _text(item.get("title"))
    if doi and not language.startswith("zh"):
        return False
    if language.startswith("zh") or has_cjk(title):
        return not doi or bool(ids)
    return False


def cnki_search_url(query: str) -> str:
    return CNKI_SEARCH_URL % quote(_text(query))


def _author_matches(target_author, candidate_authors) -> bool:
    """目标中文姓名是否**完整**出现在候选中（允许排版空格）。

    单字姓一律不命中：``张`` 在任何一篇中文论文的作者栏里都可能出现，拿它当证据
    等于对所有中文条目放行。这条与 ``identity.py`` 的闸门同一条口径。
    """
    name = extract_cn_first_author(target_author)
    if not name:
        name = _text(target_author)
    if not name:
        return True  # 目标本来就没有作者可核，交给题名门槛决定
    haystack = "".join(str(item or "") for item in (candidate_authors or ()))
    haystack = "".join(haystack.split())
    return name in haystack


def pick_cnki_match(target_title: str, target_author,
                    candidates, *, threshold: float = TITLE_MATCH_THRESHOLD):
    """在检索结果里挑唯一的高置信匹配；没有就返回 ``None``（绝不猜）。"""
    best = None
    best_score = 0.0
    for item in candidates or []:
        if not isinstance(item, dict):
            continue
        title = _text(item.get("title"))
        if not title:
            continue
        score = cjk_title_similarity(target_title, title)
        if score is None:
            score = title_similarity(target_title, title)
        if score < threshold:
            continue
        if not _author_matches(target_author, _authors_of(item)):
            continue
        if score > best_score:
            best, best_score = item, score
    return best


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


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #


def _config_for(root: Path) -> PortableConfig:
    """读一次配置；坏了就用默认值——界面开着比"配置写错就 500"重要。"""
    try:
        return load_config(init_portable_root(root))
    except (PortableError, OSError):
        return PortableConfig()


def _chrome_port(config: PortableConfig | None, override: int | None = None) -> int:
    port = int(override or (config.campus_chrome_port if config else 0) or 9333)
    # 9222 是全网扫描的那个端口；与 stage3_bridge 同一条规矩：换成项目端口。
    return 9333 if port == 9222 else port


def _resolve_delays(config: PortableConfig | None, delay_min, delay_max) -> tuple:
    """``(min, max)`` 秒；下限硬夹在 ``CNKI_DELAY_FLOOR`` 之上。

    这里**夹**而不是**拒**：请求里的 ``delay_min=1.5`` 只是"想快一点"，不是配置
    错误，为它回一个 400 很不友好；但让它真的按 1.5 秒跑会把整批送进风控。
    """
    base_min = float(getattr(config, "cnki_delay_min", DEFAULT_CNKI_DELAY_MIN)
                     or DEFAULT_CNKI_DELAY_MIN)
    base_max = float(getattr(config, "cnki_delay_max", DEFAULT_CNKI_DELAY_MAX)
                     or DEFAULT_CNKI_DELAY_MAX)
    low = base_min if delay_min is None else _positive(delay_min, base_min)
    high = base_max if delay_max is None else _positive(delay_max, base_max)
    low = max(CNKI_DELAY_FLOOR, low)
    high = max(CNKI_DELAY_FLOOR, high)
    return (low, high) if high >= low else (high, low)


def _positive(value, fallback: float) -> float:
    if isinstance(value, bool):
        return fallback
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if number != number or number in (float("inf"), float("-inf")) or number <= 0:
        return fallback
    return number


def _is_cnki_url(url: str) -> bool:
    text = str(url or "").casefold()
    return any(host in text for host in CNKI_HOSTS)


def _pick_tab(targets, *, require_cnki: bool):
    """挑标签页：优先知网页，其次任意 ``page``；``require_cnki`` 时不将就。"""
    pages = [item for item in targets if (item.target_type or "page") == "page"]
    for item in pages:
        if _is_cnki_url(item.url) or _is_cnki_url(item.title):
            return item
    if require_cnki:
        return None
    return pages[0] if pages else None


async def _page_state(session) -> tuple:
    """``(url, title, body_text)``——阻断识别的三样输入。"""
    url = await session.eval_js("location.href", await_promise=False) or ""
    title = await session.eval_js("document.title", await_promise=False) or ""
    body = await session.eval_js(JS_BODY_TEXT, await_promise=False) or ""
    return (str(url), str(title), str(body))


async def _page_diagnostics(session) -> dict:
    """一次读取可见文字 + 可见性信号；脚本不可用/返回形状不对时给空字典。"""
    raw = await session.eval_js(JS_PAGE_DIAGNOSTIC, await_promise=False)
    return raw if isinstance(raw, dict) else {}


def _signal_flags(diagnostic: dict) -> dict:
    """把页面诊断压成 :func:`detect_cnki_block_signal` 的关键字参数。"""
    diag = diagnostic if isinstance(diagnostic, dict) else {}
    return {
        "has_result_rows": bool(diag.get("has_result_rows")),
        "has_detail_content": bool(diag.get("has_detail_content")),
        "has_visible_overlay": bool(diag.get("has_visible_overlay")),
        "overlay_kind": str(diag.get("overlay_kind") or ""),
        "overlay_text": str(diag.get("overlay_text") or ""),
    }


async def _diagnose(session) -> tuple:
    """``(url, title, visible_text, diagnostic)``。

    诊断脚本能跑就用它的可见文字；跑不了（老页面、JS 被禁、测试替身不认这个标记）
    就退回"``location.href`` + ``document.title`` + 可见正文"三件套。可见性信号
    在这条退路上是空集，判据随之退化成 Wave 37A 的老行为——绝不比旧版更宽松。
    """
    diag = await _page_diagnostics(session)
    if diag:
        url = str(diag.get("url") or "")
        title = str(diag.get("title") or "")
        text = str(diag.get("visible_text") or "")
        if not url or not title:
            page_url, page_title, page_body = await _page_state(session)
            url = url or page_url
            title = title or page_title
            text = text or page_body
        return url, title, text, diag
    url, title, body = await _page_state(session)
    return url, title, body, {}


async def _block_or_none(session) -> tuple | None:
    url, title, text, diag = await _diagnose(session)
    return detect_cnki_block_signal(url, title, text, **_signal_flags(diag))


# --------------------------------------------------------------------------- #
# 能力 A：读取当前知网标签页
# --------------------------------------------------------------------------- #


async def capture_cnki_tab(portable_root, *, config: PortableConfig | None = None,
                           max_pages: int = 1, port: int | None = None,
                           cdp_factory=None, sleep_fn=None) -> dict:
    """把 Chrome 上已经打开的知网页读成 ``BibRecord`` 并存进会话库。

    失败一律抛 :class:`CnkiError`：``E_CNKI_TAB_NOT_FOUND``（先让人去开页面）、
    ``E_CNKI_NEED_HUMAN``（验证码/登录/限流/无权限，带 ``reason``/``detail``）。
    """
    root = Path(portable_root).expanduser()
    cfg = config if config is not None else _config_for(root)
    target_port = _chrome_port(cfg, port)
    pages = max(1, min(10, int(max_pages or 1)))
    delay_min, delay_max = _resolve_delays(cfg, None, None)
    sleep = sleep_fn or asyncio.sleep
    factory = cdp_factory or (lambda number: CdpClient(number))

    client = factory(target_port)
    async with client:
        try:
            targets = await client.list_targets()
        except CdpError as exc:
            raise CnkiError("E_CNKI_TAB_NOT_FOUND",
                            "Chrome :%d 上没有可用的调试端口（%s）"
                            % (target_port, exc.detail or exc.code)) from None
        target = _pick_tab(targets, require_cnki=True)
        if target is None or not target.ws_url:
            raise CnkiError("E_CNKI_TAB_NOT_FOUND",
                            "请先在校园网 Chrome :%d 打开知网检索结果页或详情页"
                            % target_port)
        session = await client.connect_tab(target)
        page_url, page_title, body, diag = await _diagnose(session)
        block = detect_cnki_block_signal(page_url, page_title, body, **_signal_flags(diag))
        if block:
            raise _need_human(block)

        collected: list = []
        pages_captured = 0
        seen_rows: set = set()
        if _looks_like_detail(page_url):
            detail = await session.eval_js(JS_DETAIL, await_promise=False)
            if isinstance(detail, dict) and _text(detail.get("title")):
                collected.append(detail)
                pages_captured = 1
        if not collected:
            for index in range(pages):
                rows = await session.eval_js(JS_SEARCH_ROWS, await_promise=False)
                fresh = 0
                for row in rows if isinstance(rows, list) else []:
                    if not isinstance(row, dict):
                        continue
                    key = "%s|%s" % (_text(row.get("title")), _text(row.get("filename")))
                    if key in seen_rows:
                        continue
                    seen_rows.add(key)
                    collected.append(row)
                    fresh += 1
                if fresh:
                    pages_captured += 1
                if index + 1 >= pages:
                    break
                before_no = await session.eval_js(JS_PAGE_NO, await_promise=False)
                # 翻页也是"人点的"，同样带上 userGesture：缺它时某些页面的
                # 拦截器会把这次点击当成脚本行为直接丢掉。
                if not await _eval_click(session, JS_NEXT_PAGE):
                    break
                await sleep(random.uniform(delay_min, delay_max))
                moved = await _wait_page_change(session, before_no, sleep=sleep)
                if not moved:
                    break
                block = await _block_or_none(session)
                if block:
                    raise _need_human(block)

    records = []
    for raw in collected:
        try:
            records.append(cnki_item_to_bib_record(raw))
        except ValueError:  # pragma: no cover - 防御：单条坏数据不拖垮整页
            continue
    warnings = [] if records else ["知网页面没有解析出任何条目（可能需要先在页面上检索）"]
    return {"records": records, "pages_captured": pages_captured,
            "page_url": page_url, "page_title": page_title,
            "warnings": warnings, "port": target_port}


def _need_human(block: tuple) -> CnkiError:
    """把 ``(reason, detail)`` 包成需要人处理的错误（供路由映射成 409）。"""
    error = CnkiError("E_CNKI_NEED_HUMAN", block[1])
    error.reason = block[0]
    error.pause_reason = block[0]
    error.pause_detail = block[1]
    return error


def _reason_of(error: Exception) -> str:
    return str(getattr(error, "pause_reason", "") or BLOCK_LOGIN)


def _detail_of(error: Exception) -> str:
    return str(getattr(error, "pause_detail", "") or getattr(error, "detail", "") or "")


def _looks_like_detail(url: str) -> bool:
    """这个 URL 是详情页吗？有 ``filename`` / 编号才算——检索页也有 ``h1``。"""
    return bool(parse_cnki_id_from_url(url))


async def _wait_page_change(session, before_no, *, sleep, timeout: float = 8.0) -> bool:
    """翻页是否真的生效：页码变了，或页码读不到时看行数/首行标题变了。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    before_rows = await session.eval_js(JS_SEARCH_ROWS, await_promise=False)
    before_first = _first_title(before_rows)
    while loop.time() < deadline:
        await sleep(0.2)
        after_no = await session.eval_js(JS_PAGE_NO, await_promise=False)
        if _text(before_no) and _text(after_no) and _text(before_no) != _text(after_no):
            return True
        after_rows = await session.eval_js(JS_SEARCH_ROWS, await_promise=False)
        if _first_title(after_rows) and _first_title(after_rows) != before_first:
            return True
    return False


def _first_title(rows) -> str:
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and _text(row.get("title")):
            return _text(row.get("title"))
    return ""


# --------------------------------------------------------------------------- #
# 后台任务骨架（能力 B / C 共用）
# --------------------------------------------------------------------------- #


class _CnkiTaskBase:
    """一个串行单标签页后台任务的状态机 + 生命周期。

    约定（两个 Manager 逐字相同，界面因此只需要一套状态渲染）：

    * 同一时刻只允许一个 ``RUNNING`` / ``PAUSED_NEED_HUMAN``；
    * 暂停**不推进**游标——``resume`` 从"当前这一条"重来；
    * ``stop`` 是干净终止：取消任务、关掉 CDP 连接、状态落 ``STOPPED``；
    * 任何异常都落 ``ERROR`` 并留下 ``error`` 文本，不静默消失。
    """

    #: 子类覆盖：给状态快照用的名字（错误码前缀）。
    busy_code = "E_CNKI_BUSY"
    staging_prefix = ENRICH_STAGING_NAME

    def __init__(self, portable_root, *, config: PortableConfig | None = None,
                 cdp_factory=None, sleep_fn=None, port: int | None = None,
                 validator_backend=None) -> None:
        self.root = Path(portable_root).expanduser().resolve()
        self._config = config
        self._cdp_factory = cdp_factory
        self._sleep = sleep_fn
        self._port = port
        self._validator_backend = validator_backend
        self.state = STATE_IDLE
        self.error = ""
        self.run_id = ""
        self.delay_min = DEFAULT_CNKI_DELAY_MIN
        self.delay_max = DEFAULT_CNKI_DELAY_MAX
        self.pause_reason = ""
        self.pause_detail = ""
        self.current_index = 0
        self.completed = 0
        self._task: asyncio.Task | None = None
        self._stop_requested = False
        # V4.3.1 Wave 42A：秒级中断。所有"等一会儿"的地方都走
        # ``_interruptible_sleep``，它把长等待切成 ``INTERRUPT_SLICE`` 的片，每片
        # 之前先看这两个标志。用户点"停止"到状态落 STOPPED 因此不超过 0.1 秒，
        # 而不是等一个 45 秒的下载超时。
        self._user_paused = False
        self._step = STEP_IDLE

    # -- helpers -----------------------------------------------------------

    @property
    def config(self) -> PortableConfig:
        if self._config is None:
            self._config = _config_for(self.root)
        return self._config

    def set_config(self, config: PortableConfig | None) -> None:
        """设置页保存后立刻生效，不必重启。"""
        self._config = config

    def _sleep_fn(self):
        return self._sleep or asyncio.sleep

    # -- 秒级中断 ----------------------------------------------------------

    def _should_abort(self) -> str:
        """``""`` / ``"stop"`` / ``"pause"``：每个等待点都要问一次的问题。"""
        if self._stop_requested:
            return "stop"
        if self._user_paused:
            return "pause"
        return ""

    async def _interruptible_sleep(self, seconds: float) -> str:
        """切成 ``INTERRUPT_SLICE`` 的小片睡，任一片之前发现 stop/pause 就立刻返回。

        返回 ``""`` 表示睡满了；否则返回 ``"stop"`` / ``"pause"``，调用方据此收尾。
        这条路径是"点了停止要马上停"的全部秘密：45 秒的下载超时也是由它切成
        0.1 秒一片的，所以最坏延迟是 0.1 秒而不是 45 秒。
        """
        remaining = max(0.0, float(seconds or 0.0))
        sleep = self._sleep_fn()
        while remaining > 0:
            state = self._should_abort()
            if state:
                return state
            slice_ = min(INTERRUPT_SLICE, remaining)
            await sleep(slice_)
            remaining -= slice_
        return self._should_abort()

    def _set_step(self, step: str) -> None:
        self._step = step

    def _current_step(self) -> str:
        """状态优先于步骤：PAUSED/STOPPED/DONE 时不该再显示"正在下载"。"""
        if self.state == STATE_STOPPED:
            return STEP_STOPPED
        if self.state == STATE_DONE:
            return STEP_DONE
        if self.state == STATE_USER_PAUSED:
            return STEP_PAUSED
        if self.state == STATE_PAUSED:
            return STEP_PAUSED_NEED_HUMAN
        if self.state == STATE_IDLE:
            return STEP_IDLE
        return self._step or STEP_IDLE

    async def pause(self) -> dict:
        """用户主动暂停：立刻落 ``PAUSED``，后台协程在下一个检查点退出。"""
        if self.state != STATE_RUNNING:
            raise CnkiError("E_CNKI_NOT_RUNNING", "只有运行中的任务可以暂停")
        self._user_paused = True
        self.state = STATE_USER_PAUSED
        self.pause_reason = "user_paused"
        self.pause_detail = ""
        return self.snapshot()

    def _factory(self):
        return self._cdp_factory or (lambda number: CdpClient(number))

    def _client(self):
        return self._factory()(_chrome_port(self.config, self._port))

    def staging_root(self) -> Path:
        campus = _text(self.config.campus_lit_dir)
        base = Path(campus).expanduser() if campus else self.root
        return base / STAGING_DIRNAME

    def is_busy(self) -> bool:
        return self.state in BUSY_STATES

    def _begin(self, *, delay_min, delay_max) -> None:
        self.state = STATE_RUNNING
        self.error = ""
        self.pause_reason = ""
        self.pause_detail = ""
        self._stop_requested = False
        self._user_paused = False
        self._step = STEP_IDLE
        self.delay_min, self.delay_max = _resolve_delays(self.config, delay_min, delay_max)
        self.run_id = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:6]

    def _spawn(self, coro) -> None:
        self._task = asyncio.create_task(coro)

    async def aclose(self) -> None:
        """应用关停：取消任务并等它收尾。幂等。"""
        self._stop_requested = True
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - 关停时不追究
                pass
        self.state = STATE_STOPPED if self.state in BUSY_STATES else self.state

    async def stop(self) -> dict:
        self._stop_requested = True
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self.state = STATE_STOPPED
        self.pause_reason = ""
        self.pause_detail = ""
        return self.snapshot()

    async def _reap_task(self) -> None:
        """把上一轮协程收干净，再起新的一轮。

        ``pause()`` 只落状态、让协程自己在下一个检查点退出；如果用户暂停后立刻点
        "继续"，旧协程可能还挂在某个 ``await`` 上。两轮同时跑会双写 ``_results``，
        所以 resume 之前先把旧协程取消并等它真正结束，再重置状态起新一轮。
        """
        task, self._task = self._task, None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - 收尾时不追究
            pass

    def _pause(self, block: tuple, detail_extra: str = "") -> None:
        self.state = STATE_PAUSED
        self.pause_reason = block[0]
        self.pause_detail = (block[1] + (" " + detail_extra if detail_extra else "")).strip()
        self._step = STEP_PAUSED_NEED_HUMAN

    def _finish(self) -> None:
        if self._stop_requested:
            self.state = STATE_STOPPED
        elif self.state not in (STATE_PAUSED, STATE_USER_PAUSED):
            self.state = STATE_DONE

    # -- snapshot ----------------------------------------------------------

    def snapshot(self) -> dict:  # pragma: no cover - 子类实现
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# 能力 B：按需补查元数据
# --------------------------------------------------------------------------- #


class CnkiEnrichManager(_CnkiTaskBase):
    """会话内中文条目的知网补查（串行、单标签页、只在用户点了才跑）。"""

    busy_code = "E_CNKI_ENRICH_BUSY"

    def __init__(self, portable_root, *, config: PortableConfig | None = None,
                 store=None, cdp_factory=None, sleep_fn=None,
                 port: int | None = None) -> None:
        super().__init__(portable_root, config=config, cdp_factory=cdp_factory,
                         sleep_fn=sleep_fn, port=port)
        self._store = store
        self.session_id = ""
        self.total = 0
        self.enriched = 0
        self.skipped = 0
        self.failed = 0
        self.current_row_id = ""
        self.current_title = ""
        self._rows: list = []
        self._index = 0
        self._notes: list = []

    # -- store -------------------------------------------------------------

    def _store_for(self):
        if self._store is None:
            from litman.pipeline.discovery_store import DiscoverySessionStore

            self._store = DiscoverySessionStore(self.root)
        return self._store

    # -- selection ---------------------------------------------------------

    @staticmethod
    def _needs_enrich(record: dict) -> bool:
        """这条中文行还缺什么？缺就补，齐全就跳过。"""
        title = _text(record.get("title"))
        if not has_cjk(title):
            return False
        ids = dict(normalize_external_ids(record.get("external_ids")))
        if _text(record.get("confirmation_status")) != "confirmed":
            return True
        if not ids.get("cnki") or not _text(record.get("source_url")):
            return True
        if not _text(record.get("year")):
            return True
        if not _text(record.get("journal")) and not _text(record.get("institution")):
            return True
        return False

    def _select_rows(self, session_id: str, row_ids) -> list:
        store = self._store_for()
        wanted = {str(item) for item in (row_ids or []) if str(item or "").strip()}
        rows = []
        for record in store.all_rows(session_id):
            row_id = _text(record.get("row_id"))
            if not row_id:
                continue
            if wanted:
                if row_id in wanted:
                    rows.append(record)
                continue
            if self._needs_enrich(record):
                rows.append(record)
        return rows

    # -- lifecycle ---------------------------------------------------------

    async def start(self, session_id: str, *, row_ids=None, delay_min=None,
                    delay_max=None) -> dict:
        if self.is_busy():
            raise CnkiError(self.busy_code, "已有知网补查任务在运行或等待处理")
        store = self._store_for()
        session = store.get_session(session_id)
        if session is None:
            raise CnkiError("E_CNKI_SESSION_NOT_FOUND", str(session_id))
        rows = self._select_rows(session_id, row_ids)
        self.session_id = str(session_id)
        self._rows = rows
        self._index = 0
        self.total = len(rows)
        self.enriched = 0
        self.skipped = 0
        self.failed = 0
        self.completed = 0
        self.current_row_id = ""
        self.current_title = ""
        self._notes = []
        self._begin(delay_min=delay_min, delay_max=delay_max)
        if not rows:
            self.state = STATE_DONE
            self._notes.append("没有需要补查的中文条目")
            return self.snapshot()
        self._spawn(self._run())
        await asyncio.sleep(0)
        return self.snapshot()

    async def resume(self) -> dict:
        # 两种暂停都能继续：用户按的（PAUSED）与等人处理验证码的（PAUSED_NEED_HUMAN）。
        if self.state not in (STATE_PAUSED, STATE_USER_PAUSED):
            raise CnkiError("E_CNKI_NOT_PAUSED", "只有暂停中的任务可以继续")
        await self._reap_task()
        self.pause_reason = ""
        self.pause_detail = ""
        self._user_paused = False
        self.state = STATE_RUNNING
        self._stop_requested = False
        self._step = STEP_IDLE
        self._spawn(self._run())
        await asyncio.sleep(0)
        return self.snapshot()

    async def _run(self) -> None:
        try:
            client = self._client()
            async with client:
                try:
                    targets = await client.list_targets()
                except CdpError as exc:
                    raise CnkiError("E_CNKI_TAB_NOT_FOUND", exc.detail or exc.code) from None
                target = _pick_tab(targets, require_cnki=False)
                if target is None or not target.ws_url:
                    raise CnkiError("E_CNKI_TAB_NOT_FOUND",
                                    "请先在校园网 Chrome 打开知网任意页面")
                session = await client.connect_tab(target)
                while self._index < len(self._rows):
                    if self._stop_requested:
                        break
                    record = self._rows[self._index]
                    outcome = await self._enrich_one(session, record)
                    if outcome == "paused":
                        return  # 游标不动：resume 从这一条重来
                    self.completed += 1
                    if outcome == "ok":
                        self.enriched += 1
                    elif outcome == "failed":
                        self.failed += 1
                    else:
                        self.skipped += 1
                    self._index += 1
                    if self._index < len(self._rows):
                        await self._sleep_fn()(random.uniform(self.delay_min, self.delay_max))
            self._finish()
        except CnkiError as exc:
            if exc.code == "E_CNKI_NEED_HUMAN":
                self._pause((_reason_of(exc), _detail_of(exc)))
            else:
                self.state = STATE_ERROR
                self.error = "%s: %s" % (exc.code, exc.detail) if exc.detail else exc.code
        except asyncio.CancelledError:
            self.state = STATE_STOPPED
            raise
        except Exception as exc:  # noqa: BLE001 - 后台任务不能把异常丢进虚空
            self.state = STATE_ERROR
            self.error = "%s: %s" % (type(exc).__name__, exc)

    async def _enrich_one(self, session, record: dict) -> str:
        row_id = _text(record.get("row_id"))
        title = _text(record.get("title"))
        self.current_row_id = row_id
        self.current_title = title
        if not title:
            return "skip"
        await session.navigate(cnki_search_url(title), timeout=30.0)
        block = await _block_or_none(session)
        if block:
            self._pause(block, "第 %d 条（%s）" % (self._index + 1, title))
            return "paused"
        rows = await session.eval_js(JS_SEARCH_ROWS, await_promise=False)
        match = pick_cnki_match(title, record.get("first_author_family")
                                or (record.get("authors") or [None])[0], rows)
        if match is None:
            self._notes.append("未找到高置信匹配：%s" % title)
            return "skip"
        if _text(match.get("url")):
            await session.navigate(_text(match.get("url")), timeout=30.0)
            block = await _block_or_none(session)
            if block:
                self._pause(block, "第 %d 条（%s）" % (self._index + 1, title))
                return "paused"
            detail = await session.eval_js(JS_DETAIL, await_promise=False)
            if isinstance(detail, dict) and _text(detail.get("title")):
                match = detail
        patch = self._patch_for(record, match)
        if not patch:
            return "skip"
        try:
            self._store_for().update_row(self.session_id, row_id, patch)
        except Exception as exc:  # noqa: BLE001 - 单行失败不拖垮整批
            self._notes.append("写回失败 %s：%s" % (row_id, exc))
            return "failed"
        return "ok"

    @staticmethod
    def _patch_for(record: dict, match: dict) -> dict:
        """只补空位（ADR-0002）：已有值一个都不覆盖，绝不用检索结果改写书目。"""
        raw: dict = {}
        try:
            raw = cnki_item_to_bib_record(match).to_dict()
        except ValueError:
            return {}
        if not raw.get("title"):
            return {}
        patch: dict = {}
        # 文本字段：目标为空才补。
        for key in ("journal", "institution", "issue", "volume", "pages",
                    "doc_type", "degree", "language", "source_url"):
            if not _text(record.get(key)) and _text(raw.get(key)):
                patch[key] = raw[key]
        if not record.get("year") and raw.get("year"):
            patch["year"] = raw["year"]
        ids = dict(normalize_external_ids(record.get("external_ids")))
        found = dict(raw.get("external_ids") or {})
        merged = dict(ids)
        for name in EXTERNAL_ID_PRIORITY:
            if not merged.get(name) and found.get(name):
                merged[name] = found[name]
        if merged != ids:
            patch["external_ids"] = merged
        if not record.get("first_author_family") and raw.get("first_author_family"):
            patch["first_author_family"] = raw["first_author_family"]
        if not record.get("authors") and raw.get("authors"):
            patch["authors"] = list(raw["authors"])
        # 身份完整（题名 + 作者 + 知网号）才升级为已确认——与 BibRecord 同一条判据。
        if _text(record.get("confirmation_status")) != "confirmed":
            merged_ids = dict(normalize_external_ids(
                patch.get("external_ids", record.get("external_ids"))))
            authors = record.get("authors") or patch.get("authors") or []
            if _text(record.get("title")) and authors and merged_ids.get("cnki"):
                patch["confirmation_status"] = "confirmed"
                patch["decided_by"] = "auto"
                patch["tier"] = "A"
        return patch

    def snapshot(self) -> dict:
        return {
            "ok": True,
            "state": self.state,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "total": self.total,
            "completed": self.completed,
            "enriched": self.enriched,
            "skipped": self.skipped,
            "failed": self.failed,
            "current_index": self._index,
            "current_row_id": self.current_row_id,
            "current_title": self.current_title,
            "pause_reason": self.pause_reason,
            "pause_detail": self.pause_detail,
            "delay_min": self.delay_min,
            "delay_max": self.delay_max,
            "notes": list(self._notes[-20:]),
            "error": self.error,
        }


# --------------------------------------------------------------------------- #
# 能力 C：Stage-3 确定性批量下 PDF
# --------------------------------------------------------------------------- #


class CnkiStage3Manager(_CnkiTaskBase):
    """Stage-3 未完成条目的知网 PDF 兜底：一条一条下、校验、归档。

    数据库锁只在"读候选清单"与"归档这一条"两个瞬间被持有——浏览器下载期间
    ``.litman.lock`` 必须空着，否则内嵌终端里的 ``export`` / ``manual-import``
    会一直吃到 ``E_DB_LOCKED``。
    """

    busy_code = "E_CNKI_STAGE3_BUSY"

    def __init__(self, portable_root, *, config: PortableConfig | None = None,
                 cdp_factory=None, sleep_fn=None, port: int | None = None,
                 validator_backend=None) -> None:
        super().__init__(portable_root, config=config, cdp_factory=cdp_factory,
                         sleep_fn=sleep_fn, port=port,
                         validator_backend=validator_backend)
        self.job_id: int | None = None
        self.library_id = ""
        self.total = 0
        self.archived = 0
        self.caj_only = 0
        self.need_review = 0
        self.failed = 0
        self.skipped = 0
        self.current_item: dict | None = None
        self._items: list = []
        self._results: list = []
        self._index = 0
        self._run_dir: Path | None = None

    # --候选 ---------------------------------------------------------------

    def _collect(self, job_id, library_id) -> tuple:
        """一次短连接读出候选清单，返回后锁已经放掉。"""
        from litman.reporting import collect_unresolved
        from litman.server import db_access

        with db_access.short_db(self.root) as database:
            resolved = _resolve_job_id(database, job_id, library_id)
            if resolved is None:
                raise CnkiError("E_CNKI_NO_JOB", "没有找到可处理的作业")
            payload = collect_unresolved(database, int(resolved))
        return int(resolved), payload

    async def start(self, *, job_id=None, library_id: str = "", job_item_ids=None,
                    delay_min=None, delay_max=None) -> dict:
        if self.is_busy():
            raise CnkiError(self.busy_code, "已有知网 Stage-3 任务在运行或等待处理")
        try:
            resolved, payload = await asyncio.to_thread(
                self._collect, job_id, library_id)
        except CnkiError:
            raise
        except Exception as exc:  # noqa: BLE001 - E_DB_LOCKED 等
            raise CnkiError(getattr(exc, "code", "E_CNKI_DB"),
                            getattr(exc, "detail", "") or str(exc)) from None
        wanted = {int(item) for item in (job_item_ids or []) if _is_int(item)}
        items = []
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            if wanted:
                if _is_int(item.get("job_item_id")) and int(item["job_item_id"]) in wanted:
                    items.append(item)
                continue
            if _text(item.get("error_code")) == "CAJ_ONLY":
                continue  # 上一轮已确认只有 CAJ：保留在未完成清单里，但不再白跑
            if is_cnki_candidate_item(item):
                items.append(item)
        if not items:
            raise CnkiError("E_CNKI_NO_CANDIDATES", "该作业没有可交给知网的中文条目")
        self.job_id = resolved
        self.library_id = _text(payload.get("library_id")) or _text(library_id)
        self._items = items
        self._results = []
        self._index = 0
        self.total = len(items)
        self.archived = self.caj_only = self.need_review = self.failed = self.skipped = 0
        self.completed = 0
        self.current_item = None
        self._begin(delay_min=delay_min, delay_max=delay_max)
        self._run_dir = self.staging_root() / ("%s_%s" % (self.staging_prefix, self.run_id))
        self._spawn(self._run())
        await asyncio.sleep(0)
        return self.snapshot()

    async def resume(self) -> dict:
        # 两种暂停都能继续：用户按的（PAUSED）与等人处理验证码的（PAUSED_NEED_HUMAN）。
        if self.state not in (STATE_PAUSED, STATE_USER_PAUSED):
            raise CnkiError("E_CNKI_NOT_PAUSED", "只有暂停中的任务可以继续")
        await self._reap_task()
        self.pause_reason = ""
        self.pause_detail = ""
        self._user_paused = False
        self.state = STATE_RUNNING
        self._stop_requested = False
        self._step = STEP_IDLE
        self._spawn(self._run())
        await asyncio.sleep(0)
        return self.snapshot()

    async def _run(self) -> None:
        try:
            client = self._client()
            async with client:
                try:
                    targets = await client.list_targets()
                except CdpError as exc:
                    raise CnkiError("E_CNKI_TAB_NOT_FOUND", exc.detail or exc.code) from None
                target = _pick_tab(targets, require_cnki=False)
                if target is None or not target.ws_url:
                    raise CnkiError("E_CNKI_TAB_NOT_FOUND",
                                    "请先在校园网 Chrome 打开知网任意页面")
                session = await client.connect_tab(target)
                while self._index < len(self._items):
                    if self._stop_requested:
                        break
                    if self._user_paused:
                        return  # pause() 已经把状态落成 PAUSED，这里只需退出协程
                    item = self._items[self._index]
                    self.current_item = _item_view(item)
                    outcome = await self._process(session, item, client=client)
                    if outcome in ("paused", "stopped"):
                        # 两种中止都不该被 _finish() 改写成 DONE：暂停保持 PAUSED，
                        # 停止保持 STOPPED（stop() 已经落好了，这里只是兜底）。
                        if outcome == "stopped" and self.state not in (
                                STATE_STOPPED, STATE_PAUSED, STATE_USER_PAUSED):
                            self.state = STATE_STOPPED
                        return
                    self.completed += 1
                    self._index += 1
                    if self._index < len(self._items):
                        self._set_step(STEP_WAITING_INTERVAL)
                        stopped = await self._interruptible_sleep(
                            random.uniform(self.delay_min, self.delay_max))
                        if stopped == "stop":
                            break
                        if stopped == "pause":
                            return
            self._finish()
        except CnkiError as exc:
            if exc.code == "E_CNKI_NEED_HUMAN":
                self._pause((_reason_of(exc), _detail_of(exc)))
            else:
                self.state = STATE_ERROR
                self.error = "%s: %s" % (exc.code, exc.detail) if exc.detail else exc.code
        except asyncio.CancelledError:
            self.state = STATE_STOPPED
            raise
        except Exception as exc:  # noqa: BLE001
            self.state = STATE_ERROR
            self.error = "%s: %s" % (type(exc).__name__, exc)

    async def _process(self, session, item: dict, *, client=None) -> str:
        item_id = item.get("job_item_id")
        title = _text(item.get("title"))
        # 暂停后 resume 会重跑同一条：复用已有那一行结果，不再追加第二条摘要。
        while len(self._results) <= self._index:
            self._results.append({"job_item_id": None, "work_key": "", "title": "",
                                  "status": "PENDING", "error_code": "",
                                  "archived_rel_path": ""})
        entry = self._results[self._index]
        entry.update({"job_item_id": item_id, "work_key": _text(item.get("work_key")),
                      "title": title, "status": "PENDING", "error_code": "",
                      "archived_rel_path": ""})

        url = _text(item.get("source_url") or item.get("landing_url"))
        if not _is_cnki_url(url):
            url = ""
        if not url:
            match = await self._locate(session, item)
            if isinstance(match, str):
                # ``_locate`` 只可能回两种中止态串：用户按的暂停与秒断的停止。
                if match in ("paused", "stopped"):
                    entry["status"] = "PAUSED" if match == "paused" else "STOPPED"
                    return match
            if not match:
                return self._land(entry, "FAILED", "E_CNKI_NO_DETAIL_URL")
            url = _text(match.get("url"))
        # 详情页的 ``#pdfDown`` 也是 XHR 渲染的：``loadEventFired`` 一到就读按钮
        # 只会拿到空对象，然后一路被判成 E_CNKI_NO_PDF_BUTTON。
        self._set_step(STEP_WAITING_RENDER)
        await session.navigate(url, timeout=30.0)
        payload, why = await self._wait_for_render(session, "detail")
        if why in ("pause", "stop"):
            entry["status"] = "PAUSED" if why == "pause" else "STOPPED"
            return "paused" if why == "pause" else "stopped"
        if why == "need_human":
            block = _overlay_block(payload)
            self._pause(block, "第 %d 条（%s）" % (self._index + 1, title))
            entry["status"] = "PAUSED"
            entry["error_code"] = block[0]
            return "paused"
        if why == "timeout":
            return self._land(entry, "FAILED", "E_CNKI_NO_PDF_BUTTON")
        buttons = payload if isinstance(payload, dict) else {}
        pdf_button = buttons.get("pdf") if isinstance(buttons.get("pdf"), dict) else None
        caj_button = buttons.get("caj") if isinstance(buttons.get("caj"), dict) else None
        if not pdf_button and caj_button:
            await self._mark_caj_only(item_id)
            self.caj_only += 1
            return self._land(entry, "CAJ_ONLY", "CAJ_ONLY")
        if not pdf_button:
            return self._land(entry, "FAILED", "E_CNKI_NO_PDF_BUTTON")

        self._set_step(STEP_CLICKING_PDF)
        directory = (self._run_dir or self.staging_root()) / (
            "item_%03d" % (self._index + 1))
        directory.mkdir(parents=True, exist_ok=True)
        await session.set_download_behavior(directory)
        before = _snapshot_files(directory)
        # 点击前先记下已存在的标签页：``#pdfDown`` 是 ``target="_blank"``，知网会
        # 新开一个标签页去下载；连下几篇后那个新标签页可能被换成拼图校验页，而
        # 原详情页一句提示都不会有。列标签页失败不该影响主流程，退化成空集。
        before_tab_ids: set = set()
        if client is not None:
            try:
                before_tab_ids = {str(target.id) for target in await client.list_targets()}
            except Exception:  # noqa: BLE001
                before_tab_ids = set()
        if not await _eval_click(session, _click_js(pdf_button)):
            return self._land(entry, "FAILED", "E_CNKI_CLICK_FAILED")
        block = await _block_or_none(session)
        if block:
            self._pause(block, "第 %d 条（%s）" % (self._index + 1, title))
            entry["status"] = "PAUSED"
            entry["error_code"] = block[0]
            return "paused"
        self._set_step(STEP_WAITING_DOWNLOAD)
        pdf, why = await self._wait_for_pdf(session, directory, before, title,
                                           client=client,
                                           before_tab_ids=before_tab_ids)
        if why in ("pause", "stop"):
            entry["status"] = "PAUSED" if why == "pause" else "STOPPED"
            return "paused" if why == "pause" else "stopped"
        if why == "need_human":
            entry["status"] = "PAUSED"
            entry["error_code"] = self.pause_reason or "E_CNKI_NEED_HUMAN"
            return "paused"
        if pdf is None:
            return self._land(entry, "FAILED", "E_CNKI_DOWNLOAD_TIMEOUT")
        _rename_download(pdf, _text(item.get("suggested_filename")))

        self._set_step(STEP_ARCHIVING)
        outcome = await asyncio.to_thread(self._archive, directory, item)
        if outcome.get("status") == "ARCHIVED":
            self.archived += 1
            return self._land(entry, "ARCHIVED", "",
                              archived_rel_path=_text(outcome.get("rel_path")))
        if outcome.get("status") == "NEED_REVIEW":
            self.need_review += 1
            return self._land(entry, "NEED_REVIEW", _text(outcome.get("error_code")))
        self.failed += 1
        return self._land(entry, "FAILED", _text(outcome.get("error_code")) or "E_ARCHIVE")

    async def _wait_for_render(self, session, kind: str, *,
                               timeout: float | None = None) -> tuple:
        """轮询 ``JS_PAGE_DIAGNOSTIC`` 直到 DOM 真的渲染出来（最长 15 秒）。

        返回 ``(payload, why)``：``why == ""`` 表示可以继续；``"pause"`` / ``"stop"``
        是用户操作；``"need_human"`` 是页面弹了可见的验证码/登录框；``"timeout"``
        是 15 秒还没内容。用**轮数**而不是墙钟判超时——注入假 sleep 的测试因此也能
        正常收敛，而不会被真实的 ``monotonic()`` 拖住。
        """
        limit = max(1, int(round((timeout or RENDER_TIMEOUT) / RENDER_POLL)))
        payload: dict = {}
        for _tick in range(limit + 1):
            state = self._should_abort()
            if state:
                return payload, state
            diag = await session.eval_js(JS_PAGE_DIAGNOSTIC, await_promise=False)
            diag = diag if isinstance(diag, dict) else {}
            if diag.get("has_visible_overlay"):
                return diag, "need_human"
            if kind == "search":
                if diag.get("has_result_rows") or int(diag.get("result_row_count") or 0) > 0:
                    return diag, ""
                text = _text(diag.get("visible_text"))
                # 明确"零结果"也要立刻收敛：白等 15 秒不会让结果变出来。
                if "没有找到" in text or "无检索结果" in text or "0 条" in text:
                    return diag, ""
                # 诊断块一问三不知（老页面、选择器被改）时退回直接数行：多问一次
                # JS 很便宜，因为一个判据失灵就白等满 15 秒才是真的贵。
                rows = await session.eval_js(JS_SEARCH_ROWS, await_promise=False)
                if isinstance(rows, list) and rows:
                    return diag, ""
            else:
                buttons = await session.eval_js(JS_DOWNLOAD_BUTTONS, await_promise=False)
                if isinstance(buttons, dict) and (buttons.get("pdf") or buttons.get("caj")):
                    return buttons, ""
            state = await self._interruptible_sleep(RENDER_POLL)
            if state:
                return payload, state
        return payload, "timeout"

    async def _wait_for_pdf(self, session, directory: Path, before, title: str = "",
                            *, client=None, before_tab_ids=None) -> tuple:
        """分片等 PDF 落盘：每 0.25 秒看一次文件、一次页面有没有弹验证码。

        返回 ``(pdf_path_or_None, why)``；``why`` 的取值同 :meth:`_wait_for_render`，
        另有 ``"timeout"``。``Browser.setDownloadBehavior`` 已经把整个浏览器实例的
        下载接管到 ``directory``，所以新标签页 / 重定向触发的下载也落在同一个目录，
        这里的目录扫描对两者一视同仁。

        ``client`` / ``before_tab_ids`` 一起打开第二条观测线：点击 ``#pdfDown`` 会
        新开一个标签页，那个标签页若被换成 ``bar.cnki.net/bar/verify`` 的拼图校验页，
        **原详情页毫无提示**。只盯原标签页的话这里会白等 45 秒。所以每 4 轮（约 1
        秒）扫一次新出现的知网标签页，命中就立刻转 ``PAUSED_NEED_HUMAN`` 提醒用户去
        完成校验——绝不尝试绕过。
        """
        limit = max(1, int(round(PDF_TIMEOUT / RENDER_POLL)))
        # 根因 2：``stable`` 必须在循环外建一次、跨切片活下去。每轮新建一个空字典
        # 等于每 0.25 秒从零开始数文件大小，"两次采样一致"永远不可能成立——1.47 MB
        # 的 PDF 明明已经完整落盘，也要一路等到 45 秒报 E_CNKI_DOWNLOAD_TIMEOUT。
        stable: dict = {}
        for _tick in range(limit):
            state = self._should_abort()
            if state:
                return None, state
            if client is not None and _tick % 4 == 0:
                tab_block = await self._new_tab_block(client, before_tab_ids)
                if tab_block:
                    self._pause(tab_block, "第 %d 条（%s）" % (self._index + 1, title))
                    return None, "need_human"
            block = await _block_or_none(session)
            if block:
                self._pause(block, "第 %d 条（%s）" % (self._index + 1, title))
                return None, "need_human"
            try:
                pdf = await session.wait_for_new_pdf(
                    directory, before, timeout=RENDER_POLL,
                    poll_interval=RENDER_POLL, stable=stable)
            except TypeError:
                # 老替身只认 ``timeout``：它自己会在单次调用里采两次样，行为不变。
                pdf = await session.wait_for_new_pdf(
                    directory, before, timeout=RENDER_POLL)
            if pdf is not None:
                return pdf, ""
        return None, "timeout"

    async def _new_tab_block(self, client, before_tab_ids) -> tuple | None:
        """点击后**新出现**的知网标签页里有没有验证码/登录墙；返回 ``(reason, detail)``。

        只认 ``page``、只认知网域名、只认点击前不存在的 id：旧标签页（别的页面、
        扩展页、worker）一律不看，避免把一张早已开着的"verify"文档误判成拦截。
        """
        known = {str(item) for item in (before_tab_ids or ())}
        try:
            targets = await client.list_targets()
        except Exception:  # noqa: BLE001 - 列标签页失败不该打断下载等待
            return None
        for target in targets or ():
            if str(getattr(target, "target_type", "")) != "page":
                continue
            if str(getattr(target, "id", "")) in known:
                continue
            url = str(getattr(target, "url", "") or "")
            title = str(getattr(target, "title", "") or "")
            if not _is_cnki_url(url):
                continue
            block = detect_cnki_block_signal(url, title, "")
            if block:
                return block
        return None

    async def _locate(self, session, item: dict):
        """没有知网详情页时，按题名+作者在知网检索定位；返回匹配行或 ``None``。"""
        title = _text(item.get("title"))
        if not title:
            return None
        self._set_step(STEP_LOCATING)
        await session.navigate(cnki_search_url(title), timeout=30.0)
        payload, why = await self._wait_for_render(session, "search")
        if why in ("pause", "stop"):
            return "paused" if why == "pause" else "stopped"
        if why == "need_human":
            self._pause(_overlay_block(payload),
                        "第 %d 条（%s）" % (self._index + 1, title))
            return "paused"
        if why == "timeout":
            raise CnkiError("E_CNKI_RENDER_TIMEOUT",
                            "知网检索页 %.0f 秒内没有渲染出结果列表" % RENDER_TIMEOUT)
        rows = await session.eval_js(JS_SEARCH_ROWS, await_promise=False)
        match = pick_cnki_match(title, item.get("first_author_family"), rows)
        return match or None

    def _land(self, entry: dict, status: str, error_code: str,
              archived_rel_path: str = "") -> str:
        entry["status"] = status
        entry["error_code"] = error_code
        entry["archived_rel_path"] = archived_rel_path
        return status.lower()

    async def _mark_caj_only(self, item_id) -> None:
        """只有 CAJ：把 ``job_items.error_code`` 记成 ``CAJ_ONLY``，不动磁盘不动 works。"""
        if not _is_int(item_id):
            return
        await asyncio.to_thread(self._set_error_code, int(item_id), "CAJ_ONLY")

    def _set_error_code(self, item_id: int, code: str) -> None:
        from litman.server import db_access

        with db_access.short_db(self.root) as database:
            row = database._conn.execute(
                "SELECT stage FROM job_items WHERE id = ?", (item_id,)).fetchone()
            stage = _text(row["stage"]) if row is not None else "stage3"
            database.update_item_stage(item_id, stage or "stage3", error_code=code)

    def _archive(self, directory: Path, item: dict) -> dict:
        """走入口桥：``import_manual_directory`` → ``pdf_tech`` + ``identity`` → 归档。"""
        from litman.archive import import_manual_directory
        from litman.server import db_access

        job_id = self.job_id
        if job_id is None:
            return {"status": "FAILED", "error_code": "E_CNKI_NO_JOB"}
        try:
            with db_access.short_db(self.root) as database:
                result = import_manual_directory(
                    database, directory, self.library_id, job_id=int(job_id),
                    move_processed=True,
                    validator_backend=self._validator_backend)
        except Exception as exc:  # noqa: BLE001 - 归档失败只影响这一条
            return {"status": "FAILED",
                    "error_code": getattr(exc, "code", "") or "E_ARCHIVE",
                    "detail": str(exc)}
        entries = [entry for entry in (result.get("items") or []) if isinstance(entry, dict)]
        if not entries:
            return {"status": "FAILED", "error_code": "E_CNKI_NOT_IMPORTED"}
        best = entries[0]
        status = _text(best.get("status")).upper()
        if status in ("SUCCESS", "ALREADY_ARCHIVED"):
            return {"status": "ARCHIVED", "rel_path": _text(best.get("rel_path"))}
        if status in ("NEED_REVIEW", "AMBIGUOUS", "INSUFFICIENT_EVIDENCE"):
            return {"status": "NEED_REVIEW", "error_code": status}
        return {"status": "FAILED", "error_code": status or "E_ARCHIVE"}

    def snapshot(self) -> dict:
        return {
            "ok": True,
            "state": self.state,
            "run_id": self.run_id,
            "job_id": self.job_id,
            "library_id": self.library_id,
            "total": self.total,
            "completed": self.completed,
            "archived": self.archived,
            "caj_only": self.caj_only,
            "need_review": self.need_review,
            "failed": self.failed,
            "skipped": self.skipped,
            "current_index": self._index,
            "current_item": self.current_item,
            "pause_reason": self.pause_reason,
            "pause_detail": self.pause_detail,
            "delay_min": self.delay_min,
            "delay_max": self.delay_max,
            # Wave 42A：只在末尾追加，既有字段一个都没改名——前端按老键读也不会坏。
            "current_step": self._current_step(),
            "can_pause": self.state == STATE_RUNNING,
            "can_resume": self.state in (STATE_PAUSED, STATE_USER_PAUSED),
            "can_stop": self.state in (STATE_RUNNING, STATE_PAUSED, STATE_USER_PAUSED),
            "items": [_item_result_view(entry,
                                        user_paused=self.state == STATE_USER_PAUSED)
                      for entry in self._results],
            "error": self.error,
        }


#: ``status``（大写，既有）→ ``status_key``（小写，Wave 42A 给前端的状态枚举）。
_STATUS_KEYS = {
    "PENDING": "pending",
    "RUNNING": "running",
    "ARCHIVED": "archived",
    "FAILED": "failed",
    "SKIPPED": "skipped",
    "CAJ_ONLY": "skipped",
    "NEED_REVIEW": "failed",
    "PAUSED": "paused_need_human",
    "PAUSED_NEED_HUMAN": "paused_need_human",
    "STOPPED": "stopped",
}


def _item_result_view(entry: dict, *, user_paused: bool = False) -> dict:
    """逐条结果视图：老键原样保留，另加三个前端要用的别名。

    ``PAUSED`` 这个 ``status`` 同时被"用户按了暂停"与"页面要人处理"两条路径写，
    所以 ``status_key`` 需要外面告诉它到底是哪一种——前端要靠这个决定是显示
    "已暂停，可继续"还是"请回 Chrome 处理验证码"。
    """
    view = dict(entry)
    status = _text(entry.get("status")).upper()
    if user_paused and status == "PAUSED":
        view["status_key"] = "paused"
    else:
        view["status_key"] = _STATUS_KEYS.get(status, "pending")
    view["item_id"] = entry.get("job_item_id")
    # ``archived_rel_path`` 是老名字，``pdf_path`` 是任务书里的名字，指向同一个值。
    view["pdf_path"] = _text(entry.get("archived_rel_path")) or None
    return view


def _overlay_block(diag) -> tuple:
    """把 ``JS_PAGE_DIAGNOSTIC`` 的遮罩信息折成 ``_pause`` 要的 ``(reason, detail)``。

    遮罩只说明"有人机验证/登录框"，我们**绝不去点它**——只把状态切成
    ``PAUSED_NEED_HUMAN`` 并提示用户切回 Chrome 手动处理。
    """
    data = diag if isinstance(diag, dict) else {}
    reason = _text(data.get("overlay_kind")) or "need_human"
    text = _text(data.get("overlay_text"))[:200]
    return (reason, text or "页面出现了人机验证或登录弹窗，请在 Chrome 里处理后继续")


def _item_view(item: dict) -> dict:
    return {"job_item_id": item.get("job_item_id"),
            "work_key": _text(item.get("work_key")),
            "title": _text(item.get("title"))}


def _is_int(value) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    try:
        int(value)
    except (TypeError, ValueError):
        return False
    return True


def _resolve_job_id(database, job_id, library_id: str):
    raw = str(job_id).strip() if job_id is not None else ""
    if raw and raw.casefold() != "latest":
        try:
            return int(raw)
        except ValueError:
            raise CnkiError("E_CNKI_JOB_SELECTOR", raw) from None
    return database.get_latest_job_id(library_id=library_id or None)


def _snapshot_files(directory: Path) -> set:
    try:
        return {path.name for path in directory.glob("*.pdf")}
    except OSError:  # pragma: no cover
        return set()


#: Windows 文件名里不允许出现的字符——与出口桥的 ``suggested_filename`` 同一套规则。
_UNSAFE_FILENAME = str.maketrans({"/": "_", "\\": "_", ":": "_", "*": "_",
                                 "?": "_", '"': "_", "<": "_", ">": "_", "|": "_"})


def _rename_download(path: Path, suggested: str) -> Path:
    """把下载下来的 PDF 改成出口桥认得的名字（失败就保留原名，绝不抛）。

    名字是入口桥唯一的确定性证据：``import_manual_directory`` 先按文件名找候选，
    找不到才退回内容证据。所以这一步的重点是"别把名字弄坏"，而不是"一定要改名"。
    """
    name = _text(suggested)
    if not name:
        return path
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    name = name.translate(_UNSAFE_FILENAME).strip(" .")
    if not name or name.lower() == path.name.lower():
        return path
    target = path.with_name(name)
    try:
        if target.exists():
            target.unlink()
        path.rename(target)
    except OSError:  # pragma: no cover - 被占用 / 权限
        return path
    return target


__all__ = [
    "BLOCK_CAPTCHA",
    "BLOCK_LOGIN",
    "BLOCK_PAYWALL",
    "BLOCK_RATE_LIMIT",
    "CNKI_HOSTS",
    "CnkiEnrichManager",
    "CnkiError",
    "CnkiStage3Manager",
    "JS_EXTRACT_SEARCH_RESULTS",
    "JS_PAGE_DIAGNOSTIC",
    "TITLE_MATCH_THRESHOLD",
    "capture_cnki_tab",
    "cnki_item_to_bib_record",
    "cnki_search_url",
    "detect_cnki_block_signal",
    "is_cnki_candidate_item",
    "parse_cnki_id_from_url",
    "pick_cnki_match",
]
