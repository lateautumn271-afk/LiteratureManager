"""Native Chrome DevTools Protocol client (V4.0 Wave 37A).

Zero Playwright, zero Selenium: everything here is ``aiohttp`` + the standard
library, written from the published CDP wire format (JSON-RPC 2.0-ish over a
WebSocket, plus the ``/json`` HTTP directory). That keeps the project MIT-clean
and keeps a 300 MB browser-automation dependency out of a portable build.

Three boundaries this module refuses to cross:

* **Loopback only.** The CDP endpoint is *unauthenticated by design* — whoever
  reaches the port can drive the browser and read every cookie in the profile.
  So a non-loopback host is rejected at construction time
  (``E_CDP_NON_LOOPBACK``), and so is a ``ws://`` URL that points elsewhere.
* **Port 9222 is forbidden.** That is the address every tutorial and every
  piece of malware on the internet probes; our campus Chrome listens on a
  project-specific port instead (``campus_chrome_port``, default 9333).
* **No silent swallowing of protocol errors.** A CDP ``error`` object becomes a
  :class:`CdpError` with the browser's own message attached. A missing reply is
  a timeout, never a fabricated empty result.

Event messages (``Page.loadEventFired``, ``Network.*``, …) arrive interleaved
with replies and carry no ``id``. :meth:`CdpTabSession.send` therefore skips
anything that is not the reply it is waiting for instead of assuming the next
frame is the answer — the single most common way a hand-rolled CDP client
deadlocks on a real page.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp
from aiohttp import WSMsgType

#: Chrome's default remote-debugging port. Never used by this project, and never
#: connected to: it is what a stranger's tooling (or a hostile page) scans for.
FORBIDDEN_CDP_PORTS = (9222,)

#: Hosts that mean "this machine". ``localhost`` resolves to one of the two
#: literals on every platform we ship to; both are accepted verbatim.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"})

#: Parts of a partial download Chrome may leave next to the real file.
PARTIAL_SUFFIXES = (".crdownload", ".tmp", ".part")

DEFAULT_CDP_PORT = 9333
DEFAULT_TIMEOUT = 15.0


class CdpError(RuntimeError):
    """Stable error code + human detail; every caller-facing failure is one of these."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------- #
# guards
# --------------------------------------------------------------------------- #


def is_loopback_host(host: str | None) -> bool:
    return str(host or "").strip().casefold() in LOOPBACK_HOSTS


def check_endpoint(host: str, port) -> tuple:
    """Validate ``(host, port)`` for a CDP endpoint; returns the normalised pair."""
    name = str(host or "").strip().casefold()
    if not is_loopback_host(name):
        raise CdpError("E_CDP_NON_LOOPBACK",
                       "CDP endpoint must be a loopback host, got %r" % (host,))
    if isinstance(port, bool):
        raise CdpError("E_CDP_PORT", "port must be an integer")
    try:
        number = int(port)
    except (TypeError, ValueError):
        raise CdpError("E_CDP_PORT", "port must be an integer") from None
    if not 1 <= number <= 65535:
        raise CdpError("E_CDP_PORT", "port must be 1..65535, got %r" % (port,))
    if number in FORBIDDEN_CDP_PORTS:
        raise CdpError(
            "E_CHROME_PORT_FORBIDDEN",
            "port %d is the well-known remote-debugging port; "
            "use the campus Chrome port instead" % number)
    return name, number


def _ws_host(url: str) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").casefold()
    except ValueError:  # pragma: no cover - urlsplit is very forgiving
        return ""


@dataclass(frozen=True)
class CdpTarget:
    """One entry of ``GET /json`` — a tab, an extension page, or a worker."""

    id: str
    target_type: str
    title: str
    url: str
    ws_url: str


# --------------------------------------------------------------------------- #
# the tab session
# --------------------------------------------------------------------------- #


