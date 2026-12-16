"""知网（CNKI）CDP 后台任务管理器（P2 Wave 49A 自 cnki_cdp 拆出）。

``_CnkiTaskBase`` / ``CnkiEnrichManager`` / ``CnkiStage3Manager`` 及结果视图辅助，
继续沿用状态机、秒级中断、礼貌节流与"绝不占着数据库锁下载"的边界。
"""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from pathlib import Path

from litman.discovery.bib_record import (
    EXTERNAL_ID_PRIORITY,
    normalize_external_ids,
)
from litman.portable import (
    DEFAULT_CNKI_DELAY_MAX,
    DEFAULT_CNKI_DELAY_MIN,
    PortableConfig,
)
from litman.validation.identity import has_cjk

from .cdp_client import CdpClient, CdpError
from .cnki_parser import (
    BLOCK_CAPTCHA,
    BLOCK_LOGIN,
    BLOCK_PAYWALL,
    BLOCK_RATE_LIMIT,
    BUSY_STATES,
    CNKI_HOSTS,
    CNKI_SEARCH_URL,
    ENRICH_STAGING_NAME,
    INTERRUPT_SLICE,
    PDF_TIMEOUT,
    RENDER_POLL,
    RENDER_TIMEOUT,
    STAGING_DIRNAME,
    STATE_DONE,
    STATE_ERROR,
    STATE_IDLE,
    STATE_PAUSED,
    STATE_RUNNING,
    STATE_STOPPED,
    STATE_USER_PAUSED,
    STEP_ARCHIVING,
    STEP_CLICKING_PDF,
    STEP_DONE,
    STEP_IDLE,
    STEP_LOCATING,
    STEP_PAUSED,
    STEP_PAUSED_NEED_HUMAN,
    STEP_STOPPED,
    STEP_WAITING_DOWNLOAD,
    STEP_WAITING_INTERVAL,
    STEP_WAITING_RENDER,
    TITLE_MATCH_THRESHOLD,
    CnkiError,
    _block_or_none,
    _chrome_port,
    _config_for,
    _detail_of,
    _is_cnki_url,
    _looks_like_detail,
    _need_human,
    _pick_tab,
    _reason_of,
    _resolve_delays,
    _text,
    capture_cnki_tab,
    cnki_item_to_bib_record,
    cnki_search_url,
    detect_cnki_block_signal,
    is_cnki_candidate_item,
    parse_cnki_id_from_url,
    pick_cnki_match,
)
from .cnki_scripts import (
    JS_DETAIL,
    JS_DOWNLOAD_BUTTONS,
    JS_EXTRACT_SEARCH_RESULTS,
    JS_NEXT_PAGE,
    JS_PAGE_DIAGNOSTIC,
    JS_PAGE_NO,
    JS_SEARCH_ROWS,
    JS_SUBMIT_CNKI_SEARCH,
    _click_js,
    _eval_click,
)

# --------------------------------------------------------------------------- #
# 后台任务骨架（能力 B / C 共用）
# --------------------------------------------------------------------------- #


