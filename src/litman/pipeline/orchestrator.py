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
import inspect
import os
import shutil
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..acquisition.cn_oa import (
    CN_SOURCE_NAMES,
    cn_sources_available,
    collect_cn_candidates,
)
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
from ..discovery import cn_parser, doi_pdf_source, doi_storage
from ..discovery.cn_sources import enrich_cn_record
from ..discovery.bib_record import (
    BibRecord,
    EXTERNAL_ID_PRIORITY,
    compute_work_key,
    extract_first_author_family,
    load_bib_batch,
    map_dofe_kind,
    normalize_doi,
    normalize_external_ids,
    save_bib_batch,
    session_to_bib_records,
)
from ..discovery.doi_service import Settings
from ..discovery.doi_session import Session
from ..portable import (
    LAST_RESORT_SOURCES,
    PortableConfig,
    PortableError,
    init_portable_root,
    normalize_workflow_mode,
)
from ..runtime_log import write_runtime_log
from ..validation import validate_candidate
from ..validation.pdf_tech import sha256_of
from .metadata import resolve_work_target

#: ``text`` = 自由引文；``bib_export`` = 平台导出的题录文件（RefWorks / RIS /
#: EndNote / NoteExpress）。后者由 ``discovery.cn_parser`` 解析，不走 DOFE。
INPUT_KINDS = ("pdf", "bib_batch", "doi_list", "text", "bib_export")
MODES = ("two-stage", "unattended")

# --------------------------------------------------------------------------- #
# 批量发现（V3.5 Wave 23）
# --------------------------------------------------------------------------- #
#: 一次批量发现最多接受的文件数（V4.0 Wave 33A：50 → 2000）。
#: 这条上限现在只防"把整个盘拖进来"这种失控输入，不再充当"人眼看着累"的
#: 提示线——真正的可承担上限交给了持久化会话：每份文件解析完就落盘，前端用
#: ``GET /api/discover/sessions/{id}/rows`` 服务端分页翻，不需要一次看完。
MAX_BATCH_FILES = 2000

#: 后台任务最终返回值里内联多少行。超过这个数，``records`` 只带前 N 条并挂
#: ``records_truncated`` / ``total_records``；全量行走会话分页接口取回。
#: 这是"结果不进内存又不出 413"的分界线：1600 条记录约 2 MiB JSON，一次塞进
#: 任务 result 再经 SSE 推给前端，内存与带宽都要翻好几倍。
INLINE_RECORDS_LIMIT = 500

#: 批量目录扫描认的扩展名——与 ``DISCOVER_SUFFIXES`` 保持一致，同一份判定。
#: Wave 35A 补 ``.ris`` / ``.enw``：中文题录导出的两个标准后缀。
BATCH_SUFFIXES = (".pdf", ".txt", ".json", ".ris", ".enw")

#: 每条待核实条目随结果带走的候选上限（Wave 24 的裁决白名单）。
MAX_ROW_CANDIDATES = 5

# 多源聚合后最多依次尝试的镜像数。V2.2 起提到 10：单个站点（例如被 Cloudflare
# 拦成 403 的 Europe PMC）不该挤占后面合法机构库的尝试名额。
MAX_MIRRORS = 10

#: L2 最后备选（Sci-Hub 镜像）的独立子预算：与 L1 的 ``MAX_MIRRORS`` 互不侵占，
#: 也刻意给得小——L2 只是最后备选，不是第二个主通道。
L2_MAX_MIRRORS = 3

#: OpenAlex 批量预取的滑窗大小：每次最多预取 100 条 DOI（最多 2 次 API 请求），
#: 避免 1000+ 条的大批量在发出第一条进度前同步串行打完全部批次。
OPENALEX_PREFETCH_WINDOW = 100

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
    #: 用户在中途按了「中止」。已完成的条目仍然有效，所以这不是错误状态：
    #: 记录原样带出，只多一个"这不是完整结果"的标记。
    cancelled: bool = False
    #: ``collect_candidates=True`` 时才有值，下标与 ``session_to_bib_records``
    #: 一一对应（被 skip 的条目本来就不进 records，这里同样跳过）。
    candidates_list: list = field(default_factory=list)
    script_notes: list = field(default_factory=list)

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
            "cancelled": bool(self.cancelled),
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
    #: ``PAUSED`` 的原因（Wave 38A）：目前只有 ``E_TEMP_BUDGET``——临时空间不足
    #: 是可恢复的暂停，不是失败。空串表示这次不是被预算拦下来的。
    pause_reason: str = ""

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
            "pause_reason": self.pause_reason,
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
    """按内容而不是扩展名判断输入类型——用户手里常常是 .txt 包着 DOI 列表。

    Wave 35A 多了一档 ``bib_export``：RefWorks / RIS / EndNote / NoteExpress
    四种题录导出。它们**必须靠内容认**——知网导出的文件叫 ``.txt``，EndNote
    导出的叫 ``.enw``，而万方的 RIS 有时干脆没有后缀。认错的代价是把一份结构
    化题录当自由引文丢给 DOFE，换来一堆"待核实"，所以顺序是：先认题录，再认
    DOI 列表，剩下的才是自由引文。
    """
    target = Path(path)
    suffix = target.suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix == ".json":
        return "bib_batch"
    text = read_text(target)
    if cn_parser.detect_bib_format(text):
        return "bib_export"
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and all(doi_of_line(line) for line in lines):
        return "doi_list"
    return "text"


def batch_too_many_message(count: int, limit: int = MAX_BATCH_FILES) -> str:
    """超限时的中文提示：两个数字都在，且给出下一步怎么做。

    旧文案 ``"%d > %d"`` 只在开发日志里读得懂；用户看到的是一个裸不等式，既
    不知道上限是多少、也不知道该改什么。``E_BATCH_TOO_MANY`` 这个码不变——
    前端按码分支，按句读。
    """
    return "一次最多解析 %d 个文件（当前 %d 个），请分批或按子目录导入" % (
        int(limit), int(count))


def collect_batch_files(folder: Path | str, *, recursive: bool = False,
                        max_files: int = MAX_BATCH_FILES) -> list[Path]:
    """一个文件夹 → 批量发现真正会去读的那串文件（有序、有上限）。

    排序用相对路径（POSIX 分隔符、小写折叠），所以同一棵树在 Windows 与
    Linux 上给出同一个顺序，任务进度条不会因为盘符大小写而抖动。

    拒绝是明确的：空目录给 ``E_BATCH_EMPTY``，超限给 ``E_BATCH_TOO_MANY``，
    路径不存在给 ``E_BATCH_PATH``——前端据此说人话，而不是静默跑一个 0 条结果。
    """
    base = Path(folder).expanduser()
    try:
        base = base.resolve()
    except (OSError, ValueError):
        raise PortableError("E_BATCH_PATH", str(folder)) from None
    if not base.is_dir():
        raise PortableError("E_BATCH_PATH", str(folder))
    wanted = tuple(suffix.casefold() for suffix in BATCH_SUFFIXES)
    walker = base.rglob("*") if recursive else base.iterdir()
    found = [path for path in walker
             if path.is_file() and path.suffix.casefold() in wanted]
    found.sort(key=lambda path: path.relative_to(base).as_posix().casefold())
    if not found:
        raise PortableError("E_BATCH_EMPTY", str(base))
    limit = max(1, int(max_files))
    if len(found) > limit:
        raise PortableError("E_BATCH_TOO_MANY",
                            batch_too_many_message(len(found), limit))
    return found


# --------------------------------------------------------------------------- #
# 暂停 / 中止检查点（Wave 23）
# --------------------------------------------------------------------------- #
def _wait_turn(wait_if_paused, cancel_event) -> bool:
    """过一道检查点：暂停时阻塞，被中止时返回 ``False``。

    顺序是刻意的——先等（可能要等很久），再问取消。反过来的话，一个在暂停
    期间被中止的作业要等到下次恢复才会发现这件事。
    """
    if wait_if_paused is not None and not wait_if_paused():
        return False
    return not (cancel_event is not None and cancel_event.is_set())


def _notify(on_progress, payload: dict) -> None:
    """进度回调只允许"锦上添花"：它抛异常绝不能毁掉已经完成的检索结果。"""
    if on_progress is None:
        return
    try:
        on_progress(payload)
    except Exception:  # noqa: BLE001 - 见上
        pass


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
    # 编著书（edited volume）在 Crossref 里 often **没有** ``author``，编者落在
    # ``editor``。只读 ``author`` 会让整本书的 ``first_author_family`` 变成 None，
    # 下游 identity 的 author_hit 直接为假 → 508 页的完整书籍被误判成
    # INSUFFICIENT_EVIDENCE 拦在 NEED_REVIEW（Job #4 的真实误杀）。
    # 这仍然只取权威注册表里的字段，不编造任何东西（ADR-0002）。
    author_source = "author"
    if not authors:
        authors = [dict(editor) for editor in (message.get("editor") or [])
                   if isinstance(editor, dict)]
        author_source = "editor" if authors else ""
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
        "author_source": author_source,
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


