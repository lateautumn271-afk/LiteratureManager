"""网页 AI 抓取的后台轮询状态机（Wave 54，``search_web_cdp`` 的私有辅助模块）。

每 2 秒轮询一次、最长 5 分钟、可取消/覆盖；检测到闭合标记且连续两次（间隔
≥1.5 秒）``content_hash`` 稳定 → 解析 → ``verify_ai_search_result`` 服务端强制
验真写入 ``DiscoverySessionStore``，状态 ``imported`` 并附 ``session_id``。
"""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from .search_ai import (parse_ai_search_response, read_search_brief,
                        update_search_brief_submission)
from .search_engine import ensure_params, verify_ai_search_result

WEB_AI_POLL_SECONDS = 2.0
WEB_AI_MAX_WAIT_SECONDS = 300.0
WEB_AI_STABLE_GAP_SECONDS = 1.5
WEB_AI_STATUSES = ("idle", "sending", "waiting", "generating", "need_human",
                   "captcha_required", "verifying", "imported", "error")
_FATAL_CAPTURE_ERRORS = ("E_CDP_UNREACHABLE", "E_CDP_NON_LOOPBACK", "E_CDP_PORT",
                         "E_CHROME_PORT_FORBIDDEN", "E_CDP_CLOSED")


def content_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def capture_payload(status: str, **extra) -> dict:
    payload = {"status": status, "raw_text": "", "has_end_marker": False,
               "content_hash": ""}
    payload.update(extra)
    return payload


def _default_capture():
    from .search_web_cdp import capture_response_from_web_ai

    return capture_response_from_web_ai


