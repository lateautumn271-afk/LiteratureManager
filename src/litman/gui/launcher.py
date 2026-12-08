"""Native window shell for the literature-manager GUI (V3.0-M1).

Two ways to show the same localhost UI:

* **default** — a WebView2 window through ``pywebview`` (``gui="edgechromium"``),
  with Win11 DWM title-bar theming that follows the selected theme;
* **``--browser``** — an app-mode Edge/Chrome window, used when WebView2 is
  missing or the user asks for it. Falls back to the default browser.

The server always runs on a background thread bound to ``127.0.0.1:0``. Closing
the window stops the loop, which closes every PTY tab before the process exits.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

from litman.portable import default_portable_root, init_portable_root
from litman.server.app import start_server
from litman.server.folder_picker import FolderPickerSlot, webview_folder_picker

TITLE = "LiteratureManager"
WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 820
MIN_SIZE = (960, 640)


def default_web_dir() -> Path:
    """Static frontend directory.

    Frozen builds keep ``web/`` next to the executables (``dist/LiteratureManager/
    web``), because PyInstaller's ``_internal`` is for code and data the app reads,
    not for a tree the user may replace. A source checkout keeps ``<repo>/ui/dist``
    so ``npm run build`` is the only step between editing React and seeing it.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "web"
    return Path(__file__).resolve().parents[3] / "ui" / "dist"


class ServerThread(threading.Thread):
    """Runs the aiohttp app on its own loop, for the life of the window."""

    def __init__(self, portable_root: Path | str, web_dir: Path | str | None,
                 folder_picker=None) -> None:
        super().__init__(name="litman-server", daemon=True)
        self.portable_root = str(portable_root)
        self.web_dir = str(web_dir) if web_dir else None
        # The window does not exist yet (the port has to be bound first so the
        # URL is known), so this is the mutable slot the window will upgrade.
        self.folder_picker = folder_picker
        self.handle = None
        self.error: BaseException | None = None
        self._ready = threading.Event()
        self._loop = None

    def run(self) -> None:  # pragma: no cover - thread body
        import asyncio

        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self.handle = self._loop.run_until_complete(
                start_server(self.portable_root, self.web_dir,
                             folder_picker=self.folder_picker))
        except BaseException as exc:  # noqa: BLE001 - reported to the caller
            self.error = exc
            self._ready.set()
            self._loop.close()
            return
        self._ready.set()
        try:
            self._loop.run_forever()
        finally:
            try:
                self._loop.run_until_complete(self.handle.aclose())
            finally:
                self._loop.close()

    def wait_ready(self, timeout: float = 20.0) -> bool:
        return self._ready.wait(timeout) and self.error is None

    def stop(self) -> None:
        if self._loop is None:
            return
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        self.join(timeout=10.0)


