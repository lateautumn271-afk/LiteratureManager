"""Phase B — optional online completion, strictly behind a confidence gate.

Two independent switches:

* **B1** fills in journal / volume / pages / authors for works that already have a
  DOI. OpenAlex's 50-DOI batch filter is asked first; whatever it misses is
  handed to the free relays — Crossref (50-DOI batch, ``mailto`` only), Europe
  PMC (``DOI:"a" OR DOI:"b"`` batch) and DataCite (per-DOI, the only one that
  knows arXiv/Zenodo/preprint identifiers). Anything that comes back is *merged*
  into ``bib_json``; nothing that is already known is erased.
* **B2** tries to find a DOI for works that have none. A candidate is only
  accepted when the normalised title similarity is ≥ 0.90, the year differs by at
  most one, and — when the local record has an author — the first-author family
  matches. Anything weaker stays ``doi = NULL`` and is written to the review list.
  A wrong DOI is worse than no DOI (ADR-0002).

Wave 19 adds the quota wall. OpenAlex answers ``429`` once the daily allowance is
gone, and the old code answered that with three polite retries per batch — on a
15k library that is hours of guaranteed failure. :class:`QuotaState` is a tiny
shared breaker: the first confirmed quota answer trips it, every later OpenAlex
call in the same run is skipped without touching the network, and the run keeps
going on the free sources instead of stalling in ``transient_errors``. The caller
(``adopt.run_adoption``) shares one instance between B1 and B2 so a wall hit in
B1 is never re-discovered per title in B2.

The HTTP client is injectable (``client.get(url) -> (status, payload)``) so the
whole module is testable offline; the default client is ``urllib`` with a polite
delay and never logs a key or an e-mail. **The OpenAlex key is attached to the
OpenAlex host only** — leaking a credential to Crossref is worse than a missing
field, so every relay URL is built with ``openalex=False``.

Wave 22 (V3.4.1) makes cancellation *instant*, which is a latency contract rather
than a flag: every polite pause goes through :func:`_wait_delay`, which waits on
the cancel event instead of sleeping, and the flag is re-read **before every
attempt, every fallback source and every single-DOI request**. Before this, 中止
could take a minute to take effect — one in-flight HTTP call at 20 s, then a
backoff nobody could interrupt, then a full Crossref → Europe PMC → DataCite
relay the user had already cancelled. Nothing here is written for a cancelled
batch or row: a half-asked lookup is not a verdict, and ``not_found`` would stick.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from ..discovery import dofe_facade as dofe
from ..discovery.bib_record import extract_first_author_family, normalize_doi

OPENALEX_WORKS = "https://api.openalex.org/works"
CROSSREF_WORKS = "https://api.crossref.org/works"
EUROPEPMC_SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
DATACITE_DOIS = "https://api.datacite.org/dois"
BATCH_SIZE = 50
TITLE_SIMILARITY_THRESHOLD = 0.90
USER_AGENT = "LiteratureManager/3.1 (in-place adoption; +https://github.com/lateautumn271-afk/LiteratureManager)"

#: Relay order after OpenAlex. Kept as a tuple so ``sources_used`` always reports
#: the same four keys — a UI badge that appears only when a source was *used*
#: must not have to guess which sources exist.
PROVIDERS = ("openalex", "crossref", "europepmc", "datacite")

#: HTTP statuses OpenAlex uses to say "your allowance is gone" rather than
#: "this work does not exist". ``402``/``403`` come from the paid tier; ``429``
#: is the daily/frequency wall and gets exactly one retry before it counts.
PAYWALL_STATUSES = frozenset({402, 403})
QUOTA_STATUSES = PAYWALL_STATUSES | {429}

#: DataCite has no batch-by-DOI filter worth trusting, so it is asked one DOI at
#: a time — only for the leftovers, and never unboundedly within one batch.
DATACITE_MAX_LOOKUPS = 25

_QUOTA_HINT_RE = re.compile(
    r"daily|credit|rate[\s_-]?limit|quota|budget|allowance|exceed", re.IGNORECASE)

_GENERIC_TITLE_RE = re.compile(
    r"^(?:discussion|index|masthead|erratum|corrigendum|editorial|preface|"
    r"front\s+matter|back\s+matter|contents|table\s+of\s+contents|cover|"
    r"introduction|conclusion|appendix|references)$",
    re.IGNORECASE,
)

_MARKUP_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _bib_of(row) -> dict:
    try:
        parsed = json.loads(row["bib_json"] or "{}")
    except (TypeError, ValueError, KeyError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# --------------------------------------------------------------------------- #
# quota breaker
# --------------------------------------------------------------------------- #


@dataclass
class QuotaState:
    """A one-way breaker for the OpenAlex daily allowance.

    ``openalex_tripped`` never comes back to ``False`` inside one run: a ``429``
    means the allowance is spent for the day, not for the next batch, so
    re-probing it costs latency and buys nothing. The free sources are asked
    instead, and the caller can tell the user *why* the bibliography came from
    Crossref rather than pretending the request succeeded.

    One instance is created per ``enrich_*`` call; ``run_adoption`` passes a
    single shared instance to B1 **and** B2 so the breaker (and the per-source
    hit counts) survive the phase boundary.
    """

    openalex_tripped: bool = False
    openalex_reason: str = ""
    openalex_requests: int = 0
    sources: dict = field(default_factory=lambda: {name: 0 for name in PROVIDERS})

    def trip(self, reason: str = "http_429") -> None:
        if not self.openalex_tripped:
            self.openalex_tripped = True
            self.openalex_reason = reason

    def note(self, source: str, count: int = 1) -> None:
        """Count a hit. ``count=0`` is a no-op so callers can pass a length."""
        if count:
            self.sources[source] = int(self.sources.get(source, 0)) + int(count)

    @property
    def exhausted(self) -> bool:
        return self.openalex_tripped

    def snapshot(self) -> dict:
        return {"openalex_tripped": self.openalex_tripped,
                "openalex_reason": self.openalex_reason,
                "openalex_requests": self.openalex_requests,
                "sources": dict(self.sources)}

    def sources_used(self) -> dict:
        return dict(self.sources)


#: Backwards/forwards-compatible alias: the class is a breaker, the *state* is a
#: quota. Both names appear in the Wave 19 brief, so both resolve here.
ProviderBreaker = QuotaState


def _quota_hint(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    try:
        text = json.dumps(payload, ensure_ascii=False, default=str)[:2048]
    except (TypeError, ValueError):
        return False
    return bool(_QUOTA_HINT_RE.search(text))


@dataclass
class UrllibJsonClient:
    """Minimal JSON GET client: loopback-free, key-free in logs, proxy-aware.

    V3.4.1 lowers the socket timeout from 20s to 10s. Twenty seconds was chosen
    when a hung relay was indistinguishable from a slow one; in practice a dead
    connection then cost *three* 20-second attempts before the batch gave up,
    which is a full minute in which the 中止 button looked broken. Ten seconds
    still clears every real OpenAlex/Crossref answer — and it caps how long a
    cancellation has to wait for the request already in flight.
    """

    timeout: float = 10.0
    proxy_url: str | None = None
    user_agent: str = USER_AGENT

    def _opener(self):
        handlers = []
        if self.proxy_url:
            handlers.append(urllib.request.ProxyHandler(
                {"http": self.proxy_url, "https": self.proxy_url}))
        return urllib.request.build_opener(*handlers)

    def get(self, url: str) -> tuple[int, dict]:
        request = urllib.request.Request(url, headers={
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        })
        try:
            with self._opener().open(request, timeout=self.timeout) as response:
                body = response.read()
                status = int(getattr(response, "status", 200))
        except urllib.error.HTTPError as exc:
            return int(exc.code), {}
        except (urllib.error.URLError, OSError, ValueError):
            return 0, {}
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            return status, {}
        return status, payload if isinstance(payload, dict) else {}


def _mailto() -> str | None:
    for key in ("UNPAYWALL_EMAIL", "OPENALEX_EMAIL", "CROSSREF_MAILTO"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    return None


def _with_identity_params(url: str, *, openalex: bool = True) -> str:
    """Add ``mailto`` — and the OpenAlex key *only* to OpenAlex.

    The key must never travel to Crossref: leaking a credential to a third party
    is worse than a missing field. Neither value is ever logged or echoed back.
    """
    params = []
    mail = _mailto()
    if mail:
        params.append(("mailto", mail))
    key = (os.environ.get("OPENALEX_API_KEY") or "").strip() if openalex else ""
    if key:
        params.append(("api_key", key))
    if not params:
        return url
    separator = "&" if "?" in url else "?"
    return url + separator + urllib.parse.urlencode(params)


def _kind_of(value: str | None) -> str:
    text = str(value or "").casefold()
    if text in ("book", "monograph"):
        return "BOOK"
    if "chapter" in text:
        return "CHAPTER"
    return "ARTICLE"


def _strip_markup(value) -> str:
    """Crossref abstracts arrive as JATS XML; Europe PMC titles carry ``<i>``."""
    text = _MARKUP_RE.sub(" ", str(value or ""))
    return _SPACE_RE.sub(" ", text).strip()


def _merge_work(db, *, doi: str, title, family, year, kind, bib) -> None:
    db.upsert_work(doi=doi, kind=kind or "ARTICLE", title=title,
                   first_author_family=family, year=year, bib=bib)


def _mark_bib(db, work_id: int, key: str, value) -> None:
    stamp = _utc_now()
    with db.tx() as conn:
        row = conn.execute("SELECT bib_json FROM works WHERE id = ?", (work_id,)).fetchone()
        if row is None:
            return
        bib = _bib_of(row)
        bib[key] = value
        conn.execute("UPDATE works SET bib_json = ?, updated_at = ? WHERE id = ?",
                     (json.dumps(bib, ensure_ascii=False, sort_keys=True), stamp, work_id))


def _mark_mismatch(db, work_id: int, verdict) -> None:
    """Record a refused merge so the review/inspection pass can find it later.

    The work keeps the title, first author and year it already had — the whole
    point is that the incoming bibliography is not allowed to overwrite them.
    """
    _mark_bib(db, work_id, "adopt_metadata_mismatch", True)
    _mark_bib(db, work_id, "adopt_metadata_mismatch_detail", verdict.detail())


# --------------------------------------------------------------------------- #
# B1 — bibliography completion for known DOIs
# --------------------------------------------------------------------------- #


def _openalex_batch_url(dois: list[str]) -> str:
    """OpenAlex OR filter: ``doi:<a>|<b>`` — the prefix appears **once** only.

    ``doi:a|doi:b`` is answered with HTTP 400 ("invalid filter"), which is what
    Wave 5 shipped and what a live 15k-PDF run exposed. Every DOI in ``dois``
    must already be free of ``|`` and ``,`` (see :func:`_filter_safe`), because
    those two characters are the filter's own separators.
    """
    filter_value = "doi:" + "|".join("https://doi.org/%s" % doi for doi in dois)
    query = urllib.parse.urlencode({
        "filter": filter_value,
        "per-page": str(min(BATCH_SIZE, len(dois))),
        "select": "doi,title,publication_year,type,primary_location,biblio,authorships",
    }, safe=":|/")
    return _with_identity_params("%s?%s" % (OPENALEX_WORKS, query))


def _openalex_single_url(doi: str) -> str:
    """Direct lookup for a DOI that cannot live inside a ``|``-joined filter."""
    quoted = urllib.parse.quote("https://doi.org/%s" % doi, safe=":/")
    return _with_identity_params("%s/%s" % (OPENALEX_WORKS, quoted))


def _crossref_batch_url(dois: list[str]) -> str:
    """Crossref OR filter over the leftover DOIs, ``mailto`` only, **never** a key."""
    filter_value = ",".join("doi:%s" % doi for doi in dois)
    query = urllib.parse.urlencode({
        "filter": filter_value,
        "rows": str(min(BATCH_SIZE, len(dois))),
    }, safe=":,/")
    return _with_identity_params("%s?%s" % (CROSSREF_WORKS, query), openalex=False)


def _europepmc_batch_url(dois: list[str]) -> str:
    """Europe PMC takes a Lucene ``OR`` query; free, no key, no registration."""
    query_text = " OR ".join('DOI:"%s"' % _lucene_safe(doi) for doi in dois)
    query = urllib.parse.urlencode({
        "query": query_text,
        "format": "json",
        "resultType": "core",
        "pageSize": str(min(BATCH_SIZE, len(dois))),
    })
    return _with_identity_params("%s?%s" % (EUROPEPMC_SEARCH, query), openalex=False)


def _datacite_url(doi: str) -> str:
    """DataCite's single-DOI endpoint: the only relay that knows Zenodo/arXiv."""
    return _with_identity_params(
        "%s/%s" % (DATACITE_DOIS, urllib.parse.quote(doi, safe="/")), openalex=False)


