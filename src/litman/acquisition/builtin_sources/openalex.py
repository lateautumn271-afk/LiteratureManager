"""OpenAlex：原有的元数据 + OA 位置来源（可选 `OPENALEX_API_KEY`）。"""

from __future__ import annotations

from datetime import datetime, timezone

from ...env_lookup import first_env
from .. import oa_discovery
from ..sources import (
    Candidate,
    HttpTransport,
    SourceResult,
    _HeaderTransport,
    sanitize_url,
)

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "openalex",
    "display_name": "OpenAlex",
    "version": "1.0",
    "description": "OpenAlex Works API：高质量元数据与 OA 位置；可选 API Key 只走 Authorization 头。",
    "required_env": [],
    "optional_env": ["OPENALEX_API_KEY"],
    "homepage": "https://openalex.org",
}


OPENALEX_KEY_ENV = "OPENALEX_API_KEY"


class OpenAlexSourceAdapter:
    name = "openalex"
    enabled = True

    def __init__(self, transport: HttpTransport, *, api_key: str | None = None) -> None:
        key = (api_key if api_key is not None
               else first_env((OPENALEX_KEY_ENV,))).strip()
        self.api_key = key
        # 有 Key 就给它配一个专用包装：只有这一个适配器的请求带 Authorization。
        self.transport = _HeaderTransport(transport, {"Authorization": "Bearer " + key}) \
            if key else transport

    def fetch(self, *, doi: str, target: str, batch_id: str, item_id: str) -> SourceResult:
        request = oa_discovery.Request(doi, target or "A", batch_id if len(batch_id) == 64 else "0" * 64,
                                       item_id, 1, oa_discovery.Budget())
        outcome = oa_discovery.discover(request, self.transport,
                                        clock=lambda: datetime.now(timezone.utc),
                                        cancelled=lambda: False)
        status = getattr(outcome, "http_status", None)
        if outcome.code == "DOI_MISMATCH":
            return SourceResult(self.name, "DOI_MISMATCH", [], "response DOI differs; no candidates",
                                http_status=status)
        if outcome.code != "CANDIDATES":
            return SourceResult(self.name, outcome.code, [],
                                "unexpected response body (status=%s)" % status,
                                http_status=status)
        rows = []
        for location in getattr(outcome, "locations", ()) or ():
            pdf_url = getattr(location, "pdf_url", None)
            landing = getattr(location, "landing_page_url", None)
            if pdf_url:
                rows.append(Candidate(self.name, sanitize_url(pdf_url), doi=doi, note="oa_pdf"))
            elif landing:
                rows.append(Candidate(self.name, sanitize_url(landing), doi=doi, note="oa_landing"))
        # Direct PDF links first: a landing page wastes a download attempt on HTML.
        rows.sort(key=lambda candidate: 0 if candidate.note == "oa_pdf" else 1)
        return SourceResult(self.name, "CANDIDATES" if rows else "NO_OA_CANDIDATE", rows,
                            work_id=getattr(outcome, "work_id", None),
                            title=getattr(outcome, "title", None),
                            year=getattr(outcome, "year", None))


def create_source(context):
    return OpenAlexSourceAdapter(context.transport,
                                 api_key=context.env("OPENALEX_API_KEY"))
