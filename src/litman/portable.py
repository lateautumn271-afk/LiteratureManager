"""Portable root layout and configuration (R5-31B / R5-33B / R6-42A / R7-45C).

Design rules:
    * everything lives under an explicit portable root — never under
      %APPDATA% / %LOCALAPPDATA%;
    * a root that cannot be written raises, it does not silently fall back;
    * secrets never reach ``config/settings.json``; they are read from the
      environment at call time and never printed.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

SUBDIRS = ("config", "data", "cache", "logs", "reports", "backups", "temp")

# A key is treated as sensitive if any of these appear in its name.
SENSITIVE_KEY = re.compile(r"(api[_-]?key|apikey|token|secret|password|passwd|credential)", re.I)

# ADR-0003: 两段式（人工在中间看一次）或无人值守（只跑受控自动段）。
WORKFLOW_MODES = ("two-stage", "unattended")

# V2.4-T1：查源滑窗预取并发度（1..8，默认 4）。
PREFETCH_DEFAULT = 4
PREFETCH_MIN = 1
PREFETCH_MAX = 8

_PROXY_SCHEME = re.compile(r"^https?://", re.I)

# 来源名 / 目录名的形状。这里刻意复制一份而不是从 acquisition 导入：
# acquisition.sources 依赖本模块，反向导入会形成环。
_SOURCE_NAME = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")

# 永久策略占位：任何启用尝试都必须被拒绝。
POLICY_LOCKED_SOURCES = ("scihub",)

# V3.0-M1：桌面壳的 UI 偏好（全部带默认值 → 旧 settings.json 原样可用）。
# 主题 id 同时覆盖内置主题与 ``<便携根>/themes/<id>/`` 外部插件目录，因此
# 只校验"文件名形状"，不校验"必须已存在"——主题插件可以稍后才放进来。
UI_THEME_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
UI_THEME_DEFAULT = "win11-system"
UI_TERMINAL_DOCKS = ("bottom", "right")
UI_TERMINAL_DOCK_DEFAULT = "bottom"
UI_THEME_BUILTINS = ("win11-system", "win11-light", "win11-dark")
# V3.0 Wave 4：界面语言。``auto`` 由前端按 ``navigator.language`` 解析。
UI_LANGUAGES = ("auto", "zh-CN", "en")
UI_LANGUAGE_DEFAULT = "auto"
_UI_LANGUAGE_ALIASES = {
    "auto": "auto",
    "zh": "zh-CN", "zh-cn": "zh-CN", "zh_cn": "zh-CN", "zh-hans": "zh-CN",
    "zh-hans-cn": "zh-CN", "zh-sg": "zh-CN", "zh-tw": "zh-CN", "zh-hk": "zh-CN",
    "cn": "zh-CN", "chinese": "zh-CN",
    "en": "en", "en-us": "en", "en_gb": "en", "en-gb": "en", "en-au": "en",
    "en-ca": "en", "english": "en",
}

# 便携包里 CodeBuddy 相关路径的默认值。**刻意留空**：正式发布版不得内置任何
# 开发机路径；老用户 settings.json 里已经写明的值照旧加载，不受影响。
DEFAULT_CODEBUDDY_CLI = ""
DEFAULT_CODEBUDDY_CONFIG_DIR = ""
DEFAULT_CAMPUS_LIT_DIR = ""
DEFAULT_CAMPUS_CHROME_PORT = 9333


def normalize_source_names(values) -> list:
    """小写、去空、保序去重；非法名字直接丢弃（配置不应因一行脏数据整份失效）。"""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set)):
        return []
    names: list = []
    for item in values:
        name = str(item or "").strip().casefold()
        if not name or not _SOURCE_NAME.match(name):
            continue
        if name not in names:
            names.append(name)
    return names

MB = 1024 * 1024


class PortableError(RuntimeError):
    """A portable-root failure with a stable code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__("%s: %s" % (code, detail))
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class PortablePaths:
    root: Path
    config: Path
    data: Path
    cache: Path
    logs: Path
    reports: Path
    backups: Path
    temp: Path

    @property
    def settings(self) -> Path:
        return self.config / "settings.json"

    @property
    def source_plugins(self) -> Path:
        """自定义来源模块目录：``<便携根>/config/source_plugins/``。

        刻意**不**进 :data:`SUBDIRS`：顶层必须保持 7 个目录（A-29 与既有测试
        都按这个布局校验）。这里只是把 ``config/`` 下的固定子路径算出来，
        不建目录——按需创建由注册中心负责。
        """
        return self.config / "source_plugins"

    def as_dict(self) -> dict:
        return {name: str(getattr(self, name)) for name in ("root",) + SUBDIRS}