#: Wave 24 之后，进程内 LLM 裁决不再存在。这个常量与 :func:`_llm_retired`
#: 一起保证旧调用方仍能拿到结构稳定的 ``llm_summary``，而不会被静默误导成
#: "已经裁决过了"。
_LLM_RETIRED_NOTE = ("进程内 LLM 裁决已退役：请在「发现与导入」用侧栏 Agent 裁决"
                     "（reference-adjudication 技能）")


def _llm_retired() -> dict:
    """旧字段的诚实答复：请求没有发生，也没有任何东西被裁决。"""
    return {"requested": False, "applied": False, "retired": True,
            "reason": _LLM_RETIRED_NOTE}


def run_discovery(input_path, *, paths, config: PortableConfig | None = None,
                  use_grobid: bool = True, use_llm: bool = False,
                  offline: bool = False, proxy_url: str | None = None,
                  api_client=None, settings: Settings | None = None,
                  grobid_base: str | None = None,
                  on_progress=None, cancel_event=None, wait_if_paused=None,
                  collect_candidates: bool = False, cn_clients=None) -> DiscoveryResult:
    """把一份输入变成 `BibRecord` 列表；两段式与无人值守共用这一段。

    Wave 23 起这里也负责"能不能停下来"：``wait_if_paused`` 阻塞式检查点 +
    ``cancel_event``。中止不是失败——已完成的条目照样带出，只把
    ``cancelled`` 标成真，调用方据此显示"这是部分结果"。

    ``cn_clients``（Wave 36A）是可注入的中文 L1 检索客户端清单：默认按需构造
    NCPSSD / PubScholar，测试可以塞假客户端从而 100% 离线。
    """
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

    if kind == "bib_export":
        # 平台导出的题录文件：字段边界由平台保证，解析完即为可信记录。
        # 解析不出来时**不抛异常**——一份 2000 行的导出里偶尔有一块残片，
        # 记一条 warning 比让整批失败有用得多。
        records = cn_parser.parse_bib_export_text(read_text(input_path),
                                                  source=Path(input_path).name)
        if not records:
            warnings.append("%s：识别为题录导出但没有解析出任何条目"
                            % Path(input_path).name)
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
    # 解析一份 PDF 可能要几十秒（GROBID），所以暂停/中止必须在动手之前就过一次。
    if not _wait_turn(wait_if_paused, cancel_event):
        return _discovery_result(kind, source_path, [], pdf_tiers={}, grobid_used=False,
                                 llm_summary=_llm_retired(),
                                 warnings=warnings, cancelled=True)

    session = Session()
    mixed_plan = None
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
        plan, notes = cn_parser.split_bilingual_citations(text)
        warnings.extend(_mixed_warnings(notes))
        if any(segment == "cn" for segment, _payload in plan):
            # 有中文引文：中英分流，中文那条不再进 DOFE（它读不懂），英文块原样
            # 走既有链路。纯英文文本的 plan 里只有 ("en", 全文) 一块，会走
            # 下面的老路径，逐字节不变。
            mixed_plan = plan
        else:
            session.replace(_refs_from_text(text, settings))

    if mixed_plan is not None:
        records, candidates_list, script_notes, cancelled = _resolve_mixed(
            mixed_plan, settings=settings,
            client_factory=lambda: _make_client(settings, proxy_url or config.proxy_url),
            offline=offline, collect_candidates=collect_candidates,
            on_progress=on_progress, cancel_event=cancel_event,
            wait_if_paused=wait_if_paused, warnings=warnings,
            proxy_url=proxy_url or config.proxy_url, cn_clients=cn_clients)
        return _discovery_result(kind, source_path, records, pdf_tiers=pdf_tiers,
                                 grobid_used=grobid_used, llm_summary=_llm_retired(),
                                 warnings=warnings, cancelled=cancelled,
                                 candidates_list=candidates_list if collect_candidates else [],
                                 script_notes=script_notes if collect_candidates else [])

    if offline:
        records = session_to_bib_records(session)
        return _discovery_result(kind, source_path, records, pdf_tiers=pdf_tiers,
                                 grobid_used=grobid_used,
                                 llm_summary=_llm_retired(),
                                 warnings=warnings)

    client = api_client or _make_client(settings, proxy_url or config.proxy_url)
    if hasattr(client, "source_flags"):
        client.source_flags = {"europepmc": settings.use_europepmc,
                               "openalex": settings.use_openalex,
                               "semantic_scholar": getattr(settings, "use_semantic_scholar", True)}
    try:
        cancelled = _search_session(session, client, settings,
                                    on_progress=on_progress, cancel_event=cancel_event,
                                    wait_if_paused=wait_if_paused)
    except Exception:
        # 检索阶段炸了就是整体失败：先把缓存尽力落盘，再把异常原样抛出——
        # 悄悄吞掉会让上游以为拿到的是"部分结果"而不是"出错了"。
        saver = getattr(client, "save", None)
        if callable(saver):
            try:
                saver()
            except Exception:  # noqa: BLE001 - 缓存落盘失败不影响异常本身
                pass
        raise
    else:
        saver = getattr(client, "save", None)
        if callable(saver):
            try:
                saver()
            except Exception:  # noqa: BLE001 - 缓存落盘失败不影响已得结果
                warnings.append("检索缓存保存失败（不影响本次结果）")

    # Wave 24：进程内 LLM 裁决整条退役。待核实条目改由侧栏 Agent 按
    # ``reference-adjudication`` 技能裁决，脚本只写请求、校验结果。
    llm_summary = _llm_retired()
    if use_llm:
        warnings.append(_LLM_RETIRED_NOTE)

    records = session_to_bib_records(session)
    candidates_list: list = []
    script_notes: list = []
    if collect_candidates:
        candidates_list, script_notes = _session_candidate_lists(session, records)
    return _discovery_result(kind, source_path, records, pdf_tiers=pdf_tiers,
                             grobid_used=grobid_used, llm_summary=llm_summary,
                             warnings=warnings, cancelled=cancelled,
                             candidates_list=candidates_list, script_notes=script_notes)


def _mixed_warnings(notes) -> list:
    """把 cn_parser 的"跳过了第 N 行"提示变成批次 warnings 的一部分。"""
    return [str(note) for note in (notes or ()) if str(note or "").strip()]


def _resolve_mixed(plan, *, settings, client_factory, offline, collect_candidates,
                   on_progress, cancel_event, wait_if_paused, warnings,
                   proxy_url: str | None = None, cn_clients=None) -> tuple:
    """中英混合引文：中文逐条解析，连续的英文块仍交给 DOFE 检索。

    为什么按"块"而不是"整篇一次性检索"：DOFE 只认英文语法，把中文行一起喂进去
    会得到一堆与题无关的候选；而把整篇英文拆成多块则是为了**保持原序**——用户
    粘贴的次序就是他要的结果次序，任何重排都会让"第 3 条去哪了"变成悬案。

    代价说明：一份中英交替的文件会发起多轮检索，DOFE 的进度计数每块重新开始。
    这在真实语料里很少见（中文引文通常集中在一段），换来的确定性值得。

    返回 ``(records, candidates_list, script_notes, cancelled)``，四条列表严格等长。
    """
    records: list = []
    candidates_list: list = []
    script_notes: list = []
    cancelled = False
    client = None
    for segment, payload in plan or ():
        if segment == "cn":
            # Wave 36A：中文自由引文先是 ``review``，这里用 L1 合法中文源（NCPSSD /
            # PubScholar）补全；只有"题名 ≥0.90 + 完整中文首作者 + 年份一致"三条
            # 同时成立才升格 ``confirmed``，且只补空位（ADR-0002）。离线时零请求。
            enriched, cn_candidates, cn_note = enrich_cn_record(
                payload, clients=cn_clients, offline=offline, proxy_url=proxy_url)
            records.append(enriched)
            candidates_list.append(cn_candidates)
            script_notes.append(cn_note)
            continue
        session = Session()
        session.replace(_refs_from_text(payload, settings))
        if not offline:
            if client is None:
                client = client_factory()
                if hasattr(client, "source_flags"):
                    client.source_flags = {
                        "europepmc": settings.use_europepmc,
                        "openalex": settings.use_openalex,
                        "semantic_scholar": getattr(settings, "use_semantic_scholar", True)}
            if not _wait_turn(wait_if_paused, cancel_event):
                cancelled = True
                break
            cancelled = _search_session(session, client, settings, on_progress=on_progress,
                                        cancel_event=cancel_event,
                                        wait_if_paused=wait_if_paused)
        segment_records = session_to_bib_records(session)
        records.extend(segment_records)
        if collect_candidates and not offline:
            seg_candidates, seg_notes = _session_candidate_lists(session, segment_records)
            candidates_list.extend(seg_candidates)
            script_notes.extend(seg_notes)
        else:
            candidates_list.extend([[] for _ in segment_records])
            script_notes.extend(["" for _ in segment_records])
        if cancelled:
            warnings.append("中英混合引文在英文块检索时被中止，已完成的条目仍然有效")
            break
    return records, candidates_list, script_notes, cancelled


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