class _CnkiTaskBase:
    """一个串行单标签页后台任务的状态机 + 生命周期。

    约定（两个 Manager 逐字相同，界面因此只需要一套状态渲染）：

    * 同一时刻只允许一个 ``RUNNING`` / ``PAUSED_NEED_HUMAN``；
    * 暂停**不推进**游标——``resume`` 从"当前这一条"重来；
    * ``stop`` 是干净终止：取消任务、关掉 CDP 连接、状态落 ``STOPPED``；
    * 任何异常都落 ``ERROR`` 并留下 ``error`` 文本，不静默消失。
    """

    #: 子类覆盖：给状态快照用的名字（错误码前缀）。
    busy_code = "E_CNKI_BUSY"
    staging_prefix = ENRICH_STAGING_NAME

    def __init__(self, portable_root, *, config: PortableConfig | None = None,
                 cdp_factory=None, sleep_fn=None, port: int | None = None,
                 validator_backend=None) -> None:
        self.root = Path(portable_root).expanduser().resolve()
        self._config = config
        self._cdp_factory = cdp_factory
        self._sleep = sleep_fn
        self._port = port
        self._validator_backend = validator_backend
        self.state = STATE_IDLE
        self.error = ""
        self.run_id = ""
        self.delay_min = DEFAULT_CNKI_DELAY_MIN
        self.delay_max = DEFAULT_CNKI_DELAY_MAX
        self.pause_reason = ""
        self.pause_detail = ""
        self.current_index = 0
        self.completed = 0
        self._task: asyncio.Task | None = None
        self._stop_requested = False
        # V4.3.1 Wave 42A：秒级中断。所有"等一会儿"的地方都走
        # ``_interruptible_sleep``，它把长等待切成 ``INTERRUPT_SLICE`` 的片，每片
        # 之前先看这两个标志。用户点"停止"到状态落 STOPPED 因此不超过 0.1 秒，
        # 而不是等一个 45 秒的下载超时。
        self._user_paused = False
        self._step = STEP_IDLE

    # -- helpers -----------------------------------------------------------

    @property
    def config(self) -> PortableConfig:
        if self._config is None:
            self._config = _config_for(self.root)
        return self._config

    def set_config(self, config: PortableConfig | None) -> None:
        """设置页保存后立刻生效，不必重启。"""
        self._config = config

    def _sleep_fn(self):
        return self._sleep or asyncio.sleep

    # -- 秒级中断 ----------------------------------------------------------

    def _should_abort(self) -> str:
        """``""`` / ``"stop"`` / ``"pause"``：每个等待点都要问一次的问题。"""
        if self._stop_requested:
            return "stop"
        if self._user_paused:
            return "pause"
        return ""

    async def _interruptible_sleep(self, seconds: float) -> str:
        """切成 ``INTERRUPT_SLICE`` 的小片睡，任一片之前发现 stop/pause 就立刻返回。

        返回 ``""`` 表示睡满了；否则返回 ``"stop"`` / ``"pause"``，调用方据此收尾。
        这条路径是"点了停止要马上停"的全部秘密：45 秒的下载超时也是由它切成
        0.1 秒一片的，所以最坏延迟是 0.1 秒而不是 45 秒。
        """
        remaining = max(0.0, float(seconds or 0.0))
        sleep = self._sleep_fn()
        while remaining > 0:
            state = self._should_abort()
            if state:
                return state
            slice_ = min(INTERRUPT_SLICE, remaining)
            await sleep(slice_)
            remaining -= slice_
        return self._should_abort()

    def _set_step(self, step: str) -> None:
        self._step = step

    def _current_step(self) -> str:
        """状态优先于步骤：PAUSED/STOPPED/DONE 时不该再显示"正在下载"。"""
        if self.state == STATE_STOPPED:
            return STEP_STOPPED
        if self.state == STATE_DONE:
            return STEP_DONE
        if self.state == STATE_USER_PAUSED:
            return STEP_PAUSED
        if self.state == STATE_PAUSED:
            return STEP_PAUSED_NEED_HUMAN
        if self.state == STATE_IDLE:
            return STEP_IDLE
        return self._step or STEP_IDLE

    async def _wait_for_render(self, session, kind: str, *,
                               timeout: float | None = None,
                               submit_query: str = "") -> tuple:
        """轮询 ``JS_PAGE_DIAGNOSTIC`` 直到 DOM 真的渲染出来（最长 15 秒）。

        返回 ``(payload, why)``：``why == ""`` 表示可以继续；``"pause"`` / ``"stop"``
        是用户操作；``"need_human"`` 是页面弹了可见的验证码/登录框；``"timeout"``
        是 15 秒还没内容。用**轮数**而不是墙钟判超时——注入假 sleep 的测试因此也能
        正常收敛，而不会被真实的 ``monotonic()`` 拖住。

        ``submit_query`` 非空时（知网检索页）：前几轮结果行仍为 0、无遮罩、也无
        "没有找到"时，自动点一次知网检索按钮（按钮没点成再发一次 Enter 兜底），
        解决"导航后只填了检索框没触发检索"的空白页卡死；只尝试一次。
        """
        limit = max(1, int(round((timeout or RENDER_TIMEOUT) / RENDER_POLL)))
        payload: dict = {}
        submit_tried = False
        for tick in range(limit + 1):
            state = self._should_abort()
            if state:
                return payload, state
            diag = await session.eval_js(JS_PAGE_DIAGNOSTIC, await_promise=False)
            diag = diag if isinstance(diag, dict) else {}
            if diag.get("has_visible_overlay"):
                return diag, "need_human"
            if kind == "search":
                if diag.get("has_result_rows") or int(diag.get("result_row_count") or 0) > 0:
                    return diag, ""
                text = _text(diag.get("visible_text"))
                # 明确"零结果"也要立刻收敛：白等 15 秒不会让结果变出来。
                if "没有找到" in text or "无检索结果" in text or "0 条" in text:
                    return diag, ""
                # 诊断块一问三不知（老页面、选择器被改）时退回直接数行：多问一次
                # JS 很便宜，因为一个判据失灵就白等满 15 秒才是真的贵。
                rows = await session.eval_js(JS_SEARCH_ROWS, await_promise=False)
                if isinstance(rows, list) and rows:
                    return diag, ""
                if submit_query and not submit_tried and tick >= 2:
                    submit_tried = True
                    await self._submit_search_once(session)
            else:
                buttons = await session.eval_js(JS_DOWNLOAD_BUTTONS, await_promise=False)
                if isinstance(buttons, dict) and (buttons.get("pdf") or buttons.get("caj")):
                    return buttons, ""
            state = await self._interruptible_sleep(RENDER_POLL)
            if state:
                return payload, state
        return payload, "timeout"

    async def _submit_search_once(self, session) -> None:
        """空白检索页兜底：点一次知网检索按钮，未点成再发一次 Enter。"""
        submitted = False
        try:
            hit = await session.eval_js(JS_SUBMIT_CNKI_SEARCH, await_promise=False,
                                        user_gesture=True)
        except TypeError:
            try:
                hit = await session.eval_js(JS_SUBMIT_CNKI_SEARCH, await_promise=False)
            except (AttributeError, CdpError):
                return
        except (AttributeError, CdpError):
            return
        if isinstance(hit, dict):
            submitted = bool(hit.get("submitted"))
        if submitted:
            return
        base = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13}
        send = getattr(session, "send", None)
        if not callable(send):
            return
        try:
            await send("Input.dispatchKeyEvent", dict(base, type="keyDown", text="\r"),
                       timeout=15.0)
            await send("Input.dispatchKeyEvent", dict(base, type="keyUp"), timeout=15.0)
        except (AttributeError, TypeError, CdpError):
            return

    async def pause(self) -> dict:
        """用户主动暂停：立刻落 ``PAUSED``，后台协程在下一个检查点退出。"""
        if self.state != STATE_RUNNING:
            raise CnkiError("E_CNKI_NOT_RUNNING", "只有运行中的任务可以暂停")
        self._user_paused = True
        self.state = STATE_USER_PAUSED
        self.pause_reason = "user_paused"
        self.pause_detail = ""
        return self.snapshot()

    def _factory(self):
        return self._cdp_factory or (lambda number: CdpClient(number))

    def _client(self):
        return self._factory()(_chrome_port(self.config, self._port))

    def staging_root(self) -> Path:
        campus = _text(self.config.campus_lit_dir)
        base = Path(campus).expanduser() if campus else self.root
        return base / STAGING_DIRNAME

    def is_busy(self) -> bool:
        return self.state in BUSY_STATES

    def _begin(self, *, delay_min, delay_max) -> None:
        self.state = STATE_RUNNING
        self.error = ""
        self.pause_reason = ""
        self.pause_detail = ""
        self._stop_requested = False
        self._user_paused = False
        self._step = STEP_IDLE
        self.delay_min, self.delay_max = _resolve_delays(self.config, delay_min, delay_max)
        self.run_id = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:6]

    def _spawn(self, coro) -> None:
        self._task = asyncio.create_task(coro)

    async def aclose(self) -> None:
        """应用关停：取消任务并等它收尾。幂等。"""
        self._stop_requested = True
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - 关停时不追究
                pass
        self.state = STATE_STOPPED if self.state in BUSY_STATES else self.state

    async def stop(self) -> dict:
        self._stop_requested = True
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self.state = STATE_STOPPED
        self.pause_reason = ""
        self.pause_detail = ""
        return self.snapshot()

    async def _reap_task(self) -> None:
        """把上一轮协程收干净，再起新的一轮。

        ``pause()`` 只落状态、让协程自己在下一个检查点退出；如果用户暂停后立刻点
        "继续"，旧协程可能还挂在某个 ``await`` 上。两轮同时跑会双写 ``_results``，
        所以 resume 之前先把旧协程取消并等它真正结束，再重置状态起新一轮。
        """
        task, self._task = self._task, None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - 收尾时不追究
            pass

    def _pause(self, block: tuple, detail_extra: str = "") -> None:
        self.state = STATE_PAUSED
        self.pause_reason = block[0]
        self.pause_detail = (block[1] + (" " + detail_extra if detail_extra else "")).strip()
        self._step = STEP_PAUSED_NEED_HUMAN

    def _finish(self) -> None:
        if self._stop_requested:
            self.state = STATE_STOPPED
        elif self.state not in (STATE_PAUSED, STATE_USER_PAUSED):
            self.state = STATE_DONE

    # -- snapshot ----------------------------------------------------------

    def snapshot(self) -> dict:  # pragma: no cover - 子类实现
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# 能力 B：按需补查元数据
# --------------------------------------------------------------------------- #


