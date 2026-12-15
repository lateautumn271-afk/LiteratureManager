"""阶段二候选收集、镜像尝试与 L2 最后备选（Wave 49B 从 orchestrator 拆出）。

严守 ADR-0005 的双重门控：只有在链上存在已启用的 L2 适配器且 L1 已穷尽
（``l1_exhausted=True``）时才会解析 L2 镜像；按源短路、健康熔断、TLS 校验与
``CAPTCHA_REQUIRED`` 人工接管语义逐字保留。
"""

from __future__ import annotations

import inspect

from ..acquisition.sources import (
    PUBLISHER_HOSTS,
    Candidate,
    _host_is,
    _url_host,
    extract_landing_pdf_urls,
    sanitize_url,
)
from ..acquisition.temp_workspace import TempBudgetExceeded
from ..portable import LAST_RESORT_SOURCES
from ..validation import validate_candidate

# 多源聚合后最多依次尝试的镜像数。V2.2 起提到 10：单个站点（例如被 Cloudflare
# 拦成 403 的 Europe PMC）不该挤占后面合法机构库的尝试名额。
MAX_MIRRORS = 10

#: L2 最后备选（Sci-Hub 镜像）的独立子预算：与 L1 的 ``MAX_MIRRORS`` 互不侵占，
#: 也刻意给得小——L2 只是最后备选，不是第二个主通道。
L2_MAX_MIRRORS = 3

# 全部候选都失败时，保留"信息量最高"的那条码：不能因为最后一个是 404
# 就把前面真正的 FORBIDDEN / HTML_NOT_PDF 盖掉——那正是用户最需要看到的线索。
_FAILURE_INFORMATIVENESS = {
    # NEED_REVIEW 权重最高：某个镜像**已经下载到 PDF**并跑完双重校验，
    # 只是身份存疑——这个信息量远大于其它镜像的 403 / HTML 页，绝不能被覆盖成 FAILED。
    "NEED_REVIEW": 95, "FORBIDDEN": 90, "BLOCKED_PERMISSION": 88, "HTML_NOT_PDF": 85,
    "INVALID_PDF": 80, "RATE_LIMITED": 70,
    # L2 命中人机验证是**可执行的人工动作**（"去浏览器里点一下"），比特意去看
    # HTTP_401 / NO_CANDIDATE 有用得多；但仍低于 NEED_REVIEW（local 候选已落盘）。
    "CAPTCHA_REQUIRED": 72,
    "TRANSPORT_ERROR": 68, "TIMEOUT": 66, "SERVICE_UNAVAILABLE": 60,
    "HTTP_401": 58, "HTTP_202": 56, "TEMP_BUDGET_EXCEEDED": 55,
    # 源在冷却期：比"没有候选"（30）更具体——它说的是"这个源还没试，因为刚被限流"。
    "COOLDOWN_SKIPPED": 44,
    "E_DOWNLOAD": 50, "NO_OA_CANDIDATE": 30, "NO_CANDIDATE": 28, "NOT_FOUND": 20,
}


def _info_rank(code: str) -> int:
    return _FAILURE_INFORMATIVENESS.get(str(code or ""), 42)


def _pick_failure(current, candidate) -> dict:
    if current is None:
        return candidate
    return candidate if _info_rank(candidate.get("code")) > _info_rank(current.get("code")) \
        else current


#: L2 影子库来源名（与 ``portable.LAST_RESORT_SOURCES`` 同源，这里只做成查表集合）。
#: Wave 39A 起是三个（scihub / libgen / annas_archive），集合本身不参与任何门控——
#: 门控永远是 ``enable_shadow_library_fallback`` + ``l1_exhausted`` 那两道。
_L2_SOURCE_NAMES = frozenset(name.casefold() for name in LAST_RESORT_SOURCES)