def _search_session(session: Session, client, settings: Settings, *,
                    on_progress=None, cancel_event=None,
                    wait_if_paused=None) -> bool:
    """逐条检索。``workers > 1`` 且 ``delay == 0`` 时并发，结果仍严格按原序落库。

    V2.5：阶段一从串行改为并发（8 学科实测：44 条 PDF 引文的检索占了绝大部分
    等待时间）。两条安全边界：

    * ``delay > 0`` 或只有一条时走原串行路径——限流语义优先于速度；
    * 工作线程**只**调 ``dofe.resolve``（HTTP + 纯计算），``session.apply`` 全部
      回到主线程按 ``session.start()`` 的原始顺序执行，因此结果 100% 确定、
      且不会出现 Session 的并发写。

    V3.5-W23：并发改成"有界在途窗口"（最多 ``workers`` 个请求在飞），补位之前
    过一次暂停/中止检查点。这样暂停之后不会再发出任何新请求，而已经发出的
    请求会照常返回并计入结果——暂停不该丢掉在途成果。返回 ``True`` 表示被中止。
    """
    items = session.start()
    workers = max(1, min(8, int(getattr(settings, "workers", 4) or 4)))
    delay = float(getattr(settings, "delay", 0.0) or 0.0)
    if cancel_event is not None and hasattr(client, "cancel"):
        # DOFE 的 ApiClient 自己认这个事件：在途请求会立刻放弃，中止不必等超时。
        client.cancel = cancel_event

    total = len(items)
    cancelled = False
    if total > 1 and workers > 1 and delay <= 0:
        resolved, cancelled = _resolve_concurrent(
            items, client, settings, workers=workers, on_progress=on_progress,
            cancel_event=cancel_event, wait_if_paused=wait_if_paused)
        # 按原始下标落库：完成顺序不影响结果，重跑一次逐字段一致。
        for index in sorted(resolved):
            reference_id, revision, job_id, _ref = items[index]
            result, candidates = resolved[index]
            session.apply(reference_id, revision, job_id, result, candidates)
    else:
        for index, (reference_id, revision, job_id, ref) in enumerate(items):
            if not _wait_turn(wait_if_paused, cancel_event):
                cancelled = True
                break
            result, candidates = _resolve_one(ref, client, settings)
            session.apply(reference_id, revision, job_id, result, candidates)
            _emit_resolve_progress(on_progress, index + 1, total, ref)
    session.finish()
    return cancelled


def _resolve_concurrent(items: list, client, settings: Settings, *, workers: int,
                        on_progress, cancel_event, wait_if_paused) -> tuple[dict, bool]:
    """有界在途窗口的并发检索（调度与 ``doi_v7_service.search_pending`` 同源）。

    返回 ``({原始下标: (result, candidates)}, cancelled)``。用下标而不是追加列表
    收集结果，正是为了让调用方能按原序 apply。
    """
    results: dict[int, tuple] = {}
    pending: dict = {}
    scheduled = 0
    completed = 0
    cancelled = not _wait_turn(wait_if_paused, cancel_event)
    pool = ThreadPoolExecutor(max_workers=workers)

    def submit() -> bool:
        nonlocal scheduled
        if scheduled >= len(items):
            return False
        index = scheduled
        scheduled += 1
        pending[pool.submit(_resolve_one, items[index][3], client, settings)] = index
        return True

    try:
        while not cancelled and len(pending) < workers and submit():
            pass
        while pending and not cancelled:
            done, _ = wait(pending, timeout=0.15, return_when=FIRST_COMPLETED)
            for future in done:
                index = pending.pop(future)
                results[index] = _settled(future)
                completed += 1
                _emit_resolve_progress(on_progress, completed, len(items), items[index][3])
            # 检查点只挡"新"工作：在途请求照常回来，回来就计入结果。
            if not _wait_turn(wait_if_paused, cancel_event):
                cancelled = True
                break
            while len(pending) < workers and submit():
                pass
    finally:
        for future in pending:
            future.cancel()
        pool.shutdown(wait=True)
    return results, cancelled


def _settled(future) -> tuple:
    """一个 future 的 ``(result, candidates)``；线程内异常折算成同形状的失败结果。"""
    try:
        return future.result()
    except Exception as exc:  # noqa: BLE001 - 线程内异常也绝不能中断整批
        return (_failed_result("%s: %s" % (type(exc).__name__, exc)), [])


def _failed_result(detail: str):
    return dofe.Result("", "查询失败", "", None, "", "", "", detail, "")


def _emit_resolve_progress(on_progress, done: int, total: int, ref) -> None:
    """``resolve`` 阶段的单条进度：计数 + 当前条目的题名（没有就取引文前 80 字）。"""
    title = str(getattr(ref, "title", "") or "").strip()
    raw = str(getattr(ref, "raw", "") or "")
    _notify(on_progress, {"phase": "resolve", "done": done, "total": total,
                          "current_item": title or raw[:80]})


def _discovery_result(kind, source_path, records, *, pdf_tiers, grobid_used, llm_summary,
                      warnings, cancelled: bool = False, candidates_list=None,
                      script_notes=None) -> DiscoveryResult:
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
                           warnings=list(warnings), cancelled=bool(cancelled),
                           candidates_list=list(candidates_list or []),
                           script_notes=list(script_notes or []))


# --------------------------------------------------------------------------- #
# 批量发现：候选白名单、合并去重、多文件跑批（V3.5 Wave 23）
# --------------------------------------------------------------------------- #
#: 候选里值得越过线程/接口边界的字段。DOFE 的候选 dict 还带着 type_ok、
#: corporate_authors 之类内部判定，全量搬过去只会让载荷膨胀、让下游误以为
#: 那些结论有跨会话效力——裁决要的是"候选是什么"，不是"当时怎么算的"。
_CANDIDATE_TEXT_FIELDS = ("doi", "title", "venue", "journal", "volume", "page",
                          "pages", "kind", "source", "url", "first_author_family")
_CANDIDATE_NUMBER_FIELDS = ("score", "title_score")
_CANDIDATE_FLAG_FIELDS = ("author_ok", "confirmed", "type_ok", "verified")

_STATUS_RANK = {"confirmed": 3, "review": 2, "not_found": 1}
_TIER_RANK = {"DIRECT": 4, "A": 3, "B": 2, "C": 1}
#: 合并同一 DOI 时可以从"较弱的副本"里补的空位（ADR-0002：只补空，不覆盖）。
_FILL_FIELDS = ("title", "authors", "first_author_family", "year", "journal",
                "volume", "pages", "issue", "institution", "degree", "doc_type",
                "source_url", "language", "external_ids")


def _sanitize_candidate(candidate) -> dict:
    """一条候选 → 只含已知字段、JSON 安全的浅字典（去掉内部判定）。"""
    if not isinstance(candidate, dict):
        return {}
    clean: dict = {}
    for key in _CANDIDATE_TEXT_FIELDS:
        value = candidate.get(key)
        if isinstance(value, str) and value.strip():
            clean[key] = value.strip()[:400]
    authors = _author_names(candidate.get("authors") or candidate.get("author") or ())
    if authors:
        clean["authors"] = authors[:50]
    for key in _CANDIDATE_NUMBER_FIELDS:
        value = candidate.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            clean[key] = value
    for key in _CANDIDATE_FLAG_FIELDS:
        value = candidate.get(key)
        if isinstance(value, bool):
            clean[key] = value
    return clean


def _candidate_whitelist(entry, limit: int = MAX_ROW_CANDIDATES) -> list:
    """一个条目的前 ``limit`` 条候选（DOFE 已按分数排序，这里只做去重与截断）。"""
    out: list = []
    seen: set = set()
    for candidate in getattr(entry, "candidates", None) or []:
        clean = _sanitize_candidate(candidate)
        if not clean:
            continue
        doi = normalize_doi(clean.get("doi"))
        if doi:
            if doi in seen:
                continue
            seen.add(doi)
            clean["doi"] = doi
        elif not clean.get("title"):
            continue
        out.append(clean)
        if len(out) >= limit:
            break
    return out


