"""v2.0 统一流水线编排：发现 → 全库短路 → 下载/双重校验/安全新增归档。

设计边界（不可协商）：

* **阶段一不写目标库**。`run_discovery` 只解析、检索、裁决，产出 `BibRecord`；
  两段式模式在这里停下等人工确认。
* **只有 `confirmed` 且 DOI 非空的条目才会进入下载链**。`review` / `not_found`
  原样归入结果，绝不"顺手试一下"——那正是把不确定条目变成错误 PDF 的入口。
* **全库短路优先于联网**（Q12）：本库已有完好文件就 `SUCCESS_EXISTING`，
  别的学科库有已验证文件就跨库复制 `SUCCESS_COPIED`，两者都不发网络请求。
* **破坏性动作一律停在一次性审批计划**（ADR-0003 / R6-40B / R7-48A）：目标库
  已有该 DOI 的登记文件但磁盘损坏/哈希漂移时，无论 two-stage 还是 unattended
  都不覆盖，只产出审批计划并把条目置为 `NEED_APPROVAL`。
* **单条失败不中断整批**：某条拿不到候选、下载失败、校验不过，只影响它自己。
* **可暂停**：传入 ``should_stop`` 时，每处理下一条之前问一次；为真就停在
  `PAUSED`，把未处理的条数记进 ``counts["remaining"]``，作业状态写 `PAUSED`。
  暂停只发生在**条目之间**——不会打断正在写入的归档，也不会留下半个文件。

`SUCCESS` 仍然只由 `litman.archive.archive_verified` 写出；本模块不自己写终态。
"""

from __future__ import annotations

import collections
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..acquisition.downloader import StreamDownloader
from ..acquisition.sources import (
    PUBLISHER_HOSTS,
    Candidate,
    SourceChain,
    _host_is,
    _url_host,
    extract_landing_pdf_urls,
    sanitize_url,
)
from ..acquisition.temp_workspace import TempBudgetExceeded, TempWorkspace
from ..archive import ArchiveError, archive_verified, copy_verified_across_libraries
from ..archive import planner as planner_mod
from ..discovery import dofe_facade as dofe
from ..discovery import doi_llm, doi_pdf_source, doi_storage
from ..discovery.bib_record import (
    BibRecord,
    extract_first_author_family,
    load_bib_batch,
    map_dofe_kind,
    save_bib_batch,
    session_to_bib_records,
)
from ..discovery.doi_service import Settings
from ..discovery.doi_session import Session
from ..portable import PortableConfig, init_portable_root, normalize_workflow_mode
from ..runtime_log import write_runtime_log
from ..validation import validate_candidate
from ..validation.pdf_tech import sha256_of
from .metadata import resolve_work_target

INPUT_KINDS = ("pdf", "bib_batch", "doi_list", "text")
MODES = ("two-stage", "unattended")

# 多源聚合后最多依次尝试的镜像数。V2.2 起提到 10：单个站点（例如被 Cloudflare
# 拦成 403 的 Europe PMC）不该挤占后面合法机构库的尝试名额。
MAX_MIRRORS = 10

#: ``files.tech_state`` values that mean "this copy is usable as-is".
#: ``OK`` comes from the Stage-2 technical gate; ``VERIFIED`` from ``litman adopt``
#: (Wave 5). Both describe the same fact, so a later pipeline run must not treat
#: an adopted file as broken and demand re-download approval.
HEALTHY_TECH_STATES = frozenset({"OK", "VERIFIED"})

# 审批计划里候选文件的落地目录（库内，plan 的路径校验要求 source 在库内）。
APPROVAL_STAGING = os.path.join(".staging", "approvals")


# --------------------------------------------------------------------------- #
# 结果结构
# --------------------------------------------------------------------------- #
@dataclass
class DiscoveryResult:
    input_kind: str
    source_path: str
    records: list = field(default_factory=list)
    confirmed: list = field(default_factory=list)
    review: list = field(default_factory=list)
    not_found: list = field(default_factory=list)
    tier_counts: dict = field(default_factory=dict)
    pdf_tiers: dict = field(default_factory=dict)
    grobid_used: bool = False
    llm_summary: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "input_kind": self.input_kind,
            "source_path": self.source_path,
            "records": [r.to_dict() for r in self.records],
            "confirmed": len(self.confirmed),
            "review": len(self.review),
            "not_found": len(self.not_found),
            "tier_counts": dict(self.tier_counts),
            "pdf_tiers": dict(self.pdf_tiers),
            "grobid_used": self.grobid_used,
            "llm_summary": dict(self.llm_summary),
            "warnings": list(self.warnings),
        }


@dataclass
class PipelineResult:
    ok: bool
    mode: str
    stage: str
    library_id: str | None = None
    job_id: int | None = None
    discovery: DiscoveryResult | None = None
    batch_path: str | None = None
    counts: dict = field(default_factory=dict)
    items: list = field(default_factory=list)
    pending_approval_plans: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    def as_dict(self) -> dict:
        payload = {
            "ok": self.ok,
            "mode": self.mode,
            "stage": self.stage,
            "library_id": self.library_id,
            "job_id": self.job_id,
            "batch_path": self.batch_path,
            "counts": dict(self.counts),
            "items": list(self.items),
            "pending_approval_plans": list(self.pending_approval_plans),
            "warnings": list(self.warnings),
        }
        if self.discovery is not None:
            payload["discovery"] = self.discovery.as_dict()
        return payload


# --------------------------------------------------------------------------- #
# 输入识别
# --------------------------------------------------------------------------- #
def read_text(path) -> str:
    target = Path(path)
    for encoding in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            return target.read_text(encoding=encoding)
        except UnicodeError:
            continue
    return target.read_text(encoding="utf-8", errors="replace")


_DOI_PREFIXES = ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/",
                 "http://dx.doi.org/", "doi:")


def doi_of_line(line: str) -> str | None:
    """一行文本若"就是一个 DOI"（可带 doi.org 链接前缀），返回规范化 DOI。"""
    text = str(line or "").strip()
    lowered = text.casefold()
    for prefix in _DOI_PREFIXES:
        if lowered.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    text = text.strip().strip("<>")
    candidate = dofe.tidy_doi(text)
    return candidate if dofe.is_doi(candidate) else None


def classify_input(path) -> str:
    """按内容而不是扩展名判断输入类型——用户手里常常是 .txt 包着 DOI 列表。"""
    target = Path(path)
    suffix = target.suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix == ".json":
        return "bib_batch"
    text = read_text(target)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and all(doi_of_line(line) for line in lines):
        return "doi_list"
    return "text"


# --------------------------------------------------------------------------- #
# 阶段一：发现
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# 权威元数据补全（只补空位；ADR-0002：绝不编造作者，绝不覆盖已有字段）
# --------------------------------------------------------------------------- #

METADATA_TIMEOUT = 8.0
METADATA_MAX_BODY = 2 * 1024 * 1024
_EMPTY_METADATA: dict = {}


