"""OpenAlex metadata contract. The only transport is the supplied callable."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
import re
import unicodedata
from urllib.parse import quote, urlsplit

ORIGIN = "https://api.openalex.org"
SELECT = "id,doi,display_name,publication_year,best_oa_location,locations"
MAX_BODY = 256 * 1024
MAX_LOCATIONS = 128
WORK_ID = re.compile(r"https://openalex\.org/W[1-9][0-9]*\Z")
SOURCE_ID = re.compile(r"https://openalex\.org/S[1-9][0-9]*\Z")
VERSION_ORDER = {"publishedVersion": 3, "acceptedVersion": 2, "submittedVersion": 1}
RATE_HEADERS = {"x-ratelimit-limit", "x-ratelimit-remaining",
                "x-ratelimit-credits-used", "x-ratelimit-reset"}


@dataclass(frozen=True)
class Budget:
    bytes: int = MAX_BODY
    elapsed_ticks: int = 32
    retry_wait: int = 32

    def __post_init__(self):
        if (type(self.bytes) is not int or not 1 <= self.bytes <= MAX_BODY
                or type(self.elapsed_ticks) is not int or not 1 <= self.elapsed_ticks <= 512
                or type(self.retry_wait) is not int or not 0 <= self.retry_wait <= 32):
            raise ValueError("invalid OA budget")


@dataclass(frozen=True)
class Request:
    doi: str
    target: str
    batch_id: str
    item_id: str
    attempt: int
    budget: Budget = Budget()


@dataclass(frozen=True)
class Response:
    origin: str
    path: str
    status: int | None
    headers: dict[str, str]
    body: bytes
    elapsed_ticks: int
    error: str | None = None


@dataclass(frozen=True)
class Location:
    location_id: str | None
    source_id: str
    source_name: str | None
    source_type: str | None
    landing_page_url: str | None
    pdf_url: str | None
    is_oa: bool
    license: str | None
    version: str | None


@dataclass(frozen=True)
class Discovery:
    request: Request
    code: str
    queried_at: str
    metadata_origin: str
    transport_mode: str
    http_status: int | None = None
    response_sha256: str | None = None
    elapsed_ticks: int = 1
    retry_after: int = 0
    rate: tuple[tuple[str, str], ...] = ()
    matched: bool = False
    work_id: str | None = None
    title: str | None = None
    year: int | None = None
    locations: tuple[Location, ...] = ()
    read_only: bool = True
    authoritative: bool = False
    verified_archived: str = "NOT_CHECKED"


def _controls(value):
    return any(unicodedata.category(ch) in {"Cc", "Cf", "Cs"} for ch in value)


def _text(value, limit):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("text field type")
    return "".join(ch for ch in value if unicodedata.category(ch) not in {"Cc", "Cf", "Cs"})[:limit]


def _doi(value):
    from litman.intake.doi import normalize_line

    if not isinstance(value, str) or not value or len(value) > 512 or _controls(value):
        raise ValueError("invalid DOI shape")
    if value.lower().startswith("https://doi.org/"):
        value = value[len("https://doi.org/"):]
    if (any(ch.isspace() for ch in value) or any(ch in value for ch in "\\?#")
            or any(piece in {"", ".", ".."} for piece in value.split("/"))):
        raise ValueError("invalid DOI path")
    items = normalize_line(value)
    expected = value.lower()
    if len(items) != 1 or items[0].reason_code is not None or items[0].key != expected:
        raise ValueError("DOI not an exact normalized token")
    return expected


def _url(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("URL field type")
    if (not value or len(value) > 2048 or _controls(value)
            or any(c.isspace() or c in "\\<>" for c in value)):
        return None
    try:
        parts = urlsplit(value)
        if (parts.scheme not in {"https", "http"} or not parts.hostname
                or parts.username is not None or parts.password is not None):
            return None
        if parts.port == 0:
            return None
    except ValueError:
        return None
    return value


def _object(pairs):
    document = dict(pairs)
    if len(document) != len(pairs):
        raise ValueError("duplicate JSON field")
    return document


def _json(raw):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


def _location(raw, expected):
    if not isinstance(raw, dict) or type(raw.get("is_oa")) is not bool:
        raise ValueError("location shape")
    landing = _url(raw.get("landing_page_url"))
    pdf = _url(raw.get("pdf_url"))
    license_code = _text(raw.get("license"), 48)
    version = _text(raw.get("version"), 48)
    location_id = _text(raw.get("id"), 256)
    loc_doi = raw.get("doi")
    if loc_doi is not None and _doi(loc_doi) != expected:
        return None
    source = raw.get("source")
    if source is not None and not isinstance(source, dict):
        raise ValueError("source field type")
    if not source or not raw["is_oa"] or not (landing or pdf):
        return None
    source_id = source.get("id")
    if not isinstance(source_id, str) or not SOURCE_ID.fullmatch(source_id):
        return None
    source_name = _text(source.get("display_name"), 200)
    source_type = _text(source.get("type"), 48)
    return Location(location_id, source_id, source_name, source_type, landing, pdf, True,
                    license_code, version)


def _locations(document, expected):
    rows = document.get("locations")
    if not isinstance(rows, list):
        raise ValueError("missing locations")
    if len(rows) > MAX_LOCATIONS:
        raise OverflowError("too many locations")
    best_raw = document.get("best_oa_location")
    best = _location(best_raw, expected) if best_raw is not None else None
    positions = [loc for raw in rows if (loc := _location(raw, expected)) is not None]
    if best:
        positions.insert(0, best)
    # Identity is a location claim. Conflicting license/version claims remain distinct.
    def key(loc):
        return (loc.source_id, loc.landing_page_url or "", loc.pdf_url or "",
                loc.version or "", loc.license or "")

    seen = set()
    unique = []
    for loc in positions:
        identity = key(loc)
        if identity not in seen:
            seen.add(identity)
            unique.append(loc)
    if len(unique) > MAX_LOCATIONS:
        raise OverflowError("too many merged locations")
    unique.sort(key=lambda x: (x is not best, -VERSION_ORDER.get(x.version, 0), x.pdf_url is None,
                               key(x)))
    return tuple(unique)


def _retry_after(header, now):
    if header is None or not isinstance(header, str) or len(header) > 100 or _controls(header):
        return 0
    header = header.strip()
    if header.isascii() and header.isdecimal():
        return int(header)
    try:
        target = parsedate_to_datetime(header)
        if target.tzinfo is None:
            return 0
        return max(0, math.ceil((target - now).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return 0


def discover(request, transport, *, clock, cancelled):
    now = clock()
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("clock must supply an aware datetime")
    stamp = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    def outcome(code, **fields):
        return Discovery(request, code, stamp, ORIGIN, transport.mode, **fields)

    if cancelled():
        return outcome("CANCELLED")
    try:
        if (request.target not in {"A", "B"} or request.doi != _doi(request.doi)
                or not isinstance(request.batch_id, str) or
                not re.fullmatch(r"[0-9a-f]{64}", request.batch_id)
                or not isinstance(request.item_id, str) or not 1 <= len(request.item_id) <= 100
                or _controls(request.item_id) or type(request.attempt) is not int or request.attempt < 1):
            return outcome("INVALID_REQUEST")
    except (TypeError, ValueError):
        return outcome("INVALID_REQUEST")
    path = "/works/doi:" + quote(request.doi, safe="/") + "?select=" + SELECT
    response = transport.get(ORIGIN, path, request, cancelled)
    if cancelled():
        return outcome("CANCELLED")
    if response.origin != ORIGIN or response.path != path:
        return outcome("UNTRUSTED_ORIGIN")
    if type(response.elapsed_ticks) is not int or not 1 <= response.elapsed_ticks <= 512:
        return outcome("INVALID_RESPONSE")
    fields = {"http_status": response.status, "elapsed_ticks": response.elapsed_ticks}
    if len(response.body) > request.budget.bytes:
        return outcome("RESPONSE_BUDGET", **fields)
    fields["response_sha256"] = hashlib.sha256(response.body).hexdigest()
    if response.elapsed_ticks >= request.budget.elapsed_ticks or response.error == "TIMEOUT":
        return outcome("TIMEOUT", **fields)
    if response.error:
        return outcome("TRANSPORT_ERROR", **fields)
    if type(response.status) is not int or not 100 <= response.status <= 599:
        return outcome("INVALID_RESPONSE", **fields)
    headers = {name.lower(): val for name, val in response.headers.items()}
    fields["rate"] = tuple(sorted((name, val) for name, val in headers.items()
                                  if name in RATE_HEADERS and isinstance(val, str)
                                  and re.fullmatch(r"[0-9]{1,16}", val)))
    status = response.status
    if status == 404:
        return outcome("NOT_MATCHED", **fields)
    if status in {401, 403}:
        return outcome("ACCESS_DENIED", **fields)
    if status == 400:
        return outcome("BAD_REQUEST", **fields)
    if 300 <= status < 400:
        return outcome("REDIRECT_REFUSED", **fields)
    if status == 429 or status >= 500:
        if status == 429:
            try:
                reason = _json(response.body).get("reason")
            except (UnicodeError, ValueError):
                reason = None
            if reason == "daily_budget":
                return outcome("DAILY_BUDGET", **fields)
        retry = _retry_after(headers.get("retry-after"), now)
        if retry > request.budget.retry_wait:
            return outcome("RETRY_BUDGET", **fields)
        return outcome("RATE_LIMITED" if status == 429 else "SERVICE_UNAVAILABLE",
                       retry_after=retry, **fields)
    if status != 200:
        return outcome("HTTP_ERROR", **fields)
    try:
        document = _json(response.body)
    except (UnicodeError, ValueError):
        return outcome("INVALID_JSON", **fields)
    try:
        work_id, value = document.get("id"), document.get("doi")
        if not isinstance(work_id, str) or not WORK_ID.fullmatch(work_id) or value is None:
            return outcome("INVALID_RESPONSE", **fields)
        if _doi(value) != request.doi:
            return outcome("DOI_MISMATCH", **fields)
        title = _text(document.get("display_name"), 300)
        year = document.get("publication_year")
        if year is not None and (type(year) is not int or not 0 <= year <= 9999):
            raise ValueError("publication year")
        locations = _locations(document, request.doi)
    except OverflowError:
        return outcome("RESPONSE_BUDGET", **fields)
    except (TypeError, ValueError):
        return outcome("INVALID_RESPONSE", **fields)
    return outcome("CANDIDATES" if locations else "NO_OA_CANDIDATE", matched=True,
                   work_id=work_id, title=title, year=year, locations=locations, **fields)