def _session_candidate_lists(session, records) -> tuple[list, list]:
    """按 ``session_to_bib_records`` 的顺序取出候选白名单与脚本备注。

    对齐靠的是"同一份 entries（跳过 skip）"，不是 DOI 索引：两条引文可能指向
    同一个 DOI，只有下标能保证 Wave 24 拿到的是**这一行**的候选。
    """
    entries = [entry for entry in getattr(session, "entries", None) or []
               if not getattr(entry, "skip", False)]
    candidates_list: list = []
    script_notes: list = []
    for entry, record in zip(entries, records):
        if getattr(record, "confirmation_status", "") == "review":
            candidates_list.append(_candidate_whitelist(entry))
        else:
            candidates_list.append([])
        script_notes.append(str(getattr(entry, "decision_note", "") or ""))
    return candidates_list, script_notes


def _coerce_record(raw) -> BibRecord:
    """``BibRecord`` / dict → ``BibRecord``；枚举字段坏了就夹回合法值再试一次。

    一张合并表不该因为某一行的 ``tier`` 是 ``"B?"`` 就整体消失。
    """
    if isinstance(raw, BibRecord):
        return raw
    if not isinstance(raw, dict):
        raise TypeError("记录必须是 BibRecord 或 dict")
    try:
        return BibRecord.from_dict(raw)
    except ValueError:
        patched = dict(raw)
        if str(patched.get("confirmation_status")) not in ("confirmed", "review", "not_found"):
            patched["confirmation_status"] = "review"
        if str(patched.get("kind")) not in ("ARTICLE", "BOOK", "CHAPTER"):
            patched["kind"] = "ARTICLE"
        if str(patched.get("tier")) not in ("A", "B", "C", "DIRECT"):
            patched["tier"] = "C"
        if str(patched.get("decided_by")) not in ("auto", "human", "llm", "direct_doi", ""):
            patched["decided_by"] = ""
        return BibRecord.from_dict(patched)


def _is_blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return not value
    return False


def _absorb(entry: dict, incoming: dict) -> None:
    """把一条同键记录并进已有那条：状态更高者为准，空字段从另一份补。

    ``(confirmation_status, tier)`` 字典序比较是刻意的：一份"已确认但只到 C
    档"的记录仍然比"待核实 A 档"更可信——档位说的是怎么确认的，不是确没确认。
    """
    current = entry["record"]
    incoming_rank = (_STATUS_RANK.get(str(incoming.get("confirmation_status")), 0),
                     _TIER_RANK.get(str(incoming.get("tier")), 0))
    current_rank = (_STATUS_RANK.get(str(current.get("confirmation_status")), 0),
                    _TIER_RANK.get(str(current.get("tier")), 0))
    base, filler = (incoming, current) if incoming_rank > current_rank else (current, incoming)
    merged = dict(base)
    for key in _FILL_FIELDS:
        if _is_blank(merged.get(key)) and not _is_blank(filler.get(key)):
            merged[key] = filler[key]
    entry["record"] = merged


def _merge_key(payload: dict, source: str, index: int, merged: dict) -> tuple:
    """一条记录在合并表里的身份：DOI → 平台标识 → 只在跨文件同文时才合并。"""
    doi = normalize_doi(payload.get("doi"))
    if doi:
        return ("doi", doi)
    # Wave 35A：没有 DOI 但有平台标识（``cnki:…``）时按平台标识跨文件合并——
    # 同一份知网题录被两个文件各导一次，是同一篇文献，不是两条。
    ids = dict(normalize_external_ids(payload.get("external_ids")))
    for name in EXTERNAL_ID_PRIORITY:
        value = ids.get(name)
        if not value:
            continue
        key = ("ext", name, value)
        existing = merged.get(key)
        if existing is None or source not in existing["sources"]:
            return key
        break
    title = str(payload.get("title") or "").strip()
    raw = str(payload.get("raw_citation") or "").strip()
    if title and raw:
        key = ("text", title.casefold(), raw.casefold())
        existing = merged.get(key)
        # 同一份文件里两条一模一样的无 DOI 引文是两条独立条目，不该被折叠。
        if existing is None or source not in existing["sources"]:
            return key
    return ("row", source, index)


def merge_discovery_records(file_batches: list[dict]) -> tuple[list[dict], list[str]]:
    """多文件发现结果 → 一张去重合并表（Wave 23）。

    合并规则只有三条，都是为了"同一篇文献被两份 PDF 各引一次"这个真实场景：

    1. 有 DOI 就按规范化 DOI 合并（大小写折叠）；
    2. 没 DOI 的条目保持独立，只有 ``(title, raw_citation)`` 完全相同且来自
       不同文件时才折叠——那是同一份文献清单被重复提交，不是两篇同题文章；
    3. 合并时状态更高（``confirmed > review > not_found``）与档位更高
       （``DIRECT > A > B > C``）的那一份说了算，空字段从另一份补齐。

    每条输出既是 ``BibRecord.to_dict()`` 的完整形状（``BibRecord.from_dict``
    必定能读回），又带 ``row_id`` / ``sources`` / ``source_count`` /
    ``candidates`` / ``script_note`` 五个交付字段。
    """
    merged: dict[tuple, dict] = {}
    order: list[tuple] = []
    warnings: list[str] = []
    for batch in file_batches or []:
        batch = batch or {}
        source = str(batch.get("source_name") or "").strip()
        records = list(batch.get("records") or [])
        candidates_list = list(batch.get("candidates_list") or [])
        script_notes = list(batch.get("script_notes") or [])
        for index, raw in enumerate(records):
            try:
                payload = _coerce_record(raw).to_dict()
            except (TypeError, ValueError) as exc:
                warnings.append("%s: 第 %d 条无法归一化（%s）"
                                % (source or "?", index + 1, exc))
                continue
            key = _merge_key(payload, source, index, merged)
            entry = merged.get(key)
            if entry is None:
                entry = {"record": payload, "sources": [], "candidates": [],
                         "script_note": ""}
                merged[key] = entry
                order.append(key)
            else:
                _absorb(entry, payload)
            if source and source not in entry["sources"]:
                entry["sources"].append(source)
            if not entry["candidates"] and payload.get("confirmation_status") == "review":
                fresh = candidates_list[index] if index < len(candidates_list) else []
                entry["candidates"] = [clean for clean in
                                       (_sanitize_candidate(item) for item in (fresh or []))
                                       if clean][:MAX_ROW_CANDIDATES]
            note = script_notes[index] if index < len(script_notes) else ""
            if not entry["script_note"] and str(note or "").strip():
                entry["script_note"] = str(note).strip()

    rows: list[dict] = []
    for position, key in enumerate(order, start=1):
        entry = merged[key]
        try:
            payload = BibRecord.from_dict(entry["record"]).to_dict()
        except (TypeError, ValueError):  # pragma: no cover - _coerce_record 已兜过
            continue
        payload["row_id"] = "r%04d" % position
        payload["sources"] = list(entry["sources"])
        payload["source_count"] = len(payload["sources"])
        payload["candidates"] = (list(entry["candidates"])
                                  if payload.get("confirmation_status") == "review" else [])
        payload["script_note"] = entry["script_note"]
        rows.append(payload)
    return rows, warnings


def _file_metas(entries, file_entries_meta) -> list[dict]:
    """每个输入文件 → ``{"file_index", "name"}``。

    续跑时要沿用**原来的**文件序号：序号决定 ``row:<file_index>:<idx>`` 这类
    合并键，重排一次就等于把无 DOI 条目的身份换了一遍。``file_entries_meta``
    就是为这件事存在的，缺省时按 1..N 顺序编号。
    """
    metas: list[dict] = []
    for position, (path, display_name) in enumerate(entries):
        name = str(display_name or getattr(path, "name", "") or path)
        meta = {"file_index": position + 1, "name": name}
        given = None
        if file_entries_meta is not None and position < len(file_entries_meta):
            given = file_entries_meta[position]
        if isinstance(given, dict):
            if given.get("file_index") is not None:
                meta["file_index"] = int(given["file_index"])
            alias = given.get("display_name") or given.get("name")
            if alias:
                meta["name"] = str(alias)
        metas.append(meta)
    return metas