#: trail 里**不算失败**的码：成功聚合、预处理跳过、L2 自身门控拒绝。
#: ``SKIPPED_NOT_CHINESE``（Wave 36A）也算——那是中文 L1 源对英文目标的一句
#: "与我无关"，写进 ``source_attempts`` 只会给每条英文文献添两行假失败。
_TRAIL_NON_FAILURE = frozenset({"CANDIDATES", "SKIPPED_PREFETCHED", "SKIPPED_DISABLED",
                                "SKIPPED_L1_NOT_EXHAUSTED", "DEFERRED_UNTIL_L1_EXHAUSTED",
                                "SKIPPED_NOT_CHINESE"})


def _collect_candidates(chain, doi: str, item_id, skip_sources=None) -> tuple:
    """返回 ``(candidates, error)``；有 ``collect_candidates`` 就聚合，否则回退 lookup。

    ``skip_sources`` 会传给链（V2.4）：批量预取已经覆盖的源不必再问一遍。

    签名与返回值保持不变——它是被测试直接调用的旧接口；需要 trail 的调用方走
    :func:`_collect_candidates_with_trail`。
    """
    candidates, error, _trail = _collect_candidates_with_trail(
        chain, doi, item_id, skip_sources=skip_sources)
    return candidates, error


def _collect_candidates_with_trail(chain, doi: str, item_id, skip_sources=None) -> tuple:
    """同 :func:`_collect_candidates`，但额外返回 L1 查源的 ``trail``。

    trail 只有进了 L2 阶段才有用：它要证明"L1 每条都跑过、为什么失败"，这是
    L2 第二道门控（``l1_exhausted``）留下的证据。
    """
    collector = getattr(chain, "collect_candidates", None)
    if callable(collector):
        attempts = [dict(item_id=str(item_id), skip_sources=skip_sources)] \
            if skip_sources else [dict(item_id=str(item_id))]
        if skip_sources:
            # 老实现不接受 skip_sources：退化成不带该参数的一次调用。
            attempts.append(dict(item_id=str(item_id)))
        last_error = None
        for kwargs in attempts:
            try:
                candidates, trail = collector(doi, **kwargs)
                return list(candidates or ()), None, list(trail or ())
            except TypeError:  # 只接受 doi / 不接受 skip_sources 的实现
                last_error = ("TypeError", None)
                continue
            except Exception as exc:  # noqa: BLE001
                return [], _lookup_error(exc), []
        if last_error is not None:
            try:
                candidates, trail = collector(doi)
                return list(candidates or ()), None, list(trail or ())
            except Exception as exc:  # noqa: BLE001
                return [], _lookup_error(exc), []

    try:
        result = chain.lookup(doi, item_id=str(item_id))
    except Exception as exc:  # noqa: BLE001
        return [], _lookup_error(exc), []
    if not getattr(result, "ok", False):
        return [], {"ok": False, "kind": "failed",
                    "code": getattr(result, "code", "NO_CANDIDATE"),
                    "detail": getattr(result, "detail", "") or "没有可用下载候选"}, []
    return list(getattr(result, "candidates", ()) or ()), None, []


def _l2_available(chain) -> bool:
    """链上是否真有**已开启**的 L2 适配器（开关关着＝完全不进阶段 C）。"""
    return bool(getattr(chain, "has_enabled_last_resort", False))


def _collect_last_resort(chain, doi: str, item_id, only_sources=None) -> tuple:
    """取 L2 候选；返回 ``(candidates, trail)``。缺方法/异常一律安静降级。

    ``only_sources`` 用于按源逐个尝试（命中即短路后续 L2 源）；对不接受该关键字
    的旧替身自动退回一次性全量调用。
    """
    collector = getattr(chain, "collect_last_resort_candidates", None)
    if not callable(collector):
        return [], []
    kwargs = {"item_id": str(item_id), "l1_exhausted": True}
    if only_sources:
        kwargs["only_sources"] = only_sources
    try:
        try:
            rows, trail = collector(doi, **kwargs)
        except TypeError as exc:
            if "only_sources" not in str(exc):
                raise
            kwargs.pop("only_sources", None)
            rows, trail = collector(doi, **kwargs)
        return list(rows or ()), list(trail or ())
    except Exception as exc:  # noqa: BLE001 - L2 出问题不能毁掉已经跑完的 L1
        # Wave 39A：L2 不再只有 scihub，所以失败留痕也不该写死一个名字——记第一个
        # 名义上的 L2 源即可，它的作用是"这次 L2 抛异常了"，而不是"具体是谁"。
        return [], [{"source": LAST_RESORT_SOURCES[0], "code": "SOURCE_ERROR",
                     "detail": type(exc).__name__}]


