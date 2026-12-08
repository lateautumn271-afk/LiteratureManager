"""Native "pick a folder" dialogs for the library registration form.

Why this is a module and not three lines in ``launcher.py``: the same callable has
three completely different bodies depending on how the app is running, and the
HTTP handler must never know which one it got.

* **WebView2 window** (the product's only real deployment) — pywebview's
  ``create_file_dialog(FOLDER_DIALOG)``. It is modal *to the main window*: the
  dialog cannot open behind the app, which is the whole reason a WebView-hosted
  picker beats spawning a separate ``tkinter`` root. ``launcher.py`` attaches
  this one as soon as the window exists.
* **``python -m litman.server`` / ``--browser``** — no WebView, so the desktop
  shell falls back to the Windows common folder dialog through PowerShell, and
  then to ``tkinter.filedialog.askdirectory``. Both run on a worker thread
  (``asyncio.to_thread`` in the handler), never on the event loop.
* **Headless** — none of the above can open a window. That is not "the user
  cancelled": :class:`FolderPickerUnavailable` carries the reason and the
  endpoint answers ``E_FOLDER_PICKER_UNAVAILABLE`` instead of pretending.

Nothing in this module may import ``webview`` at module scope: pywebview is an
optional, GUI-only dependency and the server has to import cleanly without it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

#: The production picker signature: ``(initial_dir) -> absolute path | None``.
FolderPicker = Callable[[str | None], "str | None"]

#: A human might leave the dialog open for a long time. This is not a user-facing
#: timeout — it only exists so a wedged helper process cannot pin a request
#: thread forever. Ten minutes is far beyond any real selection.
PICK_TIMEOUT_SECONDS = 600.0

CREATE_NO_WINDOW = 0x08000000

#: Windows PowerShell 5.1 is present on every supported Windows; ``pwsh`` is not.
#: ``-STA`` is mandatory for WinForms: without it ``ShowDialog`` throws.
_PS_FOLDER_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = 'Select a literature library folder'
$dialog.ShowNewFolderButton = $true
$start = $env:LM_PICK_INITIAL
if ($start -and (Test-Path -LiteralPath $start -PathType Container)) {
    $dialog.SelectedPath = $start
}
$result = $dialog.ShowDialog()
if ($result -eq [System.Windows.Forms.DialogResult]::OK -and $dialog.SelectedPath) {
    [Console]::Out.Write($dialog.SelectedPath)
}
"""


class FolderPickerUnavailable(RuntimeError):
    """No GUI folder chooser exists in this process (headless, no display, ...)."""


def _powershell_executables() -> tuple:
    if sys.platform != "win32":
        return ()
    return ("powershell", "pwsh")


def _pick_with_powershell(initial_dir: str | None) -> str | None:
    """The native Windows folder dialog, via one short-lived PowerShell process.

    ``subprocess.run`` blocks the *calling* thread only; the endpoint calls it
    through ``asyncio.to_thread``, so the aiohttp loop keeps serving requests
    while the user browses their disk.
    """
    env = dict(os.environ)
    env["LM_PICK_INITIAL"] = str(initial_dir or "")
    errors = []
    for executable in _powershell_executables():
        if not executable:
            continue
        command = [executable, "-NoProfile", "-NonInteractive", "-STA",
                   "-ExecutionPolicy", "Bypass", "-Command", _PS_FOLDER_SCRIPT]
        try:
            completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=PICK_TIMEOUT_SECONDS, env=env,
                creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append("%s: %s" % (executable, type(exc).__name__))
            continue
        if completed.returncode != 0:
            errors.append("%s exited %d" % (executable, completed.returncode))
            continue
        text = completed.stdout.decode("utf-8", "replace").strip()
        return text or None  # empty stdout means the user closed the dialog
    raise FolderPickerUnavailable(
        "no Windows folder dialog: " + ("; ".join(errors) or "powershell missing"))


def _pick_with_tkinter(initial_dir: str | None) -> str | None:
    """Last resort: stdlib only, no extra dependency, no console helper."""
    try:
        import tkinter
        from tkinter import filedialog
    except Exception as exc:  # noqa: BLE001 - ImportError on a stripped runtime
        raise FolderPickerUnavailable("tkinter is unavailable: %s" % exc) from exc
    try:
        root = tkinter.Tk()
    except Exception as exc:  # noqa: BLE001 - TclError: no $DISPLAY / no desktop
        raise FolderPickerUnavailable("tkinter cannot open a window: %s" % exc) from exc
    try:
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except tkinter.TclError:  # pragma: no cover - window manager dependent
            pass
        picked = filedialog.askdirectory(
            parent=root, title="Select a literature library folder",
            initialdir=str(initial_dir or ""), mustexist=True)
        text = str(picked or "").strip()
        return text or None
    finally:
        try:
            root.destroy()
        except Exception:  # noqa: BLE001 - destroying a broken root must not raise
            pass