def _writable(directory: Path) -> bool:
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".probe-", delete=True):
            return True
    except OSError:
        return False


def init_portable_root(root: Path | str) -> PortablePaths:
    """Create the 7 portable subdirectories. Idempotent; never falls back elsewhere."""
    target = Path(root).expanduser()
    try:
        target = target.resolve()
    except OSError as exc:
        raise PortableError("E_PORTABLE_ROOT", "cannot resolve %r" % (root,)) from exc
    if target.exists() and not target.is_dir():
        raise PortableError("E_PORTABLE_ROOT", "%s is not a directory" % target)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PortableError("E_PORTABLE_ROOT", "cannot create %s" % target) from exc

    made = {}
    for name in SUBDIRS:
        directory = target / name
        try:
            directory.mkdir(exist_ok=True)
        except OSError as exc:
            raise PortableError("E_PORTABLE_SUBDIR", "cannot create %s" % directory) from exc
        if not _writable(directory):
            raise PortableError("E_PORTABLE_NOT_WRITABLE", "%s is not writable" % directory)
        made[name] = directory

    return PortablePaths(root=target, **made)


def normalize_workflow_mode(value) -> str:
    """校验并规范化流水线模式；未知值直接报错而不是悄悄退回默认。"""
    mode = str(value or "").strip().casefold()
    if mode not in WORKFLOW_MODES:
        raise PortableError("E_CONFIG_WORKFLOW_MODE",
                            "workflow_mode must be one of %s" % (WORKFLOW_MODES,))
    return mode


def normalize_prefetch_concurrency(value) -> int:
    """校验查源并发度（1..8）；非法值直接报错，不悄悄改成默认值。"""
    if isinstance(value, bool):
        raise PortableError("E_CONFIG_PREFETCH_CONCURRENCY",
                            "prefetch_concurrency must be an int in 1..8")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise PortableError("E_CONFIG_PREFETCH_CONCURRENCY",
                            "prefetch_concurrency must be an int in 1..8") from None
    if not PREFETCH_MIN <= number <= PREFETCH_MAX:
        raise PortableError("E_CONFIG_PREFETCH_CONCURRENCY",
                            "prefetch_concurrency must be in %d..%d"
                            % (PREFETCH_MIN, PREFETCH_MAX))
    return number


