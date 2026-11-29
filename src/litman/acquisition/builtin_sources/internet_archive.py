"""Internet Archive 公开档案：按 DOI 查公开扫描件里的 PDF。

IA 的 ``advancedsearch`` 会把「DOI 出现在哪条 item 里」直接索引出来，命中后再看
``metadata/{identifier}`` 的 ``files`` 列表——只有明确以 ``.pdf`` 结尾的文件才可能是
我们要的东西（其余是 OCR 文本、缩略图、元数据）。

防错配：搜索是全文匹配，会召回只"提到"该 DOI 的无关条目，所以必须**逐条核对**
``doi`` 与 ``external-identifier``，去掉 ``doi:`` / ``https://doi.org/`` 前缀后与
目标 DOI 大小写无关地逐字相等，才承认这条 identifier。
"""

from __future__ import annotations

import urllib.parse

from ..sources import (
    Candidate,
    SourceResult,
    _JsonSourceAdapter,
    _clean_doi_value,
    sanitize_url,
)

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "internet_archive",
    "display_name": "Internet Archive 公开档案",
    "version": "1.0",
    "description": "在 Internet Archive 公开档案里按 DOI 找公开扫描 PDF（免 Key，只取明确 .pdf 文件）。",
    "required_env": [],
    "optional_env": [],
    "homepage": "https://archive.org",
}

MAX_IDENTIFIERS = 2      # 单个 DOI 最多看两个 item，避免一次查询打十几次请求
MAX_PER_ITEM = 2         # 单个 item 最多取两个 PDF
MAX_TOTAL = 4            # 单次检索最多 4 条候选


def _doi_candidates(document: dict) -> list:
    """把一条搜索结果里所有可能是 DOI 的字段摊平并清洗。"""
    values = []
    raw = document.get("doi")
    for item in (raw if isinstance(raw, list) else [raw]):
        cleaned = _clean_doi_value(item)
        if cleaned:
            values.append(cleaned)
    external = document.get("external-identifier")
    for item in (external if isinstance(external, list) else [external]):
        text = str(item or "").strip()
        if not text:
            continue
        # IA 常见写法：urn:doi:10.x/y、doi:10.x/y、https://doi.org/10.x/y
        lowered = text.casefold()
        for prefix in ("urn:doi:", "urn:", "info:doi/"):
            if lowered.startswith(prefix):
                text = text[len(prefix):]
                break
        cleaned = _clean_doi_value(text)
        if cleaned:
            values.append(cleaned)
    return values


def _pdf_rank(name: str) -> tuple:
    """优先"标准" PDF：IA 的 ``*_text.pdf`` 是 OCR 层，通常不是排版正文。"""
    lowered = name.casefold()
    return (1 if lowered.endswith("_text.pdf") else 0, len(lowered), lowered)


class InternetArchiveOAAdapter(_JsonSourceAdapter):
    name = "internet_archive"
    default_base = "https://archive.org"

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")

        query = 'doi:"%s" OR identifier:"%s"' % (doi.replace('"', ""), doi.replace('"', ""))
        search_url = "%s/advancedsearch.php?%s" % (self.base_url, urllib.parse.urlencode([
            ("q", query), ("fl[]", "identifier"), ("fl[]", "doi"),
            ("fl[]", "external-identifier"), ("rows", "5"), ("page", "1"),
            ("output", "json"),
        ]))
        payload, error, status = self._get_json(search_url)
        if error:
            return SourceResult(self.name, error, [], "Internet Archive 检索失败",
                                http_status=status)

        documents = ((payload or {}).get("response") or {}).get("docs") or []
        wanted = doi.casefold()
        identifiers = []
        for document in documents:
            if not isinstance(document, dict):
                continue
            # 逐条核对：只有 DOI 真正相等的 item 才算命中，搜到的"提及"一律不要。
            if not any(value.casefold() == wanted for value in _doi_candidates(document)):
                continue
            identifier = str(document.get("identifier") or "").strip()
            if identifier and identifier not in identifiers:
                identifiers.append(identifier)
            if len(identifiers) >= MAX_IDENTIFIERS:
                break

        if not identifiers:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [],
                                "Internet Archive 无精确 DOI 匹配的公开件")

        rows = []
        for identifier in identifiers:
            meta_url = "%s/metadata/%s" % (self.base_url,
                                           urllib.parse.quote(identifier, safe=""))
            meta, meta_error, _meta_status = self._get_json(meta_url)
            if meta_error:
                continue
            files = (meta or {}).get("files") or []
            names = [str(item.get("name") or "").strip() for item in files
                     if isinstance(item, dict)]
            pdfs = [name for name in names if name.casefold().endswith(".pdf")]
            for name in sorted(pdfs, key=_pdf_rank)[:MAX_PER_ITEM]:
                url = "%s/download/%s/%s" % (self.base_url,
                                             urllib.parse.quote(identifier, safe=""),
                                             urllib.parse.quote(name))
                rows.append(Candidate(self.name, sanitize_url(url), doi=doi, note="oa_pdf"))
                if len(rows) >= MAX_TOTAL:
                    break
            if len(rows) >= MAX_TOTAL:
                break

        if not rows:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [],
                                "命中的 item 里没有明确的 PDF 文件")
        return SourceResult(self.name, "CANDIDATES", rows)


def create_source(context):
    return InternetArchiveOAAdapter(context.transport)