class CdpTabSession:
    """One WebSocket attached to one tab. Owns its socket and its HTTP session."""

    def __init__(self, ws_url: str, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        text = str(ws_url or "").strip()
        if not text.startswith(("ws://", "wss://")):
            raise CdpError("E_CDP_BAD_TARGET", "not a websocket debugger URL: %r" % (ws_url,))
        if not is_loopback_host(_ws_host(text)):
            raise CdpError("E_CDP_NON_LOOPBACK",
                           "debugger URL must be loopback, got %r" % (text,))
        self.ws_url = text
        self.timeout = float(timeout)
        self._http: aiohttp.ClientSession | None = None
        self._ws = None
        self._next_id = 0
        self._closed = False

    # -- lifecycle ---------------------------------------------------------

    async def __aenter__(self) -> "CdpTabSession":
        await self._ensure()
        return self

    async def __aexit__(self, *_exc_info) -> None:
        await self.aclose()

    async def _ensure(self) -> None:
        if self._closed:
            raise CdpError("E_CDP_CLOSED", "session already closed")
        if self._ws is not None and not self._ws.closed:
            return
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None))
        self._ws = await self._http.ws_connect(
            self.ws_url,
            # A page's screenshots / console dumps can exceed the 4 MiB default.
            max_msg_size=0,
            heartbeat=None,
            autoping=True,
        )

    async def aclose(self) -> None:
        """Idempotent, exception-proof: closes the socket *and* the HTTP session."""
        self._closed = True
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001 - already-dead sockets are fine
                pass
        http, self._http = self._http, None
        if http is not None:
            try:
                await http.close()
            except Exception:  # noqa: BLE001
                pass

    # -- RPC ---------------------------------------------------------------

    async def send(self, method: str, params: dict | None = None,
                   timeout: float | None = None) -> dict:
        """Send one command and return its ``result``.

        Interleaved events (no ``id``) are skipped, not mistaken for the reply.
        """
        limit = self.timeout if timeout is None else float(timeout)
        await self._ensure()
        self._next_id += 1
        want = self._next_id
        payload = {"id": want, "method": str(method), "params": dict(params or {})}
        try:
            await self._ws.send_json(payload)
        except (ConnectionError, RuntimeError) as exc:
            raise CdpError("E_CDP_CLOSED", "%s: %s" % (method, exc)) from None

        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise CdpError("E_CDP_TIMEOUT", "%s did not answer in %.1fs"
                               % (method, limit))
            try:
                message = await self._ws.receive(timeout=remaining)
            except asyncio.TimeoutError:
                raise CdpError("E_CDP_TIMEOUT", "%s did not answer in %.1fs"
                               % (method, limit)) from None
            except (ConnectionError, RuntimeError) as exc:
                raise CdpError("E_CDP_CLOSED", "%s: %s" % (method, exc)) from None

            if message.type in (WSMsgType.CLOSE, WSMsgType.CLOSING,
                                WSMsgType.CLOSED, WSMsgType.ERROR):
                raise CdpError("E_CDP_CLOSED",
                               "browser closed the debugger socket during %s" % method)
            if message.type != WSMsgType.TEXT:
                continue  # binary / pong: never a reply
            try:
                frame = json.loads(message.data)
            except (TypeError, ValueError):
                continue  # a non-JSON frame is noise, not an answer
            if not isinstance(frame, dict):
                continue
            if frame.get("id") != want:
                # Async event, or the reply to a command we already gave up on.
                continue
            error = frame.get("error")
            if isinstance(error, dict) and error:
                raise CdpError("E_CDP_PROTOCOL",
                               "%s failed: %s" % (method,
                                                  error.get("message")
                                                  or json.dumps(error, ensure_ascii=False)))
            result = frame.get("result")
            return result if isinstance(result, dict) else {}

    # -- page primitives ---------------------------------------------------

    async def navigate(self, url: str, *, wait_load: bool = True,
                       timeout: float = 20.0) -> dict:
        """``Page.navigate`` + optional wait for ``document.readyState === "complete"``."""
        await self.send("Page.enable", {}, timeout=timeout)
        result = await self.send("Page.navigate", {"url": str(url)}, timeout=timeout)
        if wait_load:
            await self.wait_ready(timeout=timeout)
        return result

    async def wait_ready(self, *, timeout: float = 20.0,
                         poll_interval: float = 0.1) -> bool:
        """Poll ``document.readyState``; ``False`` on timeout (never raises for slowness)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout)
        while True:
            try:
                state = await self.eval_js("document.readyState", await_promise=False,
                                           timeout=max(1.0, deadline - loop.time()))
            except CdpError as exc:
                if exc.code in ("E_CDP_CLOSED", "E_CDP_PROTOCOL"):
                    raise
                state = ""
            if state == "complete":
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(min(poll_interval, max(0.0, deadline - loop.time())))

    async def eval_js(self, expression: str, *, await_promise: bool = True,
                      timeout: float = DEFAULT_TIMEOUT,
                      user_gesture: bool = False) -> Any:
        """``Runtime.evaluate`` with ``returnByValue`` → the plain Python value.

        ``user_gesture=True`` 只在"要像人真的点了一下"时用：实机知网详情页的
        ``#pdfDown`` 是 ``<a target="_blank">``，不带 ``userGesture`` 的
        ``Runtime.evaluate`` 里 ``el.click()`` 会被 Chrome 的内置弹窗拦截器
        **静默丢弃**——返回 ``true``、不抛错、也不发起任何导航或下载，四个条目
        于是全是空目录。带上它之后同一按钮 0.6 秒开始 ``.crdownload``。
        默认不加这个键，老调用的 payload 形态因此一字不变。
        """
        params = {
            "expression": str(expression),
            "returnByValue": True,
            "awaitPromise": bool(await_promise),
        }
        if user_gesture:
            params["userGesture"] = True
        result = await self.send("Runtime.evaluate", params, timeout=timeout)
        details = result.get("exceptionDetails")
        if isinstance(details, dict) and details:
            text = (details.get("exception") or {}).get("description") \
                or details.get("text") or "JavaScript threw"
            raise CdpError("E_CDP_JS", str(text)[:500])
        inner = result.get("result")
        if not isinstance(inner, dict):
            return None
        if inner.get("subtype") == "error":  # pragma: no cover - defensive
            raise CdpError("E_CDP_JS", str(inner.get("description") or "JS error"))
        return inner.get("value")

    async def wait_selector(self, selector: str, *, timeout: float = 10.0,
                            poll_interval: float = 0.2) -> bool:
        """Poll until ``document.querySelector(selector)`` is truthy."""
        probe = "!!document.querySelector(%s)" % json.dumps(str(selector))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout)
        while True:
            try:
                if await self.eval_js(probe, await_promise=False) is True:
                    return True
            except CdpError as exc:
                if exc.code in ("E_CDP_CLOSED", "E_CDP_PROTOCOL"):
                    raise
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(min(poll_interval, max(0.0, deadline - loop.time())))

    # -- downloads ---------------------------------------------------------

    async def set_download_behavior(self, download_dir: Path | str,
                                    behavior: str = "allow") -> None:
        """Route Chrome's downloads into ``download_dir``.

        ``Browser.setDownloadBehavior`` is the modern name; older Chrome builds
        only know the page-scoped command, so the fallback is a real one rather
        than a comment. Both take ``eventsEnabled`` so a future wave can watch
        ``Browser.downloadProgress`` instead of polling the directory.
        """
        directory = Path(download_dir).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        target = str(directory)
        try:
            await self.send("Browser.setDownloadBehavior", {
                "behavior": behavior,
                "downloadPath": target,
                "eventsEnabled": True,
            })
        except CdpError as exc:
            if exc.code != "E_CDP_PROTOCOL":
                raise
            await self.send("Page.setDownloadBehavior", {
                "behavior": behavior,
                "downloadPath": target,
            })

    async def wait_for_new_pdf(self, download_dir: Path | str,
                               before_files: set | frozenset,
                               *, timeout: float = 45.0,
                               poll_interval: float = 0.25,
                               stable: dict[str, int] | None = None) -> Path | None:
        """Wait for one *complete* new ``.pdf`` to appear; ``None`` on timeout.

        "Complete" is three conditions, all cheap and all necessary: the file is
        not in the pre-click snapshot, no ``.crdownload`` / ``.tmp`` sibling is
        still being written, and two consecutive polls report the same non-zero
        size. Without the size check a 2-page PDF would be handed to the archive
        layer mid-write and fail technical validation for no reason.

        ``stable`` 可以跨多次短调用复用（``CnkiStage3Manager._wait_for_pdf`` 就是
        每 0.25 秒调一次）：把"上次看到的字节数"留在调用方手里，两次采样一致才有
        可能成立。此前每次调用都新建一个空字典，等于每 0.25 秒从零开始数——1.47 MB
        的 PDF 明明已经完整落盘，也要一路等到 45 秒超时。

        单次调用且没给 ``stable`` 时，休眠间隔会被压到 ``timeout / 3`` 以内，
        保证短超时调用也能凑够两次采样，而不是 ``poll_interval >= timeout`` 时
        第一次就撞上 deadline 返回 ``None``。
        """
        directory = Path(download_dir).expanduser()
        seen = {str(name) for name in (before_files or ())}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout)
        tracker = stable if stable is not None else {}
        interval = max(0.01, float(poll_interval))
        if stable is None and float(timeout) > 0:
            interval = min(interval, max(0.01, float(timeout) / 3.0))
        while True:
            candidate = _settled_pdf(directory, seen, tracker)
            if candidate is not None:
                return candidate
            if loop.time() >= deadline:
                return None
            await asyncio.sleep(interval)


def _target_from_payload(payload) -> CdpTarget | None:
    if not isinstance(payload, dict):
        return None
    target_id = str(payload.get("id") or "").strip()
    if not target_id:
        return None
    return CdpTarget(
        id=target_id,
        target_type=str(payload.get("type") or "page"),
        title=str(payload.get("title") or ""),
        url=str(payload.get("url") or ""),
        ws_url=str(payload.get("webSocketDebuggerUrl") or ""),
    )


def _settled_pdf(directory: Path, seen: set, stable: dict) -> Path | None:
    """One pass of "is there a finished new PDF here yet?"."""
    try:
        files = list(directory.glob("*.pdf"))
    except OSError:  # pragma: no cover - vanished directory
        return None
    for path in sorted(files, key=lambda item: item.name.lower()):
        if path.name in seen or not path.is_file():
            continue
        if _has_partial_sibling(directory, path):
            continue
        try:
            size = path.stat().st_size
        except OSError:  # pragma: no cover - replaced mid-scan
            continue
        if size <= 0:
            continue
        if stable.get(path.name) == size:
            return path
        stable[path.name] = size
    return None


def _has_partial_sibling(directory: Path, path: Path) -> bool:
    for suffix in PARTIAL_SUFFIXES:
        try:
            if (directory / (path.name + suffix)).exists():
                return True
        except OSError:  # pragma: no cover
            continue
    return False


# --------------------------------------------------------------------------- #
# the client
# --------------------------------------------------------------------------- #


class CdpClient:
    """``GET /json`` directory + tab sessions for one loopback CDP endpoint.

    Tabs created here are tracked, so :meth:`aclose` closes them even when the
    caller forgot — the whole point is that a cancelled background task leaves
    no open WebSocket behind (that is what turns into ``ResourceWarning`` noise
    and, on Windows, into a browser tab Chrome refuses to reuse).
    """

    def __init__(self, port: int = DEFAULT_CDP_PORT, *, host: str = "127.0.0.1",
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        self.host, self.port = check_endpoint(host, port)
        self.timeout = float(timeout)
        self._http: aiohttp.ClientSession | None = None
        self._tabs: list[CdpTabSession] = []
        self._closed = False

    @property
    def base_url(self) -> str:
        return "http://%s:%d" % (self.host, self.port)

    async def __aenter__(self) -> "CdpClient":
        return self

    async def __aexit__(self, *_exc_info) -> None:
        await self.aclose()

    async def _ensure(self) -> aiohttp.ClientSession:
        if self._closed:
            raise CdpError("E_CDP_CLOSED", "client already closed")
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout))
        return self._http

    async def list_targets(self) -> list:
        """``GET /json`` → :class:`CdpTarget` list (order preserved)."""
        http = await self._ensure()
        try:
            async with http.get(self.base_url + "/json") as response:
                if response.status != 200:
                    raise CdpError("E_CDP_UNREACHABLE",
                                   "GET /json returned HTTP %d" % response.status)
                payload = await response.json(content_type=None)
        except CdpError:
            raise
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
            raise CdpError("E_CDP_UNREACHABLE",
                           "%s: %s" % (self.base_url, exc)) from None
        except ValueError as exc:
            raise CdpError("E_CDP_UNREACHABLE",
                           "GET /json did not return JSON: %s" % exc) from None
        if not isinstance(payload, list):
            raise CdpError("E_CDP_UNREACHABLE", "GET /json did not return a list")
        targets = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            targets.append(CdpTarget(
                id=str(item.get("id") or ""),
                target_type=str(item.get("type") or ""),
                title=str(item.get("title") or ""),
                url=str(item.get("url") or ""),
                ws_url=str(item.get("webSocketDebuggerUrl") or ""),
            ))
        return targets

    async def create_tab(self, url: str = "about:blank") -> CdpTarget:
        """新建一个标签页并返回 :class:`CdpTarget`（Wave 56A）。

        Chrome 115+ 的 ``/json/new`` 只接受 ``PUT``；老版本只认 ``GET``（回 405
        时回退）。两者都不可用（例如某些发行版直接关掉 HTTP 建页）时，退到
        已连接页面上的 ``Target.createTarget``，再 ``list_targets()`` 定位新标签页。
        """
        target_url = str(url or "about:blank")
        encoded = quote(target_url, safe=":/?&=#%")
        http = await self._ensure()
        last_error = ""
        for method in ("PUT", "GET"):
            endpoint = self.base_url + "/json/new?" + encoded
            try:
                async with http.request(method, endpoint) as response:
                    if response.status == 405:
                        last_error = "HTTP 405"
                        continue
                    if response.status != 200:
                        last_error = "HTTP %d" % response.status
                        break
                    payload = await response.json(content_type=None)
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
                raise CdpError("E_CDP_UNREACHABLE",
                               "%s: %s" % (self.base_url, exc)) from None
            except ValueError as exc:
                last_error = "invalid JSON: %s" % exc
                break
            target = _target_from_payload(payload)
            if target is not None:
                if not target.ws_url:
                    try:
                        targets = await self.list_targets()
                        found = next((item for item in targets if item.id == target.id), None)
                        if found is not None:
                            target = found
                    except CdpError:
                        pass
                return target
            last_error = "response carried no target id"
            break

        targets = await self.list_targets()
        page = next((item for item in targets
                     if (item.target_type or "page") == "page" and item.ws_url), None)
        if page is None:
            raise CdpError("E_CDP_UNREACHABLE",
                           "no page target available to create a tab (%s)"
                           % (last_error or "HTTP /json/new unavailable"))
        session = await self.connect_tab(page)
        created = await session.send("Target.createTarget", {"url": target_url})
        target_id = str((created or {}).get("targetId") or "")
        if not target_id:
            raise CdpError("E_CDP_UNREACHABLE",
                           "Target.createTarget returned no targetId")
        after = await self.list_targets()
        found = next((item for item in after if item.id == target_id), None)
        if found is None:
            raise CdpError("E_CDP_UNREACHABLE",
                           "new target %s did not appear in GET /json" % target_id)
        return found

    async def connect_tab(self, target_or_ws_url) -> CdpTabSession:
        """Open a session for a :class:`CdpTarget` or a raw ``ws://`` URL."""
        if isinstance(target_or_ws_url, CdpTarget):
            ws_url = target_or_ws_url.ws_url
        else:
            ws_url = str(target_or_ws_url or "")
        if not ws_url:
            raise CdpError("E_CDP_BAD_TARGET", "target has no debugger WebSocket URL")
        session = CdpTabSession(ws_url, timeout=self.timeout)
        try:
            await session._ensure()
        except CdpError:
            await session.aclose()
            raise
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
            await session.aclose()
            raise CdpError("E_CDP_UNREACHABLE",
                           "%s: %s" % (ws_url, exc)) from None
        self._tabs.append(session)
        return session

    async def aclose(self) -> None:
        self._closed = True
        for session in list(self._tabs):
            await session.aclose()
        self._tabs.clear()
        http, self._http = self._http, None
        if http is not None:
            try:
                await http.close()
            except Exception:  # noqa: BLE001
                pass


__all__ = [
    "CdpClient",
    "CdpError",
    "CdpTabSession",
    "CdpTarget",
    "DEFAULT_CDP_PORT",
    "DEFAULT_TIMEOUT",
    "FORBIDDEN_CDP_PORTS",
    "LOOPBACK_HOSTS",
    "check_endpoint",
    "is_loopback_host",
]
