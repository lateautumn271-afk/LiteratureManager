"""阶段一权威元数据补全与已退役 LLM 守卫（Wave 49B 从 orchestrator 拆出）。

只补空位（ADR-0002）；由 ``stage1_discovery`` 与 ``orchestrator`` 完整 re-export。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from ..discovery.bib_record import extract_first_author_family, map_dofe_kind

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
