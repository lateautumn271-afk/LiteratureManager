"""Zotero as a read-only neighbour (V3.3 Wave 17).

Three rules shape everything below, and they are not negotiable:

1. **Never write Zotero's own state.** ``zotero.sqlite`` is only ever *copied* and
   opened with ``PRAGMA query_only = ON``; ``prefs.js`` / ``profiles.ini`` /
   ``extensions.json`` are only ever *read*. There is no code path in this module
   that opens a Zotero file for writing.
2. **Loopback only.** The connector and the local API live at
   ``http://127.0.0.1:23119``. Ping uses a 0.35 s timeout, pushes 5 s. Nothing here
   resolves a hostname, dials the internet, or touches a CDP port.
3. **Every dependency is injectable.** Registry, ``%APPDATA%``, HTTP, the process
   launcher and the common install paths all arrive as arguments, so the unit tests
   are offline, deterministic and finish in milliseconds.

What we actually use, in the order Zotero itself would:

* the **install** — registry uninstall keys → ``App Paths\\zotero.exe`` →
  ``HKCR\\zotero\\shell\\open\\command`` → the usual ``Program Files`` locations;
* the **profile** — ``profiles.ini`` → ``prefs.js`` (data dir, base attachment path,
  local-API flag) → ``extensions.json`` (installed plugin names, informational only);
* the **library** — Zotero's local API when it is running and enabled, otherwise a
  throwaway snapshot of ``zotero.sqlite`` (+ ``-wal``), which is the only way to see
  rows that have not been checkpointed yet.

Everything we hand back is *their* data plus *our* identity function
(:func:`litman.db.database.compute_work_fingerprint`), which is what lets a Chinese
paper without a DOI match on title + first author + year.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import unicodedata
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Sequence

from .. import text_utils as _text_utils
from ..db.database import compute_work_fingerprint

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #

#: Zotero's own localhost ports. The connector and the local API share one server.
ZOTERO_BASE_URL = "http://127.0.0.1:23119"
CONNECTOR_PING_PATH = "/connector/ping"
CONNECTOR_SAVE_PATH = "/connector/saveItems"
LOCAL_API_ITEMS_PATH = "/api/users/0/items"
LOCAL_API_TOP_PATH = "/api/users/0/items/top"
LOCAL_API_COLLECTIONS_PATH = "/api/users/0/collections"

#: A liveness probe must never make the UI wait: 350 ms is ~3× a healthy loopback
#: round trip and still under half a second as required.
PING_TIMEOUT_SECONDS = 0.35
#: A push is a real transfer to a local app; 5 s is the documented ceiling.
PUSH_TIMEOUT_SECONDS = 5.0
#: Reading a page of the local API is a local SQLite query inside Zotero.
API_TIMEOUT_SECONDS = 5.0

#: Real-time push is a convenience, not a bulk channel. Beyond this the answer is
#: BibLaTeX/RIS, which does not depend on Zotero being open at all.
MAX_LIVE_PUSH_ITEMS = 50

#: Hard stop while paging the local API, so a broken Zotero cannot spin forever.
LOCAL_API_MAX_ITEMS = 2000
LOCAL_API_PAGE_SIZE = 100

#: ``itemTypes.typeName`` values that are never bibliography.
NON_BIBLIO_TYPES = ("attachment", "note", "annotation")

#: Consumed by the diagnostics endpoint; the help page scrolls to this anchor.
ZOTERO_ANCHOR = "zotero-setup"

#: RIS type per Litman work kind.
_RIS_TYPES = {"ARTICLE": "JOUR", "BOOK": "BOOK", "CHAPTER": "CHAP"}
_BIBLATEX_TYPES = {"ARTICLE": "article", "BOOK": "book", "CHAPTER": "incollection"}


class ZoteroError(RuntimeError):
    """A Zotero interaction this build refuses or cannot complete."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------- #
# data shapes
# --------------------------------------------------------------------------- #
@dataclass
class ZoteroItem:
    """One bibliography item as Zotero sees it (never a file operation)."""

    item_id: int
    item_key: str
    item_type: str
    title: str = ""
    authors: list = field(default_factory=list)
    first_author_family: str = ""
    year: int | None = None
    doi: str | None = None
    extra: str = ""
    collections: list = field(default_factory=list)

    @property
    def select_uri(self) -> str:
        return "zotero://select/library/items/" + str(self.item_key or "")

    @property
    def fingerprint(self) -> str | None:
        return compute_work_fingerprint(title=self.title,
                                        first_author_family=self.first_author_family,
                                        year=self.year)

    def to_dict(self) -> dict:
        return {
            "item_id": self.item_id,
            "item_key": self.item_key,
            "item_type": self.item_type,
            "title": self.title,
            "authors": list(self.authors),
            "first_author_family": self.first_author_family,
            "year": self.year,
            "doi": self.doi,
            "extra": self.extra,
            "collections": list(self.collections),
            "select_uri": self.select_uri,
        }


@dataclass
class ZoteroCollection:
    key: str
    name: str
    parent_key: str | None = None
    item_count: int = 0

    def to_dict(self) -> dict:
        return {"key": self.key, "name": self.name,
                "parent_key": self.parent_key, "item_count": self.item_count}


@dataclass
class ZoteroIndex:
    """A read-only view of somebody's Zotero library."""

    items: list = field(default_factory=list)
    collections: list = field(default_factory=list)
    by_doi: dict = field(default_factory=dict)
    by_fingerprint: dict = field(default_factory=dict)
    source: str = "sqlite"
    sqlite_path: str = ""

    @property
    def total(self) -> int:
        return len(self.items)

    def to_dict(self, *, with_items: bool = True) -> dict:
        payload = {
            "source": self.source,
            "sqlite_path": self.sqlite_path,
            "total_items": len(self.items),
            "total_collections": len(self.collections),
            "by_doi": len(self.by_doi),
            "by_fingerprint": len(self.by_fingerprint),
            "collections": [item.to_dict() for item in self.collections],
        }
        if with_items:
            payload["items"] = [item.to_dict() for item in self.items]
        return payload


@dataclass
class ZoteroStatus:
    """Everything the setup card needs, and nothing that writes."""

    installed: bool = False
    exe_path: str = ""
    version: str = ""
    source: str = "none"          # override | registry | fallback | none
    profile_dir: str = ""
    data_dir: str = ""
    sqlite_path: str = ""
    sqlite_exists: bool = False
    base_attachment_path: str = ""
    local_api_enabled: bool = False
    running: bool = False
    local_api_reachable: bool = False
    addons: list = field(default_factory=list)
    exe_override: str = ""
    data_dir_override: str = ""

    def to_dict(self) -> dict:
        return {
            "installed": bool(self.installed),
            "exe_path": self.exe_path,
            "version": self.version,
            "source": self.source,
            "profile_dir": self.profile_dir,
            "data_dir": self.data_dir,
            "sqlite_path": self.sqlite_path,
            "sqlite_exists": bool(self.sqlite_exists),
            "base_attachment_path": self.base_attachment_path,
            "local_api_enabled": bool(self.local_api_enabled),
            "running": bool(self.running),
            "local_api_reachable": bool(self.local_api_reachable),
            "addons": [dict(entry) for entry in self.addons],
            "exe_override": self.exe_override,
            "data_dir_override": self.data_dir_override,
        }


# --------------------------------------------------------------------------- #
# injectable defaults
# --------------------------------------------------------------------------- #
def _default_reg_reader(hive: str, path: str, *, subkeys: bool = False):
    """Read the Windows registry **read-only**.

    Contract (also what the tests implement): ``reg_reader(hive, path, subkeys=False)``
    returns a ``dict`` of values for that key, or a ``list`` of child key names when
    ``subkeys=True``. A missing key returns ``{}`` / ``[]`` — never raises.

    ``hive`` is one of ``"HKLM"`` / ``"HKCU"`` / ``"HKCR"``. On a non-Windows host
    (and on a locked-down machine) every call returns empty, which simply makes the
    registry layer contribute nothing.
    """
    if sys.platform != "win32":  # pragma: no cover - exercised on Windows only
        return [] if subkeys else {}
    try:  # pragma: no cover - stdlib registry access
        import winreg
    except ImportError:  # pragma: no cover
        return [] if subkeys else {}
    roots = {"HKLM": winreg.HKEY_LOCAL_MACHINE, "HKCU": winreg.HKEY_CURRENT_USER,
             "HKCR": winreg.HKEY_CLASSES_ROOT}
    root = roots.get(str(hive).upper())
    if root is None:  # pragma: no cover
        return [] if subkeys else {}
    try:  # pragma: no cover
        with winreg.OpenKey(root, path) as key:
            if subkeys:
                names = []
                index = 0
                while True:
                    try:
                        names.append(winreg.EnumKey(key, index))
                    except OSError:
                        return names
                    index += 1
            values = {}
            index = 0
            while True:
                try:
                    name, value, _kind = winreg.EnumValue(key, index)
                except OSError:
                    return values
                values[name] = value
                index += 1
    except OSError:  # pragma: no cover
        return [] if subkeys else {}


def _opener():
    """A urllib opener with proxies disabled — loopback must never be proxied."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _default_http_get(url: str, timeout: float) -> tuple[int, str]:
    request = urllib.request.Request(url, method="GET")
    with _opener().open(request, timeout=timeout) as response:
        return int(response.status), response.read(2 ** 20).decode("utf-8", "replace")


def _default_http_post(url: str, body: bytes, headers: dict,
                       timeout: float) -> tuple[int, str]:
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers=dict(headers))
    try:
        with _opener().open(request, timeout=timeout) as response:
            return int(response.status), response.read(2 ** 20).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:  # a 4xx still carries a readable body
        return int(exc.code), exc.read().decode("utf-8", "replace")


def _default_launcher(exe_path: str):
    """Start Zotero detached: a launcher must never own the GUI's lifetime."""
    flags = 0
    if sys.platform == "win32":  # pragma: no cover - real process creation
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
    return subprocess.Popen([str(exe_path)], close_fds=True, creationflags=flags)


def _default_appdata_dir() -> Path:
    import os
    raw = os.environ.get("APPDATA") or ""
    if raw.strip():
        return Path(raw)
    return Path.home() / "AppData" / "Roaming"


def _default_common_exe_paths(environ=None) -> list:
    """The three usual install locations, in the order Zotero's installer uses them.

    Built from environment variables only — no absolute path is ever hardcoded here,
    which is also why this function is safe to read in a review.
    """
    import os
    env = environ if environ is not None else os.environ
    roots = []
    for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        value = str(env.get(name) or "").strip()
        if value:
            roots.append(Path(value) / "Zotero" / "zotero.exe")
    return roots


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _text(value) -> str:
    return str(value if value is not None else "").strip()