#: 中文 L1 源能给出的"有意义"的失败码，按信息量从高到低。
_CN_INFORMATIVE_CODES = ("CAPTCHA_REQUIRED", "LOGIN_REQUIRED", "RATE_LIMITED",
                         "HTTP_ERROR", "TRANSPORT_ERROR", "SOURCE_ERROR")


def _cn_failure_code(trail) -> str:
    """中文 L1 全失败时给条目的错误码：能说"要人去浏览器点一下"就别只说"没有源"。"""
    codes = {str(row.get("code") or "") for row in trail or ()
             if isinstance(row, dict)}
    for code in _CN_INFORMATIVE_CODES:
        if code in codes:
            return code
    return "E_NO_DOI_SOURCE"


def _cn_failure_detail(trail) -> str:
    """把中文 L1 的 trail 压成一行可读的原因（写进 job_items.detail）。"""
    parts = []
    for row in trail or ():
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "")
        if not code or code in _TRAIL_NON_FAILURE:
            continue
        parts.append("%s=%s" % (row.get("source") or "cn", code))
    suffix = "（%s）" % "；".join(parts) if parts else ""
    code = _cn_failure_code(trail)
    if code == "CAPTCHA_REQUIRED":
        return ("无 DOI：中文 L1 源命中人机验证，需人工在浏览器处理，程序不绕过" + suffix)
    if code == "LOGIN_REQUIRED":
        return ("无 DOI：中文 L1 源需要登录查看，程序不绕过" + suffix)
    return ("无 DOI：中文 L1 源均未给出可下载的公开全文，已列入未完成清单" + suffix)


def _backfill_l1_trail(trail, record_attempt) -> None:
    """把 L1 查源 trail 里的失败补写成 ``source_attempts`` 行。

    只在进入 L2 阶段前调用：那时 ``source_attempts`` 必须完整自证"L1 全部跑完并
    记录每条失败原因"。开关关着时不调用，因此默认路径的遥测逐字节不变。
    """
    for row in trail or ():
        if not isinstance(row, dict):
            continue
        source = str(row.get("source") or "")
        code = str(row.get("code") or "")
        if not source or not code:
            continue
        if source.casefold() in _L2_SOURCE_NAMES or code in _TRAIL_NON_FAILURE:
            continue
        record_attempt(source, "", row.get("http_status"), code,
                       str(row.get("detail") or ""))


def _lookup_error(exc) -> dict:
    return {"ok": False, "kind": "failed", "code": "E_SOURCE_LOOKUP",
            "detail": "%s: %s" % (type(exc).__name__, exc)}


def _landing_expansion_allowed(candidate, url: str, outcome) -> bool:
    """只对"200 的公开 HTML 落地页"展开，且**只展开一跳**、绝不碰出版商站点。"""
    if outcome.code != "HTML_NOT_PDF" or outcome.http_status != 200:
        return False
    if (getattr(candidate, "note", "") or "") == "landing_pdf":
        return False      # 展开产物不再展开：杜绝递归
    # L2 的候选已经是镜像落地页里解析出来的直链：再展开一次只会白打一次镜像。
    if str(getattr(candidate, "source", "") or "").casefold() in _L2_SOURCE_NAMES:
        return False
    host = _url_host(url)
    if not host:
        return False
    # V2.8 止损：PMC 的 200 HTML 是 `<title>Preparing to download ...</title>` 反爬
    # 等待页，里面根本没有 PDF 直链——再发一次 peek_text 纯属白耗往返。
    if _host_is(host, "pmc.ncbi.nlm.nih.gov"):
        return False
    # V2.9：机构 TDM 是直接返回 PDF/XML 的 API 端点，没有 HTML 落地页可抓；
    # 对它做 peek_text 只会白烧一次配额。
    if _host_is(host, "api.wiley.com") or _host_is(host, "api.elsevier.com"):
        return False
    return not any(_host_is(host, domain) for domain in PUBLISHER_HOSTS)