def _lucene_safe(text: str) -> str:
    """Strip the Lucene metacharacters a DOI/title may legitimately contain."""
    return re.sub(r'["\\]', " ", str(text or "")).strip()


def _filter_safe(doi: str) -> bool:
    return bool(doi) and "," not in doi and "|" not in doi


#: Statuses that mean "the request failed, the answer is unknown" — never "the
#: work does not exist". Marking those as ``not_found`` is what poisoned
#: thousands of rows during the live run.
TRANSIENT_STATUSES = frozenset({0, 429, 500, 502, 503, 504})


def _cancelled(cancel_event) -> bool:
    """``True`` when the caller asked us to stop; ``None`` means "never".

    Kept as a function instead of inlining ``cancel_event is not None and
    cancel_event.is_set()`` a dozen times: every one of those twelve call sites
    is a place where forgetting the ``is not None`` would crash the scan on the
    CLI path, which never passes an event at all.
    """
    return bool(cancel_event is not None and cancel_event.is_set())


def _wait_delay(seconds: float, cancel_event=None) -> bool:
    """Polite pause that a cancellation can cut short.

    ``time.sleep`` is not interruptible: a stop request that lands one
    millisecond into a two-second backoff still waits the full two seconds, and
    the UI has no way to tell "finishing the current request" from "frozen".
    Waiting on the event itself means the thread wakes the instant the user
    presses 中止 (and the caller can then stop *before* spending the next
    request).

    Returns ``True`` when the wait ran to completion, ``False`` when it was cut
    short — i.e. the caller is now cancelled and must not continue.
    """
    if not seconds or seconds <= 0:
        return not _cancelled(cancel_event)
    if cancel_event is None:
        time.sleep(seconds)
        return True
    # ``Event.wait`` returns ``True`` only when the flag was set during the wait.
    return not cancel_event.wait(seconds)