def _norm_doi(value) -> str:
    """Lowercase, no resolver prefix, no ``doi:`` — the form we compare on."""
    text = _text(value).casefold()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/",
                   "http://dx.doi.org/", "doi:"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text.strip()


def _year_of(value) -> int | None:
    return _text_utils.extract_year(
        _text(value), pattern=re.compile(r"(1[89]\d{2}|2[01]\d{2})"), group=1,
        min_year=1800, max_year=2100)


def _pref_value(raw: str):
    """``prefs.js`` right-hand side → Python value (JSON subset is enough)."""
    text = (raw or "").strip().rstrip(";").strip()
    if not text:
        return ""
    if text.startswith('"'):
        try:
            return json.loads(text)
        except ValueError:
            return text.strip('"')
    if text in ("true", "false"):
        return text == "true"
    try:
        return int(text)
    except ValueError:
        return text


_PREF_RE = re.compile(
    r'^\s*user_pref\(\s*"((?:[^"\\]|\\.)*)"\s*,\s*(.+?)\s*\)\s*;\s*$', re.MULTILINE)


def parse_prefs_js(text: str) -> dict:
    """Every ``user_pref("k", v);`` line → ``{k: v}``; a broken line is skipped.

    Deliberately a regex and not a JS engine: ``prefs.js`` is a generated file whose
    right-hand side is always a JSON scalar or ``true``/``false``.
    """
    prefs: dict = {}
    for match in _PREF_RE.finditer(str(text or "")):
        name, raw = match.group(1), match.group(2)
        prefs[name] = _pref_value(raw)
    return prefs


def read_profiles_ini(path) -> dict:
    """Pick the profile Zotero would start, and resolve its directory.

    ``Default=1`` wins, then ``Name=default``, then the first profile. A relative
    ``Path=`` is resolved against the ini's own directory, exactly like Mozilla.
    """
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    import configparser
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error:
        return {}
    profiles = []
    for section in parser.sections():
        if not section.casefold().startswith("profile"):
            continue
        raw_path = _text(parser.get(section, "Path", fallback=""))
        if not raw_path:
            continue
        relative = _text(parser.get(section, "IsRelative", fallback="1")) != "0"
        resolved = (target.parent / raw_path) if relative else Path(raw_path)
        profiles.append({
            "name": _text(parser.get(section, "Name", fallback="")),
            "path": str(resolved),
            "default": _text(parser.get(section, "Default", fallback="")) == "1",
        })
    if not profiles:
        return {}
    chosen = next((item for item in profiles if item["default"]), None)
    if chosen is None:
        chosen = next((item for item in profiles
                       if item["name"].casefold() == "default"), None)
    if chosen is None:
        chosen = profiles[0]
    return {"profile_dir": chosen["path"], "profile_name": chosen["name"],
            "profiles": profiles}


def read_extensions_json(path) -> list:
    """Installed add-ons as ``[{id, name}]`` — information only, never a dependency.

    Zotero writes a Firefox-style ``extensions.json``; a name may live under
    ``defaultLocale`` or ``locales``, so both are read and the id is kept as fallback.
    """
    target = Path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return []
    addons = payload.get("addons") if isinstance(payload, dict) else None
    if not isinstance(addons, list):
        return []
    found = []
    for entry in addons:
        if not isinstance(entry, dict):
            continue
        addon_id = _text(entry.get("id"))
        if not addon_id:
            continue
        name = _text(entry.get("name"))
        if not name:
            locale = entry.get("defaultLocale")
            if isinstance(locale, dict):
                name = _text(locale.get("name"))
        if not name and isinstance(entry.get("locales"), list):
            for item in entry["locales"]:
                if isinstance(item, dict) and _text(item.get("name")):
                    name = _text(item["name"])
                    break
        found.append({"id": addon_id, "name": name or addon_id})
    return found


def _parse_shell_command(raw) -> str:
    """``"C:\\…\\zotero.exe" "%1"`` → the executable path."""
    text = _text(raw)
    if not text:
        return ""
    if text.startswith('"'):
        end = text.find('"', 1)
        candidate = text[1:end] if end > 0 else text.strip('"')
    else:
        candidate = text.split(" ")[0]
    candidate = candidate.strip()
    return candidate if candidate.casefold().endswith("zotero.exe") else ""


# --------------------------------------------------------------------------- #
# 1. detection (read-only)
# --------------------------------------------------------------------------- #
_UNINSTALL_PATHS = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
)
_APP_PATH_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\zotero.exe"
_SHELL_KEY = r"zotero\shell\open\command"


def _detect_from_registry(reg_reader) -> tuple[str, str]:
    """``(exe_path, version)`` from the registry; ``("", "")`` when nothing is there.

    Three sources in Zotero's own precedence: the uninstall entry (it carries
    ``DisplayVersion`` too), ``App Paths`` (the documented way to find an installed
    Windows app), and the ``zotero://`` protocol handler.
    """
    for base in _UNINSTALL_PATHS:
        try:
            keys = reg_reader("HKLM", base, subkeys=True) or []
        except Exception:  # noqa: BLE001 - a hostile registry must not break the probe
            keys = []
        for name in keys:
            try:
                values = reg_reader("HKLM", base + "\\" + str(name)) or {}
            except Exception:  # noqa: BLE001
                continue
            if "zotero" not in _text(values.get("DisplayName")).casefold():
                continue
            version = _text(values.get("DisplayVersion"))
            icon = _text(values.get("DisplayIcon"))
            if icon.casefold().endswith("zotero.exe"):
                return icon, version
            location = _text(values.get("InstallLocation"))
            if location:
                candidate = Path(location) / "zotero.exe"
                if candidate.is_file():
                    return str(candidate), version
    try:
        app_path = reg_reader("HKLM", _APP_PATH_KEY) or {}
    except Exception:  # noqa: BLE001
        app_path = {}
    for key in ("", "Path", "Executable"):
        candidate = _text(app_path.get(key))
        if candidate.casefold().endswith("zotero.exe"):
            return candidate, ""
    try:
        shell = reg_reader("HKCR", _SHELL_KEY) or {}
    except Exception:  # noqa: BLE001
        shell = {}
    return _parse_shell_command(shell.get("")), ""


def detect_zotero(config=None, *, reg_reader=None, appdata_dir=None,
                  http_get=None, probe: bool = True,
                  common_exe_paths=None) -> ZoteroStatus:
    """Discover an installed Zotero without writing, dialing or guessing.

    Layer order for the executable: manual override → registry → common paths.
    The profile / data dir is always read (it is two small files) so a user whose
    Zotero lives on another drive still gets export support.
    """
    reg_reader = reg_reader or _default_reg_reader
    http_get = http_get or _default_http_get
    appdata = Path(appdata_dir) if appdata_dir is not None else _default_appdata_dir()
    status = ZoteroStatus()

    override_exe = _text(getattr(config, "zotero_exe_path", ""))
    override_data = _text(getattr(config, "zotero_data_dir", ""))
    status.exe_override = override_exe
    status.data_dir_override = override_data

    if override_exe:
        candidate = Path(override_exe).expanduser()
        if candidate.is_file():
            status.exe_path = str(candidate)
            status.source = "override"
    if not status.exe_path:
        exe, version = _detect_from_registry(reg_reader)
        if exe and Path(exe).is_file():
            status.exe_path, status.version, status.source = exe, version, "registry"
    if not status.exe_path:
        paths = (common_exe_paths if common_exe_paths is not None
                 else _default_common_exe_paths())
        for candidate in paths:
            path = Path(candidate if isinstance(candidate, Path) else str(candidate))
            if path.is_file():
                status.exe_path = str(path)
                status.source = "fallback"
                break
    status.installed = bool(status.exe_path) and Path(status.exe_path).is_file()

    # -- layer 2: profile / prefs / extensions --------------------------------
    zotero_dir = appdata / "Zotero" / "Zotero"
    profile = read_profiles_ini(zotero_dir / "profiles.ini")
    profile_dir = Path(profile["profile_dir"]) if profile.get("profile_dir") else None
    if profile_dir is not None:
        status.profile_dir = str(profile_dir)
    prefs: dict = {}
    if profile_dir is not None:
        prefs_path = profile_dir / "prefs.js"
        if prefs_path.is_file():
            try:
                prefs = parse_prefs_js(prefs_path.read_text(encoding="utf-8",
                                                            errors="replace"))
            except OSError:
                prefs = {}
        status.addons = read_extensions_json(profile_dir / "extensions.json")

    base_attachment = _text(prefs.get("extensions.zotero.baseAttachmentPath"))
    status.base_attachment_path = base_attachment
    status.local_api_enabled = prefs.get(
        "extensions.zotero.httpServer.localAPI.enabled") is True

    data_dir = ""
    if override_data:
        data_dir = override_data
    else:
        use_data_dir = prefs.get("extensions.zotero.useDataDir") is True
        configured = _text(prefs.get("extensions.zotero.dataDir"))
        if use_data_dir and configured:
            data_dir = configured
        else:
            # ``%APPDATA%`` is ``<home>/AppData/Roaming``; the default data dir is
            # ``<home>/Zotero``. Derived, never hardcoded.
            data_dir = str(appdata.parent.parent / "Zotero")
    status.data_dir = data_dir
    sqlite_path = Path(data_dir) / "zotero.sqlite" if data_dir else None
    status.sqlite_path = str(sqlite_path) if sqlite_path is not None else ""
    status.sqlite_exists = bool(sqlite_path is not None and sqlite_path.is_file())

    # -- layer 3: liveness on loopback ---------------------------------------
    if probe:
        try:
            code, _body = http_get(ZOTERO_BASE_URL + CONNECTOR_PING_PATH,
                                   PING_TIMEOUT_SECONDS)
            status.running = 200 <= int(code) < 400
        except Exception:  # noqa: BLE001 - "not running" is a normal answer
            status.running = False
        if status.running and status.local_api_enabled:
            try:
                code, _body = http_get(
                    ZOTERO_BASE_URL + LOCAL_API_ITEMS_PATH + "?limit=1",
                    PING_TIMEOUT_SECONDS)
                status.local_api_reachable = 200 <= int(code) < 300
            except Exception:  # noqa: BLE001
                status.local_api_reachable = False

    return status


