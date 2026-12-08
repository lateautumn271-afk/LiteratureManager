"""One place where a long job says how far along it is, and one way to stop it.

Before Wave 12 each long operation invented its own progress shape:
``AdoptManager`` kept a dict behind a lock, the plan endpoint blocked the request
until it was finished, and applying 1,248 moves gave the browser nothing at all
until the last one landed. This module is the shared answer.

Design notes that matter:

* **Worker threads, not tasks.** Planning walks a 15k-file tree and applying
  fsyncs on exFAT; both block for minutes. A ``threading.Thread`` per job keeps
  the event loop free and lets the job keep a real database connection.
* **Snapshots, not subscriptions.** Every mutation bumps a revision counter and
  the SSE handler compares revisions. No callback registry means no dead
  listeners, no lock ordering between the loop and the workers, and a client
  that disconnects costs nothing.
* **Header auth only.** ``EventSource`` cannot send ``X-Litman-Token``, and
  putting a session token in a query string is how tokens end up in logs. The
  stream is therefore consumed with ``fetch()`` + ``ReadableStream``, which can
  send the header, and the middleware keeps its single rule.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from aiohttp import web

STATES = ("queued", "running", "paused", "done", "cancelled", "error")
TERMINAL = frozenset({"done", "cancelled", "error"})

#: ``progress`` for anything still moving; the rest map one-to-one.
#: ``paused`` is *not* terminal: the worker thread is alive and waiting, so the
#: stream keeps the connection open and a resume is still possible.
_EVENT_OF_STATE = {
    "queued": "progress",
    "running": "progress",
    "paused": "progress",
    "done": "done",
    "cancelled": "cancelled",
    "error": "error",
}

DEFAULT_POLL_SECONDS = 0.1
DEFAULT_HEARTBEAT_SECONDS = 15.0


class TaskCancelled(RuntimeError):
    """Raised by a worker that noticed ``cancel_event`` and stopped early."""

    code = "E_TASK_CANCELLED"


#: How long ``wait_if_paused`` sleeps between checks. Short enough that a cancel
#: frees a paused worker promptly, long enough not to spin a core.
PAUSE_POLL_SECONDS = 0.05


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class TaskRunner:
    """Thread-safe registry of background jobs and their progress."""

    def __init__(self, *, keep_finished: int = 24,
                 poll_seconds: float = DEFAULT_POLL_SECONDS,
                 heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS) -> None:
        self._lock = threading.Lock()
        self._tasks: dict[str, dict] = {}
        self._order: list[str] = []
        self._threads: dict[str, threading.Thread] = {}
        self._cancels: dict[str, threading.Event] = {}
        #: One gate per *pausable* task: set = running, clear = paused. Tasks that
        #: never asked to be pausable have no entry here at all.
        self._pauses: dict[str, threading.Event] = {}
        self._keep_finished = max(1, int(keep_finished))
        self._poll_seconds = max(0.01, float(poll_seconds))
        self._heartbeat_seconds = max(0.05, float(heartbeat_seconds))

    # -- read-only knobs for the SSE handler --------------------------------

    @property
    def poll_seconds(self) -> float:
        return self._poll_seconds

    @property
    def heartbeat_seconds(self) -> float:
        return self._heartbeat_seconds

    # -- lifecycle ----------------------------------------------------------

    def start(self, kind: str, worker: Callable[..., Any],
              *, library_id: str | None = None, total: int | None = None,
              message: str = "", cancellable: bool = True,
              pausable: bool = False) -> dict:
        """Run ``worker(emit, cancel_event)`` on a thread; return the first snapshot.

        ``emit`` takes a partial dict (``phase`` / ``done`` / ``total`` /
        ``current_item`` / ``message`` / ``meta``) and merges it into the
        snapshot. Fields omitted by the worker keep their previous value, so a
        phase change does not have to restate ``done``.

        ``pausable=True`` opts the worker into a third argument:
        ``worker(emit, cancel_event, wait_if_paused)``. The default stays
        ``False`` so every existing two-argument worker keeps working untouched
        — a pause button on a job that cannot pause is worse than no button.
        """
        task_id = uuid.uuid4().hex
        cancel = threading.Event()
        pause_event = threading.Event()
        pause_event.set()  # "set" means running; paused clears it
        record = {
            "task_id": task_id,
            "kind": str(kind or "task"),
            "library_id": library_id,
            "state": "queued",
            "phase": "queued",
            "done": 0,
            "total": int(total) if total is not None else None,
            "current_item": None,
            "message": str(message or ""),
            "cancellable": bool(cancellable),
            "cancelled": False,
            "pausable": bool(pausable),
            "meta": {},
            "result": None,
            "error": None,
            "started_at": _utc_now(),
            "finished_at": None,
            "_t0": time.monotonic(),
            "_t1": None,
            "revision": 0,
        }
        with self._lock:
            self._tasks[task_id] = record
            self._order.append(task_id)
            self._cancels[task_id] = cancel
            if record["pausable"]:
                self._pauses[task_id] = pause_event
            self._prune()
            snapshot = self._public(record)
        thread = threading.Thread(
            target=self._run, name="litman-task-%s" % record["kind"], daemon=True,
            args=(task_id, worker, cancel, pause_event, record["pausable"]))
        with self._lock:
            self._threads[task_id] = thread
        thread.start()
        return snapshot

    def _run(self, task_id: str, worker, cancel: threading.Event,
             pause_event: threading.Event, pausable: bool) -> None:
        def emit(update: dict | None = None, **fields) -> None:
            payload = dict(update or {})
            payload.update(fields)
            self.update(task_id, **payload)

        def wait_if_paused() -> bool:
            """Block while paused; ``False`` means "stop, the job was cancelled".

            Polling instead of a single blocking ``wait()`` is deliberate: a
            cancel must free the worker even if nobody ever resumes it, and
            ``cancel()`` sets the same event for exactly that reason.
            """
            if cancel.is_set():
                return False
            while not pause_event.wait(PAUSE_POLL_SECONDS):
                if cancel.is_set():
                    return False
            return not cancel.is_set()

        try:
            self.update(task_id, state="running", phase="start")
            result = worker(emit, cancel, wait_if_paused) if pausable else worker(emit, cancel)
        except TaskCancelled:
            self._finish(task_id, "cancelled")
        except Exception as exc:  # noqa: BLE001 - a task must never kill the app
            self._finish(task_id, "error", error=getattr(exc, "code", None) or type(exc).__name__,
                         message=str(exc)[:400] or type(exc).__name__)
        else:
            # A worker that noticed the cancel itself still returns its partial
            # payload; keep it. ``done`` would have retconned a stopped job into
            # a completed one, so the state stays ``cancelled``.
            self._finish(task_id, "cancelled" if cancel.is_set() else "done", result=result)

    def update(self, task_id: str, **fields) -> dict | None:
        """Merge partial progress. ``done``/``total``/``current_item`` are explicit."""
        with self._lock:
            record = self._tasks.get(task_id)
            if record is None:
                return None
            if record["state"] in TERMINAL:
                return self._public(record)
            for key in ("phase", "current_item", "message"):
                if key in fields and fields[key] is not None:
                    record[key] = fields[key]
            if "done" in fields and fields["done"] is not None:
                record["done"] = max(0, int(fields["done"]))
            if "total" in fields and fields["total"] is not None:
                record["total"] = max(0, int(fields["total"]))
            if isinstance(fields.get("meta"), dict):
                # Shallow merge: a batch job republishes file_index/ref_done every
                # tick, and restating the whole map would be wasteful and racy.
                record["meta"].update(fields["meta"])
            if fields.get("cancelled"):
                record["cancelled"] = True
            if fields.get("state") in ("running", "queued"):
                record["state"] = fields["state"]
            record["revision"] += 1
            return self._public(record)

    def _finish(self, task_id: str, state: str, *, result=None, error=None,
                message: str | None = None) -> None:
        with self._lock:
            record = self._tasks.get(task_id)
            if record is None:
                return
            record["state"] = state
            record["result"] = result
            record["error"] = error
            record["finished_at"] = _utc_now()
            record["_t1"] = time.monotonic()
            if state == "cancelled":
                record["cancelled"] = True
            if message:
                record["message"] = message
            if state == "done" and record["total"]:
                record["done"] = record["total"]
            if state == "done" and record["phase"] in ("queued", "start"):
                record["phase"] = "done"
            record["revision"] += 1

    # -- queries ------------------------------------------------------------

    def snapshot(self, task_id: str) -> dict | None:
        with self._lock:
            record = self._tasks.get(task_id)
            return self._public(record) if record is not None else None

    def active(self) -> list:
        with self._lock:
            return [self._public(self._tasks[task_id]) for task_id in self._order
                    if task_id in self._tasks
                    and self._tasks[task_id]["state"] not in TERMINAL]

    def recent(self) -> list:
        with self._lock:
            return [self._public(self._tasks[task_id]) for task_id in self._order
                    if task_id in self._tasks]

    def busy(self, *, kind: str | None = None, library_id: str | None = None) -> dict | None:
        """The first unfinished task matching the filter, or ``None``."""
        for snapshot in self.active():
            if kind is not None and snapshot["kind"] != kind:
                continue
            if library_id is not None and snapshot["library_id"] != library_id:
                continue
            return snapshot
        return None

    def cancel(self, task_id: str) -> bool:
        """Ask a worker to stop. Idempotent; ``False`` once it is already over."""
        with self._lock:
            record = self._tasks.get(task_id)
            if record is None or record["state"] in TERMINAL:
                return False
            if not record["cancellable"]:
                return False
            event = self._cancel_event(task_id)
            pause_event = self._pauses.get(task_id)
            record["cancelled"] = True
            record["message"] = record["message"] or "cancelling"
            record["revision"] += 1
        if event is not None:
            event.set()
        # A paused worker is parked inside ``wait_if_paused``. Without this the
        # cancel would sit in the queue until someone happened to resume the job.
        if pause_event is not None:
            pause_event.set()
        return True

    def pause(self, task_id: str) -> bool:
        """Freeze a pausable running task. ``False`` when it cannot be paused.

        The worker is *not* interrupted mid-write: it only blocks at the next
        ``wait_if_paused()`` checkpoint, which is exactly the guarantee the
        worker author opted into by passing ``pausable=True``.
        """
        with self._lock:
            record = self._tasks.get(task_id)
            if record is None or record["state"] in TERMINAL:
                return False
            if not record["pausable"] or record["cancelled"]:
                return False
            if record["state"] != "running":
                return False
            event = self._pauses.get(task_id)
            if event is None:
                return False
            event.clear()
            record["state"] = "paused"
            record["revision"] += 1
            return True

    def resume(self, task_id: str) -> bool:
        """Let a paused task continue. ``False`` when it was not paused."""
        with self._lock:
            record = self._tasks.get(task_id)
            if record is None or record["state"] in TERMINAL:
                return False
            if record["state"] != "paused" or record["cancelled"]:
                return False
            event = self._pauses.get(task_id)
            if event is not None:
                event.set()
            record["state"] = "running"
            record["revision"] += 1
            return True

    def cancel_event(self, task_id: str) -> threading.Event | None:
        with self._lock:
            return self._cancel_event(task_id)

    def _cancel_event(self, task_id: str) -> threading.Event | None:
        return self._cancels.get(task_id)

    def wait(self, task_id: str, timeout: float | None = None) -> dict | None:
        """Block until the task is terminal (tests and CLI callers only)."""
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        while True:
            with self._lock:
                record = self._tasks.get(task_id)
                if record is None:
                    return None
                if record["state"] in TERMINAL:
                    return self._public(record)
            if deadline is not None and time.monotonic() >= deadline:
                return self.snapshot(task_id)
            time.sleep(0.02)

    # -- internals ----------------------------------------------------------

    def _prune(self) -> None:
        finished = [task_id for task_id in self._order
                    if task_id in self._tasks and self._tasks[task_id]["state"] in TERMINAL]
        for task_id in finished[:max(0, len(finished) - self._keep_finished)]:
            self._tasks.pop(task_id, None)
            self._threads.pop(task_id, None)
            self._cancels.pop(task_id, None)
            self._pauses.pop(task_id, None)
            with contextlib.suppress(ValueError):
                self._order.remove(task_id)

    @staticmethod
    def _public(record: dict) -> dict:
        elapsed_ms = int(((record["_t1"] if record["_t1"] is not None else time.monotonic())
                          - record["_t0"]) * 1000)
        total, done = record["total"], record["done"]
        percent = None
        if total:
            percent = int(round(min(done, total) * 100.0 / total))
        cancelled = bool(record["cancelled"])
        eta_ms = None
        # A cancelled job is winding down, not progressing: any ETA would be a
        # lie the user can see ticking.
        if (record["state"] == "running" and not cancelled and total
                and percent is not None and done > 0 and total > done):
            eta_ms = int(elapsed_ms * (total - done) / done)
        return {
            "task_id": record["task_id"],
            "kind": record["kind"],
            "library_id": record["library_id"],
            "state": record["state"],
            "phase": record["phase"],
            "done": done,
            "total": total,
            "percent": percent,
            "current_item": record["current_item"],
            "message": record["message"],
            "elapsed_ms": elapsed_ms,
            "eta_ms": eta_ms,
            "cancellable": record["cancellable"] and record["state"] not in TERMINAL,
            "cancelled": cancelled,
            "pausable": bool(record.get("pausable")) and record["state"] not in TERMINAL,
            "paused": record["state"] == "paused",
            "meta": dict(record.get("meta") or {}),
            "result": record["result"],
            "error": record["error"],
            "started_at": record["started_at"],
            "finished_at": record["finished_at"],
            "revision": record["revision"],
        }


#: The application key handlers use to reach the runner.
TASKS = web.AppKey("tasks", TaskRunner)


def _sse(event: str, payload: dict) -> bytes:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return ("event: %s\ndata: %s\n\n" % (event, body)).encode("utf-8")


def add_routes(app, runner: TaskRunner) -> None:
    """Mount ``/api/tasks/*``. Called from ``server.app.create_app``."""
    app[TASKS] = runner

    def _json(payload: dict, status: int = 200):
        return web.json_response(payload, status=status,
                                 headers={"Cache-Control": "no-store"})

    async def _active(request):
        return _json({"ok": True, "tasks": runner.active()})

    async def _one(request):
        snapshot = runner.snapshot(request.match_info["task_id"])
        if snapshot is None:
            return _json({"ok": False, "error": "E_TASK_MISSING"}, 404)
        return _json({"ok": True, "task": snapshot})

    async def _cancel(request):
        task_id = request.match_info["task_id"]
        snapshot = runner.snapshot(task_id)
        if snapshot is None:
            return _json({"ok": False, "error": "E_TASK_MISSING"}, 404)
        if snapshot["state"] in TERMINAL:
            return _json({"ok": True, "cancelled": False, "task": snapshot})
        if not snapshot["cancellable"]:
            return _json({"ok": False, "error": "E_TASK_NOT_CANCELLABLE",
                          "task": snapshot}, 409)
        runner.cancel(task_id)
        return _json({"ok": True, "cancelled": True, "task": runner.snapshot(task_id)}, 202)

    async def _pause(request):
        """``POST /api/tasks/{id}/pause`` — 202 when it actually froze."""
        task_id = request.match_info["task_id"]
        snapshot = runner.snapshot(task_id)
        if snapshot is None:
            return _json({"ok": False, "error": "E_TASK_MISSING"}, 404)
        if snapshot["state"] in TERMINAL:
            return _json({"ok": True, "paused": False, "task": snapshot})
        if not snapshot["pausable"]:
            return _json({"ok": False, "error": "E_TASK_NOT_PAUSABLE",
                          "task": snapshot}, 409)
        started = runner.pause(task_id)
        current = runner.snapshot(task_id) or snapshot
        return _json({"ok": True, "paused": current["paused"] is True, "task": current},
                     202 if started else 200)

    async def _resume(request):
        """``POST /api/tasks/{id}/resume`` — 202 when a paused task restarted."""
        task_id = request.match_info["task_id"]
        snapshot = runner.snapshot(task_id)
        if snapshot is None:
            return _json({"ok": False, "error": "E_TASK_MISSING"}, 404)
        resumed = runner.resume(task_id)
        current = runner.snapshot(task_id) or snapshot
        return _json({"ok": True, "resumed": resumed, "task": current},
                     202 if resumed else 200)

    async def _events(request):
        task_id = request.match_info["task_id"]
        if runner.snapshot(task_id) is None:
            return _json({"ok": False, "error": "E_TASK_MISSING"}, 404)
        response = web.StreamResponse(status=200, headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        })
        await response.prepare(request)
        revision = -1
        pinged = time.monotonic()
        try:
            while True:
                snapshot = runner.snapshot(task_id)
                if snapshot is None:
                    break
                if snapshot["revision"] != revision:
                    revision = snapshot["revision"]
                    await response.write(_sse(_EVENT_OF_STATE.get(snapshot["state"], "progress"),
                                              snapshot))
                if snapshot["state"] in TERMINAL:
                    break
                if time.monotonic() - pinged >= runner.heartbeat_seconds:
                    pinged = time.monotonic()
                    await response.write(b": ping\n\n")
                await asyncio.sleep(runner.poll_seconds)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            with contextlib.suppress(Exception):
                await response.write_eof()
        return response

    router = app.router
    router.add_get("/api/tasks/active", _active)
    router.add_get("/api/tasks/{task_id}", _one)
    router.add_get("/api/tasks/{task_id}/events", _events)
    router.add_post("/api/tasks/{task_id}/cancel", _cancel)
    router.add_post("/api/tasks/{task_id}/pause", _pause)
    router.add_post("/api/tasks/{task_id}/resume", _resume)


__all__ = ["PAUSE_POLL_SECONDS", "STATES", "TASKS", "TERMINAL", "TaskCancelled",
           "TaskRunner", "add_routes"]