def _get_with_retry(client, url: str, *, attempts: int = 3,
                    polite_delay: float = 0.2,
                    cancel_event=None) -> tuple:
    """Two retries with linear backoff; ``polite_delay=0`` stays instant for tests.

    V3.4.1: the wait is *interruptible* and cancellation is checked **before
    every attempt**, so a stop request costs zero extra requests. The old code
    slept out its backoff with ``time.sleep`` and only noticed the cancel flag
    after the sleep — up to a full extra second plus one more doomed GET.
    """
    status, payload = 0, {}
    for attempt in range(max(1, attempts)):
        if _cancelled(cancel_event):
            return 0, {}
        try:
            status, payload = client.get(url)
        except Exception:  # noqa: BLE001 - a broken transport is a transient failure
            status, payload = 0, {}
        if status not in TRANSIENT_STATUSES or attempt >= attempts - 1:
            break
        if polite_delay and not _wait_delay(polite_delay * (attempt + 1), cancel_event):
            return 0, {}
    return status, payload


def _raw_get(client, url: str) -> tuple:
    """One GET, never raises, always answers ``(status, dict)``."""
    try:
        status, payload = client.get(url)
    except Exception:  # noqa: BLE001 - a broken transport is a transient failure
        return 0, {}
    if not isinstance(payload, dict):
        payload = {}
    return int(status), payload


def _openalex_get(client, url: str, *, quota: "QuotaState | None",
                  polite_delay: float = 0.2, cancel_event=None) -> tuple:
    """One OpenAlex GET that trips the breaker the moment the allowance is gone.

    * ``429`` **with** a daily/credit/rate-limit notice in the body is conclusive
      on the first response — retrying it is what burned three calls per batch
      on the live run, so it does not get a second one.
    * ``429`` **without** such a notice gets exactly one retry: a single blip is
      not a wall, and a ``200`` on the retry means the allowance is fine.
    * ``402``/``403`` (paid/credit wall) trip immediately.
    * ``500/502/503/504/0`` keep the normal short retry and never trip — a flaky
      gateway is not a quota.

    V3.4.1: ``cancel_event`` is honoured before every attempt and the backoff is
    an interruptible :func:`_wait_delay`, so a cancelled run issues no retry at
    all and returns ``(0, {})`` instead of inventing a quota verdict.
    """
    attempts = 0
    while True:
        if _cancelled(cancel_event):
            return 0, {}
        attempts += 1
        status, payload = _raw_get(client, url)
        if quota is not None:
            quota.openalex_requests += 1
        if status == 429:
            if _quota_hint(payload) or attempts >= 2:
                if quota is not None:
                    quota.trip("http_429")
                return status, payload
            if polite_delay and not _wait_delay(polite_delay * attempts, cancel_event):
                return 0, {}
            continue
        if status in PAYWALL_STATUSES:
            if quota is not None:
                quota.trip("http_%d" % status)
            return status, payload
        if status not in TRANSIENT_STATUSES:
            return status, payload
        if attempts >= 3:
            if quota is not None and _quota_hint(payload):
                quota.trip("quota_hint_%d" % status)
            return status, payload
        if polite_delay and not _wait_delay(polite_delay * attempts, cancel_event):
            return 0, {}