def _persistent_tail(session_store, session_id: str, payload: dict, *,
                     cancelled: bool, warnings, grobid_used: bool) -> dict:
    """有会话时收尾：定状态、并以**库里的行**替换内存里那份合并表。

    为什么以库为准：续跑只跑了一部分文件，内存里的 ``merge_discovery_records``
    会把 ``row_id`` 从 ``r0001`` 重新编号，而库里那批行号是上一次分配的。以库
    为准，前端选中的 ``r0003`` 续跑后还是同一篇文献。
    """
    try:
        summary = session_store.finalize_session(
            session_id, status="cancelled" if cancelled else "completed",
            warnings=warnings, grobid_used=grobid_used)
        payload["records"] = session_store.all_rows(session_id)
        payload["counts"] = dict(summary.get("counts") or payload.get("counts") or {})
        payload["tier_counts"] = dict(summary.get("tier_counts")
                                      or payload.get("tier_counts") or {})
        payload["sources"] = list(summary.get("sources") or payload.get("sources") or [])
        payload["source_name"] = str(summary.get("source_name")
                                     or payload.get("source_name") or "")
        payload["warnings"] = list(summary.get("warnings") or [])
        payload["session_id"] = session_id
        payload["session_status"] = summary.get("status")
        payload["pending_files"] = int(summary.get("pending_files") or 0)
        payload["resumable"] = bool(summary.get("resumable"))
    except Exception as exc:  # noqa: BLE001 - 收尾坏了也不能丢掉已解析的结果
        payload.setdefault("warnings", []).append("会话收尾失败：%s" % exc)
        payload["session_id"] = session_id
        payload["pending_files"] = 0
        payload["resumable"] = False
    payload["total_records"] = len(payload.get("records") or [])
    return payload


def run_discovery_batch(inputs: list[tuple[Path, str]], *, paths,
                        config: PortableConfig | None = None, use_grobid: bool = True,
                        offline: bool = False, proxy_url: str | None = None,
                        on_progress=None, cancel_event=None, wait_if_paused=None,
                        discover_fn=None, session_store=None, session_id: str | None = None,
                        file_entries_meta: list | None = None) -> dict:
    """逐个文件跑发现，再把结果合并成一张表（Wave 23 / V4.0 Wave 33A）。

    四条纪律：

    * **顺序执行**。并发解析 2000 份 PDF 只会把 GROBID 打爆，也不会让人更早看到
      第一份结果；进度条本来就是一条一条往前走的。
    * **永不传 ``use_llm=True``**。进程内裁决已退役（Wave 24），这一位只是
      为了保持旧调用方签名不变；批量场景一律交给侧栏 Agent 裁决。
    * **单文件失败不终止整批**：记进 ``failed_files`` 与 warnings，接着跑下一个。
    * **有会话就逐文件落盘**（Wave 33A）：每完成/失败一个文件立刻写进
      ``DiscoverySessionStore``。这样"跑到第 1700 份崩了"不再是零，前 1699 份
      的结果已经在库里等着续跑。

    ``on_progress`` 收到的是双层进度：``done``/``total`` 是当前文件的引文条数，
    ``meta`` 里带文件序号、文件名、文件阶段与该文件内的细化计数（有会话时还有
    ``session_id``）。

    传了 ``session_store`` + ``session_id`` 时返回值**以库为准**：``records`` 是
    会话里的全部行（含续跑前那批），并额外带 ``session_id`` / ``pending_files``
    / ``resumable`` / ``session_status`` / ``total_records``。不传时行为与 Wave 23
    逐字一致。
    """
    config = config or PortableConfig()
    run_one = discover_fn or run_discovery
    entries = list(inputs or [])
    file_total = len(entries)
    metas = _file_metas(entries, file_entries_meta)
    persistent = session_store is not None and bool(session_id)
    warnings: list[str] = []
    failed_files: list[dict] = []
    batches: list[dict] = []
    completed_files = 0
    grobid_used = False
    cancelled = False
    tallies = {"confirmed": 0, "review": 0, "not_found": 0}

    def file_progress(payload: dict, *, index: int, name: str, phase: str) -> None:
        record = dict(payload or {})
        meta = dict(record.get("meta") or {})
        meta.update({
            "file_index": index,
            "file_total": file_total,
            "file_name": name,
            "file_phase": phase,
            "ref_done": int(record.get("done") or 0),
            "ref_total": int(record.get("total") or 0),
            "confirmed": tallies["confirmed"],
            "review": tallies["review"],
            "not_found": tallies["not_found"],
        })
        if persistent:
            # 进度里带上会话号：前端拿着它就能立刻开分页查询，不必等任务结束。
            meta["session_id"] = session_id
        record["meta"] = meta
        _notify(on_progress, record)

    for position, (path, display_name) in enumerate(entries):
        meta = metas[position]
        index = int(meta["file_index"])
        name = str(meta["name"] or display_name or Path(path).name)
        if not _wait_turn(wait_if_paused, cancel_event):
            cancelled = True
            break
        file_progress({"phase": "extract", "done": 0, "total": 0, "current_item": name},
                      index=index, name=name, phase="extract")
        try:
            result = run_one(
                path, paths=paths, config=config, use_grobid=use_grobid,
                use_llm=False, offline=offline, proxy_url=proxy_url,
                on_progress=lambda payload, _i=index, _n=name: file_progress(
                    payload, index=_i, name=_n, phase="resolve"),
                cancel_event=cancel_event, wait_if_paused=wait_if_paused,
                collect_candidates=True)
        except Exception as exc:  # noqa: BLE001 - 一份坏文件不该毁掉整批
            detail = "%s: %s" % (type(exc).__name__, exc)
            failed_files.append({"name": name, "error": detail})
            warnings.append("%s: %s" % (name, exc))
            if persistent:
                try:
                    session_store.record_file_error(
                        session_id, index, display_name=name, error_detail=detail,
                        warning_text="%s: %s" % (name, exc))
                except Exception as store_exc:  # noqa: BLE001 - 落盘失败不该终止整批
                    warnings.append("会话落盘失败（%s）：%s" % (name, store_exc))
            file_progress({"phase": "error", "done": 0, "total": 0, "current_item": name},
                          index=index, name=name, phase="done")
            continue

        records = list(getattr(result, "records", []) or [])
        candidates_list = list(getattr(result, "candidates_list", []) or [])
        script_notes = list(getattr(result, "script_notes", []) or [])
        batches.append({
            "source_name": name,
            "records": records,
            "candidates_list": candidates_list,
            "script_notes": script_notes,
        })
        completed_files += 1
        file_grobid = bool(getattr(result, "grobid_used", False))
        grobid_used = grobid_used or file_grobid
        for record in records:
            status = str(getattr(record, "confirmation_status", "review"))
            tallies[status] = tallies.get(status, 0) + 1
        file_warnings = [str(item) for item in (getattr(result, "warnings", []) or [])]
        warnings.extend(file_warnings)
        if persistent:
            try:
                session_store.record_file_result(
                    session_id, index, display_name=name, records=records,
                    candidates_list=candidates_list, script_notes=script_notes,
                    grobid_used=file_grobid, warnings=file_warnings)
            except Exception as store_exc:  # noqa: BLE001 - 见上
                warnings.append("会话落盘失败（%s）：%s" % (name, store_exc))
        file_progress({"phase": "done", "done": len(records), "total": len(records),
                       "current_item": name}, index=index, name=name, phase="done")
        if getattr(result, "cancelled", False):
            cancelled = True
            break

    rows, merge_warnings = merge_discovery_records(batches)
    warnings.extend(merge_warnings)
    sources: list[str] = []
    for row in rows:
        for source in row.get("sources") or []:
            if source not in sources:
                sources.append(source)
    if not sources:
        sources = [str(name or Path(path).name) for path, name in (inputs or [])]

    counts = {"total": len(rows), "confirmed": 0, "review": 0, "not_found": 0}
    tier_counts = {name: 0 for name in ("A", "B", "C", "DIRECT")}
    for row in rows:
        status = str(row.get("confirmation_status") or "review")
        counts[status] = counts.get(status, 0) + 1
        tier = str(row.get("tier") or "C")
        tier_counts[tier] = tier_counts.get(tier, 0) + 1

    payload = {
        "ok": True,
        "input_kind": "batch",
        "source_name": sources[0] if len(sources) == 1 else "",
        "records": rows,
        "counts": counts,
        "tier_counts": tier_counts,
        "grobid_used": grobid_used,
        "llm_summary": {"requested": False, "applied": False,
                        "reason": "batch：不做 LLM 裁决（由后续 Agent 统一裁决）"},
        "warnings": warnings,
        "sources": sources,
        "file_count": file_total,
        "completed_files": completed_files,
        "failed_files": failed_files,
        "cancelled": cancelled,
    }
    if persistent:
        payload = _persistent_tail(session_store, session_id, payload,
                                   cancelled=cancelled, warnings=warnings,
                                   grobid_used=grobid_used)
    return payload