def _http_json(url: str, proxy_url: str | None = None):
    """最小只读 JSON GET（无凭证、限长、限时）；失败一律返回 ``None``。"""
    import json as jsonlib
    import urllib.request

    handlers = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url,
                                                     "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, headers={
        "Accept": "application/json",
        # 不带任何邮箱 / Token：注册接口的公共池不需要身份，也不该泄露身份。
        "User-Agent": "LiteratureManager/3.0",
    })
    try:
        with opener.open(request, timeout=METADATA_TIMEOUT) as response:
            body = response.read(METADATA_MAX_BODY)
        return jsonlib.loads(body.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - 补全失败只是保持原状
        return None


def _metadata_from_crossref(doi: str, proxy_url: str | None = None) -> dict:
    import urllib.parse

    payload = _http_json("https://api.crossref.org/works/"
                         + urllib.parse.quote(str(doi or ""), safe="/"), proxy_url)
    message = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(message, dict):
        return {}
    titles = message.get("title") or []
    title = str(titles[0]).strip() if titles and titles[0] else ""
    authors = [dict(author) for author in (message.get("author") or [])
               if isinstance(author, dict)]
    years = []
    for field_name in ("published", "published-print", "published-online", "issued"):
        parts = (message.get(field_name) or {}).get("date-parts") or []
        if parts and parts[0] and isinstance(parts[0][0], int):
            years.append(parts[0][0])
    venues = message.get("container-title") or []
    return {
        "title": title,
        "authors": _author_names(authors),
        "first_author_family": extract_first_author_family(authors),
        "year": years[0] if years else None,
        "journal": str(venues[0]).strip() if venues and venues[0] else "",
        "volume": str(message.get("volume") or "").strip(),
        "pages": str(message.get("page") or "").strip(),
        "kind": map_dofe_kind(message.get("type")),
    }


def _metadata_from_openalex(doi: str, proxy_url: str | None = None) -> dict:
    import urllib.parse

    payload = _http_json("https://api.openalex.org/works/doi:"
                         + urllib.parse.quote(str(doi or ""), safe="/"), proxy_url)
    if not isinstance(payload, dict):
        return {}
    names = []
    for entry in payload.get("authorships") or ():
        author = (entry or {}).get("author") or {}
        name = str(author.get("display_name") or "").strip()
        if name:
            names.append(name)
    source = ((payload.get("primary_location") or {}).get("source") or {})
    biblio = payload.get("biblio") or {}
    first = str(biblio.get("first_page") or "").strip()
    last = str(biblio.get("last_page") or "").strip()
    pages = first + ("-" + last if last and last != first else "")
    return {
        "title": str(payload.get("title") or "").strip(),
        "authors": names,
        "first_author_family": extract_first_author_family(names),
        "year": payload.get("publication_year") if isinstance(
            payload.get("publication_year"), int) else None,
        "journal": str(source.get("display_name") or "").strip(),
        "volume": str(biblio.get("volume") or "").strip(),
        "pages": pages,
        "kind": map_dofe_kind(payload.get("type")),
    }


def _metadata_from_registry(doi: str, proxy_url: str | None = None) -> dict:
    """Crossref 优先、OpenAlex 兜底；两次都空就是空字典（不猜任何字段）。"""
    if not str(doi or "").strip():
        return {}
    metadata = _metadata_from_crossref(doi, proxy_url)
    if metadata.get("title") or metadata.get("authors"):
        return metadata
    return _metadata_from_openalex(doi, proxy_url)


def _author_names(authors) -> list[str]:
    """作者列表统一成人名串：Crossref 的 ``{"family", "given"}`` → ``"Given Family"``。

    ``BibRecord.authors`` 是``tuple[str, ...]``；直接把 dict 塞进去会变成
    ``"{'family': 'Chen'}"`` 这种字符串，既不能显示也不能比对。
    """
    if isinstance(authors, str):
        authors = [authors]
    out: list[str] = []
    for item in authors or ():
        if isinstance(item, dict):
            family = str(item.get("family") or item.get("last") or item.get("name")
                         or item.get("literal") or "").strip()
            given = str(item.get("given") or item.get("first") or "").strip()
            name = ("%s %s" % (given, family)).strip() if family else given
        else:
            name = str(item or "").strip()
        if name:
            out.append(name)
    return out


def _metadata_from_candidate(candidate) -> dict:
    """把 DOFE 候选（Crossref/OpenAlex 归一化后的 dict）摊成补全字段。"""
    if not isinstance(candidate, dict):
        return {}
    authors = candidate.get("authors")
    if isinstance(authors, str):
        authors = [part.strip() for part in authors.split(",") if part.strip()]
    if not isinstance(authors, (list, tuple)):
        authors = []
    authors = _author_names(authors)
    return {
        "title": str(candidate.get("title") or "").strip(),
        "authors": list(authors),
        "first_author_family": (extract_first_author_family(authors)
                                or str(candidate.get("first_author_family") or "").strip()
                                or None),
        "year": candidate.get("year") if isinstance(candidate.get("year"), int) else None,
        "journal": str(candidate.get("venue") or candidate.get("journal") or "").strip(),
        "volume": str(candidate.get("volume") or "").strip(),
        "pages": str(candidate.get("page") or candidate.get("pages") or "").strip(),
        "kind": map_dofe_kind(candidate.get("kind")),
    }


def _enrich_bib_record(record, metadata):
    """**只补空位**：已有非空字段一律不动，没有作者就不写作者。

    ADR-0002 的红线在这里：``first_author_family`` 只能来自权威注册信息或原文
    内嵌属性；查不到就保持 ``None``，绝不用 "Unknown" 之类的占位值糊过去。
    """
    if not isinstance(metadata, dict) or not metadata:
        return record
    patch = {}
    if not str(record.title or "").strip() and metadata.get("title"):
        patch["title"] = str(metadata["title"]).strip()
    if not str(record.first_author_family or "").strip():
        family = metadata.get("first_author_family") or extract_first_author_family(
            metadata.get("authors"))
        if family:
            patch["first_author_family"] = family
    if not tuple(record.authors or ()) and metadata.get("authors"):
        cleaned = tuple(_author_names(metadata["authors"]))
        if cleaned:
            patch["authors"] = cleaned
    if record.year is None and metadata.get("year"):
        patch["year"] = int(metadata["year"])
    if not str(record.journal or "").strip() and metadata.get("journal"):
        patch["journal"] = str(metadata["journal"]).strip()
    if not str(record.volume or "").strip() and metadata.get("volume"):
        patch["volume"] = str(metadata["volume"]).strip()
    if not str(record.pages or "").strip() and metadata.get("pages"):
        patch["pages"] = str(metadata["pages"]).strip()
    # kind 只允许「从 ARTICLE 升级到 BOOK/CHAPTER」，绝不把已判定的类型降级。
    mapped_kind = metadata.get("kind")
    if record.kind == "ARTICLE" and mapped_kind in ("BOOK", "CHAPTER"):
        patch["kind"] = mapped_kind
    if not patch:
        return record
    try:
        return replace(record, **patch)
    except (TypeError, ValueError):  # pragma: no cover - 非 dataclass 替身
        return record


def _enrich_doi_list_records(records, client, *, max_workers: int = 4) -> list:
    """裸 DOI 列表 → 带权威书目的记录（并发 4 路，单条失败保持原样）。"""
    lookup = getattr(client, "lookup_doi", None)
    if not callable(lookup) or not records:
        return list(records)

    def _one(record):
        try:
            found = lookup(record.doi) or []
        except Exception:  # noqa: BLE001 - 一条查不到不影响整批
            return record
        chosen = None
        folded = str(record.doi or "").casefold()
        for candidate in found:
            if isinstance(candidate, dict) and str(candidate.get("doi") or "").casefold() == folded:
                chosen = candidate
                break
        if chosen is None:
            chosen = next((item for item in found if isinstance(item, dict)), None)
        metadata = _metadata_from_candidate(chosen)
        return _enrich_bib_record(record, metadata) if metadata else record

    enriched = list(records)
    try:
        with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as pool:
            for index, record in enumerate(pool.map(_one, records)):
                enriched[index] = record
    except Exception:  # noqa: BLE001 - 并发池不可用时保持裸 DOI
        return list(records)
    return enriched


def _top_up_metadata(record, hint=None, *, proxy_url: str | None = None):
    """归档前把缺失的标题/作者补上：先看预取，再问注册接口，只补空位。"""
    if not str(getattr(record, "doi", "") or "").strip():
        return record
    if str(record.title or "").strip() and str(record.first_author_family or "").strip():
        return record
    metadata: dict = {}
    if isinstance(hint, dict):
        metadata = _metadata_from_candidate(hint.get("metadata") or hint)
    if not (metadata.get("title") or metadata.get("authors")):
        fetched = _metadata_from_registry(record.doi, proxy_url)
        # 注册接口是权威来源：它给出的字段优先于预取的候选片段。
        metadata = {**metadata, **{key: value for key, value in fetched.items() if value}}
    return _enrich_bib_record(record, metadata)


def _metadata_top_up_enabled(allow_network, source_chain, downloader) -> bool:
    """补元数据只发生在「真实生产链」上：注入的替身一律零外网请求。

    注入 ``source_chain`` / ``downloader`` 的必然是可单测的替身或离线批处理，
    那时多打一次注册接口既没必要也不允许。
    """
    return bool(allow_network and source_chain is None and downloader is None)


def run_discovery(input_path, *, paths, config: PortableConfig | None = None,
                  use_grobid: bool = True, use_llm: bool = False,
                  offline: bool = False, proxy_url: str | None = None,
                  api_client=None, settings: Settings | None = None,
                  grobid_base: str | None = None) -> DiscoveryResult:
    """把一份输入变成 `BibRecord` 列表；两段式与无人值守共用这一段。"""
    config = config or PortableConfig()
    # 必须先绑定：Settings 的默认 output_dir / cache_path 在实例化时取值。
    doi_storage.bind_portable_paths(paths)
    settings = settings or Settings()

    source_path = str(Path(input_path))
    kind = classify_input(input_path)
    warnings: list = []
    pdf_tiers: dict = {}
    grobid_used = False

    if kind == "bib_batch":
        records = load_bib_batch(input_path)
        return _discovery_result(kind, source_path, records, pdf_tiers={}, grobid_used=False,
                                 llm_summary={"requested": False}, warnings=warnings)

    if kind == "doi_list":
        doi_values = [doi_of_line(line) for line in read_text(input_path).splitlines()
                      if line.strip()]
        records, seen = [], set()
        for doi in doi_values:
            if not doi or doi.casefold() in seen:
                continue
            seen.add(doi.casefold())
            records.append(BibRecord(doi=doi, confirmation_status="confirmed",
                                     decided_by="direct_doi", source="direct_doi",
                                     tier="DIRECT", raw_citation=doi))
        if not offline:
            # 裸 DOI 只有一串编号：Stage-2 归档时 ``archive_verified`` 需要标题与
            # 第一作者才能落库（``E_AUTHOR_MISSING`` 就是这么来的）。这里一次性
            # 按 DOI 取权威注册信息回填，离线或查询失败时保留原样（绝不编造）。
            client = api_client or _make_client(settings, proxy_url or config.proxy_url)
            records = _enrich_doi_list_records(records, client)
        return _discovery_result(kind, source_path, records, pdf_tiers={}, grobid_used=False,
                                 llm_summary={"requested": False}, warnings=warnings)

    # PDF / 自由引文文本：先构造 Session。
    session = Session()
    if kind == "pdf":
        # 显式参数 → 设置页里的回环地址 → load_pdf 自带默认值。以前只有显式
        # 参数一条路，用户在界面上改了端口等于没改。
        base = grobid_base or getattr(config, "grobid_base", None)
        import_result = doi_pdf_source.load_pdf(
            input_path, use_grobid=use_grobid,
            **({"base": base} if base else {}))
        if import_result.status != "ok":
            raise ValueError("%s: %s" % (import_result.status, import_result.message))
        grobid_used = use_grobid and not import_result.degraded
        if import_result.degraded:
            warnings.append("GROBID 不可用，PDF 字段退回内置解析器（已优雅降级）")
        pdf_tiers = doi_pdf_source.tier_counts(import_result)
        session.replace([entry.ref for entry in import_result.entries])
        _gate_pdf_entries(session, import_result)
    else:
        text = read_text(input_path)
        session.replace(_refs_from_text(text, settings))

    if offline:
        records = session_to_bib_records(session)
        return _discovery_result(kind, source_path, records, pdf_tiers=pdf_tiers,
                                 grobid_used=grobid_used,
                                 llm_summary={"requested": bool(use_llm), "applied": False,
                                              "reason": "offline：未联网，未做 LLM 裁决"},
                                 warnings=warnings)

    settings.use_llm = bool(use_llm)
    settings.use_llm_confirm = bool(use_llm)
    client = api_client or _make_client(settings, proxy_url or config.proxy_url)
    if hasattr(client, "source_flags"):
        client.source_flags = {"europepmc": settings.use_europepmc,
                               "openalex": settings.use_openalex,
                               "semantic_scholar": getattr(settings, "use_semantic_scholar", True),
                               "llm": settings.use_llm}
    try:
        _search_session(session, client, settings)
    finally:
        saver = getattr(client, "save", None)
        if callable(saver):
            try:
                saver()
            except Exception:  # noqa: BLE001 - 缓存落盘失败不影响已得结果
                warnings.append("检索缓存保存失败（不影响本次结果）")

    llm_summary = {"requested": bool(use_llm)}
    if use_llm:
        if not doi_llm.enabled():
            llm_summary.update({"applied": False, "reason": "未配置 DOFE_LLM_CMD，已静默跳过"})
            warnings.append("已请求 LLM 裁决，但未配置 DOFE_LLM_CMD，本轮跳过")
        else:
            llm_summary.update({"applied": True, **doi_v7_confirm(session, settings)})

    records = session_to_bib_records(session)
    return _discovery_result(kind, source_path, records, pdf_tiers=pdf_tiers,
                             grobid_used=grobid_used, llm_summary=llm_summary,
                             warnings=warnings)


# B 档题名进入自动检索的门槛：这是"值不值得花一次接口"的**入口闸**，
# 与 DOFE 自身 assess() 的确认门槛无关——查回来不达标的仍然进 REVIEW。
PDF_TITLE_GATE = 0.70


def _tier_of_pdf_entry(import_result, number: str) -> str:
    for entry in import_result.entries:
        if str(entry.ref.number) == str(number):
            return entry.tier
    return "C"


def _title_score(title: str) -> float:
    """pdf_title 的题名质量分（延迟导入：没有 pymupdf 的环境也能用）。"""
    from ..discovery.pdf_title import title_score

    return title_score(title or "")


def _pdf_entry_searchable(ref, tier: str, degraded: bool) -> bool:
    """PDF 条目是否该进自动检索（A 档以外）。

    V2.5 的三条放行口径，都来自 8 学科真实 PDF 的实测漏检：

    * 原文里本来就带 DOI（含 arXiv 编号转出的 DOI）——直查最便宜，绝不跳过；
    * GROBID 降级时字段来自 DOFE 解析器，B 档题名只要非空就值得一试；
    * 未降级但题名落到 B 档时，用 ``title_score`` 卡 0.70，垃圾题名不占接口。
    """
    if tier == "A":
        return True
    if ref.embedded_dois:
        return True
    if dofe.has_bib_locator(ref):
        # 无标题体例（Science / ACS / EMBO J / PNAS 的 "Author, Journal Vol, page (Year)"）
        # 靠作者+刊名+卷+页+年这套书目坐标就能直查，不该因为没标题被挡在门外。
        return True
    if degraded:
        return tier == "B" and bool(ref.title)
    return tier == "B" and _title_score(ref.title) >= PDF_TITLE_GATE


def _gate_pdf_entries(session, import_result) -> None:
    """把不该自动检索的 PDF 条目就地置为 REVIEW（其余保持 UNSEARCHED 待检索）。"""
    degraded = bool(getattr(import_result, "degraded", False))
    for entry in session.entries:
        tier = _tier_of_pdf_entry(import_result, entry.ref.number) or "C"
        if _pdf_entry_searchable(entry.ref, tier, degraded):
            continue
        entry.status = "REVIEW"
        entry.decision_note = "%s 档：不自动检索，需人工核对" % tier


def _refs_from_text(text: str, settings: Settings) -> list:
    """自由引文 → Reference 列表。

    `make_reference` 会把 "doi: 10.x" 这类标签当作行内杂物删掉（它服务于版面
    清理），但流水线不能因此丢掉用户明确写出的 DOI：这里从原文补回
    `embedded_dois`，让直查链路仍可用。
    """
    entries, _warnings, _strategy = dofe.split_reference_entries(text, settings.reference_style)
    refs = []
    for number, raw in entries:
        ref = dofe.make_reference(number, raw)
        found = ref.embedded_dois
        if not found:
            found = dofe.extract_dois(raw)
        # arXiv 编号（arXiv:xxxx / CoRR, abs/xxxx / arxiv.org/abs/xxxx / hep-th/xxxxxxx）
        # 转成官方 DataCite DOI 后一并作为直查入口，总数仍限 3 条。
        found = dofe.with_arxiv_dois(found, raw, limit=3)
        if found != ref.embedded_dois:
            ref = dofe.Reference(ref.number, ref.raw, ref.title, ref.author, ref.year,
                                 found, ref.journal, ref.volume, ref.pages, ref.kind)
        refs.append(ref)
    if settings.limit:
        refs = refs[:int(settings.limit)]
    return refs


def _make_client(settings: Settings, proxy_url: str | None):
    """构造 DOFE 客户端。

    ``settings.email`` 为空时，仅在**内存里**回退读 ``UNPAYWALL_EMAIL``：Crossref
    礼貌池能不能给 3 并发 + 0.38s 间隔，只看请求里带不带 mailto。这个值绝不
    写进配置文件 / DB / 日志 / 缓存键（``ApiClient.get`` 计算缓存键时还会再剥一层）。
    """
    email = (getattr(settings, 'email', '') or '').strip()
    if not email:
        email = os.environ.get('UNPAYWALL_EMAIL', '').strip()
    return dofe.client_for(email, settings.delay, settings.timeout,
                           Path(settings.cache_path).expanduser(), settings.cache_mib,
                           settings.cache_days, proxy_url=(proxy_url or None))


def _resolve_one(ref, client, settings: Settings) -> tuple:
    """单条检索（可在工作线程里跑）：只做 HTTP + 纯计算，不碰 Session。

    返回 ``(result, candidates)``；异常折算成与串行路径完全相同的 Result，
    所以并发与串行对同一条输入产出逐字段一致。
    """
    candidates: list = []

    def collect(_number, supplied, _sink=candidates):
        _sink[:] = list(supplied or [])

    try:
        result = dofe.resolve(ref, client, settings.use_datacite, collect)
    except Exception as exc:  # noqa: BLE001 - 单条异常不能中断整批
        result = dofe.Result(ref.number, "查询失败", "", None, "", ref.title, "",
                             "%s: %s" % (type(exc).__name__, exc), ref.raw)
    return result, candidates


def _search_session(session: Session, client, settings: Settings) -> None:
    """逐条检索。``workers > 1`` 且 ``delay == 0`` 时并发，结果仍严格按原序落库。

    V2.5：阶段一从串行改为并发（8 学科实测：44 条 PDF 引文的检索占了绝大部分
    等待时间）。两条安全边界：

    * ``delay > 0`` 或只有一条时走原串行路径——限流语义优先于速度；
    * 工作线程**只**调 ``dofe.resolve``（HTTP + 纯计算），``session.apply`` 全部
      回到主线程按 ``session.start()`` 的原始顺序执行，因此结果 100% 确定、
      且不会出现 Session 的并发写。
    """
    items = session.start()
    workers = max(1, min(8, int(getattr(settings, "workers", 4) or 4)))
    delay = float(getattr(settings, "delay", 0.0) or 0.0)

    if len(items) > 1 and workers > 1 and delay <= 0:
        resolved: list = []
        with ThreadPoolExecutor(max_workers=min(len(items), workers)) as pool:
            futures = [pool.submit(_resolve_one, item[3], client, settings) for item in items]
            for future in futures:
                try:
                    resolved.append(future.result())
                except Exception as exc:  # noqa: BLE001 - 线程内异常也绝不能中断整批
                    resolved.append((dofe.Result("", "查询失败", "", None, "", "", "",
                                                 "%s: %s" % (type(exc).__name__, exc), ""), []))
        for (reference_id, revision, job_id, _ref), (result, candidates) in zip(items, resolved):
            session.apply(reference_id, revision, job_id, result, candidates)
    else:
        for reference_id, revision, job_id, ref in items:
            result, candidates = _resolve_one(ref, client, settings)
            session.apply(reference_id, revision, job_id, result, candidates)
    session.finish()


def doi_v7_confirm(session: Session, settings: Settings) -> dict:
    """跑一轮 LLM 裁决（延迟导入，避免无 LLM 场景付出导入成本）。"""
    from ..discovery import doi_v7_service

    try:
        return doi_v7_service.llm_confirm_pending(session, settings)
    except Exception as exc:  # noqa: BLE001 - 裁决失败不应该毁掉已确认的结果
        return {"applied": False, "reason": "%s: %s" % (type(exc).__name__, exc)}


def _discovery_result(kind, source_path, records, *, pdf_tiers, grobid_used, llm_summary,
                      warnings) -> DiscoveryResult:
    confirmed = [r for r in records if r.is_confirmed]
    review = [r for r in records if r.confirmation_status == "review"]
    not_found = [r for r in records if r.confirmation_status == "not_found"]
    if kind == "pdf" and pdf_tiers:
        tier_counts = dict(pdf_tiers)
    else:
        tier_counts = {name: 0 for name in ("A", "B", "C", "DIRECT")}
        for record in records:
            tier_counts[record.tier] = tier_counts.get(record.tier, 0) + 1
    return DiscoveryResult(input_kind=kind, source_path=source_path, records=records,
                           confirmed=confirmed, review=review, not_found=not_found,
                           tier_counts=tier_counts, pdf_tiers=dict(pdf_tiers),
                           grobid_used=grobid_used, llm_summary=dict(llm_summary),
                           warnings=list(warnings))


# --------------------------------------------------------------------------- #
# 阶段二：短路 → 下载 → 校验 → 归档
# --------------------------------------------------------------------------- #
def _enabled_adapter(chain, name: str):
    for adapter in getattr(chain, "order", ()) or ():
        if getattr(adapter, "name", "") == name and getattr(adapter, "enabled", False):
            return adapter
    return None


def _network_needed_dois(db, records, library_id: str) -> list:
    """只读筛出真正要联网的 DOI（本库已有登记文件的条目会短路，无需查源）。

    只碰 DB 元数据、不读盘、不联网：这是主线程上的一次廉价预筛。
    """
    seen, rows = set(), []
    for record in records:
        if not getattr(record, "is_confirmed", False) or not record.doi:
            continue
        folded = record.doi.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        try:
            work = db.get_work_by_doi(record.doi)
            links = (db.list_work_files(work_id=work["id"], library_id=library_id)
                     if work else [])
        except Exception:  # noqa: BLE001 - 预筛失败只退化成"按需联网"
            links = []
        if links:
            continue
        rows.append(record.doi)
    return rows


def _prefetch_openalex_batch(chain, dois, *, explicit: bool) -> tuple:
    """批量预取 OpenAlex（一次请求问 ≤50 条），返回 ``(cache, skip_sources)``。

    只在 ``openalex_content`` 真的启用（即配了 Key）时值得做；条数少于 2 且不是
    显式要求时直接跳过——单条的往返成本本来就不高。任何异常都安静退化成"没有
    预取"，由单条回退链兜底。
    """
    adapter = _enabled_adapter(chain, "openalex_content")
    if adapter is None or not dois:
        return {}, None
    if len(dois) < 2 and not explicit:
        return {}, None
    include_locations = _enabled_adapter(chain, "openalex") is not None
    try:
        from ..acquisition.builtin_sources.openalex_content import batch_prefetch_openalex

        cache = batch_prefetch_openalex(
            dois, getattr(adapter, "transport", None),
            api_key=getattr(adapter, "api_key", None),
            base_url=getattr(adapter, "base_url", None) or "https://api.openalex.org",
            include_locations=include_locations)
    except Exception:  # noqa: BLE001 - 预取失败绝不中断作业
        return {}, None
    if not cache:
        return {}, None
    skip = {"openalex_content"}
    if include_locations:
        skip.add("openalex")
    return cache, skip


def _window_fetch(chain, doi: str, skip_sources):
    """滑窗预取的工作线程体：**纯只读 HTTP**，绝不碰 SQLite / 文献库。"""
    collector = getattr(chain, "collect_candidates", None)
    if not callable(collector):
        return None
    kwargs = {"item_id": "0"}
    if skip_sources:
        kwargs["skip_sources"] = skip_sources
    try:
        candidates, _trail = collector(doi, **kwargs)
    except TypeError:
        try:
            candidates, _trail = collector(doi)
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001 - 单条预取失败退化成主线程同步收集
        return None
    return list(candidates or ())


def _needs_network(db, library_id: str, record) -> bool:
    """主线程预判：这条记录是否真的要走「下载 → 校验」。

    与 :func:`_execute_one` 的前三段短路条件逐一对应。返回 ``False`` 的条目仍由
    主线程按旧逻辑处理（已有完好文件 / 损坏待审批 / 跨库 donor / 未确认 / 离线），
    因此并发窗口里只有「确实需要联网」的条目。
    """
    if not record.is_confirmed or not record.doi:
        return False
    work = db.get_work_by_doi(record.doi)
    links = db.list_work_files(work_id=work["id"], library_id=library_id) if work else []
    if links:
        return False
    return _pick_donor(db, record.doi, library_id) is None


def _persist_work_metadata(db, record) -> int | None:
    """主线程：把已确认记录的**书目元数据**提前落进 ``works``（V2.10）。

    存在理由：Stage-3 兜底（外部浏览器下载）只拿到 PDF，不再回头问 Crossref，
    而 ``works`` 里若没有这条 DOI 的行，出口清单就带不出标题/作者/年份，入口
    归档也无法判定「同一著作」。所以在 ``add_job_item`` 之后立刻补一行。

    边界（故意收得很紧）：
        * **只写 ``works``**，绝不碰 ``files`` / ``work_files`` —— 没有字节就没有
          文件行，短路判定（``_needs_network`` / ``_execute_one`` 都只看 links）
          因此完全不受影响；
        * DOI 为空，或标题与第一作者同时缺失时**不写**，避免用空壳行污染库里
          的著作表；
        * 任何异常都吞掉并返回 ``None``：元数据补录是锦上添花，绝不能让一条记录
          因为写库失败而掉出下载链。
    """
    doi = (getattr(record, "doi", "") or "").strip()
    if not doi:
        return None
    try:
        target, bib = resolve_work_target(record)
        if not target.title and not target.first_author_family:
            return None
        return db.upsert_work(doi=target.doi, kind=target.kind, title=target.title,
                              first_author_family=target.first_author_family,
                              isbn=target.isbn, edition=target.edition,
                              year=target.year, bib=bib)
    except Exception:  # noqa: BLE001 - 补录失败不得中断作业
        return None


def execute_bib_records(db, paths, config: PortableConfig, library_id: str, records,
                        *, source_chain=None, downloader=None, validator_backend=None,
                        allow_network: bool = True, mode: str = "two-stage",
                        proxy_url: str | None = None,
                        should_stop=None, on_progress=None) -> PipelineResult:
    """对已确认记录逐条执行「短路 → 下载 → 双重校验 → 安全新增归档」。

    ``should_stop`` 是可选的协作式暂停钩子（TUI 的「暂停」按钮用它）：每条记录
    开始前调用一次，返回真则停下并返回 ``stage="PAUSED"``，已处理的条目照常计入
    ``items``/``counts``，未处理的条数记在 ``counts["remaining"]``。不传时行为与
    之前完全一致。

    ``on_progress(event)`` 是可选进度回调（V2.1-T2 的实时进度条）：每处理一条前后
    各触发一次，事件字段固定为 ``phase/index/total/doi/stage/counts/detail``。
    回调抛异常会被吞掉——**界面出错绝不允许中断作业**。
    """
    library = db.get_library(library_id)
    if library is None:
        raise ValueError("E_LIBRARY_MISSING: %s" % library_id)
    root = Path(library["root_path"])
    if not root.is_dir():
        raise ValueError("E_LIBRARY_ROOT: %s" % root)

    job_id = db.create_job(library_id, "pipeline")
    db.update_job_state(job_id, "RUNNING", stage="RUNNING")

    counts = {"confirmed": 0, "short_circuited_existing": 0, "short_circuited_copied": 0,
              "archived_new": 0, "need_approval": 0, "queued_offline": 0,
              "failed": 0, "review": 0, "not_found": 0, "total": 0, "remaining": 0}
    items: list = []
    plans: list = []
    warnings: list = []

    workspace = None
    active_downloader = downloader
    if active_downloader is None and allow_network:
        workspace = TempWorkspace(paths, config)
        active_downloader = StreamDownloader(workspace, db, config, sleep=lambda _s: None)
    chain = (source_chain if source_chain is not None
             else _default_source_chain(config, proxy_url, paths))
    proxy_used = proxy_url or config.proxy_url
    # 只有「生产默认链 + 内部下载器」才允许为补元数据多打一次注册接口；注入
    # 自定义 source_chain / downloader 的必定是测试或离线场景 —— 零外网请求。
    metadata_top_up = _metadata_top_up_enabled(allow_network, source_chain, downloader)

    # ---- V2.4-T1 提速：批量预取 + 快车道 + 滑窗预取 ------------------------
    # 只读 HTTP 才能并发（工作线程绝不碰 SQLite）；配置与归档仍留在本线程。
    explicit_prefetch = bool(getattr(chain, "allow_prefetch", False))
    allow_parallel = allow_network and (
        source_chain is None or explicit_prefetch)
    prefetched: dict = {}
    skip_sources = None
    pending_dois: list = []
    if allow_parallel:
        pending_dois = _network_needed_dois(db, records, library_id)
        prefetched, skip_sources = _prefetch_openalex_batch(
            chain, pending_dois, explicit=explicit_prefetch)

    concurrency = max(1, min(8, int(getattr(config, "prefetch_concurrency", 4) or 4)))
    executor = None
    inflight: dict = {}
    window_queue = collections.deque()
    # ---- V2.8：Stage-2 有界 3 并发下载/校验 -------------------------------
    # 只在纯生产路径启用：注入自定义 downloader / validator_backend 的都是测试
    # 替身或特殊调用方，必须继续走既有同步路径（逐字节兼容）。
    stage2_workers = max(1, min(3, concurrency))
    stage2_executor = None
    stage2_inflight: dict = {}
    stage2_targets: dict = {}
    submit_cursor = 0
    if allow_parallel and downloader is None and validator_backend is None:
        stage2_executor = ThreadPoolExecutor(max_workers=stage2_workers)

    if allow_parallel and concurrency > 1 and stage2_executor is None:
        # Stage-2 并发时不再开候选预取窗口：工作线程本来就各自收集候选，再预取一遍
        # 会让同一条 DOI 被查两次（既浪费往返，也破坏"命中即短路"的遥测语义）。
        window_queue = collections.deque(
            doi for doi in pending_dois
            if not (prefetched.get(doi.casefold(), {}) or {}).get("fast_candidates"))
        if window_queue:
            executor = ThreadPoolExecutor(max_workers=concurrency)

    def _skip_for(doi: str):
        """按条判断能否跳过预取源。

        V2.5 修复的漏条根因：批量预取只要**返回非空**，旧实现就给整批条目都传
        ``skip_sources={"openalex_content","openalex"}``。批次里没命中的 DOI
        （实测 ``10.1038/sj.bjc.6604199``）因此被跳过单条回退，错过
        ``content.openalex.org/W2039139796.pdf``。现在只对**确实在 prefetched 里**
        的 DOI 跳过，其余传 None 让单条查源兜底。
        """
        return skip_sources if (skip_sources and doi.casefold() in prefetched) else None

    def _pump_window() -> None:
        while executor is not None and len(inflight) < concurrency and window_queue:
            nxt = window_queue.popleft()
            key = nxt.casefold()
            if key in inflight:
                continue
            inflight[key] = executor.submit(_window_fetch, chain, nxt, _skip_for(nxt))

    seen = set()
    pending = list(records)
    total = len(pending)
    paused = False

    if stage2_executor is not None:
        # 主线程预判：已登记（含损坏待审批）/ 有跨库 donor / 未确认 / 重复 DOI
        # 的条目一律不下载，仍由主线程按旧逻辑短路处理。
        _seen_pre: set = set()
        for _idx, _rec in enumerate(pending):
            _key = (_rec.doi or "").casefold()
            if _key and _key in _seen_pre:
                continue
            if _key:
                _seen_pre.add(_key)
            stage2_targets[_idx] = _needs_network(db, library_id, _rec)

    def _submit_stage2() -> None:
        """把窗口内下一条「真需要下载」的记录提交给线程池。

        提交窗口是 ``stage2_workers * 2``（而非 ``stage2_workers``）：**执行线程数
        仍然恒等于 ``stage2_workers``**（池大小不变，不会额外吃带宽），但队列里多压
        一到两条，队头阻塞就不会让整批停摆。V2.8.0 把窗口设成 3，实测 ``Amano 2013``
        首条闭源 403 卡住 55s 时，另外 2 个工作线程空转 45s，提速仅 19%。
        """
        nonlocal submit_cursor
        while (stage2_executor is not None
               and len(stage2_inflight) < stage2_workers * 2
               and submit_cursor < len(pending)):
            idx = submit_cursor
            submit_cursor += 1
            if not stage2_targets.get(idx):
                continue
            rec = pending[idx]
            stage2_inflight[idx] = stage2_executor.submit(
                _fetch_and_validate_isolated, record=rec, job_id=job_id,
                slot_id=idx + 1, chain=chain, downloader=active_downloader,
                prefetched=prefetched.get((rec.doi or "").casefold()),
                precollected=None, skip_sources=_skip_for(rec.doi))

    try:
        for index, record in enumerate(pending):
            if should_stop is not None and should_stop():
                paused = True
                counts["remaining"] = len(pending) - index
                break
            _pump_window()
            _submit_stage2()
            _emit_progress(on_progress, index=index + 1, total=total, doi=record.doi or "",
                           stage="RUNNING", counts=counts)
            if not record.is_confirmed or not record.doi:
                status = "not_found" if record.confirmation_status == "not_found" else "review"
                counts[status] += 1
                counts["total"] += 1
                entry = {"doi": record.doi or "", "title": record.title,
                         "status": status, "stage": status.upper(),
                         "detail": "未确认条目：不进入下载链"}
                items.append(entry)
                _emit_progress(on_progress, index=index + 1, total=total, doi=record.doi or "",
                               stage=entry["stage"], counts=counts, detail=entry["detail"])
                continue
            if record.doi.casefold() in seen:
                continue
            seen.add(record.doi.casefold())
            counts["confirmed"] += 1
            counts["total"] += 1
            folded = record.doi.casefold()
            entry_prefetch = prefetched.get(folded)
            if metadata_top_up:
                # 旧 bib_batch.json / 离线发现→在线执行：归档需要标题与第一作者，
                # 这里只补空位（ADR-0002），补不到就照旧走 E_AUTHOR_MISSING。
                record = _top_up_metadata(record, entry_prefetch, proxy_url=proxy_used)
            precollected = None
            future = inflight.pop(folded, None) if executor is not None else None
            if future is not None:
                try:
                    precollected = future.result()
                except Exception:  # noqa: BLE001 - 预取失败退回同步收集
                    precollected = None
            item_id = db.add_job_item(job_id, record.doi, record.source or "discovery")
            # V2.10：书目元数据独立于字节持久化，Stage-3 兜底导出/归档才有依据。
            _persist_work_metadata(db, record)
            stage2_future = stage2_inflight.pop(index, None)
            if stage2_future is not None:
                outcome = _finish_isolated_item(db=db, library_id=library_id,
                                                record=record, item_id=item_id,
                                                future=stage2_future)
            else:
                outcome = _execute_one(db=db, root=root, library_id=library_id, record=record,
                                       item_id=item_id, chain=chain,
                                       downloader=active_downloader,
                                       validator_backend=validator_backend,
                                       allow_network=allow_network, proxy_url=proxy_used,
                                       prefetched=entry_prefetch, precollected=precollected,
                                       skip_sources=_skip_for(record.doi))
            counts[outcome["status"]] += 1
            plan_entry = outcome.pop("plan", None)
            items.append(outcome)
            if plan_entry is not None:
                plans.append(plan_entry)
            _emit_progress(on_progress, index=index + 1, total=total, doi=record.doi or "",
                           stage=outcome.get("stage", ""), counts=counts,
                           detail=outcome.get("detail", ""))
    finally:
        if executor is not None:
            # 暂停/异常都不留悬挂线程：取消未开始的预取，已发出的自然超时收尾。
            executor.shutdown(wait=False, cancel_futures=True)
        if stage2_executor is not None:
            stage2_executor.shutdown(wait=False, cancel_futures=True)
        if downloader is None and active_downloader is not None:
            # 内部创建的 StreamDownloader 自带 Keep-Alive 连接池；不显式关闭会在
            # 解释器收尾时留下 ResourceWarning: unclosed socket（单测里直接污染输出）。
            # close() 只关空闲连接并停用回池，正在传输的连接不受影响。
            pool = getattr(active_downloader, "_keepalive", None)
            if pool is not None:
                try:
                    pool.close()
                except Exception:  # noqa: BLE001 - 收尾失败不得影响作业结果
                    pass

    final_stage = "PAUSED" if paused else "COMPLETED"
    db.update_job_state(job_id, "PAUSED" if paused else "DONE", stage=final_stage)
    _emit_progress(on_progress, index=len(items), total=total, doi="",
                   stage=final_stage, counts=counts)
    _log_job_summary(paths, job_id, library_id, counts, items)
    return PipelineResult(ok=True, mode=mode, stage=final_stage,
                          library_id=library_id, job_id=job_id, counts=counts,
                          items=items, pending_approval_plans=plans, warnings=warnings)


def _emit_progress(on_progress, *, index: int, total: int, doi: str, stage: str,
                   counts: dict, detail: str = "") -> None:
    """进度回调的安全包装：界面异常绝不回流到作业。"""
    if on_progress is None:
        return
    event = {"phase": "stage2", "index": index, "total": total, "doi": doi,
             "stage": stage, "counts": dict(counts or {}), "detail": detail}
    try:
        on_progress(event)
    except Exception:  # noqa: BLE001 - 回调失败不中断整批
        pass


def _failure_breakdown(items) -> dict:
    """按错误码统计失败条目（供日志一行看懂整批成败原因）。"""
    breakdown: dict = {}
    for item in items or ():
        code = str(item.get("error_code") or "").strip()
        if code:
            breakdown[code] = breakdown.get(code, 0) + 1
    return breakdown


def _log_job_summary(paths, job_id, library_id, counts, items) -> None:
    """把脱敏后的作业统计写进 ``<便携根>/logs/litman.log``。

    用户关掉窗口后最容易问的一句是"这批到底为什么成了 6 篇、败了 14 篇"，
    所以这里把错误码分组一起落盘。
    """
    breakdown = _failure_breakdown(items)
    detail = ("job=%s library=%s archived=%d existing=%d failed=%d"
              % (job_id, library_id,
                 counts.get("archived_new", 0),
                 counts.get("short_circuited_existing", 0)
                 + counts.get("short_circuited_copied", 0),
                 counts.get("failed", 0)))
    if breakdown:
        pairs = sorted(breakdown.items(), key=lambda kv: (-kv[1], kv[0]))
        detail += " breakdown=" + ",".join("%s:%d" % (code, n) for code, n in pairs)
    write_runtime_log(paths, "INFO", "pipeline_finished", detail)


def _execute_one(*, db, root: Path, library_id: str, record, item_id: int, chain,
                 downloader, validator_backend, allow_network: bool,
                 proxy_url: str | None, prefetched=None, precollected=None,
                 skip_sources=None) -> dict:
    """单条记录的完整判定链。返回的是"条目结果"，不是异常。"""
    doi = record.doi
    base = {"doi": doi, "title": record.title, "rel_path": None, "detail": ""}

    work = db.get_work_by_doi(doi)
    links = db.list_work_files(work_id=work["id"], library_id=library_id) if work else []

    if links:
        healthy, broken = _partition_existing(root, links)
        if healthy:
            db.update_item_stage(item_id, "SUCCESS_EXISTING", state="SUCCESS", verified=True)
            return {**base, "status": "short_circuited_existing", "stage": "SUCCESS_EXISTING",
                    "rel_path": healthy[0]["rel_path"], "verified": True,
                    "detail": "目标库已有完好文件（零网络请求）"}
        # 已有登记文件但损坏 / 哈希漂移 / tech_state != OK → 硬停审批。
        return _approval_path(db=db, root=root, library_id=library_id, record=record,
                              item_id=item_id, old_link=broken[0], chain=chain,
                              downloader=downloader, validator_backend=validator_backend,
                              allow_network=allow_network, base=base)

    donor = _pick_donor(db, doi, library_id)
    if donor is not None:
        target, _bib = resolve_work_target(record)
        try:
            copied = copy_verified_across_libraries(
                db, doi, donor["library_id"], library_id, target,
                job_item_id=item_id, validator_backend=validator_backend)
        except ArchiveError as exc:
            return _mark_review(db, item_id, base, exc.code, exc.detail)
        except Exception as exc:  # noqa: BLE001
            return _mark_failed(db, item_id, base, type(exc).__name__, str(exc))
        db.update_item_stage(item_id, "SUCCESS_COPIED", state="SUCCESS", verified=True)
        return {**base, "status": "short_circuited_copied", "stage": "SUCCESS_COPIED",
                "rel_path": copied["rel_path"], "verified": True,
                "detail": "从学科库 %s 跨库复制（源文件只读，零网络请求）"
                          % donor["library_id"]}

    if not allow_network:
        db.update_item_stage(item_id, "QUEUED_OFFLINE", state="PENDING")
        return {**base, "status": "queued_offline", "stage": "QUEUED_OFFLINE",
                "detail": "离线模式：未发起任何网络请求"}

    fetched = _fetch_and_validate(record=record, item_id=item_id, chain=chain,
                                  downloader=downloader, db=db,
                                  validator_backend=validator_backend,
                                  prefetched=prefetched, precollected=precollected,
                                  skip_sources=skip_sources)
    if not fetched["ok"]:
        if fetched["kind"] == "review":
            return _mark_review(db, item_id, base, fetched["code"], fetched["detail"])
        return _mark_failed(db, item_id, base, fetched["code"], fetched["detail"])

    target, bib = resolve_work_target(record, pdf_metadata=fetched["validation"].tech.metadata)
    try:
        archived = archive_verified(db, fetched["path"], fetched["validation"], target,
                                    library_id, job_item_id=item_id, bib=bib)
    except ArchiveError as exc:
        return _mark_review(db, item_id, base, exc.code, exc.detail or str(exc))
    except Exception as exc:  # noqa: BLE001
        return _mark_failed(db, item_id, base, type(exc).__name__, str(exc))
    return {**base, "status": "archived_new", "stage": "SUCCESS", "verified": True,
            "rel_path": archived["rel_path"], "detail": "下载 → 双重校验 → 安全新增归档"}


def _approval_path(*, db, root, library_id, record, item_id, old_link, chain, downloader,
                   validator_backend, allow_network, base) -> dict:
    """ADR-0003 / R6-40B / R7-48A：损坏文件的替换必须停在一次性审批。"""
    old_path = root / old_link["rel_path"]
    old_sha = sha256_of(old_path) if old_path.is_file() else None
    if old_sha is None:
        return _mark_failed(db, item_id, base, "E_EXISTING_MISSING",
                            "登记文件已不在磁盘上，无法建立替换计划")

    candidate_pdf = None
    candidate_sha = None
    detail = "目标库已有该 DOI 的登记文件但已损坏，等待一次性人工审批"
    if allow_network:
        fetched = _fetch_and_validate(record=record, item_id=item_id, chain=chain,
                                      downloader=downloader, db=db,
                                      validator_backend=validator_backend)
        if fetched["ok"]:
            candidate_pdf = fetched["path"]
            candidate_sha = sha256_of(candidate_pdf)
        else:
            detail += "；替换件未能取得（%s）" % fetched["code"]

    plan = None
    staged = None
    if candidate_pdf is not None:
        staged = _stage_approval_candidate(root, candidate_pdf)
        actions = [{
            "op_type": "REPLACE",
            "source_path": str(staged),
            "target_path": str(old_path),
            "expected_source_sha256": sha256_of(staged),
            "expected_target_sha256": old_sha,
            "work_doi": (record.doi or "").lower() or None,
        }]
        try:
            plan = planner_mod.build_plan(db, library_id, "replace", actions)
        except Exception as exc:  # noqa: BLE001 - 计划建不起来也只是"没有可执行计划"
            detail += "；审批计划生成失败（%s）" % type(exc).__name__
            plan = None

    db.update_item_stage(item_id, "NEED_APPROVAL", error_code="E_EXISTING_DAMAGED")
    entry = {
        "doi": record.doi,
        "library_id": library_id,
        "old_rel_path": old_link["rel_path"],
        "expected_target_sha256": old_sha,
        "candidate_pdf": str(staged) if staged is not None else None,
        "candidate_sha256": candidate_sha,
        "plan_sha256": plan["plan_sha256"] if plan else None,
        "summary": plan["summary"] if plan else None,
        "plan": plan,
        "reason": "E_EXISTING_DAMAGED",
        "detail": detail,
    }
    return {**base, "status": "need_approval", "stage": "NEED_APPROVAL",
            "rel_path": old_link["rel_path"], "detail": detail, "plan": entry}


def _stage_approval_candidate(root: Path, candidate_pdf) -> Path:
    """把已校验的替换件放进库内 `.staging/approvals`，供审批计划引用。

    只新增这一个候选文件，目标库里原有的任何文件都不动。
    """
    directory = root / APPROVAL_STAGING
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / (sha256_of(candidate_pdf) + ".pdf")
    if not destination.is_file():
        shutil.copyfile(candidate_pdf, destination)
    return destination


# 全部候选都失败时，保留"信息量最高"的那条码：不能因为最后一个是 404
# 就把前面真正的 FORBIDDEN / HTML_NOT_PDF 盖掉——那正是用户最需要看到的线索。
_FAILURE_INFORMATIVENESS = {
    # NEED_REVIEW 权重最高：某个镜像**已经下载到 PDF**并跑完双重校验，
    # 只是身份存疑——这个信息量远大于其它镜像的 403 / HTML 页，绝不能被覆盖成 FAILED。
    "NEED_REVIEW": 95, "FORBIDDEN": 90, "BLOCKED_PERMISSION": 88, "HTML_NOT_PDF": 85,
    "INVALID_PDF": 80, "RATE_LIMITED": 70,
    "TRANSPORT_ERROR": 68, "TIMEOUT": 66, "SERVICE_UNAVAILABLE": 60,
    "HTTP_401": 58, "HTTP_202": 56, "TEMP_BUDGET_EXCEEDED": 55,
    "E_DOWNLOAD": 50, "NO_OA_CANDIDATE": 30, "NO_CANDIDATE": 28, "NOT_FOUND": 20,
}


def _info_rank(code: str) -> int:
    return _FAILURE_INFORMATIVENESS.get(str(code or ""), 42)


def _pick_failure(current, candidate) -> dict:
    if current is None:
        return candidate
    return candidate if _info_rank(candidate.get("code")) > _info_rank(current.get("code")) \
        else current


def _collect_candidates(chain, doi: str, item_id, skip_sources=None) -> tuple:
    """返回 ``(candidates, error)``；有 ``collect_candidates`` 就聚合，否则回退 lookup。

    ``skip_sources`` 会传给链（V2.4）：批量预取已经覆盖的源不必再问一遍。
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
                candidates, _trail = collector(doi, **kwargs)
                return list(candidates or ()), None
            except TypeError:  # 只接受 doi / 不接受 skip_sources 的实现
                last_error = ("TypeError", None)
                continue
            except Exception as exc:  # noqa: BLE001
                return [], _lookup_error(exc)
        if last_error is not None:
            try:
                candidates, _trail = collector(doi)
                return list(candidates or ()), None
            except Exception as exc:  # noqa: BLE001
                return [], _lookup_error(exc)

    try:
        result = chain.lookup(doi, item_id=str(item_id))
    except Exception as exc:  # noqa: BLE001
        return [], _lookup_error(exc)
    if not getattr(result, "ok", False):
        return [], {"ok": False, "kind": "failed",
                    "code": getattr(result, "code", "NO_CANDIDATE"),
                    "detail": getattr(result, "detail", "") or "没有可用下载候选"}
    return list(getattr(result, "candidates", ()) or ()), None


def _lookup_error(exc) -> dict:
    return {"ok": False, "kind": "failed", "code": "E_SOURCE_LOOKUP",
            "detail": "%s: %s" % (type(exc).__name__, exc)}


def _landing_expansion_allowed(candidate, url: str, outcome) -> bool:
    """只对"200 的公开 HTML 落地页"展开，且**只展开一跳**、绝不碰出版商站点。"""
    if outcome.code != "HTML_NOT_PDF" or outcome.http_status != 200:
        return False
    if (getattr(candidate, "note", "") or "") == "landing_pdf":
        return False      # 展开产物不再展开：杜绝递归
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


def _call_download(downloader, *, max_attempts: int, **kwargs):
    """调用 ``downloader.download``，兼顾不接受 ``max_attempts`` 的测试替身。

    自定义替身（例如只实现 ``download(**kwargs)`` 的极简桩）收到未知关键字会抛
    ``TypeError``；此时按"不支持该参数"理解，退回不传参的旧调用方式。真实的
    其它 ``TypeError`` 仍然照原样抛出，不能被这层吞掉。
    """
    try:
        return downloader.download(max_attempts=max_attempts, **kwargs)
    except TypeError as exc:
        if "max_attempts" not in str(exc):
            raise
    return downloader.download(**kwargs)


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
        # 队列后面还有镜像时只给 1 次机会：genome.cshlp.org 这类死站要卡 30–50s
        # 才超时，盲目重试两次等于把一个死镜像的成本乘二。最后一根稻草
        # （以及 openalex_content 官方托管）仍保留 2 次，它们值得多等一轮。
        max_attempts = 1 if (source != "openalex_content" and index < len(pending)) else 2
        try:
            if isolated:
                outcome, attempts = download_fn(url=url, source=source,
                                                max_attempts=max_attempts)
                if attempt_sink is not None and attempts:
                    attempt_sink.extend(attempts)
            else:
                outcome = _call_download(downloader, max_attempts=max_attempts,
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
                state["worst"] = _pick_failure(state["worst"], {
                    "code": "PREVIEW_PDF_ONLY",
                    "detail": "Elsevier 只返回单页预览（缺机构 Insttoken）；"
                              "已下载候选：%s" % outcome.path})
                continue
            return {"ok": True, "path": outcome.path, "validation": validation}
        # 保留"已下到文件但身份存疑"的现场：方法名 + 临时文件路径，
        # 让人工核实时不必从头重下。
        state["worst"] = _pick_failure(state["worst"], {
            "code": validation.decision,
            "detail": "%s；已下载候选：%s" % (validation.identity.method, outcome.path)})
    return None


def _preview_only(validation) -> bool:
    """校验通过但只有 1 页？Elsevier 个人 Key 的"单页预览"就是这个形态。"""
    tech = getattr(validation, "tech", None)
    return int(getattr(tech, "page_count", 0) or 0) == 1


def _fetch_and_validate(*, record, item_id, chain, downloader, db, validator_backend,
                        prefetched=None, precollected=None, skip_sources=None) -> dict:
    """按候选顺序取第一个能下载且双重校验通过的 PDF。

    V2.4 的**快车道**：若批量预取给出 ``fast_candidates``（OpenAlex 官方托管
    全文），先只试它——命中就直接归档，其余源一个都不问（单篇 ~40s → ~1.5s）。
    快车道落空时才回退到 ``fallback_candidates`` + 其余源（``precollected`` 是
    滑窗预取已经取回的结果，省掉主线程的等待）。

    候选队列可被**一次**落地页展开追加（``citation_pdf_url`` 等），但总尝试数
    始终受 :data:`MAX_MIRRORS` 约束，且展开产物绝不会再被展开。
    """
    entry = prefetched if isinstance(prefetched, dict) else {}
    fast = list(entry.get("fast_candidates") or ())
    collected = None if precollected is None else list(precollected)
    if downloader is None or (chain is None and not fast and collected is None):
        return {"ok": False, "kind": "failed", "code": "E_NO_SOURCE_CHAIN",
                "detail": "未配置检索链或下载器"}

    target, _bib = resolve_work_target(record)
    state = _new_mirror_state()

    if fast:
        hit = _run_mirrors(fast, state=state, record=record, item_id=item_id,
                           downloader=downloader, db=db,
                           validator_backend=validator_backend, target=target)
        if hit is not None:
            return hit

    pending = list(entry.get("fallback_candidates") or ())
    fetch_error = None
    if collected is not None:
        pending.extend(collected)
    elif chain is not None:
        others, fetch_error = _collect_candidates(chain, record.doi, item_id,
                                                  skip_sources=skip_sources)
        pending.extend(others)
    if fetch_error is not None and not pending:
        return fetch_error

    # 候选的顺序信任来源：链侧已经 ``rank_candidates(normalize_candidate_urls(...))``，
    # 预取的 fallback 也一样。这里**不再二次归一化**——落地页候选（纯 HTML）正是
    # 归一化会丢弃的形态，而落地页轻提取还需要它。
    if not pending:
        if state["worst"]:
            last = state["worst"]
            kind = "review" if last["code"] in ("NEED_REVIEW",) else "failed"
            return {"ok": False, "kind": kind, **last}
        return {"ok": False, "kind": "failed", "code": "NO_OA_CANDIDATE",
                "detail": "所有检索源都没有给出可下载的开放获取候选"}

    hit = _run_mirrors(pending, state=state, record=record, item_id=item_id,
                       downloader=downloader, db=db,
                       validator_backend=validator_backend, target=target)
    if hit is not None:
        return hit
    last = state["worst"] or {"code": "NO_CANDIDATE", "detail": "没有可用下载候选"}
    kind = "review" if last["code"] in ("NEED_REVIEW",) else "failed"
    return {"ok": False, "kind": kind, **last}


def _fetch_and_validate_isolated(*, record, job_id: int, slot_id: int, chain,
                                 downloader, prefetched=None, precollected=None,
                                 skip_sources=None) -> dict:
    """**工作线程专用**：下载 + 只读校验，绝不触碰 ``db``。

    与 :func:`_fetch_and_validate` 的分工：候选收集、镜像预算、落地页单跳展开全部
    复用，但下载走 ``StreamDownloader.download_isolated``（零 DB 依赖），校验走
    ``validate_candidate(..., db=None)``（不读不写校验缓存）。脱敏遥测原样带回，
    由主线程统一写 ``source_attempts``——SQLite 连接严禁跨线程访问。
    """
    attempts: list[dict] = []
    entry = prefetched if isinstance(prefetched, dict) else {}
    fast = list(entry.get("fast_candidates") or ())
    collected = None if precollected is None else list(precollected)
    if downloader is None or (chain is None and not fast and collected is None):
        return {"ok": False, "kind": "failed", "code": "E_NO_SOURCE_CHAIN",
                "detail": "未配置检索链或下载器", "attempts": attempts}

    target, _bib = resolve_work_target(record)
    state = _new_mirror_state()

    def _download(**kwargs):
        return downloader.download_isolated(job_id=job_id, item_id=slot_id,
                                            doi=record.doi, **kwargs)

    def _mirrors(queue):
        return _run_mirrors(queue, state=state, record=record, item_id=slot_id,
                            downloader=downloader, db=None, validator_backend=None,
                            target=target, library_id="", download_fn=_download,
                            attempt_sink=attempts)

    if fast:
        hit = _mirrors(fast)
        if hit is not None:
            return {**hit, "attempts": attempts}

    pending = list(entry.get("fallback_candidates") or ())
    fetch_error = None
    if collected is not None:
        pending.extend(collected)
    elif chain is not None:
        # V2.8.1：必须把 ``skip_sources`` 透传下去。V2.8.0 这里写死 None，导致
        # 批量预取已经覆盖过的 ``openalex_content`` / ``openalex`` 在每条非快车道
        # DOI 上又被问了一遍，匀速浪费往返（也把"命中即短路"的遥测语义冲淡）。
        others, fetch_error = _collect_candidates(
            chain, record.doi, slot_id, skip_sources=skip_sources)
        pending.extend(others)
    if fetch_error is not None and not pending:
        return {**fetch_error, "attempts": attempts}
    if not pending:
        if state["worst"]:
            last = state["worst"]
            return {"ok": False, "kind": "review" if last["code"] == "NEED_REVIEW" else "failed",
                    **last, "attempts": attempts}
        return {"ok": False, "kind": "failed", "code": "NO_OA_CANDIDATE",
                "detail": "所有检索源都没有给出可下载的开放获取候选",
                "attempts": attempts}

    hit = _mirrors(pending)
    if hit is not None:
        return {**hit, "attempts": attempts}
    last = state["worst"] or {"code": "NO_CANDIDATE", "detail": "没有可用下载候选"}
    return {"ok": False, "kind": "review" if last["code"] == "NEED_REVIEW" else "failed",
            **last, "attempts": attempts}


def _finish_isolated_item(*, db, library_id: str, record, item_id: int, future) -> dict:
    """主线程收尾：重放遥测 → 归档 / 标记失败。所有 DB 写入都发生在这里。"""
    base = {"doi": record.doi, "title": record.title, "rel_path": None, "detail": ""}
    try:
        fetched = future.result()
    except TempBudgetExceeded:
        raise
    except Exception as exc:  # noqa: BLE001 - 工作线程异常按失败条目处理
        return _mark_failed(db, item_id, base, type(exc).__name__, str(exc))

    for attempt in fetched.get("attempts") or ():
        try:
            db.record_source_attempt(item_id, attempt.get("source", ""),
                                     attempt.get("url", ""), attempt.get("http_status"),
                                     attempt.get("code", ""))
        except Exception:  # noqa: BLE001 - 遥测不得中断作业
            pass

    if not fetched.get("ok"):
        if fetched.get("kind") == "review":
            return _mark_review(db, item_id, base, fetched.get("code"), fetched.get("detail"))
        return _mark_failed(db, item_id, base, fetched.get("code"), fetched.get("detail"))

    target, bib = resolve_work_target(record, pdf_metadata=fetched["validation"].tech.metadata)
    try:
        archived = archive_verified(db, fetched["path"], fetched["validation"], target,
                                    library_id, job_item_id=item_id, bib=bib)
    except ArchiveError as exc:
        return _mark_review(db, item_id, base, exc.code, exc.detail or str(exc))
    except Exception as exc:  # noqa: BLE001
        return _mark_failed(db, item_id, base, type(exc).__name__, str(exc))
    return {**base, "status": "archived_new", "stage": "SUCCESS", "verified": True,
            "rel_path": archived["rel_path"], "detail": "下载 → 双重校验 → 安全新增归档"}


def _record_failure(db, item_id, source, url, code) -> None:
    """把下载器之外的失败也写进 source_attempts（URL 先脱敏）。"""
    try:
        db.record_source_attempt(item_id, source, sanitize_url(url), None, code)
    except Exception:  # noqa: BLE001 - 遥测不得中断作业
        pass


def _job_of(item_id: int) -> int:
    """下载器只把 job_id 用于临时槽命名；这里给一个稳定值即可，不参与判定。"""
    return 0


def _library_of(db, item_id: int) -> str:
    row = db._conn.execute(
        "SELECT j.library_id FROM job_items i JOIN jobs j ON j.id = i.job_id WHERE i.id = ?",
        (item_id,)).fetchone()
    return row["library_id"] if row else ""


def _partition_existing(root: Path, links) -> tuple:
    healthy, broken = [], []
    for link in links:
        path = root / link["rel_path"]
        if not path.is_file():
            broken.append({**link, "reason": "E_FILE_MISSING"})
            continue
        if link.get("tech_state") not in HEALTHY_TECH_STATES:
            broken.append({**link, "reason": "E_TECH_STATE_%s" % link.get("tech_state")})
            continue
        recorded = (link.get("sha256") or "").lower()
        if recorded and sha256_of(path) != recorded:
            broken.append({**link, "reason": "E_HASH_DRIFT"})
            continue
        healthy.append(link)
    return healthy, broken


def _pick_donor(db, doi: str, library_id: str):
    for row in db.find_verified_work_in_other_libraries(doi, library_id):
        donor_library = db.get_library(row["library_id"])
        if donor_library is None:
            continue
        path = Path(donor_library["root_path"]) / row["rel_path"]
        if not path.is_file() or row.get("tech_state") not in HEALTHY_TECH_STATES:
            continue
        recorded = (row.get("sha256") or "").lower()
        if recorded and sha256_of(path) != recorded:
            continue
        return row
    return None


def _default_source_chain(config: PortableConfig, proxy_url: str | None,
                          paths=None) -> SourceChain:
    """默认装配：委托给来源注册中心（V2.3-T1）。

    ``scihub`` 仍然只是占位且默认禁用——偏好顺序不等于授权。各内置源是否参与由
    ``config.disabled_sources`` 决定；``unpaywall`` / ``core`` / ``bhl`` 没有配邮箱
    或 Key 时自身就是 ``enabled=False``，不会产生请求。自定义源仅在被显式启用后
    才会加载（见 :mod:`litman.acquisition.source_registry`）。
    """
    from ..acquisition.source_registry import build_source_chain

    if paths is None:
        # 没有便携根时仍要能装配内置源（自定义源目录无从谈起）。
        return build_source_chain(None, config, proxy_url=proxy_url)
    return build_source_chain(paths, config, proxy_url=proxy_url)


def _mark_review(db, item_id, base, code, detail) -> dict:
    db.update_item_stage(item_id, "NEED_REVIEW", error_code=(code or "")[:64] or None)
    return {**base, "status": "review", "stage": "NEED_REVIEW",
            "error_code": code, "detail": detail or code}


def _mark_failed(db, item_id, base, code, detail) -> dict:
    db.update_item_stage(item_id, "FAILED", state="FAILED", error_code=(code or "")[:64] or None)
    return {**base, "status": "failed", "stage": "FAILED",
            "error_code": code, "detail": detail or code}


# --------------------------------------------------------------------------- #
# 总入口
# --------------------------------------------------------------------------- #
def run_pipeline(input_path, *, library_id: str, db, paths=None, config: PortableConfig | None = None,
                 mode: str | None = None, use_grobid: bool = True, use_llm: bool = False,
                 offline: bool = False, batch_output=None, execute_stage2: bool = False,
                 source_chain=None, downloader=None, validator_backend=None,
                 api_client=None, allow_network: bool | None = None,
                 proxy_url: str | None = None,
                 should_stop=None, on_progress=None) -> PipelineResult:
    """两段式 / 无人值守的统一入口（ADR-0003）。

    * ``two-stage``：发现后停在 ``AWAITING_CONFIRMATION``（不下载、不写目标库），
      或直接执行已确认批次（``input`` 是 ``lm.bib_batch.v1`` / ``execute_stage2``）。
    * ``unattended``：发现 → 只取 confirmed → 立即执行阶段二；破坏性动作仍硬停。
    """
    if paths is None:
        db_root = getattr(db, "root", None)
        if db_root is None:
            raise ValueError("E_PATHS_REQUIRED: 需要显式传入 PortablePaths")
        paths = init_portable_root(db_root)
    config = config or PortableConfig()
    effective_mode = normalize_workflow_mode(mode or config.workflow_mode)
    if effective_mode not in MODES:
        raise ValueError("E_PIPELINE_MODE: %s" % effective_mode)
    if allow_network is None:
        allow_network = not offline

    kind = classify_input(input_path)
    discovery = None
    batch_path = None

    if kind == "bib_batch" or execute_stage2:
        records = load_bib_batch(input_path)
        if batch_output:
            batch_path = str(save_bib_batch(records, batch_output))
    else:
        discovery = run_discovery(input_path, paths=paths, config=config,
                                  use_grobid=use_grobid, use_llm=use_llm,
                                  offline=offline, proxy_url=proxy_url,
                                  api_client=api_client)
        records = discovery.records
        if batch_output:
            batch_path = str(save_bib_batch(records, batch_output))
        if effective_mode == "two-stage":
            return PipelineResult(
                ok=True, mode=effective_mode, stage="AWAITING_CONFIRMATION",
                library_id=library_id, discovery=discovery, batch_path=batch_path,
                counts={"discovered": len(records),
                        "confirmed": len(discovery.confirmed),
                        "review": len(discovery.review),
                        "not_found": len(discovery.not_found),
                        "archived_new": 0, "queued_offline": 0},
                warnings=list(discovery.warnings))
        records = discovery.confirmed

    result = execute_bib_records(db, paths, config, library_id, records,
                                 source_chain=source_chain, downloader=downloader,
                                 validator_backend=validator_backend,
                                 allow_network=allow_network, mode=effective_mode,
                                 proxy_url=proxy_url, should_stop=should_stop,
                                 on_progress=on_progress)
    result.discovery = discovery
    result.batch_path = batch_path
    if discovery is not None:
        result.warnings = list(discovery.warnings) + list(result.warnings)
    return result