class CnkiEnrichManager(_CnkiTaskBase):
    """会话内中文条目的知网补查（串行、单标签页、只在用户点了才跑）。"""

    busy_code = "E_CNKI_ENRICH_BUSY"

    def __init__(self, portable_root, *, config: PortableConfig | None = None,
                 store=None, cdp_factory=None, sleep_fn=None,
                 port: int | None = None) -> None:
        super().__init__(portable_root, config=config, cdp_factory=cdp_factory,
                         sleep_fn=sleep_fn, port=port)
        self._store = store
        self.session_id = ""
        self.total = 0
        self.enriched = 0
        self.skipped = 0
        self.failed = 0
        self.current_row_id = ""
        self.current_title = ""
        self._rows: list = []
        self._index = 0
        self._notes: list = []

    # -- store -------------------------------------------------------------

    def _store_for(self):
        if self._store is None:
            from litman.pipeline.discovery_store import DiscoverySessionStore

            self._store = DiscoverySessionStore(self.root)
        return self._store

    # -- selection ---------------------------------------------------------

    @staticmethod
    def _needs_enrich(record: dict) -> bool:
        """这条中文行还缺什么？缺就补，齐全就跳过。"""
        title = _text(record.get("title"))
        if not has_cjk(title):
            return False
        ids = dict(normalize_external_ids(record.get("external_ids")))
        if _text(record.get("confirmation_status")) != "confirmed":
            return True
        if not ids.get("cnki") or not _text(record.get("source_url")):
            return True
        if not _text(record.get("year")):
            return True
        if not _text(record.get("journal")) and not _text(record.get("institution")):
            return True
        return False

    def _select_rows(self, session_id: str, row_ids) -> list:
        store = self._store_for()
        wanted = {str(item) for item in (row_ids or []) if str(item or "").strip()}
        rows = []
        for record in store.all_rows(session_id):
            row_id = _text(record.get("row_id"))
            if not row_id:
                continue
            if wanted:
                if row_id in wanted:
                    rows.append(record)
                continue
            if self._needs_enrich(record):
                rows.append(record)
        return rows

    # -- lifecycle ---------------------------------------------------------

    async def start(self, session_id: str, *, row_ids=None, delay_min=None,
                    delay_max=None) -> dict:
        if self.is_busy():
            raise CnkiError(self.busy_code, "已有知网补查任务在运行或等待处理")
        store = self._store_for()
        session = store.get_session(session_id)
        if session is None:
            raise CnkiError("E_CNKI_SESSION_NOT_FOUND", str(session_id))
        rows = self._select_rows(session_id, row_ids)
        self.session_id = str(session_id)
        self._rows = rows
        self._index = 0
        self.total = len(rows)
        self.enriched = 0
        self.skipped = 0
        self.failed = 0
        self.completed = 0
        self.current_row_id = ""
        self.current_title = ""
        self._notes = []
        self._begin(delay_min=delay_min, delay_max=delay_max)
        if not rows:
            self.state = STATE_DONE
            self._notes.append("没有需要补查的中文条目")
            return self.snapshot()
        self._spawn(self._run())
        await asyncio.sleep(0)
        return self.snapshot()

    async def resume(self) -> dict:
        # 两种暂停都能继续：用户按的（PAUSED）与等人处理验证码的（PAUSED_NEED_HUMAN）。
        if self.state not in (STATE_PAUSED, STATE_USER_PAUSED):
            raise CnkiError("E_CNKI_NOT_PAUSED", "只有暂停中的任务可以继续")
        await self._reap_task()
        self.pause_reason = ""
        self.pause_detail = ""
        self._user_paused = False
        self.state = STATE_RUNNING
        self._stop_requested = False
        self._step = STEP_IDLE
        self._spawn(self._run())
        await asyncio.sleep(0)
        return self.snapshot()

    async def _run(self) -> None:
        try:
            client = self._client()
            async with client:
                try:
                    targets = await client.list_targets()
                except CdpError as exc:
                    raise CnkiError("E_CNKI_TAB_NOT_FOUND", exc.detail or exc.code) from None
                target = _pick_tab(targets, require_cnki=False)
                if target is None or not target.ws_url:
                    raise CnkiError("E_CNKI_TAB_NOT_FOUND",
                                    "请先在校园网 Chrome 打开知网任意页面")
                session = await client.connect_tab(target)
                while self._index < len(self._rows):
                    if self._stop_requested:
                        break
                    record = self._rows[self._index]
                    outcome = await self._enrich_one(session, record)
                    if outcome == "paused":
                        return  # 游标不动：resume 从这一条重来
                    self.completed += 1
                    if outcome == "ok":
                        self.enriched += 1
                    elif outcome == "failed":
                        self.failed += 1
                    else:
                        self.skipped += 1
                    self._index += 1
                    if self._index < len(self._rows):
                        await self._sleep_fn()(random.uniform(self.delay_min, self.delay_max))
            self._finish()
        except CnkiError as exc:
            if exc.code == "E_CNKI_NEED_HUMAN":
                self._pause((_reason_of(exc), _detail_of(exc)))
            else:
                self.state = STATE_ERROR
                self.error = "%s: %s" % (exc.code, exc.detail) if exc.detail else exc.code
        except asyncio.CancelledError:
            self.state = STATE_STOPPED
            raise
        except Exception as exc:  # noqa: BLE001 - 后台任务不能把异常丢进虚空
            self.state = STATE_ERROR
            self.error = "%s: %s" % (type(exc).__name__, exc)

    async def _enrich_one(self, session, record: dict) -> str:
        row_id = _text(record.get("row_id"))
        title = _text(record.get("title"))
        self.current_row_id = row_id
        self.current_title = title
        if not title:
            return "skip"
        await session.navigate(cnki_search_url(title), timeout=30.0)
        block = await _block_or_none(session)
        if block:
            self._pause(block, "第 %d 条（%s）" % (self._index + 1, title))
            return "paused"
        payload, why = await self._wait_for_render(session, "search", submit_query=title)
        if why in ("pause", "stop"):
            return "paused" if why == "pause" else "stopped"
        if why == "need_human":
            self._pause(_overlay_block(payload), "第 %d 条（%s）" % (self._index + 1, title))
            return "paused"
        rows = await session.eval_js(JS_SEARCH_ROWS, await_promise=False)
        match = pick_cnki_match(title, record.get("first_author_family")
                                or (record.get("authors") or [None])[0], rows)
        if match is None:
            self._notes.append("未找到高置信匹配：%s" % title)
            return "skip"
        if _text(match.get("url")):
            await session.navigate(_text(match.get("url")), timeout=30.0)
            block = await _block_or_none(session)
            if block:
                self._pause(block, "第 %d 条（%s）" % (self._index + 1, title))
                return "paused"
            detail = await session.eval_js(JS_DETAIL, await_promise=False)
            if isinstance(detail, dict) and _text(detail.get("title")):
                match = detail
        patch = self._patch_for(record, match)
        if not patch:
            return "skip"
        try:
            self._store_for().update_row(self.session_id, row_id, patch)
        except Exception as exc:  # noqa: BLE001 - 单行失败不拖垮整批
            self._notes.append("写回失败 %s：%s" % (row_id, exc))
            return "failed"
        return "ok"

    @staticmethod
    def _patch_for(record: dict, match: dict) -> dict:
        """只补空位（ADR-0002）：已有值一个都不覆盖，绝不用检索结果改写书目。"""
        raw: dict = {}
        try:
            raw = cnki_item_to_bib_record(match).to_dict()
        except ValueError:
            return {}
        if not raw.get("title"):
            return {}
        patch: dict = {}
        # 文本字段：目标为空才补。
        for key in ("journal", "institution", "issue", "volume", "pages",
                    "doc_type", "degree", "language", "source_url"):
            if not _text(record.get(key)) and _text(raw.get(key)):
                patch[key] = raw[key]
        if not record.get("year") and raw.get("year"):
            patch["year"] = raw["year"]
        ids = dict(normalize_external_ids(record.get("external_ids")))
        found = dict(raw.get("external_ids") or {})
        merged = dict(ids)
        for name in EXTERNAL_ID_PRIORITY:
            if not merged.get(name) and found.get(name):
                merged[name] = found[name]
        if merged != ids:
            patch["external_ids"] = merged
        if not record.get("first_author_family") and raw.get("first_author_family"):
            patch["first_author_family"] = raw["first_author_family"]
        if not record.get("authors") and raw.get("authors"):
            patch["authors"] = list(raw["authors"])
        # 身份完整（题名 + 作者 + 知网号）才升级为已确认——与 BibRecord 同一条判据。
        if _text(record.get("confirmation_status")) != "confirmed":
            merged_ids = dict(normalize_external_ids(
                patch.get("external_ids", record.get("external_ids"))))
            authors = record.get("authors") or patch.get("authors") or []
            if _text(record.get("title")) and authors and merged_ids.get("cnki"):
                patch["confirmation_status"] = "confirmed"
                patch["decided_by"] = "auto"
                patch["tier"] = "A"
        return patch

    def snapshot(self) -> dict:
        return {
            "ok": True,
            "state": self.state,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "total": self.total,
            "completed": self.completed,
            "enriched": self.enriched,
            "skipped": self.skipped,
            "failed": self.failed,
            "current_index": self._index,
            "current_row_id": self.current_row_id,
            "current_title": self.current_title,
            "pause_reason": self.pause_reason,
            "pause_detail": self.pause_detail,
            "delay_min": self.delay_min,
            "delay_max": self.delay_max,
            "notes": list(self._notes[-20:]),
            "error": self.error,
        }