def _openalex_record(key: str, item: dict) -> dict:
    return {"doi": key, "title": item.get("title"),
            "publication_year": item.get("publication_year"),
            "type": item.get("type"), "bib": _bib_from_openalex(item),
            "source": "openalex"}


def _bib_from_openalex(item: dict) -> dict:
    bib: dict = {}
    source = ((item.get("primary_location") or {}).get("source") or {}).get("display_name")
    if source:
        bib["journal"] = source
    biblio = item.get("biblio") or {}
    if biblio.get("volume"):
        bib["volume"] = str(biblio["volume"])
    first, last = biblio.get("first_page"), biblio.get("last_page")
    if first and last and str(last) != str(first):
        bib["pages"] = "%s-%s" % (first, last)
    elif first:
        bib["pages"] = str(first)
    authors = []
    for authorship in item.get("authorships") or []:
        name = ((authorship or {}).get("author") or {}).get("display_name")
        if name:
            authors.append(str(name))
    if authors:
        bib["authors"] = authors
    return bib


def _author_names(raw) -> list[str]:
    """Normalise Crossref dicts, DataCite creators and plain strings.

    Everything comes out as ``"Given Family"`` so that
    :func:`extract_first_author_family` sees the same shape OpenAlex produces.
    """
    out: list[str] = []
    for entry in raw or []:
        if isinstance(entry, str):
            text = entry.strip()
            if text:
                out.append(text)
            continue
        if not isinstance(entry, dict):
            continue
        family = str(entry.get("family") or entry.get("familyName") or "").strip()
        given = str(entry.get("given") or entry.get("givenName") or "").strip()
        if family and given:
            out.append("%s %s" % (given, family))
        elif family:
            out.append(family)
        elif entry.get("name"):
            out.append(str(entry["name"]).strip())
    return out


def _year_from_date_parts(item: dict) -> int | None:
    for key in ("issued", "published", "published-print", "published-online", "created"):
        parts = (item.get(key) or {}).get("date-parts") or []
        if parts and parts[0] and isinstance(parts[0][0], int):
            return parts[0][0]
    return None


def _bib_from_crossref(item: dict) -> dict:
    bib: dict = {}
    container = item.get("container-title") or []
    if container and container[0]:
        bib["journal"] = _strip_markup(container[0])
    if item.get("volume"):
        bib["volume"] = str(item["volume"])
    page = str(item.get("page") or "").strip()
    if page:
        bib["pages"] = page
    authors = _author_names(item.get("author"))
    if authors:
        bib["authors"] = authors
    abstract = _strip_markup(item.get("abstract"))
    if abstract:
        bib["abstract"] = abstract
    return bib


def _crossref_record(key: str, item: dict) -> dict:
    titles = item.get("title") or []
    title = _strip_markup(titles[0]) if titles else None
    return {"doi": key, "title": title, "publication_year": _year_from_date_parts(item),
            "type": item.get("type"), "bib": _bib_from_crossref(item), "source": "crossref"}


def _bib_from_europepmc(item: dict) -> dict:
    bib: dict = {}
    info = item.get("journalInfo") or {}
    journal = (info.get("journal") or {}).get("title") or item.get("journalTitle")
    if journal:
        bib["journal"] = _strip_markup(journal)
    volume = info.get("volume") or item.get("journalVolume")
    if volume:
        bib["volume"] = str(volume)
    pages = item.get("pageInfo")
    if pages:
        bib["pages"] = str(pages)
    authors = []
    for entry in ((item.get("authorList") or {}).get("author") or []):
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("fullName") or "").strip()
        if not name:
            family = str(entry.get("lastName") or "").strip()
            initials = str(entry.get("initials") or "").strip()
            name = " ".join(part for part in (family, initials) if part)
        if name:
            authors.append(name)
    if authors:
        bib["authors"] = authors
    abstract = _strip_markup(item.get("abstractText"))
    if abstract:
        bib["abstract"] = abstract
    return bib


def _europepmc_record(key: str, item: dict) -> dict:
    title = _strip_markup(item.get("title")) or None
    year = item.get("pubYear")
    try:
        year = int(str(year)) if year not in (None, "") else None
    except (TypeError, ValueError):
        year = None
    return {"doi": key, "title": title, "publication_year": year,
            "type": item.get("pubType"), "bib": _bib_from_europepmc(item),
            "source": "europepmc"}


def _bib_from_datacite(attributes: dict) -> dict:
    bib: dict = {}
    container = (attributes.get("container") or {}).get("title")
    if container:
        bib["journal"] = _strip_markup(container)
    elif attributes.get("publisher"):
        bib["journal"] = _strip_markup(attributes["publisher"])
    if attributes.get("volume"):
        bib["volume"] = str(attributes["volume"])
    pages = attributes.get("page") or attributes.get("pages")
    if pages:
        bib["pages"] = str(pages)
    authors = _author_names(attributes.get("creators"))
    if authors:
        bib["authors"] = authors
    for entry in attributes.get("descriptions") or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("descriptionType") or "").casefold() == "abstract":
            text = _strip_markup(entry.get("description"))
            if text:
                bib["abstract"] = text
            break
    return bib


def _datacite_record(doi: str, payload: dict) -> dict | None:
    data = payload.get("data") or {}
    attributes = data.get("attributes") or {}
    if not attributes:
        return None
    titles = attributes.get("titles") or []
    title = _strip_markup((titles[0] or {}).get("title")) if titles else None
    year = attributes.get("publicationYear")
    try:
        year = int(str(year)) if year not in (None, "") else None
    except (TypeError, ValueError):
        year = None
    kind = (attributes.get("types") or {}).get("resourceTypeGeneral")
    return {"doi": doi, "title": title, "publication_year": year, "type": kind,
            "bib": _bib_from_datacite(attributes), "source": "datacite"}


