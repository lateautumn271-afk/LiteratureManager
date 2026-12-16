"""知网（CNKI）阻断识别、条目解析与标签页读取（P2 Wave 49A 自 cnki_cdp 拆出）。

纯识别 + 解析 + 页面读取；不绕过任何人机校验，不碰 L1/L2 获取链。
"""

from __future__ import annotations

import asyncio
import random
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
from .cnki_scripts import (
    JS_BODY_TEXT,
    JS_DETAIL,
    JS_NEXT_PAGE,
    JS_PAGE_DIAGNOSTIC,
    JS_PAGE_NO,
    JS_SEARCH_ROWS,
    JS_EXTRACT_SEARCH_RESULTS,
    _eval_click,
)

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

#: 认得出"这是知网"的主机片段。``kns.cnki.net`` 是检索与详情，``cnki.net`` 是
#: 门户与机构登录，``cnki.com.cn`` 是部分老的期刊页。
CNKI_HOSTS = ("kns.cnki.net", "cnki.net", "cnki.com.cn")

#: 中国期刊 / 知网 DOI 的识别标记（统一小写比较）：知网独家 DOI（``/j.cnki.``）
#: 与国内期刊 DOI（``/j.issn.``）。
_CN_JOURNAL_DOI_MARKERS = ("/j.cnki.", "j.cnki.", "/j.issn.", "j.issn.")
#: 中国大陆常见 DOI 注册前缀（10.3969 = 万方/知网；其余为国内期刊/数据库）。
_CN_DOI_PREFIXES = (
    "10.3969/", "10.13907/", "10.3785/", "10.1631/", "10.3724/", "10.1360/",
    "10.7498/", "10.6023/", "10.7503/", "10.7641/", "10.19720/", "10.19582/",
)


def is_cn_journal_doi(doi) -> bool:
    """是不是中国期刊 / 知网 DOI（大小写无关；外文前缀如 ``10.1186/`` 不算）。"""
    text = str(doi or "").strip().casefold()
    for prefix in ("https://doi.org/", "http://doi.org/", "http://dx.doi.org/",
                   "https://dx.doi.org/"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if text.startswith("doi:"):
        text = text[4:].strip()
    if not text:
        return False
    if any(marker in text for marker in _CN_JOURNAL_DOI_MARKERS):
        return True
    return text.startswith(_CN_DOI_PREFIXES)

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
    """Stage-3 未完成条目能不能交给知网引擎（Wave 56A 口径）。

    五条正面证据（任一即可）：出版商提示是 ``cnki``、平台标识里有知网号、
    落地页是知网域名、DOI 本身是中国期刊 / 知网 DOI（如 ``10.13907/j.cnki.*``
    或 ``10.3785/j.issn.*``），或"中文题名/语言且没有明确的外文出版商 DOI"。
    """
    if not isinstance(item, dict):
        return False
    hint = _text(item.get("publisher_hint")).casefold()
    if hint == "cnki":
        return True
    ids = dict(normalize_external_ids(item.get("external_ids")))
    if ids.get("cnki"):
        return True
    urls = " ".join(_text(item.get(key)).casefold()
                    for key in ("landing_url", "source_url"))
    if any(host in urls for host in CNKI_HOSTS):
        return True
    doi = _text(item.get("doi"))
    language = _text(item.get("language")).casefold()
    title = _text(item.get("title"))
    if doi and is_cn_journal_doi(doi):
        return True
    if language.startswith("zh") or has_cjk(title):
        if not doi:
            return True
        return hint in ("", "unknown", "cnki")
    return False


def cnki_search_url(query: str, *, korder: str = "") -> str:
    """知网检索页 URL；``korder="DOI"`` 时带上 ``korder=DOI`` 精确检索 DOI。"""
    kw = quote(_text(query))
    if _text(korder).upper() == "DOI":
        return CNKI_SEARCH_URL.replace("?kw=", "?korder=DOI&kw=") % kw
    return CNKI_SEARCH_URL % kw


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