def _expand_landing(downloader, candidate, url: str, outcome, *,
                    expanded: set, tried: set) -> list:
    """读一次落地页 HTML，把里面的 PDF 直链变成新候选（读失败就安静放弃）。"""
    if url in expanded or not _landing_expansion_allowed(candidate, url, outcome):
        return []
    expanded.add(url)
    peek = getattr(downloader, "peek_text", None)
    if not callable(peek):
        return []
    try:
        html = peek(url)
    except Exception:  # noqa: BLE001 - 落地页读不到不影响其它候选
        return []
    if not html:
        return []
    rows = []
    for link in extract_landing_pdf_urls(html, url):
        if link in tried:
            continue
        rows.append(Candidate(getattr(candidate, "source", "landing"), link,
                              doi=getattr(candidate, "doi", None), note="landing_pdf"))
    return rows


def _new_mirror_state() -> dict:
    return {"tried": set(), "expanded": set(), "worst": None, "budget": MAX_MIRRORS}


def _call_optional(caller, payload: dict, optional: tuple):
    """按"可选关键字"调用 ``caller(payload)``，被测替身拒绝时逐级降级。

    ``optional`` 是 ``((name, value), ...)``。降级**只**发生在 ``TypeError`` 明确
    点名了我们传过的某个可选关键字时：自定义替身（只实现 ``download(**kwargs)``
    或固定签名的桩）收到未知关键字会抛 ``TypeError``，那不代表真实调用有问题；
    而真实的其它 ``TypeError`` 仍然照原样抛出，绝不被这层吞掉。
    """
    current = dict(payload)
    current.update({name: value for name, value in optional})
    while True:
        try:
            return caller(current)
        except TypeError as exc:
            message = str(exc or "")
            dropped = [name for name, _value in optional
                       if name in current and name in message]
            if not dropped:
                raise
            for name in dropped:
                current.pop(name, None)


def _call_download(downloader, *, max_attempts: int, referer=None, **kwargs):
    """调用 ``downloader.download``，兼顾不接受可选关键字的测试替身。

    可选关键字是 ``max_attempts`` 与 ``referer``：两者都可能被极简桩拒绝，
    拒绝时只丢那一个，其余参数原样保留。
    """
    optional = (("max_attempts", max_attempts), ("referer", referer))
    return _call_optional(lambda payload: downloader.download(**payload),
                          dict(kwargs), optional)