# --------------------------------------------------------------------------- #
# 2. baseAttachmentPath audit (advisory, never a mutation)
# --------------------------------------------------------------------------- #
def check_base_attachment_alignment(status: ZoteroStatus,
                                    library_roots: Iterable) -> dict:
    """Compare Zotero's *linked attachment base directory* with our library roots.

    Advisory only: this function has no write path at all. It answers the one
    question that decides whether a later disk move will break every link —
    "are these two looking at the same tree?".
    """
    base = _text(getattr(status, "base_attachment_path", ""))
    roots = [Path(str(item)) for item in (library_roots or []) if _text(item)]
    payload = {
        "aligned": None,
        "base_attachment_path": base,
        "library_roots": [str(item) for item in roots],
        "code": "",
        "message": "",
        "read_only": True,
        "anchor": ZOTERO_ANCHOR,
    }
    if not base:
        payload.update({
            "code": "ZOTERO_BASE_ATTACHMENT_UNSET",
            "message": ("Zotero 尚未设置「链接附件的根目录」。建议在 Zotero 的"
                        "「设置 → 文件和文件夹」里指向与文献库同盘（最好是同一父目录）"
                        "的位置，否则搬盘后所有链接附件会断链。本程序只做体检，"
                        "不会修改 Zotero 的任何配置。"),
        })
        return payload

    base_path = Path(base).expanduser()
    if not base_path.exists():
        payload.update({
            "aligned": False,
            "code": "ZOTERO_BASE_ATTACHMENT_MISSING",
            "message": ("Zotero 的「链接附件根目录」指向一个不存在的目录：%s。"
                        "搬盘或改名后最常见就是这个状态；请在 Zotero 设置里重新选一次"
                        "（本程序只体检，不修改）。" % base),
        })
        return payload
    if not roots:
        payload.update({
            "code": "ZOTERO_NO_LIBRARY",
            "message": ("还没有登记文献库根目录，无法判断是否对齐。添加文献库后会自动比对；"
                        "Zotero 配置保持原样。"),
        })
        return payload

    for root in roots:
        root_path = Path(root).expanduser()
        same = base_path == root_path
        base_is_ancestor = _is_ancestor(base_path, root_path)
        root_is_ancestor = _is_ancestor(root_path, base_path)
        sibling = base_path.parent == root_path.parent
        if same or base_is_ancestor or root_is_ancestor or sibling:
            payload.update({
                "aligned": True,
                "code": "ZOTERO_BASE_ATTACHMENT_ALIGNED",
                "message": ("「链接附件根目录」与文献库（%s）在同一棵目录树下，"
                            "搬动整个父目录不会断链。" % root_path),
            })
            return payload

    payload.update({
        "aligned": False,
        "code": "ZOTERO_BASE_ATTACHMENT_MISALIGNED",
        "message": ("「链接附件根目录」(%s) 与已登记的文献库根目录不在同一父目录下。"
                    "若把文献库搬到别的盘，Zotero 的链接附件会全部断链。建议在 Zotero 的"
                    "「设置 → 文件和文件夹」里把根目录改到文献库所在的盘（本程序只体检，"
                    "不会修改 Zotero 的配置）。" % base),
    })
    return payload


def _is_ancestor(parent: Path, child: Path) -> bool:
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return parent != child


# --------------------------------------------------------------------------- #
# 3. read-only index
# --------------------------------------------------------------------------- #
def _creator_name(first: str, last: str, field_mode: int) -> str:
    """``fieldMode=1`` stores a single-field name (``张三``) in ``lastName``."""
    if int(field_mode or 0) == 1:
        return _text(last) or _text(first)
    first, last = _text(first), _text(last)
    if first and last:
        return "%s %s" % (first, last)
    return last or first


def _index_append(index: ZoteroIndex, item: ZoteroItem) -> None:
    index.items.append(item)
    if item.doi:
        index.by_doi.setdefault(_norm_doi(item.doi), item)
    fingerprint = item.fingerprint
    if fingerprint:
        index.by_fingerprint.setdefault(fingerprint, item)


_INDEX_SQL = (
    "SELECT i.itemID AS item_id, i.key AS item_key, it.typeName AS type_name,"
    " (SELECT v.value FROM itemData d JOIN fields f ON f.fieldID = d.fieldID"
    "   JOIN itemDataValues v ON v.valueID = d.valueID"
    "   WHERE d.itemID = i.itemID AND f.fieldName = 'title') AS title,"
    " (SELECT v.value FROM itemData d JOIN fields f ON f.fieldID = d.fieldID"
    "   JOIN itemDataValues v ON v.valueID = d.valueID"
    "   WHERE d.itemID = i.itemID AND f.fieldName = 'DOI') AS doi,"
    " (SELECT v.value FROM itemData d JOIN fields f ON f.fieldID = d.fieldID"
    "   JOIN itemDataValues v ON v.valueID = d.valueID"
    "   WHERE d.itemID = i.itemID AND f.fieldName = 'date') AS date,"
    " (SELECT v.value FROM itemData d JOIN fields f ON f.fieldID = d.fieldID"
    "   JOIN itemDataValues v ON v.valueID = d.valueID"
    "   WHERE d.itemID = i.itemID AND f.fieldName = 'extra') AS extra"
    " FROM items i JOIN itemTypes it ON it.itemTypeID = i.itemTypeID"
    " WHERE i.itemID NOT IN (SELECT itemID FROM deletedItems)"
    "   AND it.typeName NOT IN ('attachment', 'note', 'annotation')"
    " ORDER BY i.itemID"
)


def _read_index_rows(connection, *, sqlite_path: str = "",
                     max_items: int = LOCAL_API_MAX_ITEMS) -> ZoteroIndex:
    """Turn a ``query_only`` connection into a :class:`ZoteroIndex`."""
    index = ZoteroIndex(source="sqlite", sqlite_path=sqlite_path)
    try:
        rows = connection.execute(_INDEX_SQL).fetchall()
    except sqlite3.Error as exc:
        raise ZoteroError("E_ZOTERO_SQLITE", str(exc)) from exc

    collections_by_id: dict = {}
    collection_keys: dict = {}
    try:
        for row in connection.execute(
                "SELECT c.collectionID AS id, c.key AS key, c.collectionName AS name,"
                " p.key AS parent_key FROM collections c"
                " LEFT JOIN collections p ON p.collectionID = c.parentCollectionID"):
            collections_by_id[int(row[0])] = ZoteroCollection(
                key=_text(row[1]), name=_text(row[2]) or _text(row[1]),
                parent_key=_text(row[3]) or None)
            collection_keys[_text(row[1])] = _text(row[2]) or _text(row[1])
        for row in connection.execute(
                "SELECT collectionID, count(*) FROM collectionItems GROUP BY collectionID"):
            collection = collections_by_id.get(int(row[0]))
            if collection is not None:
                collection.item_count = int(row[1])
    except sqlite3.Error:
        collections_by_id = {}

    members: dict = {}
    try:
        for row in connection.execute(
                "SELECT ci.itemID AS item_id, c.key AS key FROM collectionItems ci"
                " JOIN collections c ON c.collectionID = ci.collectionID"):
            members.setdefault(int(row[0]), []).append(_text(row[1]))
    except sqlite3.Error:
        members = {}

    creators: dict = {}
    try:
        for row in connection.execute(
                "SELECT ic.itemID AS item_id, c.firstName AS first, c.lastName AS last,"
                " c.fieldMode AS field_mode FROM itemCreators ic"
                " JOIN creators c ON c.creatorID = ic.creatorID"
                " ORDER BY ic.itemID, ic.orderIndex"):
            creators.setdefault(int(row[0]), []).append((row[1], row[2], row[3]))
    except sqlite3.Error:
        creators = {}

    for row in rows[:max_items]:
        item = ZoteroItem(
            item_id=int(row[0]), item_key=_text(row[1]), item_type=_text(row[2]),
            title=_text(row[3]), doi=_norm_doi(row[4]) or None,
            year=_year_of(row[5]), extra=_text(row[6]),
        )
        people = creators.get(item.item_id, [])
        item.authors = [_creator_name(first, last, mode) for first, last, mode in people]
        if people:
            first_last = _text(people[0][1]) or _text(people[0][0])
            item.first_author_family = first_last
        keys = members.get(item.item_id, [])
        item.collections = [collection_keys.get(key, key) for key in keys]
        _index_append(index, item)

    index.collections = sorted(collections_by_id.values(),
                               key=lambda entry: (entry.name.casefold(), entry.key))
    return index