# --------------------------------------------------------------------------- #
# 阶段二：短路 → 下载 → 校验 → 归档
# --------------------------------------------------------------------------- #
def _enabled_adapter(chain, name: str):
    for adapter in getattr(chain, "order", ()) or ():
        if getattr(adapter, "name", "") == name and getattr(adapter, "enabled", False):
            return adapter
    return None


def _record_key(record) -> str:
    """``job_items.doi_key`` 该写什么：有 DOI 就是 DOI，没有就是命名空间键。

    单独抽一个函数是因为这条规矩要在四处保持一致（入队、短路、去重、元数据
    补录）。``record.item_key`` 是唯一实现，这里只是把"记录可能是 dict"这件事
    挡在外面——``BibRecord`` 是常态，但 ``execute_bib_records`` 也接受鸭子类型。
    """
    item_key = getattr(record, "item_key", None)
    if isinstance(item_key, str) and item_key.strip():
        return item_key.strip()
    doi = str(getattr(record, "doi", None) or "").strip()
    if doi:
        return doi.casefold()
    return str(getattr(record, "work_key", "") or "").strip()


def _work_of_key(db, record, key: str):
    """按记录的身份去库里找已有著作：有 DOI 走老查询，无 DOI 走通用键查询。"""
    doi = str(getattr(record, "doi", None) or "").strip()
    if doi:
        return db.get_work_by_doi(doi)
    lookup = getattr(db, "get_work_by_key", None)
    return lookup(key) if callable(lookup) else None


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


def _prefetch_openalex_batch(chain, dois, *, explicit: bool, should_stop=None,
                             on_chunk=None) -> tuple:
    """批量预取 OpenAlex（一次请求问 ≤50 条），返回 ``(cache, skip_sources)``。

    只在 ``openalex_content`` 真的启用（即配了 Key）时值得做；条数少于 2 且不是
    显式要求时直接跳过——单条的往返成本本来就不高。任何异常都安静退化成"没有
    预取"，由单条回退链兜底。``should_stop`` / ``on_chunk`` 透传给批量内核：
    前者让大批量可被用户暂停立刻打断，后者按批回报进度。
    """
    adapter = _enabled_adapter(chain, "openalex_content")
    if adapter is None or not dois:
        return {}, None
    if len(dois) < 2 and not explicit:
        return {}, None
    include_locations = _enabled_adapter(chain, "openalex") is not None
    try:
        from ..acquisition.builtin_sources.openalex_content import batch_prefetch_openalex

        try:
            cache = batch_prefetch_openalex(
                dois, getattr(adapter, "transport", None),
                api_key=getattr(adapter, "api_key", None),
                base_url=getattr(adapter, "base_url", None) or "https://api.openalex.org",
                include_locations=include_locations,
                should_stop=should_stop, on_chunk=on_chunk)
        except TypeError as exc:
            if "should_stop" not in str(exc) and "on_chunk" not in str(exc):
                raise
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
    key = _record_key(record)
    if not record.is_confirmed or not key:
        return False
    work = _work_of_key(db, record, key)
    links = db.list_work_files(work_id=work["id"], library_id=library_id) if work else []
    if links:
        return False
    if not record.doi:
        # 无 DOI 的中文条目（Wave 36A 起由 NCPSSD / PubScholar 供全文）**不进并发
        # 窗口**：它们的检索是"题名 + 作者 + 年份"的关键词查询，公益平台不该被
        # 3 个并发线程同时压着打；而且它们本来就没有可预取的 DOI，留在主线程
        # 串行执行既礼貌又不拖慢任何英文条目。主线程仍会正常走查源 → 下载 → 校验。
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
    key = _record_key(record)
    if not doi and not key:
        return None
    try:
        target, bib = resolve_work_target(record)
        if not target.title and not target.first_author_family:
            return None
        external_ids = (record.db_external_ids()
                        if callable(getattr(record, "db_external_ids", None)) else None)
        return db.upsert_work(doi=target.doi, kind=target.kind, title=target.title,
                              first_author_family=target.first_author_family,
                              isbn=target.isbn, edition=target.edition,
                              year=target.year, bib=bib,
                              external_ids=external_ids or None,
                              abstract=(bib or {}).get("abstract") or None,
                              language=(bib or {}).get("language") or None,
                              # 无 DOI 的著作只能靠指纹被下一次导入认出来。
                              fingerprint=key if key.startswith("fp:") else None)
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
    各触发一次，事件字段固定为 ``phase/index/total/doi/stage/counts/detail``；
    每条跑完的那一次额外带一个**可选**的 ``item``（Wave 38A）——界面据此增量追加
    明细，工作线程万一抛错，已经跑出来的条目也不会变成"无条目"。
    回调抛异常会被吞掉——**界面出错绝不允许中断作业**。

    ``TempBudgetExceeded``（``temp/`` 放不下）不再是异常出口：它被就地收束成
    ``stage="PAUSED"`` + ``pause_reason="E_TEMP_BUDGET"``，游标停在触发的那一条，
    ``jobs`` 表落 ``PAUSED``（旧行为会残留 ``RUNNING``），已处理的条目与统计全保留。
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
    if allow_network:
        temp_holder = (workspace if workspace is not None
                       else getattr(active_downloader, "workspace", None))
        reclaim = getattr(temp_holder, "reclaim_stale_active", None)
        if callable(reclaim):
            try:
                # 回收上次进程中断遗留的僵尸 active=True 槽位（跨 job 或超龄）。
                reclaim(active_job_id=job_id)
            except Exception:  # noqa: BLE001 - 回收失败不得阻断新作业
                pass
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
    prefetch_offset = 0
    prefetch_stop_requested = False
    prefetch_progress_index = 0
    pending = list(records)
    total = len(pending)

    def _emit_prefetch_progress(done, win_total) -> None:
        _emit_progress(on_progress, index=prefetch_progress_index, total=total, doi="",
                       stage="PREFETCH", counts=counts,
                       detail="正在预取 OpenAlex 元数据（%d/%d）…" % (done, win_total))

    def _prefetch_next_window() -> None:
        nonlocal skip_sources, prefetch_offset, prefetch_stop_requested
        if prefetch_offset >= len(pending_dois):
            return
        window = pending_dois[prefetch_offset:prefetch_offset + OPENALEX_PREFETCH_WINDOW]
        prefetch_offset += len(window)
        if not window:
            return
        stop_hit = {"value": False}

        def _stop_probe():
            if should_stop is None:
                return False
            hit = bool(should_stop())
            if hit:
                stop_hit["value"] = True
            return hit

        probe = _stop_probe if should_stop is not None else None
        try:
            chunk_cache, chunk_skip = _prefetch_openalex_batch(
                chain, window, explicit=explicit_prefetch,
                should_stop=probe, on_chunk=_emit_prefetch_progress)
        except TypeError as exc:
            if "should_stop" not in str(exc) and "on_chunk" not in str(exc):
                raise
            chunk_cache, chunk_skip = _prefetch_openalex_batch(
                chain, window, explicit=explicit_prefetch)
        if chunk_cache:
            prefetched.update(chunk_cache)
        if chunk_skip:
            merged_skip = set(chunk_skip)
            skip_sources = (merged_skip if skip_sources is None
                            else set(skip_sources) | merged_skip)
        if stop_hit["value"]:
            prefetch_stop_requested = True

    if allow_parallel:
        pending_dois = _network_needed_dois(db, records, library_id)
        if pending_dois:
            _prefetch_next_window()

    concurrency = max(1, min(8, int(getattr(config, "prefetch_concurrency", 4) or 4)))
    executor = None
    inflight: dict = {}
    window_queue = collections.deque()
    # ---- V2.8：Stage-2 有界 3 并发下载/校验 -------------------------------
    # 只在纯生产路径启用：注入自定义 downloader / validator_backend 的都是测试
    # 替身或特殊调用方，必须继续走既有同步路径（逐字节兼容）。
    # V4.3 Wave 39A：Stage-2 的执行线程数 = ``download_concurrency``（1..6，默认 3）。
    # 默认值刻意等于旧硬编码的 3 —— 升级后线程数与提交窗口逐字节不变；用户把它
    # 调大只是"允许更多不同域名同时在飞"，同域名仍由下载器里的 per-host 锁严格
    # 串行（礼貌间隔因此不需要重算）。
    stage2_workers = max(1, min(6, int(getattr(config, "download_concurrency", 3) or 3)))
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
        return (skip_sources
                if (skip_sources and str(doi or "").casefold() in prefetched) else None)

    def _pump_window() -> None:
        while executor is not None and len(inflight) < concurrency and window_queue:
            nxt = window_queue.popleft()
            key = nxt.casefold()
            if key in inflight:
                continue
            inflight[key] = executor.submit(_window_fetch, chain, nxt, _skip_for(nxt))

    seen = set()
    paused = False
    pause_reason = ""

    if stage2_executor is not None:
        # 主线程预判：已登记（含损坏待审批）/ 有跨库 donor / 未确认 / 重复 DOI
        # 的条目一律不下载，仍由主线程按旧逻辑短路处理。
        _seen_pre: set = set()
        for _idx, _rec in enumerate(pending):
            _key = _record_key(_rec).casefold()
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
            if prefetch_stop_requested or (should_stop is not None and should_stop()):
                paused = True
                counts["remaining"] = len(pending) - index
                break
            if (allow_parallel and not prefetch_stop_requested
                    and prefetch_offset < len(pending_dois)
                    and str(record.doi or "").casefold()
                    == str(pending_dois[prefetch_offset] or "").casefold()):
                prefetch_progress_index = index
                _prefetch_next_window()
                if prefetch_stop_requested:
                    paused = True
                    counts["remaining"] = len(pending) - index
                    break
            _pump_window()
            _submit_stage2()
            _emit_progress(on_progress, index=index + 1, total=total, doi=record.doi or "",
                           stage="RUNNING", counts=counts)
            record_key = _record_key(record)
            if not record.is_confirmed or not record_key:
                status = "not_found" if record.confirmation_status == "not_found" else "review"
                counts[status] += 1
                counts["total"] += 1
                entry = {"doi": record.doi or "", "work_key": record_key or None,
                         "title": record.title,
                         "status": status, "stage": status.upper(),
                         "detail": "未确认条目：不进入下载链"}
                items.append(entry)
                _emit_progress(on_progress, index=index + 1, total=total, doi=record.doi or "",
                               stage=entry["stage"], counts=counts, detail=entry["detail"],
                               item=entry)
                continue
            if record_key.casefold() in seen:
                continue
            seen.add(record_key.casefold())
            counts["confirmed"] += 1
            counts["total"] += 1
            folded = (record.doi or "").casefold()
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
            # job_items.doi_key 是 NOT NULL：无 DOI 条目写它的命名空间键。
            item_id = db.add_job_item(job_id, record_key, record.source or "discovery")
            # V2.10：书目元数据独立于字节持久化，Stage-3 兜底导出/归档才有依据。
            _persist_work_metadata(db, record)
            stage2_future = stage2_inflight.pop(index, None)
            try:
                if stage2_future is not None:
                    outcome = _finish_isolated_item(db=db, library_id=library_id,
                                                    record=record, item_id=item_id,
                                                    future=stage2_future,
                                                    downloader=active_downloader)
                else:
                    outcome = _execute_one(db=db, root=root, library_id=library_id, record=record,
                                           item_id=item_id, chain=chain,
                                           downloader=active_downloader,
                                           validator_backend=validator_backend,
                                           allow_network=allow_network, proxy_url=proxy_used,
                                           prefetched=entry_prefetch, precollected=precollected,
                                           skip_sources=_skip_for(record.doi))
            except TempBudgetExceeded as exc:
                # Wave 38A：``temp/`` 放不下**不是**数据损坏，也不该是一条 ERROR。
                # 旧行为让它一路抛穿整个函数，``finally`` 只关线程池，``jobs`` 表里
                # 这条作业永远停在 RUNNING，界面上"无条目"。现在收束成 PAUSED：
                # 游标停在"这一条"，已处理的条目与统计全部保留，界面能续跑。
                paused = True
                pause_reason = "E_TEMP_BUDGET"
                counts["remaining"] = total - index
                budget_note = (
                    "临时空间配额不足，批次已暂停（%s）。已处理 %d 条全部保留，"
                    "释放 temp/ 空间后可从这一条继续。"
                    % (getattr(exc, "detail", "") or str(exc), index))
                _emit_progress(on_progress, index=index, total=total,
                               doi=record.doi or "", stage="PAUSED", counts=counts,
                               detail=budget_note)
                break
            counts[outcome["status"]] += 1
            plan_entry = outcome.pop("plan", None)
            items.append(outcome)
            if plan_entry is not None:
                plans.append(plan_entry)
            _emit_progress(on_progress, index=index + 1, total=total, doi=record.doi or "",
                           stage=outcome.get("stage", ""), counts=counts,
                           detail=outcome.get("detail", ""), item=outcome)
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
    # ``recovery_point`` 记一个稳定码而不是整句中文：库里的这个字段是给"下次从哪
    # 接着跑"和诊断面板用的，翻译层在界面上。
    db.update_job_state(job_id, "PAUSED" if paused else "DONE", stage=final_stage,
                        recovery_point=pause_reason or None)
    _emit_progress(on_progress, index=len(items), total=total, doi="",
                   stage=final_stage, counts=counts,
                   detail=pause_reason and "已暂停：%s" % pause_reason or "")
    _log_job_summary(paths, job_id, library_id, counts, items)
    return PipelineResult(ok=True, mode=mode, stage=final_stage,
                          library_id=library_id, job_id=job_id, counts=counts,
                          items=items, pending_approval_plans=plans, warnings=warnings,
                          pause_reason=pause_reason)


