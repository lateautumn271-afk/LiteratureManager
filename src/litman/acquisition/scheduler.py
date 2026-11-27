"""Deterministic acquisition simulation. This module has no I/O ports."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import heapq

SOURCES = ("SIM_A", "SIM_B")
LIVE_SOURCES = ("OPENALEX",)
SECOND_NS = 1_000_000_000
ELIGIBLE = frozenset(("ACCEPTED", "DUP_IN_HISTORY"))
OUTCOMES = frozenset(("CANDIDATE", "NO_CANDIDATE", "UNAVAILABLE", "RETRYABLE"))
TERMINAL = frozenset(("CANDIDATE_PENDING_VALIDATION", "ALL_SOURCES_FAILED", "CANCELLED"))
FLAGS = {"read_only": True, "authoritative": False, "verified_archived": "NOT_CHECKED"}


class SimError(ValueError):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)


@dataclass(frozen=True)
class QueueItem:
    item_id: str
    doi: str | None
    disposition: str


@dataclass(frozen=True)
class Batch:
    target: str
    batch_id: str
    queue_sha256: str
    preview_sha256: str
    items: tuple[QueueItem, ...]


@dataclass(frozen=True)
class Policy:
    global_limit: int = 2
    source_limits: tuple[int, int] = (1, 1)
    intervals: tuple[int, int] = (2, 1)
    timeout: int = 4
    retries: int = 1
    backoff: int = 2
    sources: tuple[str, ...] = SOURCES

    def __post_init__(self):
        if (self.sources not in (SOURCES, LIVE_SOURCES) or not 1 <= self.global_limit <= 8
                or len(self.source_limits) != len(self.sources) or len(self.intervals) != len(self.sources)
                or not all(1 <= limit <= 8 for limit in self.source_limits)
                or not all(0 <= limit <= 16 for limit in self.intervals)
                or not 1 <= self.timeout <= 16 or not 0 <= self.retries <= 2
                or not 1 <= self.backoff <= 16):
            raise SimError("E_POLICY", "无效的模拟调度配置。")


@dataclass(frozen=True)
class Reply:
    kind: str
    delay: int
    reason: str = ""
    retry_after: int = 0
    candidate: str | None = None


class SimProvider:
    """Prevalidated pure lookup; a missing fixture is an explicit no-candidate reply."""

    def __init__(self, profile):
        if not isinstance(profile, dict) or set(profile) - set(SOURCES):
            raise SimError("E_SIM_FIXTURE", "无效的来源表。")
        self.script = {}
        for source, cases in profile.items():
            if not isinstance(cases, dict) or len(cases) > 64:
                raise SimError("E_SIM_FIXTURE", "无效的来源夹具。")
            for doi, steps in cases.items():
                if not isinstance(steps, list) or not 1 <= len(steps) <= 3:
                    raise SimError("E_SIM_FIXTURE", "无效的模拟尝试序列。")
                normalized = []
                for step in steps:
                    try:
                        reply = Reply(**step)
                    except (TypeError, ValueError) as exc:
                        raise SimError("E_SIM_FIXTURE", "无效的模拟回执。") from exc
                    if (reply.kind not in OUTCOMES or type(reply.delay) is not int
                            or not 1 <= reply.delay <= 32 or type(reply.retry_after) is not int
                            or not 0 <= reply.retry_after <= 32
                            or not isinstance(reply.reason, str) or len(reply.reason) > 48
                            or (reply.candidate is not None and
                                (not isinstance(reply.candidate, str) or len(reply.candidate) > 64))
                            or (reply.kind == "CANDIDATE") != bool(reply.candidate)
                            or (reply.retry_after and reply.kind != "RETRYABLE")):
                        raise SimError("E_SIM_FIXTURE", "无效的模拟回执字段。")
                    normalized.append(reply)
                self.script[source, doi] = tuple(normalized)

    def plan(self, source, doi, attempt):
        replies = self.script.get((source, doi), self.script.get((source, "*"), ()))
        if 1 <= attempt <= len(replies):
            return replies[attempt - 1]
        return Reply("NO_CANDIDATE", 1, "NO_CANDIDATE")


@dataclass
class Job:
    batch: Batch
    item: QueueItem
    status: str = "PENDING"
    source_index: int = 0
    tries: int = 0
    attempts: int = 0
    ready_tick: int = 0
    reason: str = ""
    candidate: str | None = None
    history: list[tuple[str, str]] = field(default_factory=list)
    sources: tuple[str, ...] = SOURCES

    @property
    def key(self):
        return self.batch.target, self.batch.batch_id, self.item.item_id

    @property
    def source(self):
        return self.sources[self.source_index] if self.source_index < len(self.sources) else None


@dataclass(frozen=True)
class Attempt:
    ticket: int
    job: Job
    source: str
    deadline: int


class Scheduler:
    def __init__(self, provider, policy=Policy(), *, monotonic_start=None):
        self.live = monotonic_start is not None
        if self.live != (policy.sources == LIVE_SOURCES and provider is None):
            raise SimError("E_ACQ_DOMAIN", "调度时钟与来源不一致。")
        if self.live and (type(monotonic_start) is not int or monotonic_start < 0):
            raise SimError("E_ACQ_CLOCK", "单调时钟无效。")
        self.provider = provider
        self.policy = policy
        self.tick = monotonic_start if self.live else 0
        self.paused = False
        self.jobs = {}
        self.batches = {}
        self.active = {}
        self.replies = []
        self.next_source_tick = dict.fromkeys(policy.sources, self.tick)
        self.events = []
        self.ticket = 0

    def record(self, kind, job=None, **fields):
        if len(self.events) >= 2048:
            raise SimError("E_SIM_BUDGET", "模拟事件达到上限。")
        stamp = "monotonic_ns" if self.live else "tick"
        event = {"seq": len(self.events) + 1, stamp: self.tick, "event": kind}
        if job is not None:
            event.update(target=job.batch.target, batch_id=job.batch.batch_id,
                         item_id=job.item.item_id, doi=job.item.doi)
        event.update(fields)
        self.events.append(event)

    def admit(self, batch):
        identity = batch.target, batch.batch_id
        if identity in self.batches:
            raise SimError("E_SIM_DUP_BATCH", "本批已载入。")
        pending = [Job(batch, item, sources=self.policy.sources)
                   for item in batch.items if item.disposition in ELIGIBLE]
        if len(self.jobs) + len(pending) > 64 or len(self.batches) >= 8:
            raise SimError("E_SIM_BUDGET", "模拟批次或任务达到上限。")
        self.batches[identity] = batch
        for item in batch.items:
            if item.disposition not in ELIGIBLE:
                self.record("EXCLUDED", target=batch.target, batch_id=batch.batch_id,
                            item_id=item.item_id, disposition=item.disposition)
        for job in pending:
            self.jobs[job.key] = job
            self.record("QUEUED", job, disposition=job.item.disposition)

    def set_paused(self, paused):
        if self.paused != paused:
            self.paused = paused
            self.record("PAUSED" if paused else "RESUMED")

    def cancel(self, batch):
        for job in self.jobs.values():
            if job.batch == batch and job.status not in TERMINAL:
                job.status = "CANCELLED"
                job.reason = "USER_CANCELLED"
                self.record("CANCELLED", job, reason=job.reason)

    @property
    def finished(self):
        return all(job.status in TERMINAL for job in self.jobs.values()) and not self.active and not self.replies

    def advance(self, tick):
        if self.live or type(tick) is not int or tick != self.tick + 1 or tick > 512:
            raise SimError("E_SIM_CLOCK", "模拟时钟必须逐 tick 单调推进。")
        self.tick = tick
        for attempt in tuple(self.active.values()):
            if self.tick >= attempt.deadline:
                self.finish(attempt, Reply("RETRYABLE", 1, "TIMEOUT"))
        while self.replies and self.replies[0][0] <= self.tick:
            _, _, attempt, reply = heapq.heappop(self.replies)
            if self.active.get(attempt.job.key) is not attempt:
                self.record("LATE_IGNORED", attempt.job, source=attempt.source, ticket=attempt.ticket)
            else:
                self.finish(attempt, reply)
        if not self.paused:
            self.dispatch_ready()

    def set_monotonic(self, now):
        if not self.live or type(now) is not int or now < self.tick:
            raise SimError("E_ACQ_CLOCK", "单调时钟域或顺序不符。")
        self.tick = now

    def claim_live(self, now, *, deadline=None):
        self.set_monotonic(now)
        if self.paused or deadline is not None and now >= deadline:
            return []
        return self.dispatch_ready(deadline=deadline)

    def settle_live(self, attempt, reply, now):
        """Accept a completion only after the worker has stopped."""
        self.set_monotonic(now)
        if self.active.get(attempt.job.key) is not attempt:
            self.record("LATE_IGNORED", attempt.job, source=attempt.source, ticket=attempt.ticket)
            return False
        if now >= attempt.deadline and attempt.job.status != "CANCELLED":
            self.record("LATE_IGNORED", attempt.job, source=attempt.source, ticket=attempt.ticket)
            self.finish(attempt, Reply("RETRYABLE", 1, "TIMEOUT"))
            return False
        pending = attempt.job.status != "CANCELLED"
        self.finish(attempt, reply)
        return pending

    def units(self, duration):
        return duration * SECOND_NS if self.live else duration

    def dispatch_ready(self, *, deadline=None):
        claimed = []
        occupancy = Counter(attempt.source for attempt in self.active.values())
        for job in self.jobs.values():
            if job.status not in {"PENDING", "WAIT_RETRY"} or job.ready_tick > self.tick:
                continue
            src = job.source
            idx = job.source_index
            reason = ("GLOBAL_CAP" if len(self.active) >= self.policy.global_limit else
                      "SOURCE_CAP" if occupancy[src] >= self.policy.source_limits[idx] else
                      "SOURCE_RATE" if self.tick < self.next_source_tick[src] else "")
            if reason:
                if job.reason != reason:
                    self.record("DISPATCH_WAIT", job, source=src, reason=reason,
                                global_in_flight=len(self.active), source_in_flight=occupancy[src],
                                **{"source_ready_ns" if self.live else "source_ready_tick":
                                   self.next_source_tick[src]})
                if job.status != "WAIT_RETRY":
                    job.reason = reason
                continue
            self.ticket += 1
            job.tries += 1
            job.attempts += 1
            job.status = "TRYING"
            job.reason = ""
            cutoff = self.tick + self.units(self.policy.timeout)
            attempt = Attempt(self.ticket, job, src, min(cutoff, deadline) if deadline is not None else cutoff)
            if not self.live:
                reply = self.provider.plan(src, job.item.doi, job.tries)
                heapq.heappush(self.replies, (self.tick + reply.delay, attempt.ticket, attempt, reply))
            self.active[job.key] = attempt
            occupancy[src] += 1
            self.next_source_tick[src] = self.tick + self.units(self.policy.intervals[idx])
            self.record("ATTEMPT_STARTED", job, source=src, ticket=attempt.ticket, attempt=job.tries,
                        global_in_flight=len(self.active), source_in_flight=occupancy[src],
                        **{"deadline_ns" if self.live else "deadline": attempt.deadline})
            claimed.append(attempt)
        return claimed

    def finish(self, attempt, reply):
        job = attempt.job
        del self.active[job.key]
        ids = {"source": attempt.source, "ticket": attempt.ticket}
        self.record("SLOT_RELEASED", job, **ids)
        if job.status == "CANCELLED":
            self.record("LATE_IGNORED", job, **ids)
            return
        if reply.kind == "CANDIDATE":
            job.status = "CANDIDATE_PENDING_VALIDATION"
            job.candidate = reply.candidate
            job.reason = ""
            self.record(job.status, job, candidate=job.candidate, **ids, **FLAGS)
            return
        job.reason = reply.reason or reply.kind
        job.history.append((attempt.source, job.reason))
        self.record("SOURCE_FAILED", job, reason=job.reason, **ids)
        if reply.retry_after:
            self.next_source_tick[attempt.source] = max(self.next_source_tick[attempt.source],
                                                        self.tick + self.units(reply.retry_after))
        if reply.kind == "RETRYABLE" and job.tries <= self.policy.retries:
            delay = max(min(32, self.policy.backoff * 2 ** (job.tries - 1)), reply.retry_after)
            job.ready_tick = self.tick + self.units(delay)
            job.status = "WAIT_RETRY"
            self.record("RETRY_SCHEDULED", job, reason=job.reason, **ids,
                        **{"ready_at_ns" if self.live else "ready_tick": job.ready_tick})
        else:
            job.source_index += 1
            job.tries = 0
            if job.source is None:
                job.status = "ALL_SOURCES_FAILED"
                self.record(job.status, job, reason=job.reason, **FLAGS)
            else:
                job.status = "PENDING"
                job.ready_tick = self.tick
                self.record("FALLBACK", job, previous_source=attempt.source, source=job.source)