def _crossref_payload_items(payload) -> list:
    """A Crossref answer is only trusted when it carries the ``message`` envelope."""
    if not isinstance(payload, dict):
        return []
    message = payload.get("message")
    if not isinstance(message, dict):
        return []
    return [item for item in (message.get("items") or []) if isinstance(item, dict)]


def _europepmc_payload_items(payload) -> list:
    if not isinstance(payload, dict):
        return []
    result_list = payload.get("resultList")
    if not isinstance(result_list, dict):
        return []
    return [item for item in (result_list.get("result") or []) if isinstance(item, dict)]


def _relay_batch(client, dois: list[str], records: dict, quota: QuotaState, *,
                 polite_delay: float = 0.2, cancel_event=None) -> bool:
    """Ask Crossref → Europe PMC → DataCite for whatever OpenAlex did not answer.

    Returns ``True`` when at least one relay gave a real ``200`` for this batch —
    that is what turns "unknown" into "answered, therefore ``not_found``".
    Sources are asked in order and each keeps only the DOIs still missing, so a
    batch costs at most three requests plus one DataCite call per last-resort DOI.

    V3.4.1: the flag is re-checked **before every fallback source and before
    every single-DOI request**. Previously a cancel that arrived during the
    Crossref call still paid for Europe PMC *and* up to 25 DataCite lookups —
    up to 27 requests the user had already asked us not to make.
    """
    if not dois or _cancelled(cancel_event):
        return False
    answered = False
    wanted = set(dois)

    status, payload = _get_with_retry(
        client, _crossref_batch_url(dois[:BATCH_SIZE]), polite_delay=polite_delay,
        cancel_event=cancel_event)
    if status == 200:
        answered = True
        added = 0
        for item in _crossref_payload_items(payload):
            key = normalize_doi(item.get("DOI"))
            if not key or key not in wanted or key in records:
                continue
            records[key] = _crossref_record(key, item)
            added += 1
        quota.note("crossref", added)

    missing = [doi for doi in dois if doi not in records]
    if missing and not _cancelled(cancel_event):
        status, payload = _get_with_retry(
            client, _europepmc_batch_url(missing[:BATCH_SIZE]), polite_delay=polite_delay,
            cancel_event=cancel_event)
        if status == 200:
            answered = True
            added = 0
            for item in _europepmc_payload_items(payload):
                key = normalize_doi(item.get("doi") or item.get("DOI"))
                if not key or key in records:
                    continue
                records[key] = _europepmc_record(key, item)
                added += 1
            quota.note("europepmc", added)

    missing = [doi for doi in dois if doi not in records]
    for doi in missing[:DATACITE_MAX_LOOKUPS]:
        if _cancelled(cancel_event):
            break
        status, payload = _get_with_retry(client, _datacite_url(doi),
                                          polite_delay=polite_delay,
                                          cancel_event=cancel_event)
        if status != 200:
            continue
        answered = True
        record = _datacite_record(doi, payload)
        if record is None:
            continue
        records[doi] = record
        quota.note("datacite", 1)
    return answered