def normalize_proxy_url(value) -> str | None:
    """规范化共享代理地址；空值表示跟随系统代理。

    凭证绝不进配置：带用户名/密码的 URL 一律拒绝（凭证只从环境变量读）。
    也绝不因为配了代理就改系统代理或放宽 TLS 校验——这只影响本进程的 opener。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not _PROXY_SCHEME.match(text):
        raise PortableError("E_CONFIG_PROXY", "proxy_url must start with http:// or https://")
    parts = urlsplit(text)
    if parts.username or parts.password or "@" in parts.netloc:
        raise PortableError("E_CONFIG_PROXY_SECRET",
                            "proxy_url must not embed credentials; read them from the environment")
    if not parts.hostname:
        raise PortableError("E_CONFIG_PROXY", "proxy_url must include a host")
    return text


def normalize_ui_theme(value) -> str:
    """校验主题 id 形状；未知 id 也放行（外部主题插件可以稍后放入）。"""
    theme = str(value or "").strip()
    if not theme:
        return UI_THEME_DEFAULT
    if not UI_THEME_ID.match(theme):
        raise PortableError("E_CONFIG_UI_THEME",
                            "ui_theme must match %s" % UI_THEME_ID.pattern)
    return theme


def normalize_ui_terminal_dock(value) -> str:
    dock = str(value or "").strip().casefold() or UI_TERMINAL_DOCK_DEFAULT
    if dock not in UI_TERMINAL_DOCKS:
        raise PortableError("E_CONFIG_UI_DOCK",
                            "ui_terminal_dock must be one of %s" % (UI_TERMINAL_DOCKS,))
    return dock


def normalize_ui_language(value) -> str:
    """``zh``/``zh_CN``/``en-US`` 等写法都归一；非法值直接报错而不是静默改写。"""
    text = str(value or "").strip().casefold()
    if not text:
        return UI_LANGUAGE_DEFAULT
    resolved = _UI_LANGUAGE_ALIASES.get(text)
    if resolved is None:
        raise PortableError("E_CONFIG_UI_LANGUAGE",
                            "ui_language must be one of %s" % (UI_LANGUAGES,))
    return resolved


def normalize_chrome_port(value) -> int:
    if isinstance(value, bool):
        raise PortableError("E_CONFIG_CHROME_PORT", "campus_chrome_port must be 1024..65535")
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise PortableError("E_CONFIG_CHROME_PORT",
                            "campus_chrome_port must be 1024..65535") from None
    if not 1024 <= port <= 65535:
        raise PortableError("E_CONFIG_CHROME_PORT", "campus_chrome_port must be 1024..65535")
    return port


def _truthy_bool(value, default: bool) -> bool:
    """Lenient on purpose: settings.json is hand-editable.

    Only a recognised "off" turns the feature off — a typo must not silently
    disable the notification the user is relying on.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().casefold()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