class WebAiWatchManager:
    """网页 AI 抓取状态机：每 2 秒轮询、最长 5 分钟；哈希连续两次稳定才导入。"""

    def __init__(self, portable_root=None, *, port: int = 9333, site=None,
                 params=None, cdp_factory=None, capture_fn=None, verify_fn=None,
                 store=None, poll_seconds: float = WEB_AI_POLL_SECONDS,
                 max_wait_seconds: float = WEB_AI_MAX_WAIT_SECONDS,
                 stable_gap_seconds: float = WEB_AI_STABLE_GAP_SECONDS,
                 sleep_fn=None, clock_fn=None, settings=None, http_get=None,
                 http_get_json=None) -> None:
        self.portable_root = (Path(portable_root).expanduser()
                              if portable_root is not None else None)
        self.port = int(port)
        self.site = site if isinstance(site, dict) else str(site or "")
        self.params = params
        self.cdp_factory = cdp_factory
        self.capture_fn = capture_fn
        self.verify_fn = verify_fn
        self.store = store
        self.poll_seconds = float(poll_seconds)
        self.max_wait_seconds = float(max_wait_seconds)
        self.stable_gap_seconds = float(stable_gap_seconds)
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.settings = settings
        self.http_get = http_get
        self.http_get_json = http_get_json
        self._task = None
        self._generation = 0
        self._target_id = ""
        self.brief_id = ""
        self._reset("idle")

    # -- 状态 ---------------------------------------------------------------
    def _reset(self, status: str) -> None:
        self.status = status
        self.session_id = ""
        self.url = ""
        self.content_hash = ""
        self.has_end_marker = False
        self.parse_mode = ""
        self.error = ""
        self.detail = ""
        self.result = None
        self.brief_id = ""
        self.baseline_hash = ""
        self._last_hash = ""
        self._last_hash_at = None

    def set_status(self, status: str, *, error: str = "", detail: str = "") -> dict:
        if status not in WEB_AI_STATUSES:
            status = "error"
        self.status = status
        if error:
            self.error = str(error)
        if detail:
            self.detail = str(detail)
        return self.snapshot()

    def snapshot(self) -> dict:
        site_id = self.site.get("id", "") if isinstance(self.site, dict) else self.site
        return {"ok": True, "status": self.status, "session_id": self.session_id,
                "url": self.url, "site_id": site_id, "error": self.error,
                "detail": self.detail, "content_hash": self.content_hash,
                "has_end_marker": bool(self.has_end_marker),
                "parse_mode": self.parse_mode, "result": self.result,
                "brief_id": self.brief_id,
                "running": bool(self._task is not None and not self._task.done())}

    # -- 生命周期 -----------------------------------------------------------
    def start(self, *, port: int | None = None, site=None, params=None,
              target_id: str = "", cdp_factory=None, brief_id: str = "",
              baseline_hash: str = "") -> dict:
        """启动（或覆盖）后台轮询；旧任务立刻作废，新任务从 ``waiting`` 开始。

        ``baseline_hash`` 是发送前页面里已有答案块的哈希：复用同一对话时旧回答
        仍留在页面上，命中它的抓取结果一律跳过，不会把上一轮答案当成新回答导入。
        """
        self._cancel_task()
        if port is not None:
            self.port = int(port)
        if site is not None:
            self.site = site
        if params is not None:
            self.params = params
        if cdp_factory is not None:
            self.cdp_factory = cdp_factory
        self._target_id = str(target_id or "")
        self._reset("waiting")
        self.brief_id = str(brief_id or "")
        self.baseline_hash = str(baseline_hash or "")
        self._generation += 1
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.status = "error"
            self.error = "E_NO_EVENT_LOOP"
            self.detail = "WebAiWatchManager.start() 必须在事件循环里调用"
            return self.snapshot()
        self._task = loop.create_task(self._watch(self._generation))
        return self.snapshot()

    def _cancel_task(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()

    async def cancel(self) -> dict:
        """取消轮询并回到 ``idle``（状态机没有 cancelled 档）。"""
        self._generation += 1
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._reset("idle")
        return self.snapshot()

    async def wait(self, timeout: float | None = None) -> dict:
        """测试与 CLI 用：等当前轮询任务结束（或到点）。"""
        task = self._task
        if task is None:
            return self.snapshot()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        return self.snapshot()

    # -- 内部 ---------------------------------------------------------------
    def _capture_kwargs(self) -> dict:
        return {"target_id": self._target_id, "site": self.site, "port": self.port,
                "cdp_factory": self.cdp_factory}

    def _resolve_params(self):
        params = self.params
        if params is None and self.portable_root is not None:
            brief = read_search_brief(self.portable_root)
            if brief is not None:
                params = brief.get("params")
        if params is None:
            raise ValueError("缺少检索参数")
        stored = ensure_params(params)
        if self.params is None:
            self.params = params
        return stored

    async def _watch(self, generation: int) -> None:
        sleep = self.sleep_fn or asyncio.sleep
        loop = asyncio.get_running_loop()
        clock = self.clock_fn or loop.time
        deadline = clock() + self.max_wait_seconds
        capture = self.capture_fn or _default_capture()
        while self._generation == generation:
            if clock() >= deadline:
                self.set_status("error", error="E_WEB_AI_TIMEOUT",
                                detail="等待网页 AI 回答超时（%d 秒）" % int(self.max_wait_seconds))
                return
            try:
                captured = await capture(**self._capture_kwargs())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单次抓取失败不拖垮轮询
                captured = capture_payload("error", error="E_WEB_AI_CAPTURE",
                                           detail=str(exc)[:300])
            if self._generation != generation:
                return
            captured = captured if isinstance(captured, dict) else {}
            status = str(captured.get("status") or "waiting")
            self.url = str(captured.get("url") or self.url)
            if status in ("need_human", "captcha_required"):
                self.set_status(status, detail=str(captured.get("detail") or ""),
                                error="E_WEB_AI_NEED_HUMAN" if status == "need_human"
                                else "E_WEB_AI_CAPTCHA")
                return
            if status == "captured":
                digest = str(captured.get("content_hash")
                             or content_hash(str(captured.get("raw_text") or "")))
                if self.baseline_hash and digest == self.baseline_hash:
                    # 复用同一对话时页面里还留着上一轮的闭合块：它不是新回答。
                    self.content_hash = digest
                    self.has_end_marker = False
                    self._last_hash = ""
                    self._last_hash_at = None
                    self.set_status("waiting")
                    await sleep(self.poll_seconds)
                    continue
                self.content_hash = digest
                self.has_end_marker = True
                now = clock()
                if (digest == self._last_hash and self._last_hash_at is not None
                        and (now - self._last_hash_at) >= self.stable_gap_seconds):
                    self.set_status("verifying")
                    await self._import(captured, generation)
                    return
                if digest != self._last_hash:
                    self._last_hash = digest
                    self._last_hash_at = now
                self.set_status("generating")
            elif status == "generating":
                self.content_hash = str(captured.get("content_hash") or "")
                self.has_end_marker = False
                self.set_status("generating")
            elif captured.get("error") in _FATAL_CAPTURE_ERRORS:
                self.set_status("error", error=str(captured.get("error")),
                                detail=str(captured.get("detail") or ""))
                return
            else:
                self.has_end_marker = False
                self.set_status("waiting")
            await sleep(self.poll_seconds)

    async def _import(self, captured: dict, generation: int) -> None:
        raw_text = str(captured.get("raw_text") or "")
        parsed = parse_ai_search_response(raw_text)
        self.parse_mode = parsed["parse_mode"]
        self.result = {"summary": parsed["summary"], "cnki_query": parsed["cnki_query"],
                       "items": len(parsed["items"]), "warnings": parsed["warnings"]}
        if not parsed["items"] and not parsed["summary"]:
            self.set_status("error", error="E_WEB_AI_PARSE",
                            detail="抓取到的回答里没有可解析的候选文献")
            return
        try:
            params = self._resolve_params()
            store = self.store
            if store is None and self.portable_root is not None:
                from ..pipeline.discovery_store import DiscoverySessionStore

                store = DiscoverySessionStore(self.portable_root)
            if store is None:
                raise ValueError("缺少会话库 store")
            verify = self.verify_fn or verify_ai_search_result
            outcome = await asyncio.to_thread(
                verify, parsed, params, store=store, settings=self.settings,
                http_get=self.http_get, http_get_json=self.http_get_json)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 验真/落盘失败折成稳定错误态
            self.set_status("error", error="E_WEB_AI_VERIFY", detail=str(exc)[:300])
            return
        if self._generation != generation:
            return
        session_id = str((outcome or {}).get("session_id") or "")
        self.session_id = session_id
        if session_id and self.brief_id and self.portable_root is not None:
            try:
                update_search_brief_submission(self.portable_root, self.brief_id, session_id)
            except OSError:  # pragma: no cover - 写回失败不影响已落盘的会话
                pass
        self.result = {"session_id": session_id,
                       "summary": (outcome or {}).get("summary", parsed["summary"]),
                       "cnki_query": (outcome or {}).get("cnki_query", parsed["cnki_query"]),
                       "stats": (outcome or {}).get("stats") or {}}
        self.set_status("imported")


__all__ = [
    "WEB_AI_MAX_WAIT_SECONDS", "WEB_AI_POLL_SECONDS", "WEB_AI_STABLE_GAP_SECONDS",
    "WEB_AI_STATUSES", "WebAiWatchManager", "capture_payload", "content_hash",
]