def enrich_doi_bibliography(db, library_id: str, *, client=None,
                            cancel_event=None, on_progress: Callable | None = None,
                            polite_delay: float = 0.2, limit: int | None = None,
                            quota: QuotaState | None = None) -> dict:
    """Fill in missing bibliographic fields for works that already carry a DOI.

    ``cancel_event`` is honoured between batches, before each single-DOI request
    and inside :func:`_relay_batch`; a cancelled batch writes nothing at all, so
    the next run asks about exactly the same works.
    """
    from ..archive import metadata_guard

    client = client or UrllibJsonClient()
    breaker = quota if quota is not None else QuotaState()
    rows = db._conn.execute(
        "SELECT w.id, w.doi, w.title, w.first_author_family, w.kind, w.bib_json,"
        " (SELECT f.rel_path FROM work_files wf2 JOIN files f ON f.id = wf2.file_id"
        "   WHERE wf2.work_id = w.id AND wf2.library_id = ?"
        "   ORDER BY wf2.is_primary DESC, wf2.id LIMIT 1) AS rel_path"
        " FROM works w JOIN work_files wf ON wf.work_id = w.id"
        " WHERE wf.library_id = ? AND w.doi IS NOT NULL"
        " GROUP BY w.id ORDER BY w.id",
        (library_id, library_id)).fetchall()

    pending = []
    for row in rows:
        bib = _bib_of(row)
        flag = bib.get("adopt_bib_enriched")
        if flag is True or flag == "not_found":
            continue
        if bib.get("journal") and bib.get("authors"):
            continue
        pending.append(row)
    if limit is not None:
        pending = pending[:max(0, int(limit))]

    enriched = 0
    not_found = 0
    mismatched = 0
    transient_errors = 0
    total = len(pending)
    for start in range(0, total, BATCH_SIZE):
        if _cancelled(cancel_event):
            break
        batch = pending[start:start + BATCH_SIZE]
        dois = [(normalize_doi(row["doi"]) or "") for row in batch]
        dois = [doi for doi in dois if doi]
        if not dois:
            continue
        safe_dois = [doi for doi in dois if _filter_safe(doi)]
        unsafe_dois = [doi for doi in dois if not _filter_safe(doi)]

        records: dict = {}
        answered = False
        openalex_failed = False

        if safe_dois and not breaker.openalex_tripped:
            status, payload = _openalex_get(
                client, _openalex_batch_url(safe_dois), quota=breaker,
                polite_delay=polite_delay, cancel_event=cancel_event)
            if _cancelled(cancel_event):
                # Stop before the batch is judged: writing ``not_found`` for works
                # we never finished asking about would be a lie the next run
                # cannot undo (the flag short-circuits re-asking).
                break
            if status == 200 and isinstance(payload, dict):
                answered = True
                for item in payload.get("results") or []:
                    key = normalize_doi((item or {}).get("doi"))
                    if key:
                        records[key] = _openalex_record(key, item)
                breaker.note("openalex", len(records))
            else:
                openalex_failed = True

        for doi in unsafe_dois:
            # A DOI containing ``|``/``,`` cannot join the batch filter, so it is
            # asked one at a time — but never once the allowance is gone, and
            # never once the user has asked us to stop.
            if breaker.openalex_tripped or _cancelled(cancel_event):
                break
            single_status, single = _openalex_get(
                client, _openalex_single_url(doi), quota=breaker,
                polite_delay=polite_delay, cancel_event=cancel_event)
            if single_status != 200:
                openalex_failed = True
                continue
            answered = True
            key = normalize_doi(single.get("doi")) if isinstance(single, dict) else None
            if key:
                records[key] = _openalex_record(key, single)
                breaker.note("openalex", 1)

        missing = [doi for doi in dois if doi not in records]
        # Relay gate, in order of certainty:
        #   * the allowance is gone (or OpenAlex errored) → the whole batch must
        #     go free, otherwise nothing is learned at all;
        #   * OpenAlex matched *part* of the batch → its index covers this cohort,
        #     so the leftovers are a real recall gap worth three extra requests.
        # When OpenAlex answers ``200`` with zero hits for the entire batch the
        # batch verdict stays authoritative: that is the Wave-5/5.1 contract
        # (``not_found``) and it keeps a 51-DOI sweep at two requests.
        if missing and not _cancelled(cancel_event) and (
                breaker.openalex_tripped or openalex_failed or records):
            if _relay_batch(client, missing, records, breaker,
                            polite_delay=polite_delay, cancel_event=cancel_event):
                answered = True

        if _cancelled(cancel_event):
            break

        if not answered:
            # A transport/HTTP failure is *not* evidence that the work is missing.
            # Leave every row in this batch pending and let the next run ask again.
            transient_errors += 1
            if polite_delay and not _wait_delay(polite_delay, cancel_event):
                break
            continue

        for row in batch:
            key = normalize_doi(row["doi"]) or ""
            record = records.get(key)
            if record is None:
                _mark_bib(db, int(row["id"]), "adopt_bib_enriched", "not_found")
                not_found += 1
                continue
            bib = dict(record.get("bib") or {})
            family = None
            authors = bib.get("authors") or []
            if authors:
                family = extract_first_author_family(authors)
            # Stage A of the DOI guard: the DOI may have been lifted out of a
            # reference list, so the remote source is describing *another* paper.
            # When the file's own name and the incoming record disagree about both
            # the surname and the title, the merge is refused and the work is
            # flagged instead of being silently re-labelled. Every relay goes
            # through this same gate — a free source is not a trusted source.
            verdict = metadata_guard.check(
                metadata_guard.from_filename(row["rel_path"] or ""),
                metadata_guard.Record(author=family,
                                      year=record.get("publication_year"),
                                      title=record.get("title")))
            if verdict.mismatch:
                _mark_mismatch(db, int(row["id"]), verdict)
                mismatched += 1
                continue
            bib["adopt_bib_enriched"] = True
            kind = record.get("type")
            _merge_work(db, doi=key,
                        title=(record.get("title") or row["title"]),
                        family=(row["first_author_family"] or family),
                        year=record.get("publication_year"),
                        kind=_kind_of(kind) if kind else row["kind"],
                        bib=bib)
            enriched += 1

        if on_progress is not None:
            try:
                on_progress({"phase": "B1", "enriched": enriched, "not_found": not_found,
                             "mismatched": mismatched, "total": total,
                             "processed": min(start + BATCH_SIZE, total),
                             "openalex_quota_exhausted": breaker.openalex_tripped,
                             "sources_used": breaker.sources_used(),
                             "current_item": (batch[-1]["title"] or batch[-1]["doi"])})
            except Exception:  # noqa: BLE001
                pass
        if polite_delay and start + BATCH_SIZE < total:
            if not _wait_delay(polite_delay, cancel_event):
                break

    return {"enriched": enriched, "not_found": not_found, "total": total,
            "mismatched": mismatched, "transient_errors": transient_errors,
            "asked": len(pending),
            "openalex_quota_exhausted": breaker.openalex_tripped,
            "openalex_quota_reason": breaker.openalex_reason,
            "sources_used": breaker.sources_used(),
            "cancelled": bool(cancel_event and cancel_event.is_set())}


# --------------------------------------------------------------------------- #
# B2 — DOI lookup for works that have none
# --------------------------------------------------------------------------- #


def _openalex_candidates(client, title: str, *, polite_delay: float = 0.2,
                         quota: QuotaState | None = None, cancel_event=None) -> tuple:
    query = urllib.parse.urlencode({"search": title, "per-page": "5",
                                    "select": "doi,title,publication_year,authorships"})
    status, payload = _openalex_get(
        client, _with_identity_params("%s?%s" % (OPENALEX_WORKS, query)),
        quota=quota, polite_delay=polite_delay, cancel_event=cancel_event)
    if status != 200 or not isinstance(payload, dict):
        return [], status
    out = []
    for item in payload.get("results") or []:
        doi = normalize_doi((item or {}).get("doi"))
        if not doi or not (item.get("title") or ""):
            continue
        names = [((authorship or {}).get("author") or {}).get("display_name")
                 for authorship in item.get("authorships") or []]
        names = [str(name) for name in names if name]
        family = extract_first_author_family(names) if names else None
        out.append({"doi": doi, "title": item.get("title"),
                    "year": item.get("publication_year"),
                    "first_author_family": family, "source": "openalex"})
    return out, status