# --------------------------------------------------------------------------- #
# 能力 C：Stage-3 确定性批量下 PDF
# --------------------------------------------------------------------------- #


class CnkiStage3Manager(_CnkiTaskBase):
    """Stage-3 未完成条目的知网 PDF 兜底：一条一条下、校验、归档。

    数据库锁只在"读候选清单"与"归档这一条"两个瞬间被持有——浏览器下载期间
    ``.litman.lock`` 必须空着，否则内嵌终端里的 ``export`` / ``manual-import``
    会一直吃到 ``E_DB_LOCKED``。
    """

    busy_code = "E_CNKI_STAGE3_BUSY"

    def __init__(self, portable_root, *, config: PortableConfig | None = None,
                 cdp_factory=None, sleep_fn=None, port: int | None = None,
                 validator_backend=None) -> None:
        super().__init__(portable_root, config=config, cdp_factory=cdp_factory,
                         sleep_fn=sleep_fn, port=port,
                         validator_backend=validator_backend)
        self.job_id: int | None = None
        self.library_id = ""
        self.total = 0
        self.archived = 0
        self.caj_only = 0
        self.need_review = 0
        self.failed = 0
        self.skipped = 0
        self.current_item: dict | None = None
        self._items: list = []
        self._results: list = []
        self._index = 0
        self._run_dir: Path | None = None

    # --候选 ---------------------------------------------------------------

    def _collect(self, job_id, library_id) -> tuple:
        """一次短连接读出候选清单，返回后锁已经放掉。"""
        from litman.reporting import collect_unresolved
        from litman.server import db_access

        with db_access.short_db(self.root) as database:
            resolved = _resolve_job_id(database, job_id, library_id)
            if resolved is None:
                raise CnkiError("E_CNKI_NO_JOB", "没有找到可处理的作业")
            payload = collect_unresolved(database, int(resolved))
        return int(resolved), payload

    async def start(self, *, job_id=None, library_id: str = "", job_item_ids=None,
                    delay_min=None, delay_max=None) -> dict:
        if self.is_busy():
            raise CnkiError(self.busy_code, "已有知网 Stage-3 任务在运行或等待处理")
        try:
            resolved, payload = await asyncio.to_thread(
                self._collect, job_id, library_id)
        except CnkiError:
            raise
        except Exception as exc:  # noqa: BLE001 - E_DB_LOCKED 等
            raise CnkiError(getattr(exc, "code", "E_CNKI_DB"),
                            getattr(exc, "detail", "") or str(exc)) from None
        wanted = {int(item) for item in (job_item_ids or []) if _is_int(item)}
        items = []
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            if wanted:
                if _is_int(item.get("job_item_id")) and int(item["job_item_id"]) in wanted:
                    items.append(item)
                continue
            if _text(item.get("error_code")) == "CAJ_ONLY":
                continue  # 上一轮已确认只有 CAJ：保留在未完成清单里，但不再白跑
            if is_cnki_candidate_item(item):
                items.append(item)
        if not items:
            raise CnkiError("E_CNKI_NO_CANDIDATES", "该作业没有可交给知网的中文条目")
        self.job_id = resolved
        self.library_id = _text(payload.get("library_id")) or _text(library_id)
        self._items = items
        self._results = []
        self._index = 0
        self.total = len(items)
        self.archived = self.caj_only = self.need_review = self.failed = self.skipped = 0
        self.completed = 0
        self.current_item = None
        self._begin(delay_min=delay_min, delay_max=delay_max)
        self._run_dir = self.staging_root() / ("%s_%s" % (self.staging_prefix, self.run_id))
        self._spawn(self._run())
        await asyncio.sleep(0)
        return self.snapshot()

    async def resume(self) -> dict:
        # 两种暂停都能继续：用户按的（PAUSED）与等人处理验证码的（PAUSED_NEED_HUMAN）。
        if self.state not in (STATE_PAUSED, STATE_USER_PAUSED):
            raise CnkiError("E_CNKI_NOT_PAUSED", "只有暂停中的任务可以继续")
        await self._reap_task()
        self.pause_reason = ""
        self.pause_detail = ""
        self._user_paused = False
        self.state = STATE_RUNNING
        self._stop_requested = False
        self._step = STEP_IDLE
        self._spawn(self._run())
        await asyncio.sleep(0)
        return self.snapshot()

    async def _run(self) -> None:
        try:
            client = self._client()
            async with client:
                try:
                    targets = await client.list_targets()
                except CdpError as exc:
                    raise CnkiError("E_CNKI_TAB_NOT_FOUND", exc.detail or exc.code) from None
                target = _pick_tab(targets, require_cnki=False)
                if target is None or not target.ws_url:
                    create = getattr(client, "create_tab", None)
                    if callable(create):
                        try:
                            target = await create(cnki_search_url(""))
                        except CdpError as exc:
                            raise CnkiError("E_CNKI_TAB_NOT_FOUND",
                                            exc.detail or exc.code) from None
                if target is None or not target.ws_url:
                    raise CnkiError("E_CNKI_TAB_NOT_FOUND",
                                    "请先在校园网 Chrome 打开知网任意页面")
                session = await client.connect_tab(target)
                while self._index < len(self._items):
                    if self._stop_requested:
                        break
                    if self._user_paused:
                        return  # pause() 已经把状态落成 PAUSED，这里只需退出协程
                    item = self._items[self._index]
                    self.current_item = _item_view(item)
                    outcome = await self._process(session, item, client=client)
                    if outcome in ("paused", "stopped"):
                        # 两种中止都不该被 _finish() 改写成 DONE：暂停保持 PAUSED，
                        # 停止保持 STOPPED（stop() 已经落好了，这里只是兜底）。
                        if outcome == "stopped" and self.state not in (
                                STATE_STOPPED, STATE_PAUSED, STATE_USER_PAUSED):
                            self.state = STATE_STOPPED
                        return
                    self.completed += 1
                    self._index += 1
                    if self._index < len(self._items):
                        self._set_step(STEP_WAITING_INTERVAL)
                        stopped = await self._interruptible_sleep(
                            random.uniform(self.delay_min, self.delay_max))
                        if stopped == "stop":
                            break
                        if stopped == "pause":
                            return
            self._finish()
        except CnkiError as exc:
            if exc.code == "E_CNKI_NEED_HUMAN":
                self._pause((_reason_of(exc), _detail_of(exc)))
            else:
                self.state = STATE_ERROR
                self.error = "%s: %s" % (exc.code, exc.detail) if exc.detail else exc.code
        except asyncio.CancelledError:
            self.state = STATE_STOPPED
            raise
        except Exception as exc:  # noqa: BLE001
            self.state = STATE_ERROR
            self.error = "%s: %s" % (type(exc).__name__, exc)

    async def _process(self, session, item: dict, *, client=None) -> str:
        item_id = item.get("job_item_id")
        title = _text(item.get("title"))
        # 暂停后 resume 会重跑同一条：复用已有那一行结果，不再追加第二条摘要。
        while len(self._results) <= self._index:
            self._results.append({"job_item_id": None, "work_key": "", "title": "",
                                  "status": "PENDING", "error_code": "",
                                  "archived_rel_path": ""})
        entry = self._results[self._index]
        entry.update({"job_item_id": item_id, "work_key": _text(item.get("work_key")),
                      "title": title, "status": "PENDING", "error_code": "",
                      "archived_rel_path": ""})

        url = _text(item.get("source_url") or item.get("landing_url"))
        if not _is_cnki_url(url):
            url = ""
        if not url:
            match = await self._locate(session, item)
            if isinstance(match, str):
                # ``_locate`` 只可能回两种中止态串：用户按的暂停与秒断的停止。
                if match in ("paused", "stopped"):
                    entry["status"] = "PAUSED" if match == "paused" else "STOPPED"
                    return match
            if not match:
                return self._land(entry, "FAILED", "E_CNKI_NO_DETAIL_URL")
            url = _text(match.get("url"))
        # 详情页的 ``#pdfDown`` 也是 XHR 渲染的：``loadEventFired`` 一到就读按钮
        # 只会拿到空对象，然后一路被判成 E_CNKI_NO_PDF_BUTTON。
        self._set_step(STEP_WAITING_RENDER)
        await session.navigate(url, timeout=30.0)
        payload, why = await self._wait_for_render(session, "detail")
        if why in ("pause", "stop"):
            entry["status"] = "PAUSED" if why == "pause" else "STOPPED"
            return "paused" if why == "pause" else "stopped"
        if why == "need_human":
            block = _overlay_block(payload)
            self._pause(block, "第 %d 条（%s）" % (self._index + 1, title))
            entry["status"] = "PAUSED"
            entry["error_code"] = block[0]
            return "paused"
        if why == "timeout":
            return self._land(entry, "FAILED", "E_CNKI_NO_PDF_BUTTON")
        buttons = payload if isinstance(payload, dict) else {}
        pdf_button = buttons.get("pdf") if isinstance(buttons.get("pdf"), dict) else None
        caj_button = buttons.get("caj") if isinstance(buttons.get("caj"), dict) else None
        if not pdf_button and caj_button:
            await self._mark_caj_only(item_id)
            self.caj_only += 1
            return self._land(entry, "CAJ_ONLY", "CAJ_ONLY")
        if not pdf_button:
            return self._land(entry, "FAILED", "E_CNKI_NO_PDF_BUTTON")

        self._set_step(STEP_CLICKING_PDF)
        directory = (self._run_dir or self.staging_root()) / (
            "item_%03d" % (self._index + 1))
        directory.mkdir(parents=True, exist_ok=True)
        await session.set_download_behavior(directory)
        before = _snapshot_files(directory)
        # 点击前先记下已存在的标签页：``#pdfDown`` 是 ``target="_blank"``，知网会
        # 新开一个标签页去下载；连下几篇后那个新标签页可能被换成拼图校验页，而
        # 原详情页一句提示都不会有。列标签页失败不该影响主流程，退化成空集。
        before_tab_ids: set = set()
        if client is not None:
            try:
                before_tab_ids = {str(target.id) for target in await client.list_targets()}
            except Exception:  # noqa: BLE001
                before_tab_ids = set()
        if not await _eval_click(session, _click_js(pdf_button)):
            return self._land(entry, "FAILED", "E_CNKI_CLICK_FAILED")
        block = await _block_or_none(session)
        if block:
            self._pause(block, "第 %d 条（%s）" % (self._index + 1, title))
            entry["status"] = "PAUSED"
            entry["error_code"] = block[0]
            return "paused"
        self._set_step(STEP_WAITING_DOWNLOAD)
        pdf, why = await self._wait_for_pdf(session, directory, before, title,
                                           client=client,
                                           before_tab_ids=before_tab_ids)
        if why in ("pause", "stop"):
            entry["status"] = "PAUSED" if why == "pause" else "STOPPED"
            return "paused" if why == "pause" else "stopped"
        if why == "need_human":
            entry["status"] = "PAUSED"
            entry["error_code"] = self.pause_reason or "E_CNKI_NEED_HUMAN"
            return "paused"
        if pdf is None:
            return self._land(entry, "FAILED", "E_CNKI_DOWNLOAD_TIMEOUT")
        _rename_download(pdf, _text(item.get("suggested_filename")))

        self._set_step(STEP_ARCHIVING)
        outcome = await asyncio.to_thread(self._archive, directory, item)
        if outcome.get("status") == "ARCHIVED":
            self.archived += 1
            return self._land(entry, "ARCHIVED", "",
                              archived_rel_path=_text(outcome.get("rel_path")))
        if outcome.get("status") == "NEED_REVIEW":
            self.need_review += 1
            return self._land(entry, "NEED_REVIEW", _text(outcome.get("error_code")))
        self.failed += 1
        return self._land(entry, "FAILED", _text(outcome.get("error_code")) or "E_ARCHIVE")

    async def _wait_for_pdf(self, session, directory: Path, before, title: str = "",
                            *, client=None, before_tab_ids=None) -> tuple:
        """分片等 PDF 落盘：每 0.25 秒看一次文件、一次页面有没有弹验证码。

        返回 ``(pdf_path_or_None, why)``；``why`` 的取值同 :meth:`_wait_for_render`，
        另有 ``"timeout"``。``Browser.setDownloadBehavior`` 已经把整个浏览器实例的
        下载接管到 ``directory``，所以新标签页 / 重定向触发的下载也落在同一个目录，
        这里的目录扫描对两者一视同仁。

        ``client`` / ``before_tab_ids`` 一起打开第二条观测线：点击 ``#pdfDown`` 会
        新开一个标签页，那个标签页若被换成 ``bar.cnki.net/bar/verify`` 的拼图校验页，
        **原详情页毫无提示**。只盯原标签页的话这里会白等 45 秒。所以每 4 轮（约 1
        秒）扫一次新出现的知网标签页，命中就立刻转 ``PAUSED_NEED_HUMAN`` 提醒用户去
        完成校验——绝不尝试绕过。
        """
        limit = max(1, int(round(PDF_TIMEOUT / RENDER_POLL)))
        # 根因 2：``stable`` 必须在循环外建一次、跨切片活下去。每轮新建一个空字典
        # 等于每 0.25 秒从零开始数文件大小，"两次采样一致"永远不可能成立——1.47 MB
        # 的 PDF 明明已经完整落盘，也要一路等到 45 秒报 E_CNKI_DOWNLOAD_TIMEOUT。
        stable: dict = {}
        for _tick in range(limit):
            state = self._should_abort()
            if state:
                return None, state
            if client is not None and _tick % 4 == 0:
                tab_block = await self._new_tab_block(client, before_tab_ids)
                if tab_block:
                    self._pause(tab_block, "第 %d 条（%s）" % (self._index + 1, title))
                    return None, "need_human"
            block = await _block_or_none(session)
            if block:
                self._pause(block, "第 %d 条（%s）" % (self._index + 1, title))
                return None, "need_human"
            try:
                pdf = await session.wait_for_new_pdf(
                    directory, before, timeout=RENDER_POLL,
                    poll_interval=RENDER_POLL, stable=stable)
            except TypeError:
                # 老替身只认 ``timeout``：它自己会在单次调用里采两次样，行为不变。
                pdf = await session.wait_for_new_pdf(
                    directory, before, timeout=RENDER_POLL)
            if pdf is not None:
                return pdf, ""
        return None, "timeout"

    async def _new_tab_block(self, client, before_tab_ids) -> tuple | None:
        """点击后**新出现**的知网标签页里有没有验证码/登录墙；返回 ``(reason, detail)``。

        只认 ``page``、只认知网域名、只认点击前不存在的 id：旧标签页（别的页面、
        扩展页、worker）一律不看，避免把一张早已开着的"verify"文档误判成拦截。
        """
        known = {str(item) for item in (before_tab_ids or ())}
        try:
            targets = await client.list_targets()
        except Exception:  # noqa: BLE001 - 列标签页失败不该打断下载等待
            return None
        for target in targets or ():
            if str(getattr(target, "target_type", "")) != "page":
                continue
            if str(getattr(target, "id", "")) in known:
                continue
            url = str(getattr(target, "url", "") or "")
            title = str(getattr(target, "title", "") or "")
            if not _is_cnki_url(url):
                continue
            block = detect_cnki_block_signal(url, title, "")
            if block:
                return block
        return None

    @staticmethod
    def _row_matches_doi(row, doi: str) -> bool:
        needle = _text(doi).casefold()
        if not needle:
            return False
        text = " ".join(_text(row.get(key)).casefold()
                        for key in ("doi", "url", "filename", "title"))
        return needle in text

    async def _locate(self, session, item: dict):
        """按题名（英文标题有 DOI 时优先按 DOI）在知网检索定位；返回匹配行或 ``None``。"""
        title = _text(item.get("title"))
        doi = _text(item.get("doi"))
        if not title and not doi:
            return None
        attempts: list = []
        if doi and not has_cjk(title):
            attempts.append(("doi", doi))
        if title:
            attempts.append(("title", title))
        if not attempts:
            attempts.append(("doi", doi))
        for mode, query in attempts:
            self._set_step(STEP_LOCATING)
            search_url = cnki_search_url(query, korder="DOI" if mode == "doi" else "")
            await session.navigate(search_url, timeout=30.0)
            payload, why = await self._wait_for_render(session, "search",
                                                       submit_query=query)
            if why in ("pause", "stop"):
                return "paused" if why == "pause" else "stopped"
            if why == "need_human":
                self._pause(_overlay_block(payload),
                            "第 %d 条（%s）" % (self._index + 1, title or doi))
                return "paused"
            if why == "timeout":
                raise CnkiError("E_CNKI_RENDER_TIMEOUT",
                                "知网检索页 %.0f 秒内没有渲染出结果列表" % RENDER_TIMEOUT)
            rows = await session.eval_js(JS_SEARCH_ROWS, await_promise=False)
            rows = rows if isinstance(rows, list) else []
            match = None
            if mode == "doi":
                match = next((row for row in rows
                              if isinstance(row, dict)
                              and self._row_matches_doi(row, query)), None)
                if match is None and len(rows) == 1 and isinstance(rows[0], dict):
                    match = rows[0]
                if match is None and title:
                    match = pick_cnki_match(title, item.get("first_author_family"), rows)
            else:
                match = pick_cnki_match(title, item.get("first_author_family"), rows)
            if match:
                return match
        return None

    def _land(self, entry: dict, status: str, error_code: str,
              archived_rel_path: str = "") -> str:
        entry["status"] = status
        entry["error_code"] = error_code
        entry["archived_rel_path"] = archived_rel_path
        return status.lower()

    async def _mark_caj_only(self, item_id) -> None:
        """只有 CAJ：把 ``job_items.error_code`` 记成 ``CAJ_ONLY``，不动磁盘不动 works。"""
        if not _is_int(item_id):
            return
        await asyncio.to_thread(self._set_error_code, int(item_id), "CAJ_ONLY")

    def _set_error_code(self, item_id: int, code: str) -> None:
        from litman.server import db_access

        with db_access.short_db(self.root) as database:
            row = database._conn.execute(
                "SELECT stage FROM job_items WHERE id = ?", (item_id,)).fetchone()
            stage = _text(row["stage"]) if row is not None else "stage3"
            database.update_item_stage(item_id, stage or "stage3", error_code=code)

    def _archive(self, directory: Path, item: dict) -> dict:
        """走入口桥：``import_manual_directory`` → ``pdf_tech`` + ``identity`` → 归档。"""
        from litman.archive import import_manual_directory
        from litman.server import db_access

        job_id = self.job_id
        if job_id is None:
            return {"status": "FAILED", "error_code": "E_CNKI_NO_JOB"}
        try:
            with db_access.short_db(self.root) as database:
                result = import_manual_directory(
                    database, directory, self.library_id, job_id=int(job_id),
                    move_processed=True,
                    validator_backend=self._validator_backend)
        except Exception as exc:  # noqa: BLE001 - 归档失败只影响这一条
            return {"status": "FAILED",
                    "error_code": getattr(exc, "code", "") or "E_ARCHIVE",
                    "detail": str(exc)}
        entries = [entry for entry in (result.get("items") or []) if isinstance(entry, dict)]
        if not entries:
            return {"status": "FAILED", "error_code": "E_CNKI_NOT_IMPORTED"}
        best = entries[0]
        status = _text(best.get("status")).upper()
        if status in ("SUCCESS", "ALREADY_ARCHIVED"):
            return {"status": "ARCHIVED", "rel_path": _text(best.get("rel_path"))}
        if status in ("NEED_REVIEW", "AMBIGUOUS", "INSUFFICIENT_EVIDENCE"):
            return {"status": "NEED_REVIEW", "error_code": status}
        return {"status": "FAILED", "error_code": status or "E_ARCHIVE"}

    def snapshot(self) -> dict:
        return {
            "ok": True,
            "state": self.state,
            "run_id": self.run_id,
            "job_id": self.job_id,
            "library_id": self.library_id,
            "total": self.total,
            "completed": self.completed,
            "archived": self.archived,
            "caj_only": self.caj_only,
            "need_review": self.need_review,
            "failed": self.failed,
            "skipped": self.skipped,
            "current_index": self._index,
            "current_item": self.current_item,
            "pause_reason": self.pause_reason,
            "pause_detail": self.pause_detail,
            "delay_min": self.delay_min,
            "delay_max": self.delay_max,
            # Wave 42A：只在末尾追加，既有字段一个都没改名——前端按老键读也不会坏。
            "current_step": self._current_step(),
            "can_pause": self.state == STATE_RUNNING,
            "can_resume": self.state in (STATE_PAUSED, STATE_USER_PAUSED),
            "can_stop": self.state in (STATE_RUNNING, STATE_PAUSED, STATE_USER_PAUSED),
            "items": [_item_result_view(entry,
                                        user_paused=self.state == STATE_USER_PAUSED)
                      for entry in self._results],
            "error": self.error,
        }


