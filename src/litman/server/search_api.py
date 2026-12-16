"""AI 检索闭环的 HTTP API（Wave 54）。

路由（全部挂在 ``/api/discover/search/`` 下，由 ``app.create_app`` 懒加载注册）：

- ``POST /quick``、``GET /quick/{task_id}``：多源 L1 快检（同步或后台任务）；
- ``POST /prompt``：生成全景提示词并写 ``staging_discovery/search_brief.json``；
- ``POST /import-ai``：导入 AI 文本/结构化候选 → 服务端强制验真落盘；
- ``POST /web-ai/send``、``/web-ai/capture``、``GET /web-ai/status``、``POST /web-ai/cancel``；
- ``GET|PUT /web-ai/presets``、``GET /history``、``POST /open-cnki``、``GET /brief/status``。

所有阻塞 I/O（检索、验真、文件读写、配置保存）一律 ``asyncio.to_thread``；
不写 Zotero、不触碰影子库、不绕过验证码。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp import web

from ..discovery.search_ai import (build_panoramic_prompt, list_search_history,
                                   parse_ai_search_response, read_search_brief,
                                   record_search_history, write_search_brief)
from ..discovery.search_engine import build_cnki_query, run_quick_search
from ..discovery.search_web_cdp import (capture_response_from_web_ai, open_cnki_search_tab,
                                        send_prompt_to_web_ai)
from ..discovery.search_web_watch import WebAiWatchManager
from ..pipeline.discovery_store import DiscoverySessionStore
from ..portable import (WEB_AI_BUILTIN_IDS, PortableConfig, PortableError,
                        init_portable_root, normalize_web_ai_sites, save_config)
from .http_utils import json_response as _json, read_json, truthy
from .search_api_helpers import (bad as _bad, build_params as _build_params,
                                 ensure_chrome_running as _ensure_chrome_running,
                                 history_entry as _history_entry,
                                 load_config_fallback, params_error as _params_error,
                                 params_from as _params_from, port_of as _port_of,
                                 port_probe as _port_probe, presets_payload as _presets_payload,
                                 resolve_site, site_key_of,
                                 verify_and_record as _verify_and_record)
from .task_runner import TASKS, TaskRunner

SEARCH_API_ROOT = web.AppKey("search_api_root", Path)
SEARCH_WATCH = web.AppKey("search_watch", WebAiWatchManager)


def add_routes(app: web.Application, portable_root: Path | str, *, config_getter=None,
               on_config=None, cdp_factory=None, capture_fn=None, verify_fn=None,
               http_get=None, http_get_json=None, chrome_launcher=None,
               port_probe=None, sleep_fn=None) -> None:
    """Mount the Wave-54 search endpoints (called last in ``create_app``)."""
    root = Path(portable_root).expanduser().resolve()
    app[SEARCH_API_ROOT] = root
    watch = WebAiWatchManager(root, cdp_factory=cdp_factory, capture_fn=capture_fn,
                              verify_fn=verify_fn, http_get=http_get,
                              http_get_json=http_get_json)
    app[SEARCH_WATCH] = watch

    def _config():
        if callable(config_getter):
            try:
                return config_getter()
            except Exception:  # noqa: BLE001 - 配置不可用按"无自定义站点"处理
                return None
        return load_config_fallback(root)

    def _runner() -> TaskRunner:
        runner = app.get(TASKS)
        if not isinstance(runner, TaskRunner):
            runner = TaskRunner()
            app[TASKS] = runner
        return runner

    # -- quick search -------------------------------------------------------
    async def _quick(request: web.Request) -> web.Response:
        body = await read_json(request)
        try:
            params = _params_from(body, root, required=True)
        except (LookupError, ValueError) as exc:
            return _params_error(exc)
        store = DiscoverySessionStore(root)
        if truthy(body.get("async")):
            def worker(emit, cancel_event):
                def progress(event):
                    event = event if isinstance(event, dict) else {}
                    emit({"phase": str(event.get("phase") or "search"),
                          "message": str(event.get("title") or ""),
                          "done": int(event.get("done") or 0),
                          "total": int(event.get("total") or 0)})
                result = run_quick_search(params, store=store, progress_cb=progress,
                                          http_get=http_get, http_get_json=http_get_json)
                entry = _history_entry("quick", params, result, source="quick_api")
                record_search_history(root, entry)
                return result
            snap = _runner().start("search_quick", worker, total=5,
                                   message="多源快速检索", cancellable=False)
            return _json({"ok": True, "async": True, "task_id": snap["task_id"],
                          "state": snap["state"]}, 202)
        try:
            result = await asyncio.to_thread(
                run_quick_search, params, store=store, http_get=http_get,
                http_get_json=http_get_json)
        except Exception as exc:  # noqa: BLE001
            return _bad("E_SEARCH_FAILED", str(exc)[:300], 500)
        entry = _history_entry("quick", params, result, source="quick_api")
        await asyncio.to_thread(record_search_history, root, entry)
        payload = dict(result)
        payload["history"] = entry
        return _json(payload)

    async def _quick_task(request: web.Request) -> web.Response:
        task_id = str(request.match_info.get("task_id") or "").strip()
        snap = _runner().snapshot(task_id)
        if snap is None:
            return _bad("E_TASK_MISSING", task_id, 404)
        payload = {"ok": True, "task": snap}
        if snap.get("state") == "done" and isinstance(snap.get("result"), dict):
            payload.update(snap["result"])
        elif snap.get("state") == "error":
            payload.update({"ok": False, "error": "E_SEARCH_FAILED",
                            "detail": str(snap.get("error") or "")[:300]})
        return _json(payload)

    # -- prompt / brief -----------------------------------------------------
    async def _prompt(request: web.Request) -> web.Response:
        body = await read_json(request)
        try:
            params = _params_from(body, root, required=True)
        except (LookupError, ValueError) as exc:
            return _params_error(exc)
        bundle = await asyncio.to_thread(
            build_panoramic_prompt, params, brief_id=str(body.get("brief_id") or ""),
            for_local_agent=truthy(body.get("for_local_agent")))
        brief = await asyncio.to_thread(write_search_brief, root, params, bundle)
        return _json({"ok": True, "brief_id": brief["brief_id"], "prompt": bundle["prompt"],
                      "cnki_query": bundle["cnki_query"],
                      "start_marker": bundle["start_marker"],
                      "end_marker": bundle["end_marker"], "brief": brief})

    async def _brief_status(request: web.Request) -> web.Response:
        brief_id = str(request.query.get("brief_id") or "").strip()
        brief = await asyncio.to_thread(read_search_brief, root, brief_id)
        if brief is None:
            return _bad("E_BRIEF_MISSING", brief_id, 404)
        session_id = str(brief.get("submitted_session_id") or "").strip()
        return _json({"ok": True, "brief_id": str(brief.get("brief_id") or ""),
                      "submitted": bool(session_id), "submitted_session_id": session_id,
                      "brief": brief})

    # -- import AI candidates ------------------------------------------------
    async def _import_ai(request: web.Request) -> web.Response:
        body = await read_json(request)
        try:
            params = _params_from(body, root, required=True)
        except (LookupError, ValueError) as exc:
            return _params_error(exc)
        raw_text = str(body.get("raw_text") or "")
        if raw_text.strip():
            parsed = parse_ai_search_response(raw_text)
        elif isinstance(body.get("parsed"), dict) or isinstance(body.get("items"), list):
            payload = body.get("parsed") if isinstance(body.get("parsed"), dict) else body
            parsed = {"summary": str(payload.get("summary") or ""),
                      "cnki_query": str(payload.get("cnki_query") or ""),
                      "items": list(payload.get("items") or []),
                      "parse_mode": "submitted", "warnings": []}
        else:
            return _bad("E_PARSE_INPUT_REQUIRED", "需要 raw_text、parsed 或 items")
        if not parsed.get("items") and not parsed.get("summary"):
            return _bad("E_PARSE_EMPTY", "没有解析出任何候选文献或综述")
        brief_id = str(body.get("brief_id") or "").strip()
        try:
            result, session_id, entry = await _verify_and_record(
                root, params, parsed, source="ai_import", brief_id=brief_id,
                extra={"item_count": len(parsed.get("items") or [])},
                http_get=http_get, http_get_json=http_get_json)
        except Exception as exc:  # noqa: BLE001
            return _bad("E_SEARCH_FAILED", str(exc)[:300], 500)
        payload = dict(result)
        payload.update({"parse_mode": parsed.get("parse_mode") or "",
                        "warnings": list(parsed.get("warnings") or []),
                        "brief_id": brief_id, "history": entry})
        return _json(payload)

    # -- web AI CDP bridge ---------------------------------------------------
    async def _web_ai_send(request: web.Request) -> web.Response:
        body = await read_json(request)
        config = _config()
        site_key = site_key_of(body)
        if not site_key:
            return _bad("E_SITE_REQUIRED", "需要 site_id 或 site")
        preset = resolve_site(body, config)
        if preset is None:
            return _bad("E_WEB_AI_SITE_UNKNOWN",
                        site_key if isinstance(site_key, str) else "")
        try:
            params = _params_from(body, root, required=False)
        except (LookupError, ValueError) as exc:
            return _params_error(exc)
        prompt_text = str(body.get("prompt") or "").strip()
        brief = None
        if not prompt_text:
            if params is None:
                return _bad("E_QUERY_REQUIRED", "需要 params.query 或 prompt")
            bundle = await asyncio.to_thread(
                build_panoramic_prompt, params, brief_id=str(body.get("brief_id") or ""),
                for_local_agent=truthy(body.get("for_local_agent")))
            brief = await asyncio.to_thread(write_search_brief, root, params, bundle)
            prompt_text = bundle["prompt"]
        brief_id = str((brief or {}).get("brief_id") or body.get("brief_id") or "").strip()
        if params is None and brief_id:
            stored = await asyncio.to_thread(read_search_brief, root, brief_id)
            if stored and isinstance(stored.get("params"), dict):
                try:
                    params = _build_params(stored["params"])
                except (LookupError, ValueError):
                    params = None
        auto_send = truthy(body.get("auto_send", True))
        watch_it = truthy(body.get("watch", True))
        ephemeral = truthy(body.get("ephemeral", True))
        if watch_it and params is None:
            return _bad("E_QUERY_REQUIRED", "后台抓取需要 params.query 或已有检索简报")
        port = _port_of(body, config)
        watch.set_status("sending", detail="正在把提示词送入网页 AI")
        sent = await send_prompt_to_web_ai(
            preset, prompt_text, port=port, auto_send=auto_send, cdp_factory=cdp_factory,
            ephemeral=ephemeral, sleep_fn=sleep_fn)
        chrome_launched = False
        if not sent.get("ok") and str(sent.get("error") or "") == "E_CDP_UNREACHABLE":
            chrome_launched = await _ensure_chrome_running(
                root, port, launcher=chrome_launcher, probe=port_probe, sleep_fn=sleep_fn)
            if chrome_launched:
                sent = await send_prompt_to_web_ai(
                    preset, prompt_text, port=port, auto_send=auto_send,
                    cdp_factory=cdp_factory, ephemeral=ephemeral, sleep_fn=sleep_fn)
        if not sent.get("ok"):
            status = str(sent.get("status") or "error")
            code = str(sent.get("error") or "E_WEB_AI_SEND")
            detail = str(sent.get("detail") or "")
            if code == "E_CDP_UNREACHABLE" and not chrome_launched:
                detail = (detail + "；已尝试自动拉起 Chrome :%d 失败，请手动启动校园网 Chrome" % port).strip("；")
            if status in ("need_human", "captcha_required"):
                watch.set_status(status, error=code, detail=detail)
                return _json({"ok": False, "send": sent, "watch": watch.snapshot(),
                              "chrome_launched": chrome_launched}, 409)
            watch.set_status("error", error=code, detail=detail)
            return _json({"ok": False, "error": code, "detail": detail, "send": sent,
                          "watch": watch.snapshot(), "chrome_launched": chrome_launched},
                         400 if code.startswith("E_PROMPT") else 502)
        if auto_send and watch_it:
            snapshot = watch.start(
                port=port, site=preset, params=params, cdp_factory=cdp_factory,
                target_id=str(sent.get("target_id") or ""), brief_id=brief_id,
                baseline_hash=str(sent.get("baseline_hash") or ""))
        else:
            snapshot = watch.set_status("idle", detail="已处理提示词（未启动后台抓取）")
        return _json({"ok": True, "send": sent, "watch": snapshot, "brief_id": brief_id,
                      "brief": brief, "chrome_launched": chrome_launched})

    async def _web_ai_capture(request: web.Request) -> web.Response:
        body = await read_json(request)
        config = _config()
        site_key = site_key_of(body)
        site_id = ""
        preset = None
        if site_key:
            preset = resolve_site(body, config)
            if preset is None:
                return _bad("E_WEB_AI_SITE_UNKNOWN",
                            site_key if isinstance(site_key, str) else "")
            site_id = preset["id"]
        port = _port_of(body, config)
        captured = await capture_response_from_web_ai(
            target_id=str(body.get("target_id") or ""), site=preset, port=port,
            cdp_factory=cdp_factory)
        status = str(captured.get("status") or "")
        brief_id = str(body.get("brief_id") or "").strip()
        payload = {"ok": True, "capture": captured, "imported": False, "session_id": "",
                   "result": None, "brief_id": brief_id}
        if status in ("need_human", "captcha_required"):
            payload.update({"ok": False, "error": "E_WEB_AI_NEED_HUMAN"
                            if status == "need_human" else "E_WEB_AI_CAPTCHA",
                            "detail": str(captured.get("detail") or "")})
            return _json(payload, 409)
        if status != "captured" or not truthy(body.get("import", True)):
            return _json(payload)
        try:
            params = _params_from(body, root, required=True)
        except (LookupError, ValueError) as exc:
            return _params_error(exc)
        parsed = parse_ai_search_response(str(captured.get("raw_text") or ""))
        if not parsed["items"] and not parsed["summary"]:
            return _bad("E_PARSE_EMPTY", "抓取到的回答里没有可解析的候选文献")
        try:
            result, session_id, entry = await _verify_and_record(
                root, params, parsed, source="web_ai", brief_id=brief_id,
                extra={"site_id": site_id}, http_get=http_get,
                http_get_json=http_get_json)
        except Exception as exc:  # noqa: BLE001
            return _bad("E_SEARCH_FAILED", str(exc)[:300], 500)
        payload.update({"imported": True, "session_id": session_id, "result": result,
                        "parse_mode": parsed["parse_mode"],
                        "warnings": parsed["warnings"], "history": entry})
        watch.brief_id, watch.session_id = brief_id, session_id
        watch.set_status("imported")
        return _json(payload)

    async def _web_ai_status(request: web.Request) -> web.Response:
        return _json(watch.snapshot())

    async def _web_ai_cancel(request: web.Request) -> web.Response:
        return _json(await watch.cancel())

    # -- presets / history / cnki -------------------------------------------
    async def _presets_get(request: web.Request) -> web.Response:
        return _json(_presets_payload(_config()))

    async def _presets_put(request: web.Request) -> web.Response:
        body = await read_json(request)
        config = _config()
        raw_sites = body.get("sites", body.get("web_ai_sites", []))
        default_id = body.get("default_id", body.get("web_ai_default_id", ""))
        default_id = str(default_id or "").strip().casefold()
        try:
            sites = normalize_web_ai_sites(raw_sites if raw_sites is not None else [])
        except PortableError as exc:
            return _bad("E_CONFIG_WEB_AI_SITE", exc.detail or str(exc))
        known = set(WEB_AI_BUILTIN_IDS) | {entry["id"] for entry in sites}
        if default_id and default_id not in known:
            return _bad("E_CONFIG_WEB_AI_SITE", "未知的默认站点：%s" % default_id)
        base = config if config is not None else PortableConfig()
        try:
            next_config = PortableConfig.from_dict(base.to_dict())
            next_config.web_ai_sites = sites
            next_config.web_ai_default_id = default_id
            next_config.validate()
            paths = init_portable_root(root)
            await asyncio.to_thread(save_config, paths, next_config)
        except PortableError as exc:
            return _bad(exc.code or "E_CONFIG_WEB_AI_SITE", exc.detail or str(exc))
        except OSError as exc:
            return _bad("E_CONFIG_SAVE", str(exc)[:300], 500)
        if callable(on_config):
            on_config(next_config)
        return _json(_presets_payload(next_config))

    async def _history(request: web.Request) -> web.Response:
        entries = await asyncio.to_thread(
            list_search_history, root, request.query.get("limit") or 20)
        return _json({"ok": True, "history": entries, "count": len(entries)})

    async def _open_cnki(request: web.Request) -> web.Response:
        body = await read_json(request)
        config = _config()
        query = str(body.get("cnki_query") or "").strip()
        if not query:
            try:
                params = _params_from(body, root, required=True)
            except (LookupError, ValueError) as exc:
                return _params_error(exc)
            query = build_cnki_query(params.query, params.author, params.journal,
                                     params.year_from, params.year_to)
        result = await open_cnki_search_tab(query, port=_port_of(body, config),
                                            cdp_factory=cdp_factory)
        chrome_launched = False
        if not result.get("ok") and str(result.get("error") or "") == "E_CDP_UNREACHABLE":
            port = _port_of(body, config)
            chrome_launched = await _ensure_chrome_running(
                root, port, launcher=chrome_launcher, probe=port_probe, sleep_fn=sleep_fn)
            if chrome_launched:
                result = await open_cnki_search_tab(query, port=port, cdp_factory=cdp_factory)
        if not result.get("ok"):
            code = str(result.get("error") or "E_OPEN_CNKI")
            return _json(dict(result, chrome_launched=chrome_launched),
                         400 if code == "E_QUERY_REQUIRED" else 502)
        return _json(dict(result, chrome_launched=chrome_launched))

    router = app.router
    router.add_post("/api/discover/search/quick", _quick)
    router.add_get("/api/discover/search/quick/{task_id}", _quick_task)
    router.add_post("/api/discover/search/prompt", _prompt)
    router.add_get("/api/discover/search/brief/status", _brief_status)
    router.add_post("/api/discover/search/import-ai", _import_ai)
    router.add_post("/api/discover/search/web-ai/send", _web_ai_send)
    router.add_post("/api/discover/search/web-ai/capture", _web_ai_capture)
    router.add_get("/api/discover/search/web-ai/status", _web_ai_status)
    router.add_post("/api/discover/search/web-ai/cancel", _web_ai_cancel)
    router.add_get("/api/discover/search/web-ai/presets", _presets_get)
    router.add_put("/api/discover/search/web-ai/presets", _presets_put)
    router.add_get("/api/discover/search/history", _history)
    router.add_post("/api/discover/search/open-cnki", _open_cnki)

    async def _cleanup(_app: web.Application) -> None:
        manager = _app.get(SEARCH_WATCH)
        if manager is not None:
            await manager.cancel()

    app.on_cleanup.append(_cleanup)


__all__ = ["SEARCH_API_ROOT", "SEARCH_WATCH", "add_routes"]