def _crossref_candidates(client, title: str, *, polite_delay: float = 0.2,
                         cancel_event=None) -> tuple:
    query = urllib.parse.urlencode({"query.bibliographic": title, "rows": "5"})
    status, payload = _get_with_retry(
        client, _with_identity_params("%s?%s" % (CROSSREF_WORKS, query), openalex=False),
        polite_delay=polite_delay, cancel_event=cancel_event)
    if status != 200 or not isinstance(payload, dict):
        return [], status
    message = payload.get("message") or {}
    out = []
    for item in message.get("items") or []:
        titles = item.get("title") or []
        doi = normalize_doi(item.get("DOI"))
        if not doi or not titles:
            continue
        authors = item.get("author") or []
        family = extract_first_author_family(authors) if authors else None
        out.append({"doi": doi, "title": titles[0], "year": _year_from_date_parts(item),
                    "first_author_family": family, "source": "crossref"})
    return out, status


def _europepmc_candidates(client, title: str, *, polite_delay: float = 0.2,
                          cancel_event=None) -> tuple:
    """Europe PMC title search — free, no key, and strong on the life sciences."""
    query = urllib.parse.urlencode({
        "query": 'TITLE:"%s"' % _lucene_safe(title),
        "format": "json",
        "pageSize": "5",
    })
    status, payload = _get_with_retry(
        client, _with_identity_params("%s?%s" % (EUROPEPMC_SEARCH, query), openalex=False),
        polite_delay=polite_delay, cancel_event=cancel_event)
    if status != 200:
        return [], status
    out = []
    for item in _europepmc_payload_items(payload):
        doi = normalize_doi(item.get("doi") or item.get("DOI"))
        record_title = _strip_markup(item.get("title"))
        if not doi or not record_title:
            continue
        names = []
        for entry in ((item.get("authorList") or {}).get("author") or []):
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("fullName") or "").strip()
            if not name:
                name = " ".join(part for part in (
                    str(entry.get("lastName") or "").strip(),
                    str(entry.get("initials") or "").strip()) if part)
            if name:
                names.append(name)
        family = extract_first_author_family(names) if names else None
        year = item.get("pubYear")
        try:
            year = int(str(year)) if year not in (None, "") else None
        except (TypeError, ValueError):
            year = None
        out.append({"doi": doi, "title": record_title, "year": year,
                    "first_author_family": family, "source": "europepmc"})
    return out, status


def _best_candidate(candidates: list, *, title: str, family: str | None,
                    year: int | None) -> tuple:
    best, best_score = None, 0.0
    for candidate in candidates:
        score = score_candidate(candidate, title=title, family=family, year=year)
        if score > best_score:
            best, best_score = candidate, score
    return best, best_score


def score_candidate(candidate: dict, *, title: str, family: str | None,
                    year: int | None) -> float:
    """Return the confidence score, or 0.0 when any hard gate fails."""
    similarity = dofe.title_similarity(candidate.get("title") or "", title or "")
    if similarity < TITLE_SIMILARITY_THRESHOLD:
        return 0.0
    if year is not None and candidate.get("year") is not None:
        if abs(int(candidate["year"]) - int(year)) > 1:
            return 0.0
    if family:
        other = (candidate.get("first_author_family") or "").strip().casefold()
        if not other or other != family.strip().casefold():
            return 0.0
    return round(similarity, 4)


def _migrate_work(db, source_id: int, target_id: int) -> None:
    """Move every link and evidence row, then drop the placeholder work row."""
    with db.tx() as conn:
        rows = conn.execute(
            "SELECT file_id, library_id, is_primary, status FROM work_files"
            " WHERE work_id = ?", (source_id,)).fetchall()
        for row in rows:
            conn.execute(
                "INSERT OR IGNORE INTO work_files (work_id, file_id, library_id,"
                " is_primary, status) VALUES (?, ?, ?, ?, ?)",
                (target_id, row["file_id"], row["library_id"], row["is_primary"],
                 row["status"]))
        conn.execute("DELETE FROM work_files WHERE work_id = ?", (source_id,))
        conn.execute("UPDATE identity_evidence SET work_id = ? WHERE work_id = ?",
                     (target_id, source_id))
        conn.execute("DELETE FROM works WHERE id = ?", (source_id,))


def _link_evidence(db, work_id: int, doi: str, candidate: dict, score: float) -> None:
    stamp = _utc_now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO identity_evidence (work_id, method, evidence_json, created_at)"
            " VALUES (?, 'MATCHED_BY_DOI', ?, ?)",
            (work_id, json.dumps({
                "adopt_method": "adopt_online_verified",
                "source": candidate.get("source"),
                "doi": doi,
                "title": candidate.get("title"),
                "year": candidate.get("year"),
                "similarity": score,
            }, ensure_ascii=False, sort_keys=True, default=str), stamp))