def _run_mirrors(pending, *, state: dict, record, item_id, downloader, db,
                 validator_backend, target, library_id=None, download_fn=None,
                 attempt_sink=None):
    """按顺序尝试候选，成功即返回结果字典；全部失败返回 ``None``。

    ``state`` 跨阶段共享 ``tried`` / ``expanded`` / ``worst`` / ``budget``，
    因此"快车道 + 回退"两段加起来仍然只花 ``MAX_MIRRORS`` 次尝试。

    V2.8 并发路径注入 ``download_fn`` / ``attempt_sink`` 时，这里完全不碰 ``db``：
    下载改由 ``StreamDownloader.download_isolated`` 完成并用 ``attempt_sink`` 收集
    脱敏遥测，校验走 ``db=None`` 的只读模式。三个参数都不传时，行为与旧版一致。
    """
    from .stage2_fetch import _settle_downloaded

    isolated = download_fn is not None
    library = library_id if library_id is not None else _library_of(db, item_id)
    index = 0
    while index < len(pending) and state["budget"] > 0:
        candidate = pending[index]
        index += 1
        url = getattr(candidate, "url", "") or ""
        if not url or url in state["tried"]:
            continue
        state["tried"].add(url)
        state["budget"] -= 1
        source = getattr(candidate, "source", "generic_open_pdf")
        # 候选自带的来源站 Referer（只有 L2 镜像候选会填）：镜像把 PDF 放在别的
        # 主机上时，只有这个域能过对方的 Cloudflare。L1 候选一律是 None。
        referer = getattr(candidate, "referer", None)
        # 队列后面还有镜像时只给 1 次机会：genome.cshlp.org 这类死站要卡 30–50s
        # 才超时，盲目重试两次等于把一个死镜像的成本乘二。最后一根稻草
        # （以及 openalex_content 官方托管）仍保留 2 次，它们值得多等一轮。
        max_attempts = 1 if (source != "openalex_content" and index < len(pending)) else 2
        try:
            if isolated:
                outcome, attempts = _call_optional(
                    lambda payload: download_fn(**payload),
                    {"url": url, "source": source},
                    (("max_attempts", max_attempts), ("referer", referer)))
                if attempt_sink is not None and attempts:
                    attempt_sink.extend(attempts)
            else:
                outcome = _call_download(downloader, max_attempts=max_attempts,
                                         referer=referer,
                                         job_id=_job_of(item_id), item_id=item_id,
                                         library_id=library,
                                         doi=record.doi, url=url, source=source)
        except TempBudgetExceeded:
            raise
        except Exception as exc:  # noqa: BLE001 - 单个镜像异常换下一个
            state["worst"] = _pick_failure(state["worst"],
                                           {"code": "E_DOWNLOAD",
                                            "detail": "%s: %s" % (type(exc).__name__, exc)})
            if not isolated:
                _record_failure(db, item_id, source, url, "E_DOWNLOAD")
            continue
        if not outcome.ok or not outcome.path:
            state["worst"] = _pick_failure(state["worst"],
                                           {"code": outcome.code,
                                            "detail": outcome.reason or outcome.code})
            # 公开落地页返回 200 HTML：读一次，把里面的 PDF 直链排到队尾。
            for extra in _expand_landing(downloader, candidate, url, outcome,
                                         expanded=state["expanded"], tried=state["tried"]):
                if len(pending) < MAX_MIRRORS and state["budget"] > 0:
                    pending.append(extra)
            continue
        validation = validate_candidate(outcome.path, target,
                                        db=None if isolated else db,
                                        job_item_id=item_id,
                                        backend=validator_backend)
        if validation.passed and validation.decision == "VERIFIED":
            if source == "elsevier_tdm" and _preview_only(validation):
                # 兜底拒收：即使有人显式开了 ELSEVIER_PDF_OPT_IN，个人 Key 拿到的
                # "200 application/pdf" 也可能只有首页（实网：24.1 MB / 145s / pages=1）。
                # 这种文件绝不能当成功归档，继续试后面的镜像。
                # 它不是"待核实现场"：单页预览没有任何人工定案的价值，立即清掉。
                _settle_downloaded(downloader, outcome.path, keep=False)
                state["worst"] = _pick_failure(state["worst"], {
                    "code": "PREVIEW_PDF_ONLY",
                    "detail": "Elsevier 只返回单页预览（缺机构 Insttoken）"})
                continue
            return {"ok": True, "path": outcome.path, "validation": validation}
        # 校验没过：``NEED_REVIEW`` 是"看一眼就能定案"，把现场移进待核实隔离区；
        # 其余（HTML 不是 PDF、损坏、截断…）当场删掉，别拿临时配额当收藏夹。
        # 保留说明里的路径：待核实的指向隔离区的新位置，删掉的如实说原路径已清理。
        decision = str(validation.decision or "").upper()
        kept = _settle_downloaded(downloader, outcome.path,
                                  keep=(decision == "NEED_REVIEW"))
        detail = "%s；%s：%s" % (validation.identity.method,
                                "待核实文件" if decision == "NEED_REVIEW" else "已清理临时文件",
                                kept)
        state["worst"] = _pick_failure(state["worst"], {
            "code": validation.decision, "detail": detail})
    return None


def _preview_only(validation) -> bool:
    """校验通过但只有 1 页？Elsevier 个人 Key 的"单页预览"就是这个形态。"""
    tech = getattr(validation, "tech", None)
    return int(getattr(tech, "page_count", 0) or 0) == 1

def _l2_supports_only_sources(collector) -> bool:
    if not callable(collector):
        return False
    try:
        params = inspect.signature(collector).parameters
    except (TypeError, ValueError):
        return False
    return "only_sources" in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