def _emit_progress(on_progress, *, index: int, total: int, doi: str, stage: str,
                   counts: dict, detail: str = "", item: dict | None = None) -> None:
    """进度回调的安全包装：界面异常绝不回流到作业。

    ``item`` 是"这一条刚刚跑完"的条目字典（Wave 38A）：界面拿它做增量追加，
    这样工作线程万一抛错转 ERROR，已经跑出来的明细也还在，而不是整页变"无条目"。
    """
    if on_progress is None:
        return
    event = {"phase": "stage2", "index": index, "total": total, "doi": doi,
             "stage": stage, "counts": dict(counts or {}), "detail": detail}
    if isinstance(item, dict):
        event["item"] = dict(item)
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
    key = _record_key(record)
    base = {"doi": doi, "work_key": key or None, "title": record.title,
            "doc_type": getattr(record, "doc_type", "") or "",
            "rel_path": None, "detail": ""}

    work = _work_of_key(db, record, key)
    links = db.list_work_files(work_id=work["id"], library_id=library_id) if work else []

    if links:
        healthy, broken = _partition_existing(root, links)
        if healthy:
            db.update_item_stage(item_id, "SUCCESS_EXISTING", state="SUCCESS", verified=True)
            return {**base, "status": "short_circuited_existing", "stage": "SUCCESS_EXISTING",
                    "rel_path": healthy[0]["rel_path"], "verified": True,
                    "detail": "目标库已有完好文件（零网络请求）"}
        if not doi:
            # 无 DOI 条目没有"重新下载"这条路可走，损坏的登记文件只能交给人。
            return _mark_review(db, item_id, base, "E_EXISTING_BROKEN",
                                "已有登记文件损坏/哈希漂移；无 DOI 条目需人工替换")
        # 已有登记文件但损坏 / 哈希漂移 / tech_state != OK → 硬停审批。
        return _approval_path(db=db, root=root, library_id=library_id, record=record,
                              item_id=item_id, old_link=broken[0], chain=chain,
                              downloader=downloader, validator_backend=validator_backend,
                              allow_network=allow_network, base=base)

    if not doi:
        # 无 DOI 的中文条目（Wave 36A）：只要链上有**已启用的中文 L1 源**
        # （NCPSSD / PubScholar），就走正常的"查源 → 下载 → 双重校验 → 归档"
        # 流程——它们的检索入口不是 DOI，而是题名 + 作者 + 年份。
        if not allow_network:
            db.update_item_stage(item_id, "QUEUED_OFFLINE", state="PENDING")
            return {**base, "status": "queued_offline", "stage": "QUEUED_OFFLINE",
                    "detail": "离线模式：未发起任何网络请求"}
        if not cn_sources_available(chain):
            # 链上没有中文源（旧调用方、只跑英文源的桩链）：与 Wave 35A 完全一致，
            # 干净地记成"无可用源"，书目留在未完成清单里交给 Stage-3。
            return _mark_failed(db, item_id, base, "E_NO_DOI_SOURCE",
                                "无 DOI：链上没有可用的中文 OA 源，已列入未完成清单")
        # 有中文源：继续往下走。donor 只能按 DOI 找，这里没有 DOI 可找。
        donor = None
    else:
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
    # 归档成功即清掉 temp/ 顶层的原始 .part 与 .meta.json（archive_verified 是复制
    # 入库，临时文件已无用），避免每篇都残留一份把配额顶满。
    _settle_downloaded(downloader, fetched["path"], keep=False)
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