#: ``status``（大写，既有）→ ``status_key``（小写，Wave 42A 给前端的状态枚举）。
_STATUS_KEYS = {
    "PENDING": "pending",
    "RUNNING": "running",
    "ARCHIVED": "archived",
    "FAILED": "failed",
    "SKIPPED": "skipped",
    "CAJ_ONLY": "skipped",
    "NEED_REVIEW": "failed",
    "PAUSED": "paused_need_human",
    "PAUSED_NEED_HUMAN": "paused_need_human",
    "STOPPED": "stopped",
}


def _item_result_view(entry: dict, *, user_paused: bool = False) -> dict:
    """逐条结果视图：老键原样保留，另加三个前端要用的别名。

    ``PAUSED`` 这个 ``status`` 同时被"用户按了暂停"与"页面要人处理"两条路径写，
    所以 ``status_key`` 需要外面告诉它到底是哪一种——前端要靠这个决定是显示
    "已暂停，可继续"还是"请回 Chrome 处理验证码"。
    """
    view = dict(entry)
    status = _text(entry.get("status")).upper()
    if user_paused and status == "PAUSED":
        view["status_key"] = "paused"
    else:
        view["status_key"] = _STATUS_KEYS.get(status, "pending")
    view["item_id"] = entry.get("job_item_id")
    # ``archived_rel_path`` 是老名字，``pdf_path`` 是任务书里的名字，指向同一个值。
    view["pdf_path"] = _text(entry.get("archived_rel_path")) or None
    return view