def default_folder_picker(initial_dir: str | None = None) -> str | None:
    """Platform chain used when no WebView window has attached its own picker.

    Order matters: the Windows common dialog first (native, remembers the last
    folder, no Tcl dependency), ``tkinter`` second. Both raise
    :class:`FolderPickerUnavailable` rather than returning ``None`` when they
    cannot even try, because "cancelled" and "impossible" are different answers
    for the UI.
    """
    backends = []
    if sys.platform == "win32":
        backends.append(_pick_with_powershell)
    backends.append(_pick_with_tkinter)

    reasons = []
    for backend in backends:
        try:
            return backend(initial_dir)
        except FolderPickerUnavailable as exc:
            reasons.append(str(exc))
    raise FolderPickerUnavailable("; ".join(reasons) or "no GUI folder chooser")


def first_selected_path(result) -> str | None:
    """Normalise whatever ``create_file_dialog`` returned into one path or ``None``.

    pywebview has shipped at least four shapes for the same call: ``None``,
    a bare ``str``, a ``tuple``/``list`` of ``str``, and (on some GTK/Qt builds)
    a sequence of wrapper objects with a ``.path`` attribute. All of them mean
    the same thing, so the caller should not have to care which version is
    installed.
    """
    if result is None:
        return None
    if isinstance(result, (str, os.PathLike)):
        text = os.fspath(result)
        return str(text) if str(text).strip() else None
    if isinstance(result, (list, tuple)):
        for item in result:
            picked = first_selected_path(item)
            if picked:
                return picked
        return None
    candidate = getattr(result, "path", None)
    if isinstance(candidate, (str, os.PathLike)):
        text = str(os.fspath(candidate)).strip()
        return text or None
    return None


def webview_folder_picker(window, webview_module=None) -> FolderPicker:
    """Bind ``window.create_file_dialog(FOLDER_DIALOG, ...)`` to one callable.

    ``webview_module`` exists so a test (or a future non-pywebview host) can pass
    a stand-in instead of importing the real package. The dialog is created from
    *this* window, which is what keeps it modal to the app instead of floating
    behind it.
    """
    if webview_module is None:  # pragma: no cover - exercised on a real desktop
        import webview as webview_module  # noqa: PLC0415 - optional dependency
    dialog_type = getattr(webview_module, "FOLDER_DIALOG", None)

    def pick(initial_dir: str | None = None) -> str | None:
        options: dict = {"allow_multiple": False}
        start = str(initial_dir or "").strip()
        if start:
            options["directory"] = start
        result = window.create_file_dialog(dialog_type, **options)
        return first_selected_path(result)

    return pick


class FolderPickerSlot:
    """A stable callable whose implementation can be upgraded at runtime.

    The server starts *before* the window exists (``ServerThread`` binds the port
    first so the URL is known), so the picker has to be a slot: the platform
    fallback answers immediately, and ``launcher.py`` swaps in the window-modal
    WebView dialog the moment ``create_window`` returns. Requests that arrive in
    between get the fallback, which is correct — just less pretty.
    """

    def __init__(self, fallback: FolderPicker | None = None) -> None:
        self._fallback: FolderPicker = fallback or default_folder_picker
        self._impl: FolderPicker | None = None

    def __call__(self, initial_dir: str | None = None) -> str | None:
        picker = self._impl or self._fallback
        return picker(initial_dir)

    def attach(self, picker: FolderPicker) -> None:
        self._impl = picker

    def detach(self) -> None:
        self._impl = None

    @property
    def backend(self) -> str:
        return "window" if self._impl is not None else "platform"


def suggested_library_name(picked: str | os.PathLike | None) -> str:
    """Folder name for the "库名" box; a drive root falls back to its letter."""
    text = str(picked or "").strip()
    if not text:
        return ""
    path = Path(text)
    name = path.name.strip()
    if name:
        return name
    return path.drive.strip("\\/:") or text


__all__ = [
    "FolderPicker",
    "FolderPickerSlot",
    "FolderPickerUnavailable",
    "PICK_TIMEOUT_SECONDS",
    "default_folder_picker",
    "first_selected_path",
    "suggested_library_name",
    "webview_folder_picker",
]