def _settle_downloaded(downloader, path, *, keep: bool) -> str:
    """校验没过的那份临时文件的归宿：待核实 → 隔离区，其余 → 立即删。

    旧行为是"全都留在 ``temp/`` 顶层等它自然过期"：失败的那条没进 NEED_REVIEW
    也不归档，却在配额里占着位置；而待核实文件恰好是"空闲"槽位，会在下一次
    配额清理时被当成垃圾删掉。现在两条路分开走：

    * ``keep=True``（``NEED_REVIEW``）→ 移进 ``temp/review_hold/``，不计配额、不被清理；
    * ``keep=False``（HTML 冒充 PDF / 损坏 / 单页预览）→ 立刻删掉 ``.part`` 与元数据。

    返回"以后还找得到它"的路径：移走的给新位置，删掉的给原路径（说明里会写"已清理"）。
    """
    workspace = getattr(downloader, "workspace", None)
    original = str(path)
    if workspace is None:
        return original
    try:
        if keep:
            held = workspace.hold_for_review(path)
            return str(held or original)
        workspace.discard_file(path)
    except Exception:  # noqa: BLE001 - 收尾失败只影响这一条的可读性，不得中断批次
        return original
    return original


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
    l1_trail: list = []
    # Wave 36A：无 DOI 的中文条目根本没有 DOI 可问，英文源链对它一个候选也给不出。
    # 这里改走中文 L1 源（NCPSSD / PubScholar）按题名检索；候选仍然进同一个镜像
    # 队列，由同一条"下载 → pdf_tech → identity → archive_verified"链路把关。
    cn_only = not str(getattr(record, "doi", None) or "").strip()
    if collected is not None:
        pending.extend(collected)
    elif cn_only:
        cn_rows, cn_trail = collect_cn_candidates(chain, target)
        pending = list(cn_rows) + pending
        # 中文 L1 的每一次尝试**当场**留痕（含 CAPTCHA_REQUIRED / LOGIN_REQUIRED）：
        # 开关关着时根本不会进 L2 阶段，等 ``_backfill_l1_trail`` 就太晚了。
        for row in cn_trail:
            if not isinstance(row, dict):
                continue
            if str(row.get("code") or "") in _TRAIL_NON_FAILURE:
                continue
            _record_failure(db, item_id, str(row.get("source") or ""), "",
                            str(row.get("code") or ""),
                            http_status=row.get("http_status"))
        if not cn_rows:
            fetch_error = {"ok": False, "kind": "failed", "code": _cn_failure_code(cn_trail),
                           "detail": _cn_failure_detail(cn_trail)}
    elif chain is not None:
        # 一律拿 trail：开启 L2 时它是 ``l1_exhausted`` 的证据；没开 L2 时它是
        # "哪些源在冷却期被跳过"的唯一留痕（Wave 38A）。两次调用走的是同一条
        # ``collect_candidates``，所以这样改不会多一个请求。
        others, fetch_error, l1_trail = _collect_candidates_with_trail(
            chain, record.doi, item_id, skip_sources=skip_sources)
        pending.extend(others)
    if fetch_error is not None and not pending and not _l2_available(chain):
        return fetch_error

    def _record_attempt(source, url, status, code, detail=""):
        _record_failure(db, item_id, source, url, code, http_status=status,
                        detail=detail)

    # 冷却跳过必须在**本条目**就落库：进了 L2 才由 ``_backfill_l1_trail`` 补写，
    # 而默认配置根本不进 L2，那时这一行永远写不进去。
    _note_cooldown_skips(l1_trail, _record_attempt)

    def _run_l2(rows):
        return _run_mirrors(rows, state=state, record=record, item_id=item_id,
                            downloader=downloader, db=db,
                            validator_backend=validator_backend, target=target)

    # 候选的顺序信任来源：链侧已经 ``rank_candidates(normalize_candidate_urls(...))``，
    # 预取的 fallback 也一样。这里**不再二次归一化**——落地页候选（纯 HTML）正是
    # 归一化会丢弃的形态，而落地页轻提取还需要它。
    if not pending:
        l2_hit = _attempt_last_resort(chain=chain, record=record, item_id=item_id,
                                      state=state, l1_trail=l1_trail, target=target,
                                      record_attempt=_record_attempt, run_queue=_run_l2)
        if l2_hit is not None:
            return l2_hit
        if state["worst"]:
            last = state["worst"]
            kind = "review" if last["code"] in ("NEED_REVIEW",) else "failed"
            return {"ok": False, "kind": kind, **last}
        if fetch_error is not None:
            return fetch_error
        return {"ok": False, "kind": "failed", "code": "NO_OA_CANDIDATE",
                "detail": "所有检索源都没有给出可下载的开放获取候选"}

    hit = _run_mirrors(pending, state=state, record=record, item_id=item_id,
                       downloader=downloader, db=db,
                       validator_backend=validator_backend, target=target)
    if hit is not None:
        return hit
    # 阶段 C：L1 全量候选都试完仍未通过双重校验，才轮到 L2（开关关着则完全跳过）。
    l2_hit = _attempt_last_resort(chain=chain, record=record, item_id=item_id,
                                  state=state, l1_trail=l1_trail, target=target,
                                  record_attempt=_record_attempt, run_queue=_run_l2)
    if l2_hit is not None:
        return l2_hit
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
    l1_trail: list = []
    if collected is not None:
        pending.extend(collected)
    elif chain is not None:
        # V2.8.1：必须把 ``skip_sources`` 透传下去。V2.8.0 这里写死 None，导致
        # 批量预取已经覆盖过的 ``openalex_content`` / ``openalex`` 在每条非快车道
        # DOI 上又被问了一遍，匀速浪费往返（也把"命中即短路"的遥测语义冲淡）。
        others, fetch_error, l1_trail = _collect_candidates_with_trail(
            chain, record.doi, slot_id, skip_sources=skip_sources)
        pending.extend(others)
    if fetch_error is not None and not pending and not _l2_available(chain):
        return {**fetch_error, "attempts": attempts}

    def _record_attempt(source, url, status, code, detail=""):
        # 只往本地列表追加：SQLite 连接严禁跨线程，由主线程统一落库。
        entry = {"source": source, "url": sanitize_url(url),
                 "http_status": status, "code": code}
        if detail:
            entry["detail"] = str(detail)[:200]
        attempts.append(entry)

    _note_cooldown_skips(l1_trail, _record_attempt)

    if not pending:
        l2_hit = _attempt_last_resort(chain=chain, record=record, item_id=slot_id,
                                      state=state, l1_trail=l1_trail, target=target,
                                      record_attempt=_record_attempt, run_queue=_mirrors)
        if l2_hit is not None:
            return {**l2_hit, "attempts": attempts}
        if state["worst"]:
            last = state["worst"]
            return {"ok": False, "kind": "review" if last["code"] == "NEED_REVIEW" else "failed",
                    **last, "attempts": attempts}
        if fetch_error is not None:
            return {**fetch_error, "attempts": attempts}
        return {"ok": False, "kind": "failed", "code": "NO_OA_CANDIDATE",
                "detail": "所有检索源都没有给出可下载的开放获取候选",
                "attempts": attempts}

    hit = _mirrors(pending)
    if hit is not None:
        return {**hit, "attempts": attempts}
    # 阶段 C：工作线程同样只解析 + 下载 + 只读校验；遥测回到主线程才落库。
    l2_hit = _attempt_last_resort(chain=chain, record=record, item_id=slot_id,
                                  state=state, l1_trail=l1_trail, target=target,
                                  record_attempt=_record_attempt, run_queue=_mirrors)
    if l2_hit is not None:
        return {**l2_hit, "attempts": attempts}
    last = state["worst"] or {"code": "NO_CANDIDATE", "detail": "没有可用下载候选"}
    return {"ok": False, "kind": "review" if last["code"] == "NEED_REVIEW" else "failed",
            **last, "attempts": attempts}


def _finish_isolated_item(*, db, library_id: str, record, item_id: int, future,
                          downloader=None) -> dict:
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
                                     attempt.get("code", ""),
                                     detail=str(attempt.get("detail") or ""))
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
    # 归档成功即清掉 temp/ 顶层的原始 .part 与 .meta.json（archive_verified 是复制
    # 入库，临时文件已无用），避免每篇都残留一份把配额顶满。
    _settle_downloaded(downloader, fetched["path"], keep=False)
    return {**base, "status": "archived_new", "stage": "SUCCESS", "verified": True,
            "rel_path": archived["rel_path"], "detail": "下载 → 双重校验 → 安全新增归档"}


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

    ``scihub`` 是 L2 最后备选（ADR-0005）：默认不参与，只有用户显式确认后才会登记，
    且它永远不抓取——偏好顺序与本机能力都不等于授权。各内置源是否参与由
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