@dataclass
class PortableConfig:
    """Defaults are explicit; ``None`` means "no per-file cap" on purpose."""

    temp_max_bytes: int = 100 * MB          # 100 MB == 100 MiB (binary megabytes)
    temp_max_age_days: int = 7
    temp_single_file_max_bytes: int | None = None   # deliberate: no hidden book-size assumption
    legacy_part_max_age_hours: int = 24
    source_order: list = field(default_factory=lambda: ["scihub", "openalex"])
    libraries: dict = field(default_factory=dict)
    workflow_mode: str = "two-stage"
    proxy_url: str | None = None
    # V2.3-T1：内置源的停用名单 + 已启用的自定义来源名单。默认空 → 旧配置平滑兼容。
    disabled_sources: list = field(default_factory=list)
    enabled_custom_sources: list = field(default_factory=list)
    # V2.4-T1：滑窗预取并发度（只影响"查源"这一步，下载与归档仍是单线程）。
    prefetch_concurrency: int = PREFETCH_DEFAULT
    # V3.0-M1：桌面 GUI 偏好。全部带默认值，旧 settings.json 缺这些键也能读。
    ui_theme: str = UI_THEME_DEFAULT
    ui_terminal_dock: str = UI_TERMINAL_DOCK_DEFAULT
    codebuddy_cli_path: str = DEFAULT_CODEBUDDY_CLI
    codebuddy_config_dir: str = DEFAULT_CODEBUDDY_CONFIG_DIR
    campus_lit_dir: str = DEFAULT_CAMPUS_LIT_DIR
    campus_chrome_port: int = DEFAULT_CAMPUS_CHROME_PORT
    # V3.0-P4：Stage-3 需要人工处理时弹 Windows 通知。默认开，可随时关掉。
    ui_stage3_notifications: bool = True
    # V3.0 Wave 4：界面语言。auto = 跟随系统。
    ui_language: str = UI_LANGUAGE_DEFAULT

    def __post_init__(self) -> None:
        # 就地规范化：任何构造路径（含 from_dict）都得到合法值。
        self.workflow_mode = normalize_workflow_mode(self.workflow_mode)
        self.proxy_url = normalize_proxy_url(self.proxy_url)
        self.prefetch_concurrency = normalize_prefetch_concurrency(self.prefetch_concurrency)
        self.disabled_sources = normalize_source_names(self.disabled_sources)
        self.enabled_custom_sources = normalize_source_names(self.enabled_custom_sources)
        self._normalize_ui()
        locked = [name for name in self.enabled_custom_sources
                  if name in POLICY_LOCKED_SOURCES]
        if locked:
            raise PortableError(
                "E_POLICY_LOCKED",
                "%s 是永久禁用的策略占位，不能出现在 enabled_custom_sources" % locked[0])

    def _normalize_ui(self) -> None:
        self.ui_theme = normalize_ui_theme(self.ui_theme)
        self.ui_terminal_dock = normalize_ui_terminal_dock(self.ui_terminal_dock)
        self.campus_chrome_port = normalize_chrome_port(self.campus_chrome_port)
        # A JSON true/"true"/1 all mean the same thing; anything unrecognisable
        # falls back to the default (on) rather than silently disabling alerts.
        self.ui_stage3_notifications = _truthy_bool(self.ui_stage3_notifications, True)
        self.ui_language = normalize_ui_language(self.ui_language)
        for name in ("codebuddy_cli_path", "codebuddy_config_dir", "campus_lit_dir"):
            setattr(self, name, str(getattr(self, name) or "").strip())

    def validate(self) -> "PortableConfig":
        """落盘/使用前再验一次，防住构造后直接改字段的调用方。"""
        self.workflow_mode = normalize_workflow_mode(self.workflow_mode)
        self.proxy_url = normalize_proxy_url(self.proxy_url)
        self.prefetch_concurrency = normalize_prefetch_concurrency(self.prefetch_concurrency)
        self.disabled_sources = normalize_source_names(self.disabled_sources)
        self.enabled_custom_sources = normalize_source_names(self.enabled_custom_sources)
        self._normalize_ui()
        locked = [name for name in self.enabled_custom_sources
                  if name in POLICY_LOCKED_SOURCES]
        if locked:
            raise PortableError(
                "E_POLICY_LOCKED",
                "%s 是永久禁用的策略占位，不能启用" % locked[0])
        return self

    def to_dict(self) -> dict:
        return {
            "temp_max_bytes": self.temp_max_bytes,
            "temp_max_bytes_unit": "MiB",
            "temp_max_age_days": self.temp_max_age_days,
            "temp_single_file_max_bytes": self.temp_single_file_max_bytes,
            "legacy_part_max_age_hours": self.legacy_part_max_age_hours,
            "source_order": list(self.source_order),
            "libraries": dict(self.libraries),
            "workflow_mode": self.workflow_mode,
            "proxy_url": self.proxy_url,
            "disabled_sources": list(self.disabled_sources),
            "enabled_custom_sources": list(self.enabled_custom_sources),
            "prefetch_concurrency": self.prefetch_concurrency,
            "ui_theme": self.ui_theme,
            "ui_terminal_dock": self.ui_terminal_dock,
            "codebuddy_cli_path": self.codebuddy_cli_path,
            "codebuddy_config_dir": self.codebuddy_config_dir,
            "campus_lit_dir": self.campus_lit_dir,
            "campus_chrome_port": self.campus_chrome_port,
            "ui_stage3_notifications": bool(self.ui_stage3_notifications),
            "ui_language": self.ui_language,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "PortableConfig":
        if not isinstance(data, dict):
            raise PortableError("E_CONFIG_SHAPE", "settings must be a JSON object")
        return cls(
            temp_max_bytes=int(data.get("temp_max_bytes", 100 * MB)),
            temp_max_age_days=int(data.get("temp_max_age_days", 7)),
            temp_single_file_max_bytes=(None if data.get("temp_single_file_max_bytes") is None
                                        else int(data["temp_single_file_max_bytes"])),
            legacy_part_max_age_hours=int(data.get("legacy_part_max_age_hours", 24)),
            source_order=list(data.get("source_order", ["scihub", "openalex"])),
            libraries=dict(data.get("libraries", {})),
            workflow_mode=data.get("workflow_mode", "two-stage"),
            proxy_url=data.get("proxy_url"),
            disabled_sources=list(data.get("disabled_sources") or []),
            enabled_custom_sources=list(data.get("enabled_custom_sources") or []),
            prefetch_concurrency=data.get("prefetch_concurrency", PREFETCH_DEFAULT),
            ui_theme=data.get("ui_theme", UI_THEME_DEFAULT),
            ui_terminal_dock=data.get("ui_terminal_dock", UI_TERMINAL_DOCK_DEFAULT),
            codebuddy_cli_path=data.get("codebuddy_cli_path", DEFAULT_CODEBUDDY_CLI),
            codebuddy_config_dir=data.get("codebuddy_config_dir", DEFAULT_CODEBUDDY_CONFIG_DIR),
            campus_lit_dir=data.get("campus_lit_dir", DEFAULT_CAMPUS_LIT_DIR),
            campus_chrome_port=data.get("campus_chrome_port", DEFAULT_CAMPUS_CHROME_PORT),
            ui_stage3_notifications=data.get("ui_stage3_notifications", True),
            # 旧配置里写了个看不懂的语言值时回退 auto，绝不因此让程序起不来。
            ui_language=_safe_ui_language(data.get("ui_language", UI_LANGUAGE_DEFAULT)),
        )


def _safe_ui_language(value) -> str:
    """读配置专用：非法值一律回退 ``auto``，把校验留给显式保存。"""
    try:
        return normalize_ui_language(value)
    except PortableError:
        return UI_LANGUAGE_DEFAULT


def find_sensitive(data, path="") -> list:
    """Return dotted paths of any sensitive-looking key that carries a value."""
    hits = []
    if isinstance(data, dict):
        for key, value in data.items():
            here = "%s.%s" % (path, key) if path else str(key)
            if isinstance(key, str) and SENSITIVE_KEY.search(key) and value not in (None, "", [], {}):
                hits.append(here)
            hits.extend(find_sensitive(value, here))
    elif isinstance(data, list):
        for index, value in enumerate(data):
            hits.extend(find_sensitive(value, "%s[%d]" % (path, index)))
    return hits


def write_settings(paths: PortablePaths, config: PortableConfig | None = None) -> bool:
    """Write ``config/settings.json`` only when absent. Refuses secret material."""
    payload = (config or PortableConfig()).validate().to_dict()
    hits = find_sensitive(payload)
    if hits:
        raise PortableError("E_CONFIG_SECRET", "refusing to store secret fields: %s" % ", ".join(hits))
    target = paths.settings
    if target.exists():
        return False
    with target.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return True


def load_config(paths: PortablePaths) -> PortableConfig:
    if not paths.settings.exists():
        return PortableConfig()
    try:
        data = json.loads(paths.settings.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PortableError("E_CONFIG_INVALID", "settings.json is unreadable") from exc
    return PortableConfig.from_dict(data)


def read_secret(name: str) -> str:
    """Read a credential from the environment. Never logs or persists the value."""
    value = os.environ.get(name)
    if not value:
        raise PortableError("E_SECRET_MISSING", "environment variable %s is not set" % name)
    return value


def default_portable_root() -> Path:
    """Where the app keeps its data when no root is given.

    Frozen EXE  -> the directory holding the executable (portable by design).
    Source run  -> the repository root.
    Never %APPDATA% / %LOCALAPPDATA%.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def save_config(paths: "PortablePaths", config: "PortableConfig") -> Path:
    """Write settings.json (overwriting), still refusing any sensitive field."""
    payload = config.validate().to_dict()
    hits = find_sensitive(payload)
    if hits:
        raise PortableError("E_CONFIG_SECRET",
                            "refusing to store secret fields: %s" % ", ".join(hits))
    target = paths.settings
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_suffix(".json.tmp")
    staging.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8", newline="\n")
    os.replace(staging, target)
    return target