def resolve_missing_dois(db, library_id: str, *, client=None, cancel_event=None,
                         on_progress: Callable | None = None,
                         polite_delay: float = 0.2,
                         limit: int | None = None,
                         quota: QuotaState | None = None) -> dict:
    """Look up DOIs for un-identified works; refuse anything below the gate.

    ``cancel_event`` is re-checked before *every* source for *every* row: a
    cancelled row is left untouched (no ``not_found``, no ``unverified``), which
    is the only honest answer for a question we never finished asking.
    """
    client = client or UrllibJsonClient()
    breaker = quota if quota is not None else QuotaState()
    rows = db._conn.execute(
        "SELECT DISTINCT w.id, w.title, w.first_author_family, w.kind, w.bib_json"
        " FROM works w JOIN work_files wf ON wf.work_id = w.id"
        " WHERE wf.library_id = ? AND w.doi IS NULL ORDER BY w.id",
        (library_id,)).fetchall()

    pending = []
    for row in rows:
        title = (row["title"] or "").strip()
        bib = _bib_of(row)
        if bib.get("adopt_doi_lookup") in ("not_found", "unverified", True):
            continue
        if len(title) < 12 or _GENERIC_TITLE_RE.match(title):
            continue
        pending.append(row)
    if limit is not None:
        pending = pending[:max(0, int(limit))]

    resolved = unverified = not_found = transient_errors = 0
    review: list[dict] = []
    total = len(pending)
    for index, row in enumerate(pending):
        if _cancelled(cancel_event):
            break
        title = (row["title"] or "").strip()
        family = row["first_author_family"]
        bib = _bib_of(row)
        year = bib.get("year") if isinstance(bib.get("year"), int) else None

        # Attempted sources, in order. Only sources that were actually asked
        # contribute a status: a breaker-skipped OpenAlex is *not* a failure, so
        # it must not turn a clean ``not_found`` into a ``transient_error``.
        attempted: list[int] = []
        seen: list = []
        best, best_score = None, 0.0

        if not breaker.openalex_tripped:
            openalex_hits, openalex_status = _openalex_candidates(
                client, title, polite_delay=polite_delay, quota=breaker,
                cancel_event=cancel_event)
            if _cancelled(cancel_event):
                # Nothing is written for this row: a cancelled lookup is not a
                # verdict, and ``not_found``/``unverified`` would stick.
                break
            attempted.append(openalex_status)
            seen.extend(openalex_hits)
            best, best_score = _best_candidate(openalex_hits, title=title,
                                               family=family, year=year)
        # Wave 5.1: a source returning unrelated low-confidence hits is *not* a
        # reason to give up — Crossref often has the same work. Fall back
        # whenever no candidate passed the gate, not only when the list is empty.
        if best is None and not _cancelled(cancel_event):
            crossref_hits, crossref_status = _crossref_candidates(
                client, title, polite_delay=polite_delay, cancel_event=cancel_event)
            if _cancelled(cancel_event):
                break
            attempted.append(crossref_status)
            seen.extend(crossref_hits)
            best, best_score = _best_candidate(crossref_hits, title=title,
                                               family=family, year=year)
        if best is None and not _cancelled(cancel_event):
            europepmc_hits, europepmc_status = _europepmc_candidates(
                client, title, polite_delay=polite_delay, cancel_event=cancel_event)
            if _cancelled(cancel_event):
                break
            attempted.append(europepmc_status)
            seen.extend(europepmc_hits)
            best, best_score = _best_candidate(europepmc_hits, title=title,
                                               family=family, year=year)

        if _cancelled(cancel_event):
            break

        if best is None:
            if any(status != 200 for status in attempted):
                # Unknown, not absent: leave the row pending for the next run.
                transient_errors += 1
                if polite_delay and index + 1 < total:
                    if not _wait_delay(polite_delay, cancel_event):
                        break
                continue
            if seen:
                unverified += 1
                _mark_bib(db, int(row["id"]), "adopt_doi_lookup", "unverified")
                review.append({"work_id": int(row["id"]), "title": title,
                               "proposed_doi": seen[0]["doi"],
                               "similarity": 0.0, "reason": "low_confidence"})
            else:
                not_found += 1
                _mark_bib(db, int(row["id"]), "adopt_doi_lookup", "not_found")
            if polite_delay and index + 1 < total:
                if not _wait_delay(polite_delay, cancel_event):
                    break
            continue

        doi = best["doi"]
        breaker.note(str(best.get("source") or "crossref"), 1)
        existing = db.get_work_by_doi(doi)
        source_id = int(row["id"])
        if existing is not None and int(existing["id"]) != source_id:
            _merge_work(db, doi=doi, title=best.get("title") or title,
                        family=(family or best.get("first_author_family")),
                        year=best.get("year"), kind=row["kind"] or "ARTICLE",
                        bib={"adopt_doi_lookup": "verified"})
            _migrate_work(db, source_id, int(existing["id"]))
            _link_evidence(db, int(existing["id"]), doi, best, best_score)
        else:
            with db.tx() as conn:
                conn.execute("UPDATE works SET doi = ?, updated_at = ? WHERE id = ?",
                             (doi, _utc_now(), source_id))
            _merge_work(db, doi=doi, title=best.get("title") or title,
                        family=(family or best.get("first_author_family")),
                        year=best.get("year"), kind=row["kind"] or "ARTICLE",
                        bib={"adopt_doi_lookup": "verified"})
            _link_evidence(db, source_id, doi, best, best_score)
        resolved += 1

        if on_progress is not None:
            try:
                on_progress({"phase": "B2", "resolved": resolved,
                             "unverified": unverified, "not_found": not_found,
                             "total": total, "processed": index + 1,
                             "openalex_quota_exhausted": breaker.openalex_tripped,
                             "sources_used": breaker.sources_used(),
                             "current_item": title})
            except Exception:  # noqa: BLE001
                pass
        if polite_delay and index + 1 < total:
            if not _wait_delay(polite_delay, cancel_event):
                break

    return {"resolved": resolved, "unverified": unverified, "not_found": not_found,
            "transient_errors": transient_errors,
            "total": total, "candidates": review,
            "openalex_quota_exhausted": breaker.openalex_tripped,
            "openalex_quota_reason": breaker.openalex_reason,
            "sources_used": breaker.sources_used(),
            "cancelled": bool(cancel_event and cancel_event.is_set())}


__all__ = [
    "BATCH_SIZE",
    "CROSSREF_WORKS",
    "DATACITE_DOIS",
    "EUROPEPMC_SEARCH",
    "OPENALEX_WORKS",
    "PAYWALL_STATUSES",
    "PROVIDERS",
    "QUOTA_STATUSES",
    "ProviderBreaker",
    "QuotaState",
    "TITLE_SIMILARITY_THRESHOLD",
    "TRANSIENT_STATUSES",
    "UrllibJsonClient",
    "enrich_doi_bibliography",
    "resolve_missing_dois",
    "score_candidate",
]