def find_browser() -> str | None:
    """Locate Edge or Chrome for the ``--browser`` app-window fallback."""
    for name in ("msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return None


def open_browser_window(url: str, *, wait: bool = True) -> int:
    """Open an app-style window; returns the process exit code (or 0)."""
    import subprocess

    browser = find_browser()
    if browser is None:
        import webbrowser

        webbrowser.open(url)
        return 0
    process = subprocess.Popen(  # noqa: S603 - explicit local browser path
        [browser, "--app=%s" % url, "--window-size=%d,%d" % (WINDOW_WIDTH, WINDOW_HEIGHT)],
        close_fds=True)
    if not wait:
        return 0
    try:
        return process.wait()
    except KeyboardInterrupt:
        return 0


def _system_prefers_dark() -> bool:
    """Windows ``AppsUseLightTheme``; ``True`` when the answer is unknown.

    Defaulting to dark is deliberate: a light titlebar flashing over a dark page
    is the exact artefact this function exists to remove, and a wrong guess in
    the dark direction is invisible on a dark desktop.
    """
    if sys.platform != "win32":
        return True
    try:
        import winreg

        path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return int(value) == 0
    except (OSError, ValueError, ImportError):
        return True


def _initial_theme(handle) -> tuple:
    """``(base, backdrop, bg_hex)`` for the very first paint of the window.

    Read from the live registry before WebView2 has parsed a byte of HTML, and
    resolved with the *same* function the server uses for the SSR ``<style>``
    (``server.themes.resolve_effective_theme``). ``bg_hex`` becomes
    ``webview.create_window(background_color=...)``: without it the native
    surface shows pywebview's default ``#202020`` grey for a frame, which on a
    Dracula (``#282a36``) or Solarized (``#fdf6e3``) theme is a visible flash.
    """
    from litman.server.app import CONFIG, PREFERS_DARK, THEMES
    from litman.server.themes import resolve_effective_theme

    backdrop = "mica"
    fallback = "#202020" if _system_prefers_dark() else "#f3f3f3"
    try:
        active = handle.app[THEMES].active()
        backdrop = str(active.get("backdrop") or "mica")
        resolved = resolve_effective_theme(active, handle.app[CONFIG],
                                          prefers_dark=handle.app[PREFERS_DARK])
        return str(resolved["base"]), backdrop, str(resolved["bg_hex"])
    except Exception:  # noqa: BLE001 - a missing registry must not block the window
        return ("dark" if _system_prefers_dark() else "light"), backdrop, fallback


def _theme_watch(handle, hwnd: int, stop: threading.Event) -> None:
    """Follow ``/api/health`` so the title bar matches the selected theme."""
    from litman.gui import dwm

    if not hwnd:
        return
    last = None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while not stop.is_set():
        try:
            request = urllib.request.Request(
                handle.url + "api/health",
                headers={"X-Litman-Token": handle.token})
            with opener.open(request, timeout=3) as response:
                data = json.loads(response.read().decode("utf-8"))
            raw_base = str(data.get("theme_base") or "").strip().casefold()
            # Same resolution as ``_initial_theme`` / theme.ts: a light-base
            # theme still means dark when the OS prefers dark. Without this the
            # first poll would undo the dark frame we just painted.
            base = "dark" if raw_base == "dark" or _system_prefers_dark() else "light"
            state = (base, data.get("backdrop", "mica"))
            if state != last:
                dwm.apply_theme(hwnd, base=state[0], backdrop=state[1])
                last = state
        except (urllib.error.URLError, OSError, ValueError):
            pass
        stop.wait(1.5)


def _run_webview(handle, portable_root: Path | str, picker=None) -> int:  # pragma: no cover - GUI
    import webview

    from litman.gui import dwm

    base, backdrop, bg_hex = _initial_theme(handle)
    window = webview.create_window(
        TITLE, handle.url, width=WINDOW_WIDTH, height=WINDOW_HEIGHT,
        min_size=MIN_SIZE, background_color=bg_hex, text_select=True)
    # V3.4-W20: upgrade 「选择文件夹…」 from the platform fallback to the
    # window-owned dialog. It is attached to *this* window, so the chooser is
    # modal to the app and can never appear behind it. Attached before
    # ``webview.start`` so the very first click after the page loads is already
    # served by the native, foreground dialog.
    attach = getattr(picker, "attach", None)
    if callable(attach):
        try:
            attach(webview_folder_picker(window))
        except Exception as exc:  # noqa: BLE001 - a missing dialog must not block the UI
            print("warn: 原生文件夹选择不可用（%s），改用系统回退。" % type(exc).__name__)
    stop = threading.Event()

    def _on_start(win) -> None:
        hwnd = dwm.window_handle(win)
        if hwnd:
            # Paint the frame in the theme the app is actually about to render,
            # not a hardcoded light: this is what removes the white flash.
            dwm.apply_theme(hwnd, base=base, backdrop=backdrop)
        threading.Thread(target=_theme_watch, args=(handle, hwnd, stop),
                         name="litman-dwm", daemon=True).start()

    try:
        webview.start(_on_start, window, gui="edgechromium", debug=False)
    finally:
        stop.set()
    return 0


def run(portable_root: Path | str | None = None, *, browser: bool = False,
        web_dir: Path | str | None = None) -> int:
    """Start the loopback server and show it in a window."""
    root = Path(portable_root).expanduser() if portable_root else default_portable_root()
    try:
        init_portable_root(root)
    except Exception as exc:  # noqa: BLE001 - portable root errors are fatal but printable
        print("error: %s" % exc)
        return 1

    resolved_web = Path(web_dir).expanduser().resolve() if web_dir else default_web_dir()
    if not (resolved_web / "index.html").is_file():
        print("warn: %s 还没有构建产物，界面会显示构建提示。" % resolved_web)

    picker = FolderPickerSlot()
    server = ServerThread(root, resolved_web, folder_picker=picker)
    server.start()
    if not server.wait_ready():
        print("error: 本地服务启动失败：%s" % (server.error,))
        return 1
    handle = server.handle
    try:
        if browser:
            print("LiteratureManager: %s" % handle.url)
            return open_browser_window(handle.url)
        try:
            return _run_webview(handle, root, picker)
        except Exception as exc:  # noqa: BLE001 - WebView2 missing, etc.
            print("warn: WebView2 窗口不可用（%s），改用浏览器窗口。" % type(exc).__name__)
            return open_browser_window(handle.url)
    finally:
        server.stop()


def main(argv: list | None = None) -> int:  # pragma: no cover - CLI shim
    import argparse

    parser = argparse.ArgumentParser(prog="litman.gui")
    parser.add_argument("--portable-root", default=None)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--web-dir", default=None)
    args = parser.parse_args(argv)
    return run(args.portable_root, browser=args.browser, web_dir=args.web_dir)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