def _index_from_local_api(*, http_get=None, max_items: int = LOCAL_API_MAX_ITEMS,
                          page_size: int = LOCAL_API_PAGE_SIZE) -> ZoteroIndex:
    """Read the shortlist through Zotero's own local API (no file copy at all)."""
    http_get = http_get or _default_http_get
    index = ZoteroIndex(source="local_api")

    collection_names: dict = {}
    collection_parents: dict = {}
    counts: dict = {}
    try:
        code, body = http_get(ZOTERO_BASE_URL + LOCAL_API_COLLECTIONS_PATH
                              + "?limit=100", API_TIMEOUT_SECONDS)
        if 200 <= int(code) < 300:
            for entry in json.loads(body or "[]"):
                data = entry.get("data") if isinstance(entry, dict) else None
                data = data if isinstance(data, dict) else entry
                key = _text((entry or {}).get("key") or data.get("key"))
                name = _text(data.get("name"))
                raw_parent = data.get("parentCollection")
                parent = _text(raw_parent) if isinstance(raw_parent, str) else ""
                collection_names[key] = name or key
                collection_parents[key] = parent or None
    except Exception:  # noqa: BLE001 - a broken collections list must not kill items
        collection_names = {}

    start = 0
    while len(index.items) < max_items:
        try:
            code, body = http_get(
                "%s%s?limit=%d&start=%d" % (ZOTERO_BASE_URL, LOCAL_API_TOP_PATH,
                                            page_size, start),
                API_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001
            if index.items:
                break
            raise ZoteroError("E_ZOTERO_LOCAL_API", str(exc)) from exc
        if not (200 <= int(code) < 300):
            if index.items:
                break
            raise ZoteroError("E_ZOTERO_LOCAL_API", "HTTP %s" % code)
        try:
            batch = json.loads(body or "[]")
        except ValueError:
            break
        if not isinstance(batch, list) or not batch:
            break
        for entry in batch:
            data = entry.get("data") if isinstance(entry, dict) else None
            data = data if isinstance(data, dict) else entry
            if not isinstance(data, dict):
                continue
            item_type = _text(data.get("itemType"))
            if item_type in NON_BIBLIO_TYPES:
                continue
            key = _text((entry or {}).get("key") or data.get("key"))
            item = ZoteroItem(
                item_id=int((entry or {}).get("version") or 0), item_key=key,
                item_type=item_type, title=_text(data.get("title")),
                doi=_norm_doi(data.get("DOI")) or None,
                year=_year_of(data.get("date")), extra=_text(data.get("extra")),
            )
            creators = data.get("creators") or []
            names = []
            for creator in creators:
                if not isinstance(creator, dict):
                    continue
                name = _text(creator.get("name"))
                if not name:
                    name = _creator_name(creator.get("firstName"),
                                         creator.get("lastName"), 0)
                if name:
                    names.append(name)
            item.authors = names
            if creators and isinstance(creators[0], dict):
                first = creators[0]
                item.first_author_family = (_text(first.get("lastName"))
                                            or _text(first.get("name")))
            keys = data.get("collections") or []
            item.collections = [collection_names.get(_text(k), _text(k)) for k in keys
                                if _text(k)]
            for key_name in data.get("collections") or []:
                counts[_text(key_name)] = counts.get(_text(key_name), 0) + 1
            _index_append(index, item)
        start += page_size
        if len(batch) < page_size:
            break

    index.collections = [
        ZoteroCollection(key=key, name=name, parent_key=collection_parents.get(key),
                         item_count=int(counts.get(key, 0)))
        for key, name in sorted(collection_names.items(), key=lambda kv: kv[1].casefold())
    ]
    return index


@contextlib.contextmanager
def _snapshot_connection(sqlite_path, temp_root, sqlite_connect=None):
    """Copy ``zotero.sqlite`` (+ its ``-wal``) into a throwaway dir and open it read-only.

    One place owns the copy/cleanup contract, so every reader (index, collection
    list, missing-PDF scan) inherits the same guarantee: **the snapshot is always
    removed**, including when the copy itself fails or a query blows up inside the
    ``with`` body. The WAL matters because Zotero keeps recent rows there until it
    checkpoints — a snapshot without it silently serves a stale library.
    """
    temp_dir = Path(temp_root)
    temp_dir.mkdir(parents=True, exist_ok=True)
    snapshot = temp_dir / ("zotero_snap_" + uuid.uuid4().hex[:12])
    snapshot.mkdir(parents=True, exist_ok=False)
    connection = None
    try:
        shutil.copy2(str(sqlite_path), str(snapshot / "zotero.sqlite"))
        wal = Path(str(sqlite_path) + "-wal")
        if wal.is_file():
            shutil.copy2(str(wal), str(snapshot / "zotero.sqlite-wal"))
        connect = sqlite_connect or sqlite3.connect
        connection = connect(str(snapshot / "zotero.sqlite"))
        # Named columns: the scan reads eight of them and index arithmetic in a
        # twenty-line SELECT is how a wrong column silently ships.
        connection.row_factory = sqlite3.Row
        # Nothing downstream can write through this handle, by construction.
        connection.execute("PRAGMA query_only = ON")
        yield connection
    except ZoteroError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise ZoteroError("E_ZOTERO_SNAPSHOT", str(exc)) from exc
    finally:
        if connection is not None:
            with contextlib.suppress(Exception):
                connection.close()
        # Unconditional: a failed read must not leave a copy of somebody's library
        # (or its WAL) sitting in our temp directory.
        shutil.rmtree(snapshot, ignore_errors=True)


def read_zotero_index(status: ZoteroStatus, temp_root, *, http_get=None,
                      sqlite_connect=None, snapshot_fn=None,
                      max_items: int = LOCAL_API_MAX_ITEMS) -> ZoteroIndex:
    """The library index, from the cheapest source that can actually answer.

    Local API first (no copy, always current), then a throwaway snapshot of
    ``zotero.sqlite``. Both are read-only; the snapshot directory lives under
    ``temp_root`` and is deleted before this function returns.
    """
    if getattr(status, "running", False) and getattr(status, "local_api_reachable", False):
        try:
            return _index_from_local_api(http_get=http_get or _default_http_get,
                                         max_items=max_items)
        except ZoteroError:
            pass  # fall through to the snapshot: a read-only index beats no index

    sqlite_path = _text(getattr(status, "sqlite_path", ""))
    if not sqlite_path or not Path(sqlite_path).is_file():
        raise ZoteroError("E_ZOTERO_NO_INDEX",
                          "Zotero 未运行且找不到 zotero.sqlite：无法读取文献库索引")
    with _snapshot_connection(sqlite_path, temp_root, sqlite_connect) as connection:
        return _read_index_rows(connection, sqlite_path=sqlite_path,
                                max_items=max_items)


# --------------------------------------------------------------------------- #
# 3b. the reverse direction: which Zotero items have no usable local PDF
# --------------------------------------------------------------------------- #
#: Two honest reasons, and nothing else. "no_pdf" means Zotero has no PDF child
#: attachment at all; "broken_link" means it has one but the file is not on disk.
MISSING_NO_PDF = "no_pdf"
MISSING_BROKEN_LINK = "broken_link"

#: ``itemAttachments.linkMode`` — 0 imported file, 1 imported URL, 2 linked file,
#: 3 linked URL. The Web API spells them out; the SQLite column is the integer, so
#: both spellings are understood (:func:`_link_mode`).
_LINK_MODE_STORAGE = (0, 1)
_LINK_MODE_LINKED_FILE = 2
_LINK_MODE_LINKED_URL = 3
_LINK_MODE_NAMES = {"imported_file": 0, "imported_url": 1, "linked_file": 2,
                    "linked_url": 3}

#: Zotero's prefixes inside ``itemAttachments.path``.
_STORAGE_PREFIX = "storage:"
_ATTACHMENTS_PREFIX = "attachments:"

#: One scan, one queue import: beyond this the answer is "narrow it down".
MAX_MISSING_ITEMS = 500

#: How many bibliography items a Local-API-only scan may look at. Each item costs
#: one ``/children`` round trip, so this path stays deliberately small.
LOCAL_API_SCAN_CEILING = 800

_CREATOR_SQL = (
    "SELECT ic.itemID AS item_id, c.firstName AS first, c.lastName AS last,"
    " c.fieldMode AS field_mode FROM itemCreators ic"
    " JOIN creators c ON c.creatorID = ic.creatorID"
    " ORDER BY ic.itemID, ic.orderIndex"
)

_ATTACHMENT_SQL = (
    "SELECT a.parentItemID AS parent_id, i.key AS item_key,"
    " a.linkMode AS link_mode, a.contentType AS content_type, a.path AS path"
    " FROM itemAttachments a JOIN items i ON i.itemID = a.itemID"
    " WHERE a.parentItemID IS NOT NULL"
    "   AND a.itemID NOT IN (SELECT itemID FROM deletedItems)"
    " ORDER BY a.parentItemID, a.itemID"
)

_COLLECTION_ROW_SQL = (
    "SELECT c.collectionID AS id, c.key AS key, c.collectionName AS name,"
    " p.key AS parent_key FROM collections c"
    " LEFT JOIN collections p ON p.collectionID = c.parentCollectionID"
)

_COLLECTION_MEMBER_SQL = (
    "SELECT ci.itemID AS item_id, c.key AS key FROM collectionItems ci"
    " JOIN collections c ON c.collectionID = ci.collectionID"
)


def _field_value(field: str) -> str:
    """A correlated scalar subquery for one ``fields.fieldName`` value.

    ``field`` is always a literal from this module — never user input — so the
    interpolation below cannot be an injection surface.
    """
    return ("(SELECT v.value FROM itemData d JOIN fields f ON f.fieldID = d.fieldID"
            " JOIN itemDataValues v ON v.valueID = d.valueID"
            " WHERE d.itemID = i.itemID AND f.fieldName = '%s')" % field)


_SCAN_SQL = (
    "SELECT i.itemID AS item_id, i.key AS item_key, it.typeName AS type_name,"
    " %s AS title, %s AS doi, %s AS date, %s AS extra,"
    " %s AS abstract, %s AS url,"
    " COALESCE(%s, %s, %s) AS venue"
    " FROM items i JOIN itemTypes it ON it.itemTypeID = i.itemTypeID"
    " WHERE i.itemID NOT IN (SELECT itemID FROM deletedItems)"
    "   AND it.typeName NOT IN ('attachment', 'note', 'annotation')"
    " ORDER BY i.itemID"
) % (_field_value("title"), _field_value("DOI"), _field_value("date"),
     _field_value("extra"), _field_value("abstractNote"), _field_value("url"),
     _field_value("publicationTitle"), _field_value("proceedingsTitle"),
     _field_value("bookTitle"))


def _strip_prefix(raw, prefix: str) -> str:
    """Drop ``prefix`` when present, case-insensitively; leave the rest alone."""
    text = _text(raw)
    return text[len(prefix):] if text[:len(prefix)].casefold() == prefix else text


def _link_mode(value) -> int:
    """``0``..``3`` from either the integer column or the Web API's string."""
    text = _text(value)
    if text.isdigit():
        return int(text)
    return _LINK_MODE_NAMES.get(text.casefold(), 0)


def _attachment_basename(raw) -> str:
    """``storage:a/b.pdf`` / ``D:\\x\\y.PDF`` → ``b.pdf`` / ``y.PDF``."""
    text = _text(raw)
    for prefix in (_STORAGE_PREFIX, _ATTACHMENTS_PREFIX):
        text = _strip_prefix(text, prefix)
    return text.replace("\\", "/").rsplit("/", 1)[-1]


def _is_pdf_attachment(attachment: dict) -> bool:
    """A PDF child attachment — by declared type, or failing that by its name.

    Linked-file attachments frequently carry an empty ``contentType`` while the
    filename is unambiguous, so the suffix check is not a nicety: without it every
    linked PDF would be reported as "no_pdf" and the user would re-download files
    they already have.
    """
    if _text(attachment.get("content_type")).casefold() == "application/pdf":
        return True
    return _attachment_basename(attachment.get("path")).casefold().endswith(".pdf")


def _attachment_local_path(attachment: dict, status: ZoteroStatus) -> tuple:
    """``(expected local path, resolvable)`` for one attachment record.

    ``resolvable`` is False when no local path can even be *named*: a ``linked_url``
    attachment, an ``attachments:`` link with no base directory configured, or an
    imported file whose data dir / attachment key is unknown. The caller still
    reports the raw value, so a broken link always comes with something to look at.
    """
    raw = _text(attachment.get("path"))
    mode = _link_mode(attachment.get("link_mode"))
    data_dir = _text(getattr(status, "data_dir", ""))
    key = _text(attachment.get("key"))
    if mode in _LINK_MODE_STORAGE:
        name = _strip_prefix(raw, _STORAGE_PREFIX)
        if not name or not data_dir or not key:
            return raw, False
        return str(Path(data_dir) / "storage" / key / name), True
    if mode == _LINK_MODE_LINKED_FILE:
        if raw[:len(_ATTACHMENTS_PREFIX)].casefold() == _ATTACHMENTS_PREFIX:
            base = _text(getattr(status, "base_attachment_path", ""))
            relative = raw[len(_ATTACHMENTS_PREFIX):].lstrip("/\\")
            if not base or not relative:
                return raw, False
            return str(Path(base) / relative), True
        return (raw, True) if raw else ("", False)
    return raw, False  # linkMode 3: a URL, never a local PDF


def _read_collection_rows(connection) -> tuple:
    """``([{key,name,parent_key,item_count}], {item_id: [collection_key]})``.

    Missing tables (a Zotero build without ``collections``) degrade to empty rather
    than failing the scan: the scan itself is useful without any collection data.
    """
    collections: dict = {}
    members: dict = {}
    try:
        for row in connection.execute(_COLLECTION_ROW_SQL):
            key = _text(row[1])
            if not key:
                continue
            collections[key] = {"key": key, "name": _text(row[2]) or key,
                                "parent_key": _text(row[3]) or None, "item_count": 0}
        for row in connection.execute(_COLLECTION_MEMBER_SQL):
            key = _text(row[1])
            members.setdefault(int(row[0]), []).append(key)
            if key in collections:
                collections[key]["item_count"] += 1
    except sqlite3.Error:
        return [], {}
    ordered = sorted(collections.values(),
                     key=lambda entry: (entry["name"].casefold(), entry["key"]))
    return ordered, members


_KIND_BY_TYPE = {"journalArticle": "ARTICLE", "book": "BOOK",
                 "bookSection": "CHAPTER", "conferencePaper": "ARTICLE",
                 "thesis": "ARTICLE", "report": "ARTICLE", "preprint": "ARTICLE"}


def _missing_kind(item_type) -> str:
    return _KIND_BY_TYPE.get(_text(item_type), "ARTICLE")


def _missing_item(row, *, authors, collections, reason, broken_paths, item_type="") -> dict:
    """The shape the API and the candidates bridge both consume."""
    key = _text(row["item_key"])
    return {
        "item_key": key,
        "item_type": _text(item_type) or _text(row["type_name"]),
        "title": _text(row["title"]),
        "authors": list(authors),
        "year": _year_of(row["date"]),
        "doi": _norm_doi(row["doi"]) or None,
        "venue": _text(row["venue"]),
        "abstract": _text(row["abstract"]),
        "url": _text(row["url"]),
        "extra": _text(row["extra"]),
        "collections": list(collections),
        "missing_reason": reason,
        "broken_paths": [path for path in broken_paths if _text(path)],
        "select_uri": "zotero://select/library/items/" + key,
    }


def _judge_missing(pdf_attachments: list, status: ZoteroStatus) -> tuple:
    """``(reason, broken_paths)`` — or ``(None, [])`` when a real PDF exists."""
    if not pdf_attachments:
        return MISSING_NO_PDF, []
    broken: list = []
    for attachment in pdf_attachments:
        expected, resolvable = _attachment_local_path(attachment, status)
        if resolvable and Path(expected).is_file():
            return None, []
        broken.append(expected or _text(attachment.get("path")))
    return MISSING_BROKEN_LINK, broken


def _scan_payload(source: str, *, collections, missing, scanned, collection_key,
                  limit: int, sqlite_path: str = "") -> dict:
    return {
        "ok": True,
        "source": source,
        "sqlite_path": sqlite_path,
        "collection_key": collection_key or "",
        "scanned": int(scanned),
        "total": len(missing),
        "no_pdf_count": sum(1 for item in missing
                            if item["missing_reason"] == MISSING_NO_PDF),
        "broken_link_count": sum(1 for item in missing
                                 if item["missing_reason"] == MISSING_BROKEN_LINK),
        "truncated": len(missing) > int(limit),
        "limit": int(limit),
        "items": missing[:int(limit)],
        "collections": list(collections),
        "read_only": True,
    }


def _scan_missing_from_connection(connection, status: ZoteroStatus, *,
                                  collection_key=None, limit: int = MAX_MISSING_ITEMS,
                                  sqlite_path: str = "") -> dict:
    """One pass over a ``query_only`` snapshot: items, children, creators, trees."""
    try:
        rows = connection.execute(_SCAN_SQL).fetchall()
        attachments: dict = {}
        for row in connection.execute(_ATTACHMENT_SQL):
            attachments.setdefault(int(row[0]), []).append({
                "key": _text(row[1]), "link_mode": row[2],
                "content_type": row[3], "path": row[4]})
        creators: dict = {}
        for row in connection.execute(_CREATOR_SQL):
            creators.setdefault(int(row[0]), []).append((row[1], row[2], row[3]))
    except sqlite3.Error as exc:
        raise ZoteroError("E_ZOTERO_SQLITE", str(exc)) from exc

    collections, members = _read_collection_rows(connection)
    names = {entry["key"]: entry["name"] for entry in collections}

    missing: list = []
    scanned = 0
    for row in rows:
        item_id = int(row["item_id"])
        keys = members.get(item_id, [])
        if collection_key and collection_key not in keys:
            continue
        scanned += 1
        people = creators.get(item_id, [])
        pdfs = [att for att in attachments.get(item_id, []) if _is_pdf_attachment(att)]
        reason, broken = _judge_missing(pdfs, status)
        if reason is None:
            continue  # a real PDF is on disk — nothing to do for this item
        missing.append(_missing_item(
            row,
            authors=[_creator_name(first, last, mode) for first, last, mode in people],
            collections=[names.get(key, key) for key in keys],
            reason=reason, broken_paths=broken))
    return _scan_payload("sqlite", collections=collections, missing=missing,
                         scanned=scanned, collection_key=collection_key,
                         limit=limit, sqlite_path=sqlite_path)


def _collections_from_local_api(*, http_get=None) -> list:
    """Collections through Zotero's own local API (one request, no file copy)."""
    http_get = http_get or _default_http_get
    try:
        code, body = http_get(ZOTERO_BASE_URL + LOCAL_API_COLLECTIONS_PATH + "?limit=100",
                              API_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        raise ZoteroError("E_ZOTERO_LOCAL_API", str(exc)) from exc
    if not (200 <= int(code) < 300):
        raise ZoteroError("E_ZOTERO_LOCAL_API", "HTTP %s" % code)
    found = []
    try:
        entries = json.loads(body or "[]")
    except ValueError as exc:
        raise ZoteroError("E_ZOTERO_LOCAL_API", str(exc)) from exc
    if not isinstance(entries, list):
        return []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        data = entry.get("data") if isinstance(entry.get("data"), dict) else entry
        key = _text(entry.get("key")) or _text(data.get("key"))
        if not key:
            continue
        raw_parent = data.get("parentCollection")
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        try:
            count = int(meta.get("numItems") or 0)
        except (TypeError, ValueError):
            count = 0
        found.append({"key": key, "name": _text(data.get("name")) or key,
                      "parent_key": _text(raw_parent) or None, "item_count": count})
    return sorted(found, key=lambda item: (item["name"].casefold(), item["key"]))


def _children_from_local_api(item_key: str, *, http_get) -> list:
    """PDF-ish child attachments of one item, in our internal attachment shape."""
    url = "%s%s/%s/children?limit=100" % (ZOTERO_BASE_URL, LOCAL_API_ITEMS_PATH,
                                          item_key)
    try:
        code, body = http_get(url, API_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 - one unreadable item must not kill the scan
        return []
    if not (200 <= int(code) < 300):
        return []
    try:
        entries = json.loads(body or "[]")
    except ValueError:
        return []
    attachments = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        data = entry.get("data") if isinstance(entry.get("data"), dict) else entry
        if _text(data.get("itemType")) != "attachment":
            continue
        key = _text(entry.get("key")) or _text(data.get("key"))
        path = _text(data.get("path"))
        if not path and _text(data.get("filename")):
            # The Web API omits ``path`` for imported files: it is derivable.
            path = _STORAGE_PREFIX + _text(data.get("filename"))
        attachments.append({"key": key, "link_mode": data.get("linkMode"),
                            "content_type": data.get("contentType"), "path": path})
    return attachments


def _scan_missing_from_local_api(status: ZoteroStatus, *, collection_key=None,
                                 http_get=None, limit: int = MAX_MISSING_ITEMS) -> dict:
    """Fallback when there is no readable ``zotero.sqlite`` but Zotero is running.

    Costs one ``/children`` request per top-level item, so the ceiling is low; the
    snapshot path above is the normal one and needs no cooperation from Zotero.
    """
    http_get = http_get or _default_http_get
    collections = _collections_from_local_api(http_get=http_get)
    names = {entry["key"]: entry["name"] for entry in collections}
    ceiling = min(LOCAL_API_SCAN_CEILING, max(int(limit) * 4, 200))

    missing: list = []
    scanned = 0
    start = 0
    while scanned < ceiling:
        try:
            code, body = http_get(
                "%s%s?limit=%d&start=%d" % (ZOTERO_BASE_URL, LOCAL_API_TOP_PATH,
                                            LOCAL_API_PAGE_SIZE, start),
                API_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001
            raise ZoteroError("E_ZOTERO_LOCAL_API", str(exc)) from exc
        if not (200 <= int(code) < 300):
            raise ZoteroError("E_ZOTERO_LOCAL_API", "HTTP %s" % code)
        try:
            batch = json.loads(body or "[]")
        except ValueError:
            break
        if not isinstance(batch, list) or not batch:
            break
        for entry in batch:
            if scanned >= ceiling:
                break
            if not isinstance(entry, dict):
                continue
            data = entry.get("data") if isinstance(entry.get("data"), dict) else entry
            item_type = _text(data.get("itemType"))
            if item_type in NON_BIBLIO_TYPES:
                continue
            key = _text(entry.get("key")) or _text(data.get("key"))
            if not key:
                continue
            keys = [_text(value) for value in data.get("collections") or [] if _text(value)]
            if collection_key and collection_key not in keys:
                continue
            scanned += 1
            pdfs = [att for att in _children_from_local_api(key, http_get=http_get)
                    if _is_pdf_attachment(att)]
            reason, broken = _judge_missing(pdfs, status)
            if reason is None:
                continue
            names_list = []
            for creator in data.get("creators") or []:
                if not isinstance(creator, dict):
                    continue
                name = _text(creator.get("name")) or _creator_name(
                    creator.get("firstName"), creator.get("lastName"), 0)
                if name:
                    names_list.append(name)
            missing.append({
                "item_key": key,
                "item_type": item_type,
                "title": _text(data.get("title")),
                "authors": names_list,
                "year": _year_of(data.get("date")),
                "doi": _norm_doi(data.get("DOI")) or None,
                "venue": (_text(data.get("publicationTitle"))
                          or _text(data.get("proceedingsTitle"))
                          or _text(data.get("bookTitle"))),
                "abstract": _text(data.get("abstractNote")),
                "url": _text(data.get("url")),
                "extra": _text(data.get("extra")),
                "collections": [names.get(value, value) for value in keys],
                "missing_reason": reason,
                "broken_paths": [path for path in broken if _text(path)],
                "select_uri": "zotero://select/library/items/" + key,
            })
        start += LOCAL_API_PAGE_SIZE
        if len(batch) < LOCAL_API_PAGE_SIZE:
            break
    return _scan_payload("local_api", collections=collections, missing=missing,
                         scanned=scanned, collection_key=collection_key, limit=limit)


def scan_missing_pdfs(status: ZoteroStatus, temp_root, *, collection_key=None,
                      http_get=None, sqlite_connect=None,
                      limit: int = MAX_MISSING_ITEMS) -> dict:
    """Which bibliography items in Zotero have no usable **local** PDF.

    The snapshot is the primary source, not the fallback: ``itemAttachments.linkMode``
    and ``path`` only exist in SQLite, and crawling ``/children`` for every item
    would mean up to a thousand loopback round trips. The Local API path exists for
    the one case the snapshot cannot serve — a running Zotero whose data dir we
    failed to locate — and is capped at :data:`LOCAL_API_SCAN_CEILING` items.

    Read-only end to end: the database is copied into ``temp_root`` and thrown away,
    and nothing here opens a Zotero file for writing.
    """
    key_filter = _text(collection_key) or None
    sqlite_path = _text(getattr(status, "sqlite_path", ""))
    if sqlite_path and Path(sqlite_path).is_file():
        with _snapshot_connection(sqlite_path, temp_root, sqlite_connect) as connection:
            return _scan_missing_from_connection(
                connection, status, collection_key=key_filter, limit=limit,
                sqlite_path=sqlite_path)
    if getattr(status, "running", False) and getattr(status, "local_api_reachable", False):
        return _scan_missing_from_local_api(status, collection_key=key_filter,
                                           http_get=http_get, limit=limit)
    raise ZoteroError("E_ZOTERO_NO_INDEX",
                      "Zotero 未运行且找不到 zotero.sqlite：无法扫描缺 PDF 条目")


def read_zotero_collections(status: ZoteroStatus, temp_root, *, http_get=None,
                            sqlite_connect=None) -> list:
    """Collections only — one table read, no item rows, no creator joins."""
    sqlite_path = _text(getattr(status, "sqlite_path", ""))
    if sqlite_path and Path(sqlite_path).is_file():
        with _snapshot_connection(sqlite_path, temp_root, sqlite_connect) as connection:
            collections, _members = _read_collection_rows(connection)
            return collections
    if getattr(status, "running", False) and getattr(status, "local_api_reachable", False):
        return _collections_from_local_api(http_get=http_get or _default_http_get)
    raise ZoteroError("E_ZOTERO_NO_INDEX",
                      "Zotero 未运行且找不到 zotero.sqlite：无法列出分类")


# --------------------------------------------------------------------------- #
# 3c. missing PDFs → lm.candidates.v1 (Wave 16's import loop, reused verbatim)
# --------------------------------------------------------------------------- #
#: ``extra`` is a free-text field where Chinese databases leave their ids.
_CSTR_RE = re.compile(r"CSTR\s*[:：]\s*([^\s;；,，]+)", re.IGNORECASE)
_CNKI_RE = re.compile(r"CNKI\s*[:：]\s*([^\s;；,，]+)", re.IGNORECASE)

#: Stamped into ``bib_json`` so a reviewer can see where a queue row came from.
MISSING_PDF_SOURCE = "zotero_missing_pdf"


def _external_ids_from_extra(extra) -> dict:
    """``extra`` → ``{"cstr": …, "cnki_id": …}`` for whatever is actually there."""
    text = _text(extra)
    ids: dict = {}
    if not text:
        return ids
    match = _CSTR_RE.search(text)
    if match:
        ids["cstr"] = match.group(1).strip()
    match = _CNKI_RE.search(text)
    if match:
        ids["cnki_id"] = match.group(1).strip()
    return ids


def missing_items_to_candidates_payload(items, *, collection_name=None,
                                        generated_at: str | None = None) -> dict:
    """Turn scanned missing items into a strict ``lm.candidates.v1`` payload.

    The point is *reuse*, not convenience: ``litman.discovery.candidates`` already
    owns identity (DOI → strong external id → fingerprint), duplicate collapsing and
    the metadata-only import that never writes ``SUCCESS`` (ADR-0002/0003). Emitting
    its schema means a Zotero round trip goes through exactly the same gate as an
    agent's shortlist.

    An item with no title, no DOI and no external id is dropped here — it has no
    identity to queue, and the validator would reject it anyway.
    """
    from ..discovery.candidates import CANDIDATES_SCHEMA

    candidates: list = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        title = _text(item.get("title"))
        doi = _norm_doi(item.get("doi"))
        external_ids = _external_ids_from_extra(item.get("extra"))
        if not title and not doi and not external_ids:
            continue
        notes = []
        if _text(item.get("item_key")):
            notes.append("zotero_item_key=%s" % _text(item["item_key"]))
        if _text(item.get("missing_reason")):
            notes.append("missing_reason=%s" % _text(item["missing_reason"]))
        if item.get("broken_paths"):
            notes.append("broken_paths=%s" % " | ".join(
                _text(path) for path in item["broken_paths"] if _text(path)))
        venue = _text(item.get("venue"))
        entry = {
            "doi": doi or None,
            "title": title or None,
            "authors": [str(name) for name in (item.get("authors") or []) if _text(name)],
            "year": item.get("year"),
            "kind": _missing_kind(item.get("item_type")),
            "journal": venue or None,
            "venue": venue or None,
            "abstract": _text(item.get("abstract")) or None,
            "landing_url": _text(item.get("url")) or None,
            "external_ids": external_ids,
            "notes": "; ".join(notes) or None,
            "source_item_key": _text(item.get("item_key")),
        }
        candidates.append(entry)

    topic = _text(collection_name)
    return {
        "schema": CANDIDATES_SCHEMA,
        "query": topic or "zotero missing pdf",
        "topic": topic,
        "source": MISSING_PDF_SOURCE,
        "generated_at": generated_at or datetime.now().isoformat(timespec="seconds"),
        "items": candidates,
    }


# --------------------------------------------------------------------------- #
# 4. matching
# --------------------------------------------------------------------------- #
_WORK_SQL = (
    "SELECT w.id AS work_id, w.doi, w.title, w.first_author_family, w.kind,"
    " w.bib_json, w.abstract, w.language, w.fingerprint, w.external_ids_json,"
    " f.rel_path, wf.is_primary"
    " FROM work_files wf JOIN works w ON w.id = wf.work_id"
    " JOIN files f ON f.id = wf.file_id"
    " WHERE wf.library_id = ?"
    " ORDER BY wf.work_id, wf.is_primary DESC, wf.id")


def _json_or_empty(raw) -> dict:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def library_work_views(database, library_id: str, library_root, *,
                       max_works: int | None = None) -> list:
    """Works of one library as plain dicts, with the first *existing* PDF on disk.

    Shared by the HTTP slice and the CLI so an export means the same thing in both
    places. One query, grouped in memory: the export needs every work at once.
    """
    root = Path(library_root).expanduser()
    try:
        rows = database._conn.execute(_WORK_SQL, (library_id,)).fetchall()
    except sqlite3.Error as exc:
        raise ZoteroError("E_ZOTERO_LIBRARY", str(exc)) from exc
    grouped: dict = {}
    order: list = []
    files: dict = {}
    for row in rows:
        work_id = row["work_id"]
        files.setdefault(work_id, []).append((bool(row["is_primary"]), row["rel_path"]))
        if work_id in grouped:
            continue
        bib = _json_or_empty(row["bib_json"])
        external = _json_or_empty(row["external_ids_json"])
        grouped[work_id] = {
            "work_id": work_id,
            "doi": _text(row["doi"]) or None,
            "title": _text(row["title"]),
            "authors": [str(item) for item in (bib.get("authors") or [])],
            "first_author_family": _text(row["first_author_family"]),
            "year": bib.get("year"),
            "journal": _text(bib.get("journal")),
            "abstract": _text(row["abstract"]),
            "language": _text(row["language"]),
            "kind": _text(row["kind"]) or "ARTICLE",
            "external_ids": {str(key): str(value) for key, value in external.items()
                             if _text(value)},
            "fingerprint": _text(row["fingerprint"]),
            "landing_url": _text(bib.get("landing_url")),
            "pdf_path": "",
        }
        order.append(work_id)
    for work_id in order:
        entry = grouped[work_id]
        for _primary, rel_path in files.get(work_id, []):
            rel = _text(rel_path)
            if not rel:
                continue
            candidate = root / rel
            if candidate.is_file():
                entry["pdf_path"] = str(candidate)
                break
        if not entry["landing_url"] and entry["doi"]:
            entry["landing_url"] = "https://doi.org/" + entry["doi"]
    works = [grouped[work_id] for work_id in order]
    return works[:max_works] if max_works else works


def match_works_to_zotero(works: Iterable[dict], zotero_index: ZoteroIndex) -> dict:
    """``{work_id: {item_key, select_uri, collections}}`` — DOI first, fingerprint next.

    The fingerprint fallback is what makes a Chinese, DOI-less paper match at all:
    it is the same function the archive uses, so "the same paper" means the same
    thing on both sides of the fence.
    """
    matched: dict = {}
    for work in works or []:
        if not isinstance(work, dict):
            continue
        work_id = work.get("work_id", work.get("id"))
        if work_id is None:
            continue
        doi = _norm_doi(work.get("doi"))
        item = zotero_index.by_doi.get(doi) if doi else None
        if item is None:
            fingerprint = _text(work.get("fingerprint")) or compute_work_fingerprint(
                title=work.get("title"),
                first_author_family=work.get("first_author_family"),
                year=work.get("year"))
            if fingerprint:
                item = zotero_index.by_fingerprint.get(fingerprint)
        if item is None:
            continue
        matched[str(work_id)] = {
            "item_key": item.item_key,
            "select_uri": item.select_uri,
            "collections": list(item.collections),
        }
    return matched


# --------------------------------------------------------------------------- #
# 5. export (BibLaTeX / RIS)
# --------------------------------------------------------------------------- #
_BIBLATEX_SPECIALS = (("\\", r"\textbackslash{}"), ("%", r"\%"), ("&", r"\&"),
                      ("#", r"\#"), ("_", r"\_"), ("{", r"\{"), ("}", r"\}"),
                      # A literal ``~`` in a BibLaTeX field is a non-breaking space.
                      ("~", r"\textasciitilde{}"), ("^", r"\textasciicircum{}"))


def _bib_escape(value) -> str:
    text = str(value if value is not None else "")
    for needle, replacement in _BIBLATEX_SPECIALS:
        text = text.replace(needle, replacement)
    return text


def _ascii_slug(value, *, limit: int = 24) -> str:
    """ASCII-only, letters+digits — a citation key must survive any BibTeX parser."""
    decomposed = unicodedata.normalize("NFKD", str(value or ""))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    kept = "".join(ch for ch in stripped if ch.isascii() and ch.isalnum())
    return kept[:limit] or "Anon"


def citation_key(work: dict) -> str:
    """``Author2024_1a2b3c`` — stable, ASCII-safe, collision-resistant per work."""
    import hashlib
    family = _text(work.get("first_author_family"))
    if not family:
        authors = [str(item).strip() for item in (work.get("authors") or [])
                   if str(item).strip()]
        family = authors[0] if authors else ""
    if family:
        # ``张三`` folds to nothing ASCII, so fall back to a neutral stem rather than
        # a pile of identical ``Anon`` keys.
        family = family.split(",")[0] if "," in family else family.split()[-1]
    author = _ascii_slug(family)
    if author == "Anon":
        author = "Zhongwen"
    year = work.get("year")
    year_text = str(int(year)) if isinstance(year, int) or str(year or "").isdigit() else "nd"
    seed = "%s|%s|%s" % (work.get("doi") or "", work.get("title") or "",
                         work.get("work_id") or "")
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:6]
    return "%s%s_%s" % (author, year_text, digest)


def _bib_file_field(pdf_path: str) -> str:
    """``D:/papers/a.pdf`` → ``file = {Full Text PDF:D\\:/papers/a.pdf:application/pdf}``.

    BibLaTeX treats ``:`` as the field separator inside ``file``, so a Windows drive
    letter has to be escaped; ``;`` separates multiple files and is escaped too.
    """
    text = str(pdf_path).replace("\\", "/").replace(":", r"\:").replace(";", r"\;")
    return "file = {Full Text PDF:%s:application/pdf}" % text


def _bib_authors(work: dict) -> str:
    authors = [str(item).strip() for item in (work.get("authors") or []) if str(item).strip()]
    if not authors:
        family = _text(work.get("first_author_family"))
        authors = [family] if family else []
    rendered = []
    for name in authors:
        if _has_cjk(name) or "," in name:
            # A CJK name has no family/given split to invert; ``张三`` stays ``张三``.
            # ``Smith, Jane`` is already in BibTeX order.
            rendered.append(_bib_escape(name))
        else:
            parts = name.split()
            if len(parts) == 1:
                rendered.append(_bib_escape(name))
            else:
                rendered.append("%s, %s" % (_bib_escape(parts[-1]),
                                            _bib_escape(" ".join(parts[:-1]))))
    return " and ".join(rendered)


def _has_cjk(text) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in str(text or ""))


def _external_note(work: dict) -> str:
    ids = work.get("external_ids") or {}
    if not isinstance(ids, dict):
        return ""
    labels = {"cstr": "CSTR", "cnki_id": "CNKI", "wanfang_id": "Wanfang",
              "vip_id": "VIP", "arxiv": "arXiv", "pmid": "PMID"}
    parts = []
    for key, label in labels.items():
        value = _text(ids.get(key))
        if value:
            parts.append("%s: %s" % (label, value))
    return "; ".join(parts)


def _render_biblatex(work: dict) -> str:
    entry_type = _BIBLATEX_TYPES.get(_text(work.get("kind")).upper() or "ARTICLE",
                                     "article")
    title = _bib_escape(work.get("title"))
    lines = ["@%s{%s," % (entry_type, citation_key(work))]
    if title:
        # Double braces: a title must survive a style that lowercases everything.
        lines.append("  title = {{%s}}," % title)
    authors = _bib_authors(work)
    if authors:
        lines.append("  author = {%s}," % authors)
    year = work.get("year")
    if isinstance(year, int) or str(year or "").isdigit():
        lines.append("  date = {%s}," % int(year))
        lines.append("  year = {%s}," % int(year))
    journal = _text(work.get("journal"))
    if journal:
        lines.append("  journaltitle = {%s}," % _bib_escape(journal))
    doi = _text(work.get("doi"))
    if doi:
        lines.append("  doi = {%s}," % _bib_escape(doi))
    url = _text(work.get("landing_url"))
    if url:
        lines.append("  url = {%s}," % _bib_escape(url))
    abstract = _text(work.get("abstract"))
    if abstract:
        lines.append("  abstract = {%s}," % _bib_escape(abstract))
    language = _text(work.get("language")).casefold()
    if language in ("zh", "en"):
        lines.append("  langid = {%s}," % ("chinese" if language == "zh" else "english"))
    note = _external_note(work)
    if note:
        lines.append("  note = {%s}," % _bib_escape(note))
    pdf = _text(work.get("pdf_path"))
    if pdf and Path(pdf).is_file():
        lines.append("  %s," % _bib_file_field(pdf))
    lines.append("}")
    return "\n".join(lines) + "\n"


def _ris_language(language: str) -> str:
    return {"zh": "CHI", "en": "ENG"}.get(_text(language).casefold(), "")


def _render_ris(work: dict) -> str:
    lines = ["TY  - %s" % _RIS_TYPES.get(_text(work.get("kind")).upper() or "ARTICLE",
                                         "JOUR")]
    if _text(work.get("title")):
        lines.append("TI  - %s" % _text(work.get("title")))
    for author in (work.get("authors") or []):
        if _text(author):
            lines.append("AU  - %s" % _text(author))
    if not (work.get("authors") or []) and _text(work.get("first_author_family")):
        lines.append("AU  - %s" % _text(work.get("first_author_family")))
    year = work.get("year")
    if isinstance(year, int) or str(year or "").isdigit():
        lines.append("PY  - %s" % int(year))
    if _text(work.get("journal")):
        lines.append("JO  - %s" % _text(work.get("journal")))
    if _text(work.get("doi")):
        lines.append("DO  - %s" % _text(work.get("doi")))
    if _text(work.get("abstract")):
        lines.append("AB  - %s" % _text(work.get("abstract")))
    language = _ris_language(work.get("language"))
    if language:
        lines.append("LA  - %s" % language)
    if _text(work.get("landing_url")):
        lines.append("UR  - %s" % _text(work.get("landing_url")))
    note = _external_note(work)
    if note:
        lines.append("N1  - %s" % note)
    pdf = _text(work.get("pdf_path"))
    if pdf and Path(pdf).is_file():
        # ``as_uri()`` percent-encodes spaces and CJK, which is what a RIS reader
        # expects from ``file:///``.
        lines.append("L1  - %s" % Path(pdf).resolve().as_uri())
    lines.append("ER  - ")
    return "\n".join(lines) + "\n"


def _existing_works(work: dict, zotero_index: ZoteroIndex | None) -> bool:
    if zotero_index is None:
        return False
    doi = _norm_doi(work.get("doi"))
    if doi and doi in zotero_index.by_doi:
        return True
    fingerprint = _text(work.get("fingerprint")) or compute_work_fingerprint(
        title=work.get("title"),
        first_author_family=work.get("first_author_family"),
        year=work.get("year"))
    return bool(fingerprint) and fingerprint in zotero_index.by_fingerprint


def export_works_for_zotero(works: Sequence[dict], *, portable_root, library_id: str,
                            fmt: str = "bib", incremental_only: bool = True,
                            zotero_index: ZoteroIndex | None = None,
                            output_path=None, timestamp: str | None = None) -> dict:
    """Write an ``.bib`` (BibLaTeX) or ``.ris`` file and report exactly what happened.

    ``incremental_only`` is the default because Zotero import has no "update" step:
    importing a file twice gives the user two copies of every paper.
    """
    kind = _text(fmt).casefold() or "bib"
    if kind not in ("bib", "ris"):
        raise ZoteroError("E_ZOTERO_FORMAT", "format 必须是 bib 或 ris，收到 %r" % fmt)
    root = Path(portable_root).expanduser()
    stamp = timestamp or datetime.now().strftime("%Y%m%d-%H%M%S")
    target = (Path(output_path).expanduser() if output_path else
              root / "reports" / ("zotero-export-%s-%s.%s"
                                  % (_text(library_id) or "library", stamp, kind)))

    rendered: list = []
    skipped = 0
    with_pdf = 0
    seen_keys: dict = {}
    for work in works or []:
        if not isinstance(work, dict):
            continue
        if incremental_only and _existing_works(work, zotero_index):
            skipped += 1
            continue
        text = _render_biblatex(work) if kind == "bib" else _render_ris(work)
        if _text(work.get("pdf_path")) and Path(work["pdf_path"]).is_file():
            with_pdf += 1
        if kind == "bib":
            # Two works can slug to the same key; BibTeX silently keeps one. Suffix
            # the second, keeping the file importable.
            key = citation_key(work)
            count = seen_keys.get(key, 0) + 1
            seen_keys[key] = count
            if count > 1:
                text = text.replace("{%s," % key, "{%s-%d," % (key, count - 1), 1)
        rendered.append(text)

    target.parent.mkdir(parents=True, exist_ok=True)
    # UTF-8, no BOM: BibTeX readers choke on a BOM before ``@article``.
    target.write_text("\n".join(part.rstrip("\n") for part in rendered) + "\n"
                      if rendered else "", encoding="utf-8", newline="\n")
    return {
        "ok": True,
        "format": kind,
        "output_path": str(target),
        "exported": len(rendered),
        "skipped_existing": skipped,
        "total_candidates": len([item for item in (works or []) if isinstance(item, dict)]),
        "with_pdf": with_pdf,
    }


# --------------------------------------------------------------------------- #
# 6. live push (≤ 50 items, loopback only)
# --------------------------------------------------------------------------- #
def _push_creators(work: dict) -> list:
    creators = []
    for name in (work.get("authors") or []):
        text = _text(name)
        if not text:
            continue
        if _has_cjk(text) or " " not in text:
            # Zotero's connector API accepts a single-field creator, which is the
            # only honest representation of ``张三``.
            creators.append({"creatorType": "author", "name": text})
            continue
        if "," in text:
            last, _, first = text.partition(",")
            creators.append({"creatorType": "author",
                             "lastName": last.strip(), "firstName": first.strip()})
        else:
            parts = text.split()
            creators.append({"creatorType": "author",
                             "lastName": parts[-1],
                             "firstName": " ".join(parts[:-1])})
    if not creators and _text(work.get("first_author_family")):
        creators.append({"creatorType": "author",
                         "name": _text(work["first_author_family"])})
    return creators


def _push_item(work: dict) -> dict:
    item = {
        "itemType": {"BOOK": "book", "CHAPTER": "bookSection"}.get(
            _text(work.get("kind")).upper(), "journalArticle"),
        "title": _text(work.get("title")),
        "creators": _push_creators(work),
    }
    if _text(work.get("journal")):
        item["publicationTitle"] = _text(work.get("journal"))
    year = work.get("year")
    if isinstance(year, int) or str(year or "").isdigit():
        item["date"] = str(int(year))
    if _text(work.get("doi")):
        item["DOI"] = _text(work.get("doi"))
    if _text(work.get("abstract")):
        item["abstractNote"] = _text(work.get("abstract"))
    if _text(work.get("landing_url")):
        item["url"] = _text(work.get("landing_url"))
    note = _external_note(work)
    if note:
        item["extra"] = note
    if _text(work.get("language")).casefold() in ("zh", "en"):
        item["language"] = "zh-CN" if _text(work.get("language")).casefold() == "zh" else "en"
    pdf = _text(work.get("pdf_path"))
    if pdf and Path(pdf).is_file():
        item["attachments"] = [{"title": "Full Text PDF", "path": pdf,
                                "mimeType": "application/pdf"}]
    return item


def push_works_to_zotero(works: Sequence[dict], status: ZoteroStatus, *,
                         http_post=None, max_items: int = MAX_LIVE_PUSH_ITEMS) -> dict:
    """Send ≤ 50 items to the *running* Zotero via its connector endpoint.

    Refusing early is the point: a 200-item push either times out or fills the user's
    library with things they did not review, and neither is recoverable by an undo.
    """
    http_post = http_post or _default_http_post
    batch = [item for item in (works or []) if isinstance(item, dict)]
    if len(batch) > int(max_items):
        raise ZoteroError(
            "E_ZOTERO_PUSH_LIMIT",
            "实时直推一次最多 %d 篇（收到 %d 篇）。请改用 BibLaTeX / RIS 批量导出。"
            % (max_items, len(batch)))
    if not getattr(status, "running", False):
        raise ZoteroError("E_ZOTERO_NOT_RUNNING",
                          "Zotero 没有在运行，无法实时直推。请先启动 Zotero，或改用导出文件。")
    if not batch:
        return {"ok": True, "pushed": 0, "with_pdf": 0}

    payload = {"items": [_push_item(work) for work in batch], "uri": ""}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json",
               "X-Zotero-Connector-API-Version": "3"}
    try:
        code, text = http_post(ZOTERO_BASE_URL + CONNECTOR_SAVE_PATH, body, headers,
                               PUSH_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - the UI needs a stable code, not a trace
        raise ZoteroError("E_ZOTERO_PUSH_FAILED", str(exc)) from exc
    if not 200 <= int(code) < 300:
        raise ZoteroError("E_ZOTERO_PUSH_FAILED",
                          "HTTP %s: %s" % (code, _text(text)[:200]))
    with_pdf = sum(1 for work in batch
                   if _text(work.get("pdf_path")) and Path(work["pdf_path"]).is_file())
    return {"ok": True, "pushed": len(batch), "with_pdf": with_pdf,
            "endpoint": ZOTERO_BASE_URL + CONNECTOR_SAVE_PATH}


# --------------------------------------------------------------------------- #
# 7. launch
# --------------------------------------------------------------------------- #
def launch_zotero(status: ZoteroStatus, *, launcher=None) -> dict:
    """Start Zotero detached, or report that it is already up."""
    if getattr(status, "running", False):
        return {"ok": True, "already_running": True, "exe_path": status.exe_path}
    exe = _text(getattr(status, "exe_path", ""))
    if not exe or not Path(exe).is_file():
        raise ZoteroError("E_ZOTERO_NOT_FOUND",
                          "没有找到 zotero.exe：请安装 Zotero，或在设置里手动指定安装路径")
    launcher = launcher or _default_launcher
    try:
        process = launcher(exe)
    except Exception as exc:  # noqa: BLE001
        raise ZoteroError("E_ZOTERO_LAUNCH", str(exc)) from exc
    return {"ok": True, "already_running": False, "exe_path": exe,
            "pid": int(getattr(process, "pid", 0) or 0)}


# --------------------------------------------------------------------------- #
# 8. the service (one object the app owns, with the index cache)
# --------------------------------------------------------------------------- #
class ZoteroService:
    """Detection + index + export in one place, with all dependencies injectable.

    An index is expensive (a copy of a database that can be hundreds of megabytes),
    so it is cached and invalidated by ``(path, mtime_ns, size)``. A cached index is
    not refreshed on mtime alone: a user who imports papers into Zotero while we are
    running will see the change as soon as Zotero checkpoints (or after "重新探测").
    """

    def __init__(self, portable_root, config=None, *, reg_reader=None, appdata_dir=None,
                 http_get=None, http_post=None, launcher=None, common_exe_paths=None,
                 sqlite_connect=None, clock=None) -> None:
        from ..portable import PortableConfig

        self.portable_root = Path(portable_root).expanduser()
        self.config = config or PortableConfig()
        self._reg_reader = reg_reader
        self._appdata_dir = appdata_dir
        self._http_get = http_get
        self._http_post = http_post
        self._launcher = launcher
        self._common = common_exe_paths
        self._sqlite_connect = sqlite_connect
        self._clock = clock or (lambda: datetime.now())
        self._index_cache: tuple | None = None
        self._status_cache: tuple | None = None

    # -- config ---------------------------------------------------------
    def set_config(self, config) -> None:
        """A settings PATCH replaces the config; cached state must not outlive it."""
        self.config = config
        self._status_cache = None

    # -- detection ------------------------------------------------------
    def detect(self, *, probe: bool = True, use_cache: bool = False) -> ZoteroStatus:
        if use_cache and self._status_cache is not None:
            key, status = self._status_cache
            if key == self._probe_key():
                return status
        status = detect_zotero(
            self.config, reg_reader=self._reg_reader, appdata_dir=self._appdata_dir,
            http_get=self._http_get, probe=probe, common_exe_paths=self._common)
        self._status_cache = (self._probe_key(), status)
        return status

    def _probe_key(self) -> tuple:
        return (str(getattr(self.config, "zotero_exe_path", "")),
                str(getattr(self.config, "zotero_data_dir", "")))

    # -- index ----------------------------------------------------------
    def index(self, *, status: ZoteroStatus | None = None, force: bool = False,
              max_items: int = LOCAL_API_MAX_ITEMS) -> ZoteroIndex:
        status = status or self.detect()
        cache_key = self._index_key(status)
        if not force and self._index_cache is not None:
            cached_key, cached = self._index_cache
            if cached_key == cache_key:
                return cached
        index = read_zotero_index(status, self.portable_root / "temp",
                                  http_get=self._http_get,
                                  sqlite_connect=self._sqlite_connect,
                                  max_items=max_items)
        self._index_cache = (cache_key, index)
        return index

    @staticmethod
    def _index_key(status: ZoteroStatus) -> tuple:
        sqlite_path = _text(getattr(status, "sqlite_path", ""))
        if not sqlite_path:
            return ("none", False, getattr(status, "running", False),
                    getattr(status, "local_api_reachable", False))
        try:
            stat = Path(sqlite_path).stat()
            shape = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            shape = (0, 0)
        return (sqlite_path, bool(getattr(status, "running", False)),
                bool(getattr(status, "local_api_reachable", False)), shape)

    # -- the rest -------------------------------------------------------
    def alignment(self, library_roots) -> dict:
        return check_base_attachment_alignment(self.detect(probe=False), library_roots)

    def matches(self, works) -> dict:
        return match_works_to_zotero(works, self.index())

    def export(self, works, *, library_id: str, fmt: str = "bib",
               incremental_only: bool = True, output_path=None,
               zotero_index: ZoteroIndex | None = None) -> dict:
        index = zotero_index
        if index is None and incremental_only:
            index = self.index()
        return export_works_for_zotero(
            works, portable_root=self.portable_root, library_id=library_id, fmt=fmt,
            incremental_only=incremental_only, zotero_index=index,
            output_path=output_path)

    def push(self, works, *, status: ZoteroStatus | None = None) -> dict:
        return push_works_to_zotero(works, status or self.detect(), http_post=self._http_post)

    def launch(self, *, status: ZoteroStatus | None = None) -> dict:
        return launch_zotero(status or self.detect(), launcher=self._launcher)

    def snapshot_counts(self) -> dict:
        """``{items, collections}`` for ``GET /api/zotero/status?include_counts=1``."""
        try:
            index = self.index()
        except ZoteroError as exc:
            return {"ok": False, "error": exc.code, "detail": exc.detail,
                    "items": 0, "collections": 0}
        return {"ok": True, "items": index.total,
                "collections": len(index.collections), "source": index.source}

    # -- reverse direction (Wave 18) ------------------------------------
    def list_collections(self, *, status: ZoteroStatus | None = None) -> list:
        """Zotero's collection tree — cheap, so the DiscoverPage dropdown can ask."""
        return read_zotero_collections(
            status or self.detect(), self.portable_root / "temp",
            http_get=self._http_get, sqlite_connect=self._sqlite_connect)

    def scan_missing_pdfs(self, collection_key=None, *, status: ZoteroStatus | None = None,
                          limit: int = MAX_MISSING_ITEMS) -> dict:
        """Which Zotero items have no usable local PDF (read-only, then discarded)."""
        return scan_missing_pdfs(
            status or self.detect(), self.portable_root / "temp",
            collection_key=collection_key, http_get=self._http_get,
            sqlite_connect=self._sqlite_connect, limit=limit)