def _overlay_block(diag) -> tuple:
    """把 ``JS_PAGE_DIAGNOSTIC`` 的遮罩信息折成 ``_pause`` 要的 ``(reason, detail)``。

    遮罩只说明"有人机验证/登录框"，我们**绝不去点它**——只把状态切成
    ``PAUSED_NEED_HUMAN`` 并提示用户切回 Chrome 手动处理。
    """
    data = diag if isinstance(diag, dict) else {}
    reason = _text(data.get("overlay_kind")) or "need_human"
    text = _text(data.get("overlay_text"))[:200]
    return (reason, text or "页面出现了人机验证或登录弹窗，请在 Chrome 里处理后继续")


def _item_view(item: dict) -> dict:
    return {"job_item_id": item.get("job_item_id"),
            "work_key": _text(item.get("work_key")),
            "title": _text(item.get("title"))}


def _is_int(value) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    try:
        int(value)
    except (TypeError, ValueError):
        return False
    return True


def _resolve_job_id(database, job_id, library_id: str):
    raw = str(job_id).strip() if job_id is not None else ""
    if raw and raw.casefold() != "latest":
        try:
            return int(raw)
        except ValueError:
            raise CnkiError("E_CNKI_JOB_SELECTOR", raw) from None
    return database.get_latest_job_id(library_id=library_id or None)


def _snapshot_files(directory: Path) -> set:
    try:
        return {path.name for path in directory.glob("*.pdf")}
    except OSError:  # pragma: no cover
        return set()


#: Windows 文件名里不允许出现的字符——与出口桥的 ``suggested_filename`` 同一套规则。
_UNSAFE_FILENAME = str.maketrans({"/": "_", "\\": "_", ":": "_", "*": "_",
                                 "?": "_", '"': "_", "<": "_", ">": "_", "|": "_"})


def _rename_download(path: Path, suggested: str) -> Path:
    """把下载下来的 PDF 改成出口桥认得的名字（失败就保留原名，绝不抛）。

    名字是入口桥唯一的确定性证据：``import_manual_directory`` 先按文件名找候选，
    找不到才退回内容证据。所以这一步的重点是"别把名字弄坏"，而不是"一定要改名"。
    """
    name = _text(suggested)
    if not name:
        return path
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    name = name.translate(_UNSAFE_FILENAME).strip(" .")
    if not name or name.lower() == path.name.lower():
        return path
    target = path.with_name(name)
    try:
        if target.exists():
            target.unlink()
        path.rename(target)
    except OSError:  # pragma: no cover - 被占用 / 权限
        return path
    return target