def _attempt_last_resort(*, chain, record, item_id, state, l1_trail, target,
                         record_attempt, run_queue):
    """阶段 C：L1 全部失败后，才允许尝试 L2 最后备选（ADR-0005）。

    ``record_attempt(source, url, status, code)`` 与 ``run_queue(candidates)`` 由两条
    执行路径各自提供：同步路径写 db，并发隔离路径只往 ``attempts`` 里追加（SQLite
    连接严禁跨线程）。

    顺序不可颠倒：**先**补齐 L1 的失败留痕，**再**取 L2 候选。这样即便 L2 一个
    字节都没拿到，``source_attempts`` 也完整自证"L1 每条都跑过、为什么失败"。

    按源逐个尝试：链提供 ``last_resort_adapters`` 且收集器支持 ``only_sources`` 时，
    按顺序一次只问一个 L2 适配器——**命中并校验通过即短路返回**，后续 L2 源零请求。
    自定义测试替身不支持时自动退回一次性全量调用。
    """
    if not _l2_available(chain):
        return None
    _backfill_l1_trail(l1_trail, record_attempt)

    def _note_trail(trail) -> None:
        for row in trail:
            source = str(row.get("source") or LAST_RESORT_SOURCES[0])
            code = str(row.get("code") or "")
            if not code or code in _TRAIL_NON_FAILURE:
                continue
            record_attempt(source, "", row.get("http_status"), code)
            state["worst"] = _pick_failure(
                state["worst"], {"code": code,
                                 "detail": str(row.get("detail") or code)})

    def _try_rows(rows):
        saved_budget = state.get("budget", 0)
        state["budget"] = L2_MAX_MIRRORS
        try:
            return run_queue(rows)
        finally:
            state["budget"] = saved_budget

    adapters = list(getattr(chain, "last_resort_adapters", None) or ())
    collector = getattr(chain, "collect_last_resort_candidates", None)
    if adapters and _l2_supports_only_sources(collector):
        for adapter in adapters:
            name = str(getattr(adapter, "name", "") or "")
            if not name:
                continue
            rows, trail = _collect_last_resort(chain, record.doi, item_id,
                                               only_sources={name})
            _note_trail(trail)
            if not rows:
                continue
            hit = _try_rows(rows)
            if hit is not None:
                return hit
        return None
    rows, trail = _collect_last_resort(chain, record.doi, item_id)
    _note_trail(trail)
    if not rows:
        return None
    return _try_rows(rows)

def _record_failure(db, item_id, source, url, code, http_status=None,
                    detail="") -> None:
    """把下载器之外的失败也写进 source_attempts（URL 先脱敏）。"""
    try:
        db.record_source_attempt(item_id, source, sanitize_url(url), http_status, code,
                                 detail=detail)
    except TypeError:  # 旧签名（测试替身/外部集成）不含 detail
        try:
            db.record_source_attempt(item_id, source, sanitize_url(url), http_status, code)
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001 - 遥测不得中断作业
        pass


def _note_cooldown_skips(trail, record_attempt) -> None:
    """把"这个源在冷却期，本次没发请求"写进 ``source_attempts``。

    只在**真的发生了冷却跳过**时才写：默认路径（没有 429、没有连续传输故障）的
    遥测一条都不多，既有断言逐字不变。
    """
    for row in trail or ():
        if not isinstance(row, dict):
            continue
        if str(row.get("code") or "") != "COOLDOWN_SKIPPED":
            continue
        source = str(row.get("source") or "")
        if not source:
            continue
        record_attempt(source, "", None, "COOLDOWN_SKIPPED",
                       str(row.get("detail") or ""))


def _job_of(item_id: int) -> int:
    """下载器只把 job_id 用于临时槽命名；这里给一个稳定值即可，不参与判定。"""
    return 0


def _library_of(db, item_id: int) -> str:
    row = db._conn.execute(
        "SELECT j.library_id FROM job_items i JOIN jobs j ON j.id = i.job_id WHERE i.id = ?",
        (item_id,)).fetchone()
    return row["library_id"] if row else ""
