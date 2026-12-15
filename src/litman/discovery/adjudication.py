"""统一裁决引擎：侧栏 Agent ↔ LiteratureManager 的引文裁决协议（V3.5 Wave 24）。

这一层替换的是 v7.2–v7.7 那条 ``DOFE_LLM_CMD`` 子进程链路：以前脚本自己拉起一个
CLI、把提示词喂进 stdin、再从 stdout 里抠 JSON。那条路在桌面上就是一个弹出来的
黑框，模型看不见候选以外的任何证据，失败了也只能在日志里猜。现在改成**可见的
侧栏 Agent**：脚本写一份裁决请求，人看得见、Agent 读得到、结果再回写到同一份
批次的裁决结果里。

三条不可妥协的边界（ADR-0002）：

1. **模型不能引入新 DOI。** Class A（``mode="decide"``）只能从该条目已有候选里
   挑一个；越界的 DOI 一律 ``blocked``，绝不落地。
2. **作者不一致时必须拿三项硬证据。** 题名 ≥ 0.98、年份差为 0、卷号/起始页一致，
   缺一项就拦下——这条规则在这里，不依赖模型自觉。
3. **Class B（``mode="recover"``）的元数据只认注册机构。** 模型给的题名/作者/年份
   一律丢弃；DOI 必须由 Crossref / OpenAlex 活着返回一条带题名或作者的记录，否则
   ``blocked``。

文件协议（都落在 ``<portable_root>/staging_discovery/``）：

* ``adjudicate_request.json`` —— 脚本 → Agent，``lm.adjudicate_request.v1``；
* ``adjudicate_result.json``  —— Agent → 脚本，``lm.adjudicate_result.v1``。

结果文件带 ``validated: true`` 才可信。绕过 MCP/CLI 直接手写 JSON 的 Agent 也必须
过一遍同样的硬门：`read_adjudication_result` 见到没有 ``validated`` 的结果会自动
重新校验并覆盖保存——**没有任何一条路径能绕过 ADR-0002**。

本模块不打开数据库、不移动文件、不下载 PDF。只读写这两份 JSON。
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from .. import text_utils as _text_utils
from . import DOFE_v6 as core
from .bib_record import (
    BibRecord,
    extract_first_author_family,
    map_dofe_kind,
    normalize_doi,
)
from .candidates import STAGING_DISCOVERY_DIRNAME

#: 请求/结果文件的 schema 字符串。改了就是破坏性变更：已经发到用户硬盘上的
#: 技能副本和旧批次文件都按这两个字面值认身份。
REQUEST_SCHEMA = "lm.adjudicate_request.v1"
RESULT_SCHEMA = "lm.adjudicate_result.v1"

#: 两个文件的名字，与 ``reference-adjudication`` 技能里的说明必须一致。
REQUEST_FILENAME = "adjudicate_request.json"
RESULT_FILENAME = "adjudicate_result.json"

#: 一次交给 Agent 的条数上限。上限是**可解释性**问题：一次 100 条已经需要认真
#: 逐条看，再多就没人真的核对了。
MAX_BATCH_ITEMS = 100

#: 每条引文随请求带走的候选上限（与 ``orchestrator.MAX_ROW_CANDIDATES`` 同值）。
MAX_CANDIDATES_PER_ITEM = 5

#: 上下文锚点（同一份参考目录里已确认的著作）最多给几条。
MAX_ANCHORS = 8

#: 摘要只用于辅助判断；整批为它花的总时间上限（秒）。
DEFAULT_ABSTRACT_BUDGET = 8.0
ABSTRACT_CHARS = 700

#: 被认为"没有 DOI"的写法。模型常把 ``null`` 写成字符串。
_NULL_DOI_TOKENS = {"", "null", "none", "n/a", "na", "无", "-", "—"}

#: 已经是**正式结论**的裁决值。带这三个值之一的记录不得再次进入批次——否则
#: 上一批被拒的条目会在下一批里原样重发，用户点一次「侧栏 Agent 裁决」就被同一
#: 批 92 条被拒条目绊住一次，游标永远推不动（V4.0 Wave 26 修的线上故障）。
ADJUDICATED_VERDICTS = ("confirmed", "rejected", "blocked")


class AdjudicationError(RuntimeError):
    """批次文件结构性错误：调用方据此给出稳定错误码，而不是一坨 traceback。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #


def _text(value) -> str:
    return str(value if value is not None else "").strip()


def _now_iso() -> str:
    return _text_utils.utc_now_iso()


def _staging_dir(portable_root) -> Path:
    directory = Path(portable_root).expanduser() / STAGING_DISCOVERY_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def request_path(portable_root) -> Path:
    """``<portable_root>/staging_discovery/adjudicate_request.json``。"""
    return _staging_dir(portable_root) / REQUEST_FILENAME


