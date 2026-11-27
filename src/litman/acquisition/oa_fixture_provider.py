"""Finite offline OpenAlex fixtures projected through the frozen scheduler."""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
import hashlib
import json

from .scheduler import ELIGIBLE, Reply, SimError
from .oa_discovery import Budget, Request, Response, discover

EXPECTED = {"normal", "multi", "no_oa", "missing", "wrong_doi", "wrong_origin",
            "invalid_json", "missing_fields", "bad_type", "rate_seconds", "rate_date",
            "daily", "server", "timeout", "redirect", "late"}
DEMO = {"10.1234/alpha": ("multi",), "10.1234/beta": ("normal",)}
TRANSIENT = {"RATE_LIMITED", "SERVICE_UNAVAILABLE", "TIMEOUT", "TRANSPORT_ERROR"}


class FixtureUnavailable(RuntimeError):
    """M1A: the v0.4C workbench shell (backend/acq_input) is not part of litman yet."""


def _fixture_shell():
    """Lazy bridge to the v0.4C fixture shell; refuses clearly when absent."""
    try:
        from backend import ROOT, hold, read_limited
        from acq_input import FIXTURES
    except ImportError as exc:
        raise FixtureUnavailable(
            "offline fixture provider needs the v0.4C workbench shell; deferred to M1B"
        ) from exc
    return ROOT, hold, read_limited, FIXTURES


def load_cases():
    root, hold, read_limited, fixtures = _fixture_shell()
    cases_path = fixtures / "openalex_cases.json"
    with ExitStack() as stack:
        for folder in (root, root / "fixtures", fixtures):
            stack.enter_context(hold(folder, directory=True))
        f = stack.enter_context(hold(cases_path))
        raw = read_limited(f, 64 * 1024)
    doc = json.loads(raw.decode("utf-8"))
    if set(doc) != {"clock", "cases"} or set(doc["cases"]) != EXPECTED:
        raise SimError("E_OA_FIXTURE", "离线元数据夹具清单不符。")
    clock = datetime.fromisoformat(doc["clock"].replace("Z", "+00:00"))
    if clock.tzinfo is None:
        raise SimError("E_OA_FIXTURE", "夹具时钟缺少时区。")
    return doc["cases"], clock


class FixtureTransport:
    mode = "OFFLINE_FIXTURE"

    def __init__(self, fixture, history, name):
        self.fixture, self.history, self.name = fixture, history, name

    def get(self, origin, path, request, cancelled):
        case = self.fixture
        body = (case["raw"].encode("utf-8") if "raw" in case else
                json.dumps(case.get("body", {}), sort_keys=True, ensure_ascii=False).encode("utf-8"))
        effective_origin = case.get("origin", origin)
        self.history.append({"case": self.name, "method": "GET", "origin": origin, "path": path,
                             "actual_fixture_origin": effective_origin, "bytes": len(body),
                             "target": request.target, "batch_id": request.batch_id,
                             "item_id": request.item_id, "attempt": request.attempt,
                             "transport": self.mode})
        return Response(effective_origin, case.get("path", path), case["status"],
                        case.get("headers", {}), body, case["delay"], case.get("error"))


class FixtureProvider:
    def __init__(self, batch, cases, clock, *, script=None):
        self.batch, self.cases, self.clock = batch, cases, clock
        self.items = {item.doi: item for item in batch.items if item.disposition in ELIGIBLE}
        self.script = DEMO if script is None else script
        self.history = []
        self.pending_details = {}

    def plan(self, source, doi, attempt):
        if source != "SIM_A" or doi not in self.items:
            return Reply("NO_CANDIDATE", 1, "NO_OFFLINE_METADATA")
        names = self.script.get(doi, ())
        if attempt > len(names):
            return Reply("NO_CANDIDATE", 1, "NO_OFFLINE_METADATA")
        name = names[attempt - 1]
        item = self.items[doi]
        request = Request(doi, self.batch.target, self.batch.batch_id, item.item_id, attempt, Budget())
        value = discover(request, FixtureTransport(self.cases[name], self.history, name),
                         clock=lambda: self.clock, cancelled=lambda: False)
        if value.code == "CANDIDATES":
            material = "\0".join((self.batch.target, self.batch.batch_id, item.item_id, source,
                                 str(attempt), value.response_sha256))
            ref = hashlib.sha256(material.encode("utf-8")).hexdigest()
            self.pending_details[ref] = value
            return Reply("CANDIDATE", value.elapsed_ticks, candidate=ref)
        if value.code in TRANSIENT:
            return Reply("RETRYABLE", value.elapsed_ticks, value.code, value.retry_after)
        if value.code in {"NO_OA_CANDIDATE", "NOT_MATCHED"}:
            return Reply("NO_CANDIDATE", value.elapsed_ticks, value.code)
        return Reply("UNAVAILABLE", value.elapsed_ticks, value.code)

    def published(self, job, events):
        if job.status != "CANDIDATE_PENDING_VALIDATION" or job.candidate not in self.pending_details:
            return None
        value = self.pending_details[job.candidate]
        request = value.request
        scope = request.target, request.batch_id, request.item_id
        if scope != job.key or request.doi != job.item.doi:
            return None
        for event in reversed(events):
            if (event["event"] != "CANDIDATE_PENDING_VALIDATION" or event.get("candidate") != job.candidate
                    or event.get("source") != "SIM_A" or event.get("doi") != request.doi
                    or tuple(event.get(k) for k in ("target", "batch_id", "item_id")) != scope):
                continue
            ticket = event.get("ticket")
            if any(e["event"] == "ATTEMPT_STARTED" and e.get("ticket") == ticket
                   and e["seq"] < event["seq"] and e.get("attempt") == request.attempt
                   and e.get("source") == "SIM_A" and e.get("doi") == request.doi
                   and tuple(e.get(k) for k in ("target", "batch_id", "item_id")) == scope
                   for e in events):
                return value
        return None