def result_path(portable_root) -> Path:
    """``<portable_root>/staging_discovery/adjudicate_result.json``。"""
    return _staging_dir(portable_root) / RESULT_FILENAME


def _atomic_write_json(path: Path, payload: dict) -> Path:
    """先写临时文件再 ``os.replace``：中途失败不会留下半个批次。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(path.name + ".tmp")
    staging.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8", newline="\n")
    staging.replace(path)
    return path


def _read_json(path: Path, *, what: str) -> dict:
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise AdjudicationError("E_ADJUDICATE_FILE", "%s: %s" % (what, exc)) from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise AdjudicationError("E_ADJUDICATE_JSON", "%s: %s" % (what, exc)) from exc
    if not isinstance(payload, dict):
        raise AdjudicationError("E_ADJUDICATE_SCHEMA",
                                "%s 根节点须为对象" % what)
    return payload


def _new_batch_id() -> str:
    return "adj-%s-%s" % (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
                          uuid.uuid4().hex[:6])


def _float_or_none(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(max(0.0, min(1.0, number)), 4)


def _int_or_none(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = _text(value)
    if text.isdigit():
        return int(text)
    return None


def _bool_or_none(value):
    return value if isinstance(value, bool) else None


# --------------------------------------------------------------------------- #
# 记录 / 候选归一化
# --------------------------------------------------------------------------- #


def _record_dict(record) -> dict:
    """``BibRecord`` / dict / 任何带 ``to_dict`` 的对象 → 一条记录字典。

    只保留 ADR-0002 认的字段；批次合并时额外挂上的 ``row_id`` / ``candidates`` /
    ``script_note`` 原样保留，它们是本模块的输入。
    """
    if isinstance(record, BibRecord):
        data = record.to_dict()
    elif isinstance(record, dict):
        data = dict(record)
        try:
            data.update(BibRecord.from_dict(data).to_dict())
        except (TypeError, ValueError):
            pass
    elif hasattr(record, "to_dict"):
        data = dict(record.to_dict())
    else:
        raise AdjudicationError("E_ADJUDICATE_RECORD",
                                "记录必须是 BibRecord 或 dict（%s）"
                                % type(record).__name__)
    return data


def _parsed_of(data: dict) -> dict:
    """请求里的 ``parsed``：只放原文解析出的书目字段，不放候选。"""
    authors = data.get("authors") or ()
    if isinstance(authors, str):
        authors = [authors]
    return {
        "title": _text(data.get("title")),
        "authors": [_text(item) for item in authors if _text(item)][:8],
        "first_author_family": _text(data.get("first_author_family")) or None,
        "year": _int_or_none(data.get("year")),
        "journal": _text(data.get("journal")),
        "volume": _text(data.get("volume")),
        "pages": _text(data.get("pages")),
        "kind": _text(data.get("kind")) or "ARTICLE",
        "doi": _text(data.get("doi")) or None,
    }


def _clean_candidate(candidate) -> dict | None:
    """一条候选 → 请求里的候选字典；没有合法 DOI 的候选不进入白名单。

    白名单是裁决的安全边界：模型只能从**这里**挑 DOI。所以宁可少给几条，也不
    收一条 DOI 形状不合法、或根本没有 DOI 的候选。
    """
    if not isinstance(candidate, dict):
        return None
    raw_doi = _text(candidate.get("doi"))
    doi = core.tidy_doi(raw_doi) if raw_doi else ""
    if not doi or not core.is_doi(doi):
        return None
    authors = candidate.get("authors") or ()
    if isinstance(authors, str):
        authors = [authors]
    abstract = _text(candidate.get("abstract"))[:ABSTRACT_CHARS]
    return {
        "doi": doi,
        "title": _text(candidate.get("title"))[:320],
        "authors": [_text(item)[:120] for item in authors if _text(item)][:8],
        "year": _int_or_none(candidate.get("year")),
        "venue": _text(candidate.get("venue") or candidate.get("journal"))[:180],
        "volume": _text(candidate.get("volume"))[:20],
        "pages": _text(candidate.get("page") or candidate.get("pages"))[:40],
        "kind": _text(candidate.get("kind"))[:40],
        "source": _text(candidate.get("source"))[:60],
        "abstract": abstract,
        # 脚本判定只是**参考意见**：Agent 会被明确告知它可以推翻脚本。
        "title_score": _float_or_none(candidate.get("title_score")),
        "author_ok": _bool_or_none(candidate.get("author_ok")),
        "year_gap": _int_or_none(candidate.get("year_gap")),
        "type_ok": _bool_or_none(candidate.get("type_ok")),
    }


def _clean_candidates(raw) -> list:
    """候选列表 → 去重、按题名分降序、截断到 :data:`MAX_CANDIDATES_PER_ITEM`。"""
    if not isinstance(raw, (list, tuple)):
        return []
    out: list = []
    seen: set = set()
    for item in raw:
        clean = _clean_candidate(item)
        if clean is None:
            continue
        key = clean["doi"].casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(clean)
    out.sort(key=lambda item: -(item.get("title_score") or 0.0))
    return out[:MAX_CANDIDATES_PER_ITEM]


def _clean_anchors(values) -> list:
    out: list = []
    for value in values or []:
        text = re.sub(r"\s+", " ", _text(value))[:90]
        if text and text not in out:
            out.append(text)
        if len(out) >= MAX_ANCHORS:
            break
    return out


# --------------------------------------------------------------------------- #
# ADR-0002 硬规则（从 ``doi_llm`` 原样搬过来，加类型）
# --------------------------------------------------------------------------- #


def _as_reference(parsed_or_ref):
    """dict / ``Reference`` 都接受；卷页比对只用到 ``volume`` / ``pages``。"""
    if isinstance(parsed_or_ref, core.Reference):
        return parsed_or_ref
    data = parsed_or_ref if isinstance(parsed_or_ref, dict) else {}
    return core.Reference(
        number="0",
        raw=_text(data.get("raw") or data.get("raw_citation")),
        title=_text(data.get("title")),
        author=_text(data.get("author") or ", ".join(data.get("authors") or [])),
        year=_int_or_none(data.get("year")),
        embedded_dois=list(data.get("embedded_dois") or []),
        journal=_text(data.get("journal")),
        volume=_text(data.get("volume")),
        pages=_text(data.get("pages")),
        kind=_text(data.get("kind")),
    )


def override_allowed(parsed_or_ref: dict | core.Reference, candidate: dict) -> bool:
    """模型要推翻脚本的「作者不一致」结论时，必须拿出三项硬证据。

    题名近乎逐字一致（≥ 0.98）+ 年份差为 0 + 卷号/起始页一致。缺一项就不允许，
    条目继续留在待核实等人工——这条规则在代码里，不依赖模型自觉。
    """
    if not isinstance(candidate, dict):
        return False
    if candidate.get("author_ok") is not False:
        return True
    if (candidate.get("title_score") or 0.0) < 0.98:
        return False
    if candidate.get("year_gap") != 0:
        return False
    # 卷页比对读的是 DOFE 的 ``page``，而请求里的候选字段叫 ``pages``（与
    # ``lm.bib_batch.v1`` 一致）。不补这个别名，第三项硬证据就永远为假——
    # 那等于把"允许推翻"写成"永不允许"，比放宽更糟：它是一种沉默失败。
    view = dict(candidate)
    if not _text(view.get("page")) and _text(view.get("pages")):
        view["page"] = view["pages"]
    return core.volume_page_match(_as_reference(parsed_or_ref), view)


# --------------------------------------------------------------------------- #
# 公开摘要（只读、内存缓存）
# --------------------------------------------------------------------------- #

_ABSTRACT_CACHE: dict[str, str] = {}


def clear_abstract_cache() -> None:
    """测试与长会话用：摘要属于"某次裁决的输入"，不是可复用的书目字段。"""
    _ABSTRACT_CACHE.clear()


def _open_url(url: str, timeout: float, proxy_url: str | None = None):
    handlers = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url,
                                                     "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, headers={
        "Accept": "application/json",
        # 不带邮箱、不带 Key：公共摘要接口不需要身份，也不该泄露身份。
        "User-Agent": "LiteratureManager/3.5 (adjudication)",
    })
    return opener.open(request, timeout=timeout)


def _http_json(url: str, timeout: float, proxy_url: str | None = None):
    with _open_url(url, timeout, proxy_url) as response:
        body = response.read(2 * 1024 * 1024)
    return json.loads(body.decode("utf-8", "replace"))


def abstract_for(doi: str, timeout: float = 8.0, proxy_url: str | None = None) -> str:
    """取公开摘要，只用于歧义裁决：Europe PMC → OpenAlex。

    只读内存缓存，不写元数据缓存：摘要属于"某次裁决的输入"，不是可复用的
    书目字段。任何网络失败都退化为空串——缺摘要只是少一份证据，不是错误。
    """
    key = core.tidy_doi(normalize_doi(doi) or "") if doi else ""
    if not key:
        return ""
    if key in _ABSTRACT_CACHE:
        return _ABSTRACT_CACHE[key]
    try:
        budget = max(0.5, float(timeout))
    except (TypeError, ValueError):
        budget = 8.0

    text = ""
    try:
        url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search?" + \
            urllib.parse.urlencode({"query": 'DOI:"%s"' % key, "format": "json",
                                    "resultType": "core", "pageSize": 1})
        items = (_http_json(url, budget, proxy_url).get("resultList") or {}).get("result") or []
        if items and isinstance(items[0], dict):
            text = _text(items[0].get("abstractText"))
    except Exception:  # noqa: BLE001 - 摘要只是辅助证据
        text = ""
    if not text:
        try:
            url = "https://api.openalex.org/works?" + urllib.parse.urlencode(
                {"filter": "doi:" + key, "per-page": 1})
            items = _http_json(url, budget, proxy_url).get("results") or []
            inverted = (items[0].get("abstract_inverted_index") or {}) if items else {}
            if isinstance(inverted, dict) and inverted:
                positions: dict[int, str] = {}
                for word, spots in inverted.items():
                    for spot in spots or []:
                        if isinstance(spot, int):
                            positions[spot] = str(word)
                text = " ".join(positions[index] for index in sorted(positions))
        except Exception:  # noqa: BLE001
            text = ""
    if text:
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()[:ABSTRACT_CHARS]
    _ABSTRACT_CACHE[key] = text
    return text


# --------------------------------------------------------------------------- #
# 注册机构核验（Class B 的唯一事实来源）
# --------------------------------------------------------------------------- #


def verify_registry_doi(doi: str, *, proxy_url: str | None = None,
                        lookup_fn=None) -> dict | None:
    """按 DOI 直查注册机构；返回权威元数据，查不到就 ``None``。

    ``lookup_fn`` 是测试注入点（签名 ``(doi) -> metadata``，与
    ``orchestrator._metadata_from_registry`` 同形）。生产路径走 Crossref 优先、
    OpenAlex 兜底的那条既有链路，绝不自己再写一套解析。

    "有记录"的判据是**题名或作者至少有一个非空**——一个只有 DOI 的回执不算核验
    过，那正是把错误 DOI 写进库的入口。
    """
    tidy = core.tidy_doi(normalize_doi(doi) or "") if doi else ""
    if not tidy or not core.is_doi(tidy):
        return None
    metadata = None
    if lookup_fn is not None:
        try:
            metadata = lookup_fn(tidy)
        except Exception:  # noqa: BLE001 - 注入点故障等于查不到
            metadata = None
    else:
        try:
            from ..pipeline.orchestrator import _metadata_from_registry

            metadata = _metadata_from_registry(tidy, proxy_url=proxy_url)
        except Exception:  # noqa: BLE001 - 网络/导入失败都只是"查不到"
            metadata = None
    if not isinstance(metadata, dict):
        return None
    title = _text(metadata.get("title"))
    authors = metadata.get("authors") or []
    if isinstance(authors, str):
        authors = [authors]
    names = [_text(item) for item in authors if _text(item)]
    if not title and not names:
        return None
    return {
        "doi": tidy,
        "title": title,
        "authors": names,
        "first_author_family": (_text(metadata.get("first_author_family"))
                                or extract_first_author_family(names) or None),
        "year": _int_or_none(metadata.get("year")),
        "journal": _text(metadata.get("journal")),
        "volume": _text(metadata.get("volume")),
        "pages": _text(metadata.get("pages")),
        "kind": map_dofe_kind(metadata.get("kind")),
        "source": "registry",
    }


# --------------------------------------------------------------------------- #
# 请求：prepare / read
# --------------------------------------------------------------------------- #


def _prompt_for(batch_id: str, source_name: str, items: list,
                request_path: Path | None = None) -> str:
    """给侧栏 Agent 的提示词：短、可执行、明确指向技能与工具。

    V3.6 Wave 25：CLI 兜底**必须**带 ``--portable-root $env:LITMAN_PORTABLE_ROOT``。
    生产上真实发生过的故障是：提示词只写了 ``litman-cli``，Agent 于是在别的盘符里
    翻出一个旧副本，那个副本连着另一个便携根，读到空的 ``staging_discovery/``，
    然后报告"没有批次"——批次其实就在 `$env:LITMAN_DISCOVERY_DIR` 里。所以这里
    用 ``& $env:LITMAN_CLI`` 的完整形式，并显式给出 ``request_path`` 与禁止扫描。
    """
    decide = sum(1 for item in items if item["mode"] == "decide")
    recover = len(items) - decide
    where = source_name or "未命名输入"
    request_hint = str(request_path) if request_path else None
    lines = [
        "用 reference-adjudication 技能裁决这批引文（batch_id: {batch_id}）。",
        "",
        "批次：{total} 条待核实 · Class A 择一 {decide} 条 · Class B 恢复 {recover} 条",
        "来源：{where}",
    ]
    if request_hint:
        lines.append("批次文件：{request}".format(request=request_hint))
    lines.extend([
        "目录：$env:LITMAN_DISCOVERY_DIR（裁决请求与结果都在这里）",
        "",
        "运行约定：便携根一律用 $env:LITMAN_PORTABLE_ROOT，CLI 一律用 $env:LITMAN_CLI；",
        "不要到别的盘符或备份目录里搜 litman-cli.exe——搜出来的旧副本连着另一个便携根。",
        "",
        "步骤（ADR-0002 硬门在服务端，绕过会被自动拦截）：",
        "1. litman_get_adjudication_batch(batch_id=\"{batch_id}\") 读取条目；",
        "   没有 MCP 时：& $env:LITMAN_CLI adjudicate-show "
        "--portable-root $env:LITMAN_PORTABLE_ROOT --batch-id {batch_id} --json",
        "2. Class A（mode=decide）：只能从该条 candidates 里选一个 DOI，选不出就 doi=null，",
        "   并在 reason 里写清哪些字段匹配、哪些冲突。作者不一致时，只有「题名≥0.98 +",
        "   年份差 0 + 卷号/起始页一致」三项同时成立才允许推翻脚本。",
        "3. Class B（mode=recover）：先按 raw_citation 修好书目字段，再查 Crossref /",
        "   OpenAlex / Europe PMC；只有真实存在的 DOI 才能填，绝不猜测、绝不编造。",
        "4. litman_submit_adjudication(batch_id=\"{batch_id}\", decisions=[{row_id, doi,",
        "   reason, confidence}]) 提交；没有 MCP 时把同样的 JSON 写成文件后：",
        "   & $env:LITMAN_CLI adjudicate-submit --portable-root $env:LITMAN_PORTABLE_ROOT "
        "--file <path> --batch-id {batch_id} --json",
        "",
        "不要修改本地文件、不要下载 PDF、不要碰文献库。",
    ])
    return "\n".join(lines).replace("{batch_id}", batch_id) \
        .replace("{total}", str(len(items))).replace("{decide}", str(decide)) \
        .replace("{recover}", str(recover)).replace("{where}", where)


def _is_adjudicated(data: dict) -> bool:
    """这条记录是否已经拿到过正式裁决结论（confirmed / rejected / blocked）。"""
    return _text(data.get("adjudication_verdict")).casefold() in ADJUDICATED_VERDICTS


def prepare_adjudication_batch(portable_root, records, *, source_name: str = "",
                               anchors=None, enrich_abstracts: bool = True,
                               proxy_url: str | None = None,
                               abstract_budget: float = DEFAULT_ABSTRACT_BUDGET,
                               exclude_row_ids=None) -> dict:
    """把待核实条目写成一份裁决请求，并给出要送进侧栏的提示词。

    分类规则只有一条：**有可用候选 DOI 的进 Class A（择一），一条都没有的进
    Class B（恢复）**。``not_found`` 天然落在 B——它连候选都没有，只能靠模型先
    修好书目字段再去真实检索。

    摘要富化是可选加速项：只对 Class A 的候选做，整批共用一个时间预算，超时就停，
    绝不因为一个慢接口把整批拖住。

    **游标语义（V4.0 Wave 26）**：``exclude_row_ids`` 里的行、以及已经带
    ``adjudication_verdict`` 的行，都不再进入批次。这是"同一批被拒条目被无限重发"
    的服务端防线：即使前端算错了待裁决数，也绝不会把结论已经落地的行再送一次。
    """
    root = Path(portable_root).expanduser()
    rows = [_record_dict(record) for record in (records or [])]
    excluded = {_text(item) for item in (exclude_row_ids or []) if _text(item)}

    pending: list[tuple[int, dict]] = []
    for index, data in enumerate(rows, start=1):
        status = _text(data.get("confirmation_status")) or "review"
        if status not in ("review", "not_found"):
            continue
        if _is_adjudicated(data):
            continue
        if excluded and (_text(data.get("row_id")) in excluded
                          or "r%04d" % index in excluded):
            continue
        pending.append((index, data))
    selected = pending[:MAX_BATCH_ITEMS]

    anchors_source = anchors
    if anchors_source is None:
        anchors_source = [data.get("title") for data in rows
                          if _text(data.get("confirmation_status")) == "confirmed"]
    clean_anchors = _clean_anchors(anchors_source)

    deadline = time.monotonic() + max(0.0, float(abstract_budget or 0.0))
    items: list[dict] = []
    for index, data in selected:
        candidates = _clean_candidates(data.get("candidates"))
        mode = "decide" if candidates else "recover"
        if mode == "decide" and enrich_abstracts:
            for candidate in candidates:
                if candidate.get("abstract"):
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0.05:
                    break
                candidate["abstract"] = abstract_for(
                    candidate["doi"], timeout=min(8.0, remaining),
                    proxy_url=proxy_url)[:ABSTRACT_CHARS]
        items.append({
            "row_id": _text(data.get("row_id")) or "r%04d" % index,
            "mode": mode,
            "confirmation_status": _text(data.get("confirmation_status")) or "review",
            "raw_citation": _text(data.get("raw_citation"))[:1200],
            "parsed": _parsed_of(data),
            "script_note": _text(data.get("script_note") or data.get("comment"))[:300],
            "candidates": candidates,
        })

    batch_id = _new_batch_id()
    payload = {
        "schema": REQUEST_SCHEMA,
        "batch_id": batch_id,
        "created_at": _now_iso(),
        "source_name": _text(source_name),
        "anchors": clean_anchors,
        "items": items,
    }
    path = _atomic_write_json(request_path(root), payload)
    decide_count = sum(1 for item in items if item["mode"] == "decide")
    return {
        "ok": True,
        "batch_id": batch_id,
        "request_path": str(path),
        "total": len(items),
        "decide_count": decide_count,
        "recover_count": len(items) - decide_count,
        # 这一批之后还剩多少条待裁决：前端用它显示「下一批还有 N 条」，
        # 也用它证明游标真的在前进（378 → 278 → 178 → 78 → 0）。
        "remaining": max(0, len(pending) - len(items)),
        "prompt": _prompt_for(batch_id, _text(source_name), items, request_path=path),
    }


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def read_adjudication_request(portable_root, *, batch_id: str | None = None,
                              offset: int = 0, limit: int = 25) -> dict:
    """分页读取裁决请求；``batch_id`` 可选，给了就必须匹配。

    缺文件不是错误：Agent 先读、脚本后写是正常时序，调用方据此显示"还没有批次"。
    """
    root = Path(portable_root).expanduser()
    page = _clamp(limit, 1, 50)
    start = max(0, int(offset or 0))
    path = request_path(root)
    empty = {"ok": True, "found": False, "schema": REQUEST_SCHEMA, "batch_id": "",
             "created_at": "", "source_name": "", "anchors": [], "total": 0,
             "offset": start, "limit": page, "items": [], "counts": {}}
    if not path.is_file():
        empty["path"] = str(path)
        empty["reason"] = "还没有裁决请求：先在「发现与导入」点「侧栏 Agent 裁决」"
        return empty

    payload = _read_json(path, what=REQUEST_FILENAME)
    schema = _text(payload.get("schema"))
    if schema != REQUEST_SCHEMA:
        raise AdjudicationError("E_ADJUDICATE_SCHEMA",
                                "期望 %s，实际 %r" % (REQUEST_SCHEMA, schema))
    items = payload.get("items")
    if not isinstance(items, list):
        raise AdjudicationError("E_ADJUDICATE_ITEMS", "items 必须是列表")

    found_batch = _text(payload.get("batch_id"))
    wanted = _text(batch_id)
    if wanted and wanted != found_batch:
        empty.update({"path": str(path), "reason": "batch_id 不匹配",
                      "batch_id": found_batch})
        return empty

    sliced = items[start:start + page]
    return {
        "ok": True,
        "found": True,
        "path": str(path),
        "schema": REQUEST_SCHEMA,
        "batch_id": found_batch,
        "created_at": _text(payload.get("created_at")),
        "source_name": _text(payload.get("source_name")),
        "anchors": list(payload.get("anchors") or [])[:MAX_ANCHORS],
        "total": len(items),
        "offset": start,
        "limit": page,
        "count": len(sliced),
        "counts": {
            "decide": sum(1 for item in items
                          if isinstance(item, dict) and item.get("mode") == "decide"),
            "recover": sum(1 for item in items
                           if isinstance(item, dict) and item.get("mode") == "recover"),
        },
        "items": [dict(item) for item in sliced if isinstance(item, dict)],
    }


# --------------------------------------------------------------------------- #
# 结果：validate_and_save / read
# --------------------------------------------------------------------------- #


def _coerce_decisions(raw) -> list:
    """``{"decisions": [...]}`` / ``[...]`` / JSON 字符串 → 决定列表。"""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            raw = json.loads(text)
        except ValueError as exc:
            raise AdjudicationError("E_ADJUDICATE_JSON", str(exc)) from exc
    if isinstance(raw, dict):
        items = raw.get("decisions")
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except ValueError as exc:
                raise AdjudicationError("E_ADJUDICATE_JSON", str(exc)) from exc
        raw = items if items is not None else raw.get("items")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise AdjudicationError("E_ADJUDICATE_DECISIONS",
                                "decisions 必须是列表（%s）" % type(raw).__name__)
    return [item for item in raw if isinstance(item, dict)]


def _metadata_of_candidate(candidate: dict) -> dict:
    """Class A 采纳后的权威元数据：就是那条候选自己的字段。"""
    authors = [_text(item) for item in (candidate.get("authors") or [])
               if _text(item)]
    return {
        "title": _text(candidate.get("title")),
        "authors": authors,
        "first_author_family": extract_first_author_family(authors) or None,
        "year": _int_or_none(candidate.get("year")),
        "journal": _text(candidate.get("venue")),
        "volume": _text(candidate.get("volume")),
        "pages": _text(candidate.get("pages")),
        "kind": map_dofe_kind(candidate.get("kind")),
    }


def _metadata_of_registry(verified: dict) -> dict:
    """Class B 采纳后的元数据：**只**来自注册机构返回的那条记录。"""
    return {
        "title": _text(verified.get("title")),
        "authors": list(verified.get("authors") or []),
        "first_author_family": verified.get("first_author_family") or None,
        "year": _int_or_none(verified.get("year")),
        "journal": _text(verified.get("journal")),
        "volume": _text(verified.get("volume")),
        "pages": _text(verified.get("pages")),
        "kind": map_dofe_kind(verified.get("kind")),
    }


def validate_and_save_adjudication(portable_root, batch_id: str, raw_decisions, *,
                                   proxy_url: str | None = None,
                                   lookup_fn=None) -> dict:
    """逐条校验 Agent 的裁决，落盘成 ``lm.adjudicate_result.v1``。

    每一次"采纳"都要过硬门：Class A 的 DOI 必须在候选白名单里、作者不一致时必须
    三项硬证据齐全；Class B 的 DOI 必须形状合法**并且**由注册机构活着返回记录。
    任何一项不过就是 ``blocked`` / ``rejected``，绝不降级采纳。
    """
    root = Path(portable_root).expanduser()
    wanted = _text(batch_id)
    path = request_path(root)
    if not path.is_file():
        raise AdjudicationError("E_ADJUDICATE_REQUEST", "裁决请求不存在")
    request = _read_json(path, what=REQUEST_FILENAME)
    if _text(request.get("schema")) != REQUEST_SCHEMA:
        raise AdjudicationError("E_ADJUDICATE_SCHEMA",
                                "请求文件版本不受支持：%r" % request.get("schema"))
    request_batch = _text(request.get("batch_id"))
    if wanted and wanted != request_batch:
        raise AdjudicationError("E_ADJUDICATE_BATCH",
                                "batch_id 不匹配：请求 %s，提交 %s"
                                % (request_batch, wanted))
    batch_id = request_batch or wanted

    items: dict[str, dict] = {}
    for item in request.get("items") or []:
        if isinstance(item, dict):
            row_id = _text(item.get("row_id"))
            if row_id:
                items[row_id] = item

    decisions: list[dict] = []
    ignored: list[str] = []
    summary = {"total": len(items), "decided": 0, "confirmed": 0, "recovered": 0,
               "rejected": 0, "blocked": 0, "ignored": 0}
    seen_rows: set = set()

    for raw in _coerce_decisions(raw_decisions):
        row_id = _text(raw.get("row_id") or raw.get("id") or raw.get("item_id"))
        item = items.get(row_id)
        if item is None:
            ignored.append(row_id or "(空 row_id)")
            continue
        if row_id in seen_rows:
            # 同一条重复提交：第一条算数，后面的忽略。让"重复"变成可解释的行为。
            ignored.append(row_id)
            continue
        seen_rows.add(row_id)

        mode = _text(item.get("mode")) or "recover"
        reason = re.sub(r"\s+", " ", _text(raw.get("reason")))[:300]
        confidence = _float_or_none(raw.get("confidence"))
        doi_raw = raw.get("doi")
        doi_text = "" if doi_raw is None else _text(doi_raw)
        resolved_doi = None
        if doi_text and doi_text.casefold() not in _NULL_DOI_TOKENS:
            resolved_doi = core.tidy_doi(normalize_doi(doi_text) or doi_text)

        decision = {
            "row_id": row_id,
            "mode": mode,
            "verdict": "rejected",
            "doi": None,
            "reason": reason,
            "confidence": confidence,
            "override_used": False,
            "recovered": False,
            "metadata": {},
        }

        if not resolved_doi:
            decision["reason"] = reason or ("模型认为没有同一著作的候选"
                                            if mode == "decide"
                                            else "模型没有给出可用 DOI")
            summary["rejected"] += 1
        elif mode == "decide":
            allowed = {str(cand.get("doi") or "").casefold(): cand
                       for cand in item.get("candidates") or []
                       if isinstance(cand, dict)}
            chosen = allowed.get(resolved_doi.casefold())
            if chosen is None:
                decision.update({
                    "verdict": "blocked",
                    "reason": "DOI 不在真实候选列表中，已拦截",
                })
                summary["blocked"] += 1
            elif chosen.get("author_ok") is False and not override_allowed(
                    item.get("parsed") or {}, chosen):
                decision.update({
                    "verdict": "blocked",
                    "doi": chosen["doi"],
                    "reason": ("模型选择了作者不一致的候选，但题名/卷页/年份三项"
                               "未同时一致，已拦截"),
                })
                summary["blocked"] += 1
            else:
                override_used = chosen.get("author_ok") is False
                decision.update({
                    "verdict": "confirmed",
                    "doi": chosen["doi"],
                    "override_used": override_used,
                    "reason": reason or ("题名/卷页/年份三项一致，允许推翻作者不一致"
                                         if override_used else "候选元数据一致"),
                    "metadata": _metadata_of_candidate(chosen),
                })
                summary["confirmed"] += 1
        else:
            if not core.is_doi(resolved_doi):
                decision.update({
                    "verdict": "blocked",
                    "reason": "DOI 形状不合法，已拦截",
                })
                summary["blocked"] += 1
            else:
                verified = verify_registry_doi(resolved_doi, proxy_url=proxy_url,
                                               lookup_fn=lookup_fn)
                if verified is None:
                    decision.update({
                        "verdict": "blocked",
                        "reason": "注册机构无法核验该 DOI，已拦截",
                    })
                    summary["blocked"] += 1
                else:
                    decision.update({
                        "verdict": "confirmed",
                        "doi": verified["doi"],
                        "recovered": True,
                        "reason": reason or "注册机构已返回该 DOI 的书目记录",
                        # ADR-0002：Class B 的书目字段只认注册机构，模型给的一律丢弃。
                        "metadata": _metadata_of_registry(verified),
                    })
                    summary["confirmed"] += 1
                    summary["recovered"] += 1
        summary["decided"] += 1
        decisions.append(decision)

    summary["ignored"] = len(ignored)
    payload = {
        "schema": RESULT_SCHEMA,
        "validated": True,
        "batch_id": batch_id,
        "created_at": _now_iso(),
        "source_name": _text(request.get("source_name")),
        "anchors": list(request.get("anchors") or [])[:MAX_ANCHORS],
        "summary": summary,
        "ignored_row_ids": ignored[:50],
        "decisions": decisions,
    }
    saved = _atomic_write_json(result_path(root), payload)
    return {
        "ok": True,
        "batch_id": batch_id,
        "result_path": str(saved),
        "summary": summary,
        "decisions": decisions,
    }


def read_adjudication_result(portable_root, *, batch_id: str | None = None,
                             proxy_url: str | None = None,
                             lookup_fn=None) -> dict:
    """读取裁决结果；**没有 ``validated: true`` 的结果会被自动重新校验**。

    这是本模块最重要的一条兜底：Agent 完全可能跳过 MCP/CLI，直接手写一份
    ``adjudicate_result.json``。那种文件没有走过任何硬门，如果原样采信，就等于
    把"模型说它是真的"当成"注册机构确认过"。所以这里见到未校验的结果，就地调用
    :func:`validate_and_save_adjudication` 重新过一遍门并覆盖保存。
    """
    root = Path(portable_root).expanduser()
    path = result_path(root)
    wanted = _text(batch_id)
    if not path.is_file():
        return {"ok": True, "found": False, "path": str(path), "batch_id": "",
                "summary": {}, "decisions": [], "validated": False,
                "reason": "Agent 还没有提交裁决结果"}
    payload = _read_json(path, what=RESULT_FILENAME)
    if _text(payload.get("schema")) != RESULT_SCHEMA:
        raise AdjudicationError("E_ADJUDICATE_SCHEMA",
                                "结果文件版本不受支持：%r" % payload.get("schema"))

    found_batch = _text(payload.get("batch_id"))
    if wanted and found_batch and wanted != found_batch:
        return {"ok": True, "found": False, "path": str(path),
                "batch_id": found_batch, "summary": {}, "decisions": [],
                "validated": False, "reason": "batch_id 不匹配"}

    if payload.get("validated") is True:
        return {
            "ok": True,
            "found": True,
            "validated": True,
            "auto_validated": False,
            "path": str(path),
            "batch_id": found_batch,
            "created_at": _text(payload.get("created_at")),
            "source_name": _text(payload.get("source_name")),
            "anchors": list(payload.get("anchors") or [])[:MAX_ANCHORS],
            "summary": dict(payload.get("summary") or {}),
            "decisions": [dict(item) for item in payload.get("decisions") or []
                          if isinstance(item, dict)],
        }

    # 未校验：任何人写的裸 JSON 都必须重新走一遍 ADR-0002 的硬门。
    raw_decisions = payload.get("decisions")
    if raw_decisions is None:
        raw_decisions = payload.get("items")
    saved = validate_and_save_adjudication(
        root, found_batch or wanted, raw_decisions or [],
        proxy_url=proxy_url, lookup_fn=lookup_fn)
    return {
        "ok": True,
        "found": True,
        "validated": True,
        "auto_validated": True,
        "path": saved["result_path"],
        "batch_id": saved["batch_id"],
        "created_at": _text(payload.get("created_at")),
        "source_name": _text(payload.get("source_name")),
        "anchors": list(payload.get("anchors") or [])[:MAX_ANCHORS],
        "summary": dict(saved["summary"]),
        "decisions": list(saved["decisions"]),
    }
