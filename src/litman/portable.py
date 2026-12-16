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
import math
import os
import re
import sys
import tempfile
import threading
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

# --------------------------------------------------------------------------- #
# V4.3 Wave 39A：内置双层下载加速（第一层跨主机并发 · 第二层单文件分片）
#
# 三个数字都是**性能开关**，不是正确性开关：任何一个被设成 1 都退回旧行为，
# 下载结果、校验强度、归档路径一律不变。
# --------------------------------------------------------------------------- #
#: 不同域名**同时**在飞的最大下载任务数。默认 3 = 既有 Stage-2 工作线程数，
#: 升级后行为逐字节不变。上限 6 是"再高就只是把同一批带宽切成更多份"的经验线。
DOWNLOAD_CONCURRENCY_DEFAULT = 3
DOWNLOAD_CONCURRENCY_MIN = 1
DOWNLOAD_CONCURRENCY_MAX = 6
#: 单个大文件切成几段并发拉取。1 = 关闭分片（纯单流）。
DOWNLOAD_SEGMENTS_DEFAULT = 4
DOWNLOAD_SEGMENTS_MIN = 1
DOWNLOAD_SEGMENTS_MAX = 8
#: 小于这个体积的文件不值得切：多段 TCP 慢启动 + 合并开销会吃掉收益。
#: 下限 1 MiB 是硬地板（再小连"分段"都谈不上），上限 100 MiB 防止手滑写成
#: 一个让所有 PDF 都走单流的数字。
DOWNLOAD_SEGMENT_MIN_MB_DEFAULT = 4
DOWNLOAD_SEGMENT_MIN_MB_MIN = 1
DOWNLOAD_SEGMENT_MIN_MB_MAX = 100

_PROXY_SCHEME = re.compile(r"^https?://", re.I)

# 来源名 / 目录名的形状。这里刻意复制一份而不是从 acquisition 导入：
# acquisition.sources 依赖本模块，反向导入会形成环。
_SOURCE_NAME = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")

# L2 最后备选名单（ADR-0005）：不是禁用，而是"必须由用户打开 enable_shadow_library_fallback
# 开关"才允许参与。开关默认关闭；开启前必须输出下面的风险告知。开关打开只是"允许尝试"：
# 真实发起镜像解析还要 L1 全部失败并留痕（l1_exhausted=True），MCP 入口则强制关闭。
LAST_RESORT_SOURCES = ("scihub", "libgen", "annas_archive")

#: 开关开启前的强制风险告知。任何要打开开关的入口（CLI / 界面 / 接口）都必须原样输出这段
#: 文字，不许自己改写成"开启后可用"之类的软话术。末尾必须与实际行为一致：只在 L1 穷尽后
#: 作为最后备选解析、不绕过验证码、不开放给自动化入口。
SHADOW_FALLBACK_RISK_NOTICE = (
    "风险告知：影子库（Sci-Hub、LibGen 一类）资源未经版权许可，取用存在法律风险（侵权、"
    "机构追责）与安全风险（来源不可控、文件可能被篡改或夹带恶意内容）。开关开启即代表你"
    "已知情并自愿承担全部后果；本程序不替你判断合法性。开启后，它只会在 L1 合法渠道全部"
    "失败并留痕之后，作为最后备选尝试镜像解析，且不绕过验证码、不开放给 MCP 自动化入口。")

#: L2 的默认尝试顺序（Wave 39A）。三者仍然共用一个总开关、一套 ``l1_exhausted`` 门控，
#: 唯一的变化是"有没有 Anna's Archive 的 key"决定后两者的先后：
#:
#: * 没有 ``ANNAS_ARCHIVE_SECRET_KEY`` → ``annas_archive`` 只能做无 key 的慢速直链提取，
#:   命中率低于 LibGen 的 ``scimag`` 直链，所以排在它后面；
#: * 有 key → Fast Download API 一次就能拿到直链，比 LibGen 的页面解析更稳，提到前面。
#:
#: 这不是"多开一扇门"：数组只决定**顺序**，进门仍要过 ``enable_shadow_library_fallback``
#: 与 ``l1_exhausted=True`` 两道闸刀。
ANNAS_SECRET_KEY_ENV = "ANNAS_ARCHIVE_SECRET_KEY"
LAST_RESORT_DEFAULT_ORDER = ("scihub", "libgen", "annas_archive")
LAST_RESORT_KEYED_ORDER = ("scihub", "annas_archive", "libgen")


def last_resort_order(environ=None, names=None) -> list:
    """L2 源的尝试顺序；``names`` 缩小到链上真正装配了的那几个（保序）。

    ``environ`` 可注入，离线测试因此不必碰进程环境变量。
    """
    env = os.environ if environ is None else environ
    try:
        has_key = bool(str(env.get(ANNAS_SECRET_KEY_ENV) or "").strip())
    except Exception:  # noqa: BLE001 - 注入的假 environ 可能不支持 get
        has_key = False
    order = list(LAST_RESORT_KEYED_ORDER if has_key else LAST_RESORT_DEFAULT_ORDER)
    if names is None:
        return order
    wanted = {str(name).strip().casefold() for name in names}
    return [name for name in order if name in wanted]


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

# V3.1 Wave 10：外观工作台的偏好。全部带默认值 → 旧 settings.json 原样可用。
UI_CONTRASTS = ("default", "high")
UI_CONTRAST_DEFAULT = "default"
UI_FONT_FAMILIES = ("system", "segoe", "yahei", "inter", "mono")
UI_FONT_FAMILY_DEFAULT = "system"
UI_FONT_SIZE_DEFAULT = 14
UI_FONT_SIZE_MIN = 12
UI_FONT_SIZE_MAX = 16

# V4.0 Wave 26：动效与微交互音效。两者都是**纯前端装饰**——后端只负责把用户的
# 选择持久化，从不读取它们去做任何业务判断。默认开音效（音量 0.35）、完整动效；
# 减弱动效时前端把位移改成纯淡入，并且不再播放任何合成音。
UI_SOUND_DEFAULT = True
UI_SOUND_VOLUME_DEFAULT = 0.35
UI_MOTION_MODES = ("full", "reduced")
UI_MOTION_DEFAULT = "full"

# ── V4.3.1 Wave 42A：界面状态（布局 / 终端尺寸）的落盘上限 ────────────────
# 桌面端每次启动随机绑端口 → 浏览器 Origin 变化 → localStorage 被清空，布局永远
# 重置。所以布局必须跟着 settings.json 走。但它进的是**用户可手改的明文配置**，
# 必须设硬上限：否则一个 20 MB 的 payload 就能让每次启动都卡在解析 JSON 上。
UI_STATE_MAX_KEYS = 32
UI_STATE_MAX_BYTES = 32 * 1024
UI_STATE_MAX_DEPTH = 6
#: 只有这三个令牌允许被用户覆盖；其余令牌一律由前端按亮度/对比度**派生**，
#: 免得一个手滑的 ``--lm-shadow`` 让整个界面失去层次。
UI_THEME_OVERRIDE_KEYS = ("--lm-bg", "--lm-fg", "--lm-accent")
_UI_HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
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

#: GROBID 外挂（V3.1 Wave 8）。地址只允许回环：PDF 正文不能发到外网主机。
DEFAULT_GROBID_BASE = "http://127.0.0.1:8070"
DEFAULT_GROBID_LAUNCH_CMD = ""
DEFAULT_GROBID_AUTO_START = False

_GROBID_LOOPBACK_HOSTS = frozenset(
    {"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"})
_HTTP_SCHEME = re.compile(r"^https?://", re.I)

#: 知网确定性 CDP 引擎的礼貌间隔（V4.0 Wave 37A）。
#:
#: 两个数字是**节流**，不是性能参数：知网对连续翻页有频率风控，一旦触发就只能
#: 请人来过验证码。所以默认值刻意偏保守（3–6 秒），下限 2 秒是硬地板——比这更快
#: 的节奏不值得为它冒整批被拦的风险；上限 60 秒则防止手滑写成 600 秒让一个 40 条
#: 的批次跑一下午。
DEFAULT_CNKI_DELAY_MIN = 3.0
DEFAULT_CNKI_DELAY_MAX = 6.0
CNKI_DELAY_FLOOR = 2.0
CNKI_DELAY_CEILING = 60.0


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

#: ``temp/`` 的默认配额（Wave 38A：100 MiB → 1 GiB）。100 MiB 装不下一个几百篇的
#: 批次：Stage-2 一次要同时挂着几条在飞的大 PDF，只要有一条卡在慢镜像上，剩下的
#: 就会撞 ``TEMP_BUDGET_EXCEEDED`` 把整批打成 ``ERROR``。默认值给到 1 GiB，既不会
#: 让一台 256 GB 的机器肉疼，也足够跑完一个真实批次。
DEFAULT_TEMP_MAX_BYTES = 1024 * MB
#: 合法区间：低于 64 MiB 连一篇 100 页的扫描版 PDF 都放不下；高于 64 GiB 就不再是
#: "临时工作区"而是第二个下载目录了。
TEMP_MAX_BYTES_MIN = 64 * MB
TEMP_MAX_BYTES_MAX = 64 * 1024 * MB
TEMP_MAX_MB_MIN = TEMP_MAX_BYTES_MIN // MB
TEMP_MAX_MB_MAX = TEMP_MAX_BYTES_MAX // MB


def normalize_temp_max_bytes(value, *, default: int = DEFAULT_TEMP_MAX_BYTES) -> int:
    """把任意输入收敛成合法的字节数；越界抛 ``E_CONFIG_TEMP_MAX``。

    只在**写入边界**（设置接口 / 显式配置）走严格版。读旧 ``settings.json`` 时
    不调用它：旧文件里那个 100 MiB 本身合法，而一个手改坏的数字也不该让程序起不来
    （与 ``cnki_delay`` 的读/写分流同一条规矩）。
    """
    if isinstance(value, bool) or value is None:
        raise PortableError("E_CONFIG_TEMP_MAX", "temp_max_bytes must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise PortableError("E_CONFIG_TEMP_MAX",
                            "temp_max_bytes must be an integer: %r" % (value,)) from None
    if number < TEMP_MAX_BYTES_MIN or number > TEMP_MAX_BYTES_MAX:
        raise PortableError(
            "E_CONFIG_TEMP_MAX",
            "temp_max_bytes out of range (%d..%d MiB): %d" % (
                TEMP_MAX_MB_MIN, TEMP_MAX_MB_MAX, number // MB))
    return number


def normalize_temp_max_mb(value) -> int:
    """``temp_max_mb`` → 合法字节数。设置接口唯一的入口。"""
    if isinstance(value, bool) or value is None:
        raise PortableError("E_CONFIG_TEMP_MAX",
                            "temp_max_mb must be an integer in %d..%d"
                            % (TEMP_MAX_MB_MIN, TEMP_MAX_MB_MAX))
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise PortableError("E_CONFIG_TEMP_MAX",
                            "temp_max_mb must be an integer in %d..%d"
                            % (TEMP_MAX_MB_MIN, TEMP_MAX_MB_MAX)) from None
    return normalize_temp_max_bytes(number * MB)


def temp_max_mb(config) -> int:
    """配置里的字节配额 → 界面用的整数 MiB（向下取整，不足 1 MiB 记 0）。"""
    try:
        return int(getattr(config, "temp_max_bytes", DEFAULT_TEMP_MAX_BYTES)) // MB
    except (TypeError, ValueError):
        return DEFAULT_TEMP_MAX_BYTES // MB


def _safe_temp_max_bytes(value) -> int:
    """读配置专用：坏值/缺键退回默认，**不做区间校验**（旧文件必须能打开）。"""
    if value is None or isinstance(value, bool):
        return DEFAULT_TEMP_MAX_BYTES
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TEMP_MAX_BYTES
    return number if number > 0 else DEFAULT_TEMP_MAX_BYTES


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


#: 同一进程里已经用 ``NamedTemporaryFile`` 证明过可写的便携根。
#: 图形界面每打开一个数据库、每读一次配置都会调 ``init_portable_root``，
#: 7 个临时文件的创建/删除在机械盘与杀软扫描下要 20 ms 以上；而"刚才能写、
#: 现在还能写"是同一进程内的稳定事实，重复证明一次毫无意义。
#: 只缓存**目录名元组**，不缓存 PortablePaths 对象——路径本身每次都要重新
#: 解析（用户可能把整个便携根改名/移动后再打开）。
_VERIFIED_WRITABLE_ROOTS: dict = {}
_VERIFIED_WRITABLE_GUARD = threading.Lock()


def clear_portable_cache() -> None:
    """Forget which roots were proven writable (tests, and after a chmod)."""
    with _VERIFIED_WRITABLE_GUARD:
        _VERIFIED_WRITABLE_ROOTS.clear()


def init_portable_root(root: Path | str) -> PortablePaths:
    """Create the 7 portable subdirectories. Idempotent; never falls back elsewhere.

    首次调用会用临时文件逐个证明可写，之后同一进程内只要 7 个目录仍在且
    仍是调用前就存在的那个目录，就直接复用结论（24.4 ms → < 0.2 ms）。
    目录若被删掉又重建，则重新证明：一个新建目录的权限与旧目录无关。
    """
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

    key = str(target)
    with _VERIFIED_WRITABLE_GUARD:
        cached = _VERIFIED_WRITABLE_ROOTS.get(key)
    made = {}
    for name in SUBDIRS:
        directory = target / name
        existed = directory.is_dir()
        try:
            directory.mkdir(exist_ok=True)
        except OSError as exc:
            raise PortableError("E_PORTABLE_SUBDIR", "cannot create %s" % directory) from exc
        # 缓存命中只对"调用前就存在"的目录生效：重建过的目录必须重新证明。
        if cached and name in cached and existed:
            made[name] = directory
            continue
        if not _writable(directory):
            raise PortableError("E_PORTABLE_NOT_WRITABLE", "%s is not writable" % directory)
        made[name] = directory

    with _VERIFIED_WRITABLE_GUARD:
        _VERIFIED_WRITABLE_ROOTS[key] = tuple(SUBDIRS)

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


def normalize_download_concurrency(value) -> int:
    """跨主机并发下载任务数（1..6）；越界直接报错，不悄悄改成默认值。"""
    return _normalize_bounded_int(
        value, "E_CONFIG_DOWNLOAD_CONCURRENCY", "download_concurrency",
        DOWNLOAD_CONCURRENCY_MIN, DOWNLOAD_CONCURRENCY_MAX)


def normalize_download_segments(value) -> int:
    """单文件分片数（1..8）；1 = 关闭分片下载。"""
    return _normalize_bounded_int(
        value, "E_CONFIG_DOWNLOAD_SEGMENTS", "download_segments",
        DOWNLOAD_SEGMENTS_MIN, DOWNLOAD_SEGMENTS_MAX)


def normalize_download_segment_min_mb(value) -> int:
    """触发分片的最小体积（1..100 MiB）。"""
    return _normalize_bounded_int(
        value, "E_CONFIG_DOWNLOAD_SEGMENT_MIN_MB", "download_segment_min_mb",
        DOWNLOAD_SEGMENT_MIN_MB_MIN, DOWNLOAD_SEGMENT_MIN_MB_MAX)


def normalize_external_downloader_min_mb(value) -> int:
    """外部下载器委托的体积下限（0..500 MiB，0 = 不设下限）。"""
    return _normalize_bounded_int(
        value, "E_CONFIG_DOWNLOADER_MIN_MB", "external_downloader_min_mb",
        EXTERNAL_DOWNLOADER_MIN_MB_MIN, EXTERNAL_DOWNLOADER_MIN_MB_MAX)


def _normalize_bounded_int(value, code: str, name: str, low: int, high: int) -> int:
    """``bool`` 被拒是刻意的：``True`` 会被 ``int()`` 吃成 1，静默改写语义。"""
    if isinstance(value, bool) or value is None:
        raise PortableError(code, "%s must be an integer in %d..%d" % (name, low, high))
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise PortableError(code,
                            "%s must be an integer in %d..%d"
                            % (name, low, high)) from None
    if not low <= number <= high:
        raise PortableError(code,
                            "%s must be in %d..%d" % (name, low, high))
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


def normalize_ui_contrast(value) -> str:
    """``default`` 或 ``high``；空值取默认，其余一律报错而不是静默改写。"""
    contrast = str(value or "").strip().casefold()
    if not contrast:
        return UI_CONTRAST_DEFAULT
    if contrast not in UI_CONTRASTS:
        raise PortableError("E_CONFIG_UI_CONTRAST",
                            "ui_contrast must be one of %s" % (UI_CONTRASTS,))
    return contrast


def normalize_ui_font_family(value) -> str:
    """字体族只认这五个枚举名：真正的字体栈写在前端，配置里绝不落字体串。"""
    family = str(value or "").strip().casefold()
    if not family:
        return UI_FONT_FAMILY_DEFAULT
    if family not in UI_FONT_FAMILIES:
        raise PortableError("E_CONFIG_UI_FONT_FAMILY",
                            "ui_font_family must be one of %s" % (UI_FONT_FAMILIES,))
    return family


def normalize_ui_font_size(value) -> int:
    """12..16 px 的整数；``"15"`` 这种手写字符串也照收。"""
    if isinstance(value, bool):
        raise PortableError("E_CONFIG_UI_FONT_SIZE",
                            "ui_font_size must be an int in %d..%d"
                            % (UI_FONT_SIZE_MIN, UI_FONT_SIZE_MAX))
    try:
        size = int(value)
    except (TypeError, ValueError):
        raise PortableError("E_CONFIG_UI_FONT_SIZE",
                            "ui_font_size must be an int in %d..%d"
                            % (UI_FONT_SIZE_MIN, UI_FONT_SIZE_MAX)) from None
    if not UI_FONT_SIZE_MIN <= size <= UI_FONT_SIZE_MAX:
        raise PortableError("E_CONFIG_UI_FONT_SIZE",
                            "ui_font_size must be in %d..%d"
                            % (UI_FONT_SIZE_MIN, UI_FONT_SIZE_MAX))
    return size


def normalize_ui_sound_enabled(value) -> bool:
    """音效开关。手改的 settings.json 里写 ``"off"`` / ``0`` 也照收。"""
    return _truthy_bool(value, UI_SOUND_DEFAULT)


def normalize_ui_sound_volume(value) -> float:
    """0.00–1.00 的音量，两位小数。

    刻意**钳制**而不是报错：滑块拖到边界外是界面问题，不该让整份配置保存失败。
    但 ``True`` / ``NaN`` / ``inf`` 仍然报错——它们不是"稍微超了一点"，而是类型错了。
    """
    if isinstance(value, bool):
        raise PortableError("E_CONFIG_UI_SOUND_VOLUME",
                            "ui_sound_volume must be a number in 0..1")
    try:
        volume = float(value)
    except (TypeError, ValueError):
        raise PortableError("E_CONFIG_UI_SOUND_VOLUME",
                            "ui_sound_volume must be a number in 0..1") from None
    if volume != volume or volume in (float("inf"), float("-inf")):
        raise PortableError("E_CONFIG_UI_SOUND_VOLUME",
                            "ui_sound_volume must be a finite number in 0..1")
    return round(min(1.0, max(0.0, volume)), 2)


def normalize_ui_motion(value) -> str:
    """``full`` 或 ``reduced``；空值取默认，其余一律报错而不是静默改写。"""
    motion = str(value or "").strip().casefold()
    if not motion:
        return UI_MOTION_DEFAULT
    if motion not in UI_MOTION_MODES:
        raise PortableError("E_CONFIG_UI_MOTION",
                            "ui_motion must be one of %s" % (UI_MOTION_MODES,))
    return motion


def _normalize_hex_color(key: str, value) -> str:
    if not isinstance(value, str):
        raise PortableError("E_CONFIG_UI_THEME_OVERRIDES",
                            "%s must be a #RGB or #RRGGBB string" % key)
    text = value.strip()
    if not _UI_HEX_COLOR.match(text):
        raise PortableError("E_CONFIG_UI_THEME_OVERRIDES",
                            "%s must be a #RGB or #RRGGBB colour" % key)
    body = text[1:].casefold()
    if len(body) == 3:
        body = "".join(ch * 2 for ch in body)
    return "#" + body


def normalize_ui_theme_overrides(value) -> dict:
    """用户自定义的三个颜色令牌，键与值都是白名单。

    只允许 ``--lm-bg`` / ``--lm-fg`` / ``--lm-accent``：这是"三色定调"。
    其余令牌由前端按 WCAG 相对亮度本地派生，所以配置里出现它们就是错误。
    """
    if value is None or value == "":
        return {}
    if not isinstance(value, dict):
        raise PortableError("E_CONFIG_UI_THEME_OVERRIDES",
                            "ui_theme_overrides must be an object")
    clean: dict = {}
    for key, raw in value.items():
        if not isinstance(key, str) or key.strip() not in UI_THEME_OVERRIDE_KEYS:
            raise PortableError(
                "E_CONFIG_UI_THEME_OVERRIDES",
                "override key %r must be one of %s" % (key, UI_THEME_OVERRIDE_KEYS))
        clean[key.strip()] = _normalize_hex_color(key.strip(), raw)
    return clean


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


def normalize_cnki_delay(value, name: str = "cnki_delay_min") -> float:
    """知网节流间隔：必须是 [2, 60] 秒内的有限数。

    拒绝 ``bool`` 是刻意的：``float(True) == 1.0`` 会让一个手滑写进去的
    ``true`` 变成"比地板还低"的节奏，而这种错误在配置文件里肉眼极难发现。
    ``NaN`` / ``inf`` 同样拒绝——``json`` 能装下它们，节流逻辑装不下。
    """
    if isinstance(value, bool):
        raise PortableError("E_CONFIG_CNKI_DELAY",
                            "%s must be a number of seconds, not a boolean" % name)
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise PortableError("E_CONFIG_CNKI_DELAY",
                            "%s must be a number of seconds" % name) from None
    if not math.isfinite(seconds):
        raise PortableError("E_CONFIG_CNKI_DELAY",
                            "%s must be a finite number of seconds" % name)
    if not CNKI_DELAY_FLOOR <= seconds <= CNKI_DELAY_CEILING:
        raise PortableError(
            "E_CONFIG_CNKI_DELAY",
            "%s must be %.1f..%.1f seconds" % (name, CNKI_DELAY_FLOOR, CNKI_DELAY_CEILING))
    return round(seconds, 3)


def normalize_cnki_delay_pair(minimum, maximum) -> tuple:
    """``(min, max)`` 一起验：两边各自合法、且 ``max >= min``。

    两条单独看都合法却互相矛盾的配置（5.0 / 3.0）会让 ``random.uniform`` 抛
    ``ValueError``——那是在批次跑到一半时才炸的错误，必须在保存那一刻拦下。
    """
    low = normalize_cnki_delay(minimum, "cnki_delay_min")
    high = normalize_cnki_delay(maximum, "cnki_delay_max")
    if high < low:
        raise PortableError("E_CONFIG_CNKI_DELAY",
                            "cnki_delay_max must be >= cnki_delay_min")
    return low, high


def normalize_grobid_base(value) -> str:
    """GROBID 服务地址：空值取默认，非回环一律拒绝（PDF 正文不出本机）。"""
    text = str(value or "").strip()
    if not text:
        return DEFAULT_GROBID_BASE
    if not _HTTP_SCHEME.match(text):
        raise PortableError("E_CONFIG_GROBID_BASE",
                            "grobid_base must start with http:// or https://")
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").strip().casefold()
    except ValueError:
        raise PortableError("E_CONFIG_GROBID_BASE", "grobid_base is not a valid URL") from None
    if parts.username or parts.password:
        raise PortableError("E_CONFIG_GROBID_BASE",
                            "grobid_base must not embed credentials")
    if host not in _GROBID_LOOPBACK_HOSTS:
        raise PortableError(
            "E_CONFIG_GROBID_BASE",
            "grobid_base must be a loopback address (127.0.0.1 / localhost / ::1)")
    return text.rstrip("/") or DEFAULT_GROBID_BASE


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


# --------------------------------------------------------------------------- #
# V3.1 Wave 7: agent engine registry (Positron-style, PTY mode)
#
# Built-in presets are *generic metadata only*: a display name, the executable
# names to look for on PATH, and the env var that relocates its config. No path
# on any particular machine is ever baked into the shipped source.
# --------------------------------------------------------------------------- #

AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")

#: ``powershell`` is the shell we fall back to; an agent must not shadow it.
RESERVED_AGENT_IDS = frozenset({"powershell", "pwsh", "cmd"})

BUILTIN_AGENT_PRESETS: tuple = (
    {
        "id": "codebuddy",
        "name": "CodeBuddy CLI",
        "binaries": ("codebuddy.ps1", "codebuddy.cmd", "codebuddy.exe", "codebuddy"),
        "default_env_hint": "CODEBUDDY_CONFIG_DIR",
    },
    {
        "id": "codex",
        "name": "Codex CLI",
        "binaries": ("codex.ps1", "codex.cmd", "codex.exe", "codex"),
        "default_env_hint": "CODEX_HOME",
    },
    {
        "id": "claude",
        "name": "Claude Code",
        "binaries": ("claude.ps1", "claude.cmd", "claude.exe", "claude"),
        "default_env_hint": "CLAUDE_CONFIG_DIR",
    },
    {
        "id": "opencode",
        "name": "OpenCode",
        "binaries": ("opencode.ps1", "opencode.cmd", "opencode.exe", "opencode"),
        "default_env_hint": "",
    },
)

_BUILTIN_PRESET_INDEX = {preset["id"]: preset for preset in BUILTIN_AGENT_PRESETS}

AGENT_FIELDS = ("id", "name", "preset", "command", "args", "env", "cwd", "enabled")


def agent_preset(agent_id: str) -> dict | None:
    return _BUILTIN_PRESET_INDEX.get(str(agent_id or "").strip().casefold())


def normalize_agent_entry(raw, *, allow_reserved: bool = False) -> dict:
    """One agent entry, or ``PortableError`` — never a half-valid dict.

    The env check is a **security boundary**, not a convenience: ``settings.json``
    is a plain file the user shares and backs up, so a key/token must never be
    written into it. Anything that looks like a credential is refused here, in
    ``PortableConfig.validate()`` and again in the HTTP layer.
    """
    if not isinstance(raw, dict):
        raise PortableError("E_AGENT_SHAPE", "agent entries must be objects")
    agent_id = str(raw.get("id") or "").strip().casefold()
    if not AGENT_ID_RE.match(agent_id):
        raise PortableError("E_AGENT_ID", "agent id must match %s" % AGENT_ID_RE.pattern)
    if agent_id in RESERVED_AGENT_IDS and not allow_reserved:
        raise PortableError("E_AGENT_ID", "%s is reserved for the built-in shell" % agent_id)
    preset = str(raw.get("preset") or ("custom" if agent_id not in _BUILTIN_PRESET_INDEX
                                       else agent_id)).strip().casefold()
    if preset and preset != "custom" and preset not in _BUILTIN_PRESET_INDEX:
        raise PortableError("E_AGENT_PRESET", preset)
    default_name = (_BUILTIN_PRESET_INDEX.get(preset or agent_id) or {}).get("name") or agent_id
    name = str(raw.get("name") or default_name).strip()
    if not name:
        raise PortableError("E_AGENT_NAME", "agent name is required")
    command = str(raw.get("command") or "").strip()
    args_raw = raw.get("args") or []
    if not isinstance(args_raw, (list, tuple)):
        raise PortableError("E_AGENT_ARGS", "args must be a list")
    args = []
    for item in args_raw:
        if not isinstance(item, str):
            raise PortableError("E_AGENT_ARGS", "every arg must be a string")
        args.append(item)
    env_raw = raw.get("env") or {}
    if not isinstance(env_raw, dict):
        raise PortableError("E_AGENT_ENV", "env must be an object")
    env: dict = {}
    for key, value in env_raw.items():
        if not isinstance(key, str) or not key.strip():
            raise PortableError("E_AGENT_ENV", "env keys must be non-empty strings")
        if not isinstance(value, str):
            raise PortableError("E_AGENT_ENV", "%s must be a string" % key)
        if SENSITIVE_KEY.search(key):
            raise PortableError(
                "E_SECRET_FIELD",
                "%s looks like a credential; keep it in the OS environment" % key)
        env[key.strip()] = value
    cwd = str(raw.get("cwd") or "").strip()
    return {
        "id": agent_id,
        "name": name,
        "preset": preset or "custom",
        "command": command,
        "args": args,
        "env": env,
        "cwd": cwd,
        "enabled": _truthy_bool(raw.get("enabled", True), True),
    }


def normalize_agents(entries) -> list:
    """Deduplicate by id (last wins) while keeping first-seen order."""
    if not entries:
        return []
    if not isinstance(entries, (list, tuple)):
        raise PortableError("E_AGENT_SHAPE", "agents must be a list")
    order: list = []
    seen: dict = {}
    for raw in entries:
        entry = normalize_agent_entry(raw)
        if entry["id"] not in seen:
            order.append(entry["id"])
        seen[entry["id"]] = entry
    return [seen[agent_id] for agent_id in order]


def find_agent(config: "PortableConfig", agent_id: str) -> dict | None:
    wanted = str(agent_id or "").strip().casefold()
    for entry in getattr(config, "agents", []) or []:
        if entry.get("id") == wanted:
            return entry
    return None


def _detect_command(preset: dict, which_fn) -> str:
    for binary in preset.get("binaries") or ():
        try:
            found = which_fn(binary)
        except (OSError, TypeError):
            found = None
        if found:
            return str(found)
    return ""


def effective_agents(config: "PortableConfig", which_fn=None) -> list:
    """Built-in presets + user overrides + the legacy CodeBuddy fields.

    ``codebuddy_cli_path`` / ``codebuddy_config_dir`` predate this registry and
    are still written by older builds (and by the diagnostics page), so they are
    folded into the ``codebuddy`` entry unless the user configured that agent
    explicitly. Every returned item is JSON-ready.
    """
    import shutil as _shutil

    which = which_fn or _shutil.which
    overrides = {entry["id"]: entry for entry in getattr(config, "agents", []) or []}
    out: list = []
    for preset in BUILTIN_AGENT_PRESETS:
        agent_id = preset["id"]
        override = overrides.get(agent_id)
        command = (override or {}).get("command") or ""
        env = dict((override or {}).get("env") or {})
        if agent_id == "codebuddy" and override is None:
            # Legacy path wins over PATH detection: it is an explicit user choice.
            if getattr(config, "codebuddy_cli_path", ""):
                command = command or config.codebuddy_cli_path
            if getattr(config, "codebuddy_config_dir", "") and not env.get("CODEBUDDY_CONFIG_DIR"):
                env["CODEBUDDY_CONFIG_DIR"] = config.codebuddy_config_dir
        detected = _detect_command(preset, which)
        out.append({
            "id": agent_id,
            "name": (override or {}).get("name") or preset["name"],
            "preset": agent_id,
            "builtin": True,
            "command": command,
            "detected_command": detected,
            "effective_command": command or detected,
            "installed": bool(command or detected),
            "args": list((override or {}).get("args") or []),
            "env": env,
            "cwd": (override or {}).get("cwd") or "",
            "enabled": (override or {}).get("enabled", True),
            "is_default": False,
            "env_hint": preset.get("default_env_hint") or "",
        })
    for agent_id, entry in overrides.items():
        if agent_id in _BUILTIN_PRESET_INDEX:
            continue
        detected = ""
        if entry.get("command"):
            candidate = entry["command"]
            detected = candidate if (os.path.isabs(candidate) and os.path.isfile(candidate)) else ""
        out.append({
            "id": agent_id,
            "name": entry["name"],
            "preset": entry.get("preset") or "custom",
            "builtin": False,
            "command": entry.get("command") or "",
            "detected_command": detected,
            "effective_command": entry.get("command") or "",
            "installed": bool(entry.get("command")),
            "args": list(entry.get("args") or []),
            "env": dict(entry.get("env") or {}),
            "cwd": entry.get("cwd") or "",
            "enabled": entry.get("enabled", True),
            "is_default": False,
            "env_hint": "",
        })
    default_id = str(getattr(config, "default_agent_id", "") or "codebuddy").casefold()
    for item in out:
        item["is_default"] = item["id"] == default_id
    if not any(item["is_default"] for item in out) and out:
        out[0]["is_default"] = True
    return out


# --------------------------------------------------------------------------- #
# V4.3 Wave 39A: external downloader registry (Motrix / Ghost / IDM …)
#
# 与 Agent 注册表同一套设计纪律：
#   * 内置预设只是**元数据**（名字、协议种类、回环端点、环境变量名、argv 模板），
#     绝不把任何机器上的绝对路径写进源码；IDM 的 exe 一律运行时探测。
#   * ``settings.json`` 是可分享、可备份的明文文件，所以**零明文密钥**：RPC 密钥只
#     允许以"环境变量名"的形式出现（``rpc_secret_env``），值永远留在进程环境里。
#   * ``aria2_rpc`` 的端点强制回环：把文献 URL 交给一个外部 RPC 进程已经够越界了，
#     再允许它指向公网主机就是把自己的下载链外包给陌生人。
# --------------------------------------------------------------------------- #

DOWNLOADER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
#: ``aria2_rpc`` = JSON-RPC 2.0（Motrix / Ghost Downloader / aria2 本体）；
#: ``cli`` = 本地可执行文件 + argv 模板（IDM 一类只有命令行入口的下载器）。
DOWNLOADER_KINDS = ("aria2_rpc", "cli")
#: 只允许"环境变量名"的形状：全大写 + 下划线 + 数字。空串表示"不带 token"。
RPC_SECRET_ENV_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
#: 这些 id 不能给自定义下载器用：``internal`` 是"LitMan 内置下载器"这个名字，
#: 外部条目冒用它会让 ``channel="external:<id>"`` 的遥测自相矛盾。
RESERVED_DOWNLOADER_IDS = frozenset({"internal", "builtin", "litman"})
#: ``aria2_rpc`` 端点唯一允许的主机集合（回环）。IPv6 的两种写法都收。
DOWNLOADER_LOOPBACK_HOSTS = frozenset(
    {"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"})

#: 外部下载器委托的体积下限（MiB）。``0`` = 所有符合条件的直链都可以委托。
EXTERNAL_DOWNLOADER_MIN_MB_DEFAULT = 0
EXTERNAL_DOWNLOADER_MIN_MB_MIN = 0
EXTERNAL_DOWNLOADER_MIN_MB_MAX = 500

#: 受保护 TDM / 带鉴权头的来源：**永远走内置下载器**，绝不把凭证交给外部进程。
PROTECTED_DOWNLOAD_SOURCES = ("openalex_content", "wiley_tdm", "elsevier_tdm")

#: ``cli`` 驱动唯一允许的占位符。argv 里出现别的花括号内容一律按"字面量"处理，
#: 不做 ``str.format`` —— 那是模板注入的入口。
CLI_PLACEHOLDERS = ("url", "dir", "filename", "out")

BUILTIN_DOWNLOADER_PRESETS: tuple = (
    {
        "id": "motrix",
        "name": "Motrix",
        "kind": "aria2_rpc",
        "endpoint": "http://127.0.0.1:16800/jsonrpc",
        "rpc_secret_env": "MOTRIX_RPC_SECRET",
        "executable": "",
        "args": [],
    },
    {
        "id": "ghost_downloader",
        "name": "Ghost Downloader",
        "kind": "aria2_rpc",
        "endpoint": "http://127.0.0.1:16800/jsonrpc",
        "rpc_secret_env": "GHOST_RPC_SECRET",
        "executable": "",
        "args": [],
    },
    {
        "id": "idm",
        "name": "IDM",
        "kind": "cli",
        # 刻意留空：运行时按 ProgramFiles(x86) / ProgramFiles 探测，源码里不出现盘符。
        "executable": "",
        # ``/n /q`` 是不弹窗、不问；``/f`` 指定落盘文件名，``/p`` 指定目录。
        # 顺序固定成"先 /d 再 /p /f"是 IDM 命令行解析的既有习惯。
        "args": ["/d", "{url}", "/p", "{dir}", "/f", "{filename}", "/n", "/q"],
        "rpc_secret_env": "",
        "endpoint": "",
    },
)

_BUILTIN_DOWNLOADER_INDEX = {preset["id"]: preset for preset in BUILTIN_DOWNLOADER_PRESETS}

DOWNLOADER_FIELDS = ("id", "name", "kind", "endpoint", "rpc_secret_env",
                     "executable", "args", "env", "enabled")


def downloader_preset(downloader_id: str) -> dict | None:
    return _BUILTIN_DOWNLOADER_INDEX.get(str(downloader_id or "").strip().casefold())


def normalize_loopback_endpoint(value) -> str:
    """``http(s)://<回环主机>[:port]/path``；非回环抛 ``E_DOWNLOADER_NON_LOOPBACK``。

    校验顺序刻意是"形状 → 凭证 → 回环"：先排除根本不是 URL 的输入，再排除
    ``http://user:pass@...``（凭证不该出现在端点里），最后才是回环白名单——
    这样错误码永远指向最具体的那个问题。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if not _HTTP_SCHEME.match(text):
        raise PortableError("E_DOWNLOADER_ENDPOINT",
                            "endpoint must start with http:// or https://")
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").strip().casefold()
    except ValueError:
        raise PortableError("E_DOWNLOADER_ENDPOINT", "endpoint is not a valid URL") from None
    if parts.username or parts.password:
        raise PortableError("E_DOWNLOADER_ENDPOINT",
                            "endpoint must not embed credentials")
    if host not in DOWNLOADER_LOOPBACK_HOSTS:
        raise PortableError(
            "E_DOWNLOADER_NON_LOOPBACK",
            "aria2_rpc endpoint must be a loopback address "
            "(127.0.0.1 / localhost / ::1): %r" % (host or text,))
    return text


def normalize_rpc_secret_env(value) -> str:
    """只接受环境变量名（``^[A-Z0-9_]{1,64}$``）或空串；其余一律拒绝。

    这一条是"零明文密钥"的入口闸刀：``rpc_secret_env="my-secret-value"`` 这种写法
    看起来像变量名其实是密钥，形状校验立刻把它拒掉。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if not RPC_SECRET_ENV_RE.match(text):
        raise PortableError(
            "E_DOWNLOADER_SECRET_ENV",
            "rpc_secret_env must be an environment variable NAME "
            "matching %s, never the secret itself" % RPC_SECRET_ENV_RE.pattern)
    return text


def normalize_downloader_entry(raw) -> dict:
    """一个下载器条目，或 ``PortableError``——绝不产出半个合法的 dict。"""
    if not isinstance(raw, dict):
        raise PortableError("E_DOWNLOADER_SHAPE", "downloader entries must be objects")
    # 先把"看起来是密钥的键"整体拒掉：rpc_secret_env 是唯一允许出现 secret 字样的键，
    # 因为它的值是变量名而不是密钥。
    for key in raw:
        if not isinstance(key, str):
            raise PortableError("E_DOWNLOADER_SHAPE", "downloader keys must be strings")
        if key.strip() == "rpc_secret_env":
            continue
        if SENSITIVE_KEY.search(key):
            raise PortableError(
                "E_SECRET_FIELD",
                "%s looks like a credential; keep it in the OS environment" % key)

    downloader_id = str(raw.get("id") or "").strip().casefold()
    if not DOWNLOADER_ID_RE.match(downloader_id):
        raise PortableError("E_DOWNLOADER_ID",
                            "downloader id must match %s" % DOWNLOADER_ID_RE.pattern)
    if downloader_id in RESERVED_DOWNLOADER_IDS:
        raise PortableError("E_DOWNLOADER_ID",
                            "%s is reserved for the built-in downloader" % downloader_id)
    preset = _BUILTIN_DOWNLOADER_INDEX.get(downloader_id) or {}
    kind = str(raw.get("kind") or preset.get("kind") or "").strip().casefold()
    if kind not in DOWNLOADER_KINDS:
        raise PortableError("E_DOWNLOADER_KIND",
                            "kind must be one of %s" % (DOWNLOADER_KINDS,))
    name = str(raw.get("name") or preset.get("name") or downloader_id).strip()
    if not name:
        raise PortableError("E_DOWNLOADER_NAME", "downloader name is required")
    endpoint = normalize_loopback_endpoint(raw.get("endpoint", preset.get("endpoint", "")))
    if kind == "aria2_rpc" and not endpoint:
        raise PortableError("E_DOWNLOADER_ENDPOINT",
                            "aria2_rpc downloaders need a loopback endpoint")
    secret_env = normalize_rpc_secret_env(
        raw.get("rpc_secret_env", preset.get("rpc_secret_env", "")))
    executable = str(raw.get("executable", preset.get("executable", "")) or "").strip()
    args_raw = raw.get("args", preset.get("args") or [])
    if not isinstance(args_raw, (list, tuple)):
        raise PortableError("E_DOWNLOADER_ARGS", "args must be a list")
    args = []
    for item in args_raw:
        if not isinstance(item, str):
            raise PortableError("E_DOWNLOADER_ARGS", "every arg must be a string")
        if any(ch in item for ch in ("\x00", "\r", "\n")):
            raise PortableError("E_DOWNLOADER_ARGS",
                                "args must not contain NUL or line breaks")
        args.append(item)
    env_raw = raw.get("env") or {}
    if not isinstance(env_raw, dict):
        raise PortableError("E_DOWNLOADER_ENV", "env must be an object")
    env: dict = {}
    for key, value in env_raw.items():
        if not isinstance(key, str) or not key.strip():
            raise PortableError("E_DOWNLOADER_ENV", "env keys must be non-empty strings")
        if not isinstance(value, str):
            raise PortableError("E_DOWNLOADER_ENV", "%s must be a string" % key)
        if SENSITIVE_KEY.search(key):
            raise PortableError(
                "E_SECRET_FIELD",
                "%s looks like a credential; keep it in the OS environment" % key)
        env[key.strip()] = value
    return {
        "id": downloader_id,
        "name": name,
        "kind": kind,
        "endpoint": endpoint,
        "rpc_secret_env": secret_env,
        "executable": executable,
        "args": args,
        "env": env,
        "builtin": downloader_id in _BUILTIN_DOWNLOADER_INDEX,
        "enabled": _truthy_bool(raw.get("enabled", True), True),
    }


def normalize_downloaders(entries) -> list:
    """去重（后写覆盖）但保留首次出现的顺序；内置预设永远不会被整体抹掉。"""
    if not entries:
        return []
    if not isinstance(entries, (list, tuple)):
        raise PortableError("E_DOWNLOADER_SHAPE", "downloaders must be a list")
    order: list = []
    seen: dict = {}
    for raw in entries:
        entry = normalize_downloader_entry(raw)
        if entry["id"] not in seen:
            order.append(entry["id"])
        seen[entry["id"]] = entry
    return [seen[downloader_id] for downloader_id in order]


def find_downloader(config: "PortableConfig", downloader_id: str) -> dict | None:
    wanted = str(downloader_id or "").strip().casefold()
    for entry in getattr(config, "downloaders", []) or []:
        if entry.get("id") == wanted:
            return entry
    return None


def detect_downloader_executable(entry, environ=None, isfile=None) -> str:
    """探测 ``cli`` 驱动的可执行文件；返回空串表示"这台机器上没有"。

    两条来源：条目自己写的 ``executable``（用户显式指定，优先），以及按
    ``ProgramFiles(x86)`` / ``ProgramFiles`` 拼出的 IDM 常见安装位置。**源码里
    不出现任何盘符**——目录一律从环境变量取。
    """
    executable = str((entry or {}).get("executable") or "").strip()
    if executable:
        return executable
    if str((entry or {}).get("id") or "").casefold() != "idm":
        return ""
    env = os.environ if environ is None else environ
    exists = isfile or os.path.isfile
    for env_name in ("ProgramFiles(x86)", "ProgramFiles"):
        try:
            base = str(env.get(env_name) or "").strip()
        except Exception:  # noqa: BLE001
            base = ""
        if not base:
            continue
        candidate = os.path.join(base, "Internet Download Manager", "IDMan.exe")
        try:
            if exists(candidate):
                return candidate
        except OSError:
            continue
    return ""


def effective_downloaders(config: "PortableConfig", environ=None, isfile=None) -> list:
    """内置预设 + 用户覆盖 + 自定义条目，全部 JSON-ready（带探测状态）。

    ``builtin`` 条目即便被用户改过也保留 ``builtin=True``，因为"能不能删"由它决定：
    删掉一个内置预设只会让它退回出厂值，不会让它从列表里消失。
    """
    overrides = {entry["id"]: entry for entry in getattr(config, "downloaders", []) or []}
    out: list = []
    for preset in BUILTIN_DOWNLOADER_PRESETS:
        entry = dict(overrides.get(preset["id"]) or {})
        merged = {
            "id": preset["id"],
            "name": entry.get("name") or preset["name"],
            "kind": entry.get("kind") or preset["kind"],
            "endpoint": entry.get("endpoint") or preset["endpoint"],
            "rpc_secret_env": entry.get("rpc_secret_env") or preset["rpc_secret_env"],
            "executable": entry.get("executable") or "",
            "args": list(entry.get("args") or preset["args"]),
            "env": dict(entry.get("env") or {}),
            "enabled": entry.get("enabled", True),
            "builtin": True,
        }
        merged["resolved_executable"] = detect_downloader_executable(
            merged, environ=environ, isfile=isfile)
        merged["detected"] = bool(merged["resolved_executable"]) or merged["kind"] == "aria2_rpc"
        out.append(merged)
    for downloader_id, entry in overrides.items():
        if downloader_id in _BUILTIN_DOWNLOADER_INDEX:
            continue
        item = dict(entry)
        item["builtin"] = False
        item["resolved_executable"] = detect_downloader_executable(
            item, environ=environ, isfile=isfile)
        item["detected"] = bool(item["resolved_executable"]) or item["kind"] == "aria2_rpc"
        out.append(item)
    default_id = str(getattr(config, "default_downloader_id", "") or "").casefold()
    for item in out:
        item["is_default"] = item["id"] == default_id
    if not any(item["is_default"] for item in out) and out:
        out[0]["is_default"] = True
    return out


# --------------------------------------------------------------------------- #
# V4.5 Wave 54：网页 AI 检索站点（自定义站点 + 默认站点）
# --------------------------------------------------------------------------- #
#: 与 ``discovery.search_ai.BUILTIN_WEB_AI_PRESETS`` 同一份 id（那边的测试钉住一致性）。
WEB_AI_BUILTIN_IDS = ("deepseek", "kimi", "chatgpt", "claude", "gemini",
                      "perplexity", "metaso")
#: 所有站点输入框选择器的末尾回退项：通用可编辑区。
WEB_AI_GENERIC_INPUT_SELECTOR = "div[contenteditable='true'], textarea"
WEB_AI_GENERIC_SEND_SELECTOR = "button[type='submit']"
WEB_AI_MAX_SITES = 20
_WEB_AI_SITE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_WEB_AI_HOST_RE = re.compile(r"^(?:\*\.)?[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")
_WEB_AI_BAD_SCHEMES = ("javascript:", "data:", "file:", "chrome:", "edge:", "about:", "blob:")


def _normalize_web_ai_hosts(value, host: str) -> list:
    raw = list(value) if isinstance(value, (list, tuple)) else ([value] if value else [])
    defaults = [host] + ([host[4:]] if host.startswith("www.") else ["www." + host])
    hosts: list = []
    for item in raw or defaults:
        text = str(item or "").strip().casefold()
        if not text or len(text) > 255 or not _WEB_AI_HOST_RE.match(text):
            raise PortableError("E_CONFIG_WEB_AI_SITE", "invalid match_hosts entry: %r" % (item,))
        if text not in hosts:
            hosts.append(text)
    return hosts[:10]


def _normalize_web_ai_selectors(value, fallback: str) -> list:
    raw = list(value) if isinstance(value, (list, tuple)) else ([value] if value else [])
    out: list = []
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text or len(text) > 200:
            continue
        if text not in out:
            out.append(text)
        if len(out) >= 20:
            break
    if fallback and fallback not in out:
        out.append(fallback)
    return out or [fallback]


def normalize_web_ai_site_entry(raw) -> dict:
    """校验一个自定义网页 AI 站点：仅接受 http/https，拒绝脚本/本地协议与凭据。"""
    if not isinstance(raw, dict):
        raise PortableError("E_CONFIG_WEB_AI_SITE", "web_ai_sites entries must be objects")
    url = str(raw.get("url") or "").strip()
    lowered = url.casefold()
    if not url or len(url) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise PortableError("E_CONFIG_WEB_AI_SITE", "site url must be a clean http(s) URL")
    if lowered.startswith(_WEB_AI_BAD_SCHEMES) or "://" not in url:
        raise PortableError("E_CONFIG_WEB_AI_SITE",
                            "仅允许 http:// 或 https:// 地址，已拒绝：%s" % url[:80])
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):
        raise PortableError("E_CONFIG_WEB_AI_SITE",
                            "仅允许 http:// 或 https:// 地址，已拒绝：%s" % url[:80])
    host = (parts.hostname or "").strip().casefold()
    if not host or parts.username or parts.password:
        raise PortableError("E_CONFIG_WEB_AI_SITE",
                            "site url must have a host and no credentials")
    name = str(raw.get("name") or "").strip()
    site_id = str(raw.get("id") or "").strip().casefold()
    if not site_id:
        site_id = re.sub(r"[^a-z0-9_-]+", "-", (name or host).casefold()).strip("-_")[:32]
    if not _WEB_AI_SITE_ID_RE.match(site_id):
        raise PortableError("E_CONFIG_WEB_AI_SITE", "invalid web ai site id: %r" % site_id)
    if site_id in WEB_AI_BUILTIN_IDS:
        raise PortableError("E_CONFIG_WEB_AI_SITE",
                            "自定义站点 id 不能与内置预设重名：%s" % site_id)
    return {
        "id": site_id, "name": (name or site_id)[:60], "url": url,
        "match_hosts": _normalize_web_ai_hosts(raw.get("match_hosts"), host),
        "input_selectors": _normalize_web_ai_selectors(
            raw.get("input_selectors"), WEB_AI_GENERIC_INPUT_SELECTOR),
        "send_selectors": _normalize_web_ai_selectors(
            raw.get("send_selectors"), WEB_AI_GENERIC_SEND_SELECTOR),
        "builtin": False,
    }


def normalize_web_ai_sites(entries) -> list:
    """自定义站点列表：逐条校验、按 id 去重（后写覆盖）、保留首次出现顺序。"""
    if not entries:
        return []
    if not isinstance(entries, (list, tuple)):
        raise PortableError("E_CONFIG_WEB_AI_SITE", "web_ai_sites must be a list")
    if len(entries) > WEB_AI_MAX_SITES:
        raise PortableError("E_CONFIG_WEB_AI_SITE",
                            "web_ai_sites has more than %d entries" % WEB_AI_MAX_SITES)
    order: list = []
    seen: dict = {}
    for raw in entries:
        entry = normalize_web_ai_site_entry(raw)
        if entry["id"] not in seen:
            order.append(entry["id"])
        seen[entry["id"]] = entry
    return [seen[key] for key in order]


def _safe_web_ai_sites(value) -> list:
    """读配置专用：坏条目逐条丢弃，手改坏的自定义站点不该让整份配置失效。"""
    if not isinstance(value, (list, tuple)):
        return []
    kept: list = []
    for raw in list(value)[:WEB_AI_MAX_SITES]:
        try:
            kept.append(normalize_web_ai_site_entry(raw))
        except PortableError:
            continue
    return kept


@dataclass
class PortableConfig:
    """Defaults are explicit; ``None`` means "no per-file cap" on purpose."""

    # Wave 38A：默认配额 100 MiB → 1 GiB（见 DEFAULT_TEMP_MAX_BYTES 的说明）。
    temp_max_bytes: int = DEFAULT_TEMP_MAX_BYTES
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
    # ADR-0005 v2：影子库兜底总开关。默认关闭 → 影子库相关逻辑完全禁用、不做任何尝试。
    # 打开它才允许"L1 全部失败后"走备选链路；打开动作必须先输出 SHADOW_FALLBACK_RISK_NOTICE。
    enable_shadow_library_fallback: bool = False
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
    # V3.1 Wave 10：外观工作台（对比度 / 字体 / 字号 / 三色覆盖）。
    ui_contrast: str = UI_CONTRAST_DEFAULT
    ui_font_family: str = UI_FONT_FAMILY_DEFAULT
    ui_font_size: int = UI_FONT_SIZE_DEFAULT
    ui_theme_overrides: dict = field(default_factory=dict)
    # V4.3.1 Wave 42A：界面布局与终端尺寸。桌面端每次启动随机绑端口，浏览器 Origin
    # 随之变化，localStorage 被清空——布局只能跟着 settings.json 走才不会每次重置。
    # 两份都过严格净化（键数 / 体积 / 深度 / 敏感键名），坏值回退空字典。
    ui_page_layouts: dict = field(default_factory=dict)
    ui_terminal_sizes: dict = field(default_factory=dict)
    # V4.0 Wave 26：动效与微交互音效。旧 settings.json 缺这三个键时取默认值，
    # 因此升级后界面与升级前完全一致（音效开、动效完整）。
    ui_sound_enabled: bool = UI_SOUND_DEFAULT
    ui_sound_volume: float = UI_SOUND_VOLUME_DEFAULT
    ui_motion: str = UI_MOTION_DEFAULT
    # V3.1 Wave 7：可扩展 Agent 引擎。空 agents = 只用内置预设 + 旧字段。
    default_agent_id: str = "codebuddy"
    agents: list = field(default_factory=list)
    # V3.1 Wave 8：GROBID 外挂。地址只允许回环；启动脚本可选，默认不自动启动。
    grobid_base: str = DEFAULT_GROBID_BASE
    grobid_launch_cmd: str = DEFAULT_GROBID_LAUNCH_CMD
    grobid_auto_start: bool = DEFAULT_GROBID_AUTO_START
    # V3.3 Wave 17：Zotero 联动。两个字段都是**手动覆盖**，空字符串 = 自动探测，
    # 因此旧 settings.json 缺这两个键时行为与以前完全一致（只读、不写 Zotero）。
    zotero_exe_path: str = ""
    zotero_data_dir: str = ""
    # V4.0 Wave 37A：知网确定性 CDP 引擎的礼貌间隔（秒）。旧 settings.json 缺这
    # 两个键时取默认 3–6 秒，行为与"没有这个配置项"时完全一致。
    cnki_delay_min: float = DEFAULT_CNKI_DELAY_MIN
    cnki_delay_max: float = DEFAULT_CNKI_DELAY_MAX
    # V4.3 Wave 39A：内置双层下载加速。三个键都带默认值 → 旧 settings.json 缺键时
    # 行为与升级前完全一致（并发 3 = 既有 Stage-2 工作线程数，分片 4 只对
    # ≥4 MiB 且服务端声明 Accept-Ranges 的文件生效）。
    download_concurrency: int = DOWNLOAD_CONCURRENCY_DEFAULT
    download_segments: int = DOWNLOAD_SEGMENTS_DEFAULT
    download_segment_min_mb: int = DOWNLOAD_SEGMENT_MIN_MB_DEFAULT
    # V4.3 Wave 39A：外部下载器（Motrix / Ghost / IDM…）。默认关闭：没人希望一个
    # 升级把文献下载悄悄转交给另一个进程。``downloaders`` 为空 = 只用内置预设。
    external_downloader_enabled: bool = False
    default_downloader_id: str = "motrix"
    external_downloader_min_mb: int = EXTERNAL_DOWNLOADER_MIN_MB_DEFAULT
    downloaders: list = field(default_factory=list)
    # V4.5 Wave 54：网页 AI 检索自定义站点与默认站点。旧 settings.json 缺这两个键
    # → 空列表 / 空串（只用内置七家预设），行为与升级前完全一致。
    web_ai_sites: list = field(default_factory=list)
    web_ai_default_id: str = ""

    def __post_init__(self) -> None:
        # 就地规范化：任何构造路径（含 from_dict）都得到合法值。
        self.workflow_mode = normalize_workflow_mode(self.workflow_mode)
        self.proxy_url = normalize_proxy_url(self.proxy_url)
        self.prefetch_concurrency = normalize_prefetch_concurrency(self.prefetch_concurrency)
        self.enabled_custom_sources = normalize_source_names(self.enabled_custom_sources)
        self._migrate_shadow_fallback()
        self.disabled_sources = normalize_source_names(self.disabled_sources)
        self.enable_shadow_library_fallback = bool(self.enable_shadow_library_fallback)
        self._normalize_ui()
        self._normalize_web_ai()

    def _normalize_web_ai(self) -> None:
        """自定义网页 AI 站点 + 默认站点；未知默认 id 退回空串（"未指定"）。"""
        self.web_ai_sites = normalize_web_ai_sites(self.web_ai_sites)
        wanted = str(self.web_ai_default_id or "").strip().casefold()
        known = set(WEB_AI_BUILTIN_IDS) | {entry["id"] for entry in self.web_ai_sites}
        self.web_ai_default_id = wanted if wanted in known else ""

    def _migrate_shadow_fallback(self) -> None:
        """旧配置把 `scihub` 记在 enabled_custom_sources 里；迁移成显式开关，别再留两份真相。"""
        if "scihub" in self.enabled_custom_sources:
            self.enable_shadow_library_fallback = True
            self.enabled_custom_sources = [
                name for name in self.enabled_custom_sources if name not in LAST_RESORT_SOURCES]

    def _normalize_ui(self) -> None:
        self.ui_theme = normalize_ui_theme(self.ui_theme)
        self.ui_terminal_dock = normalize_ui_terminal_dock(self.ui_terminal_dock)
        self.campus_chrome_port = normalize_chrome_port(self.campus_chrome_port)
        # A JSON true/"true"/1 all mean the same thing; anything unrecognisable
        # falls back to the default (on) rather than silently disabling alerts.
        self.ui_stage3_notifications = _truthy_bool(self.ui_stage3_notifications, True)
        self.ui_language = normalize_ui_language(self.ui_language)
        self.ui_contrast = normalize_ui_contrast(self.ui_contrast)
        self.ui_font_family = normalize_ui_font_family(self.ui_font_family)
        self.ui_font_size = normalize_ui_font_size(self.ui_font_size)
        self.ui_theme_overrides = normalize_ui_theme_overrides(self.ui_theme_overrides)
        self.ui_sound_enabled = normalize_ui_sound_enabled(self.ui_sound_enabled)
        self.ui_sound_volume = normalize_ui_sound_volume(self.ui_sound_volume)
        self.ui_motion = normalize_ui_motion(self.ui_motion)
        self.ui_page_layouts = normalize_ui_state(
            self.ui_page_layouts, code="E_CONFIG_UI_PAGE_LAYOUTS",
            name="ui_page_layouts")
        self.ui_terminal_sizes = normalize_ui_state(
            self.ui_terminal_sizes, code="E_CONFIG_UI_TERMINAL_SIZES",
            name="ui_terminal_sizes")
        for name in ("codebuddy_cli_path", "codebuddy_config_dir", "campus_lit_dir",
                     "zotero_exe_path", "zotero_data_dir"):
            setattr(self, name, str(getattr(self, name) or "").strip())
        # Re-normalising here is what refuses a secret that was poked straight
        # into ``config.agents`` after construction (see normalize_agent_entry).
        self.agents = normalize_agents(self.agents)
        self.default_agent_id = self._normalize_default_agent()
        self.grobid_base = normalize_grobid_base(self.grobid_base)
        self.grobid_launch_cmd = str(self.grobid_launch_cmd or "").strip()
        self.grobid_auto_start = _truthy_bool(self.grobid_auto_start,
                                              DEFAULT_GROBID_AUTO_START)
        # 显式构造 / 显式保存走严格版：越界的节流值是配置错误，不能悄悄改成合规值
        # 让人以为"我设的 1 秒生效了"。
        self.cnki_delay_min, self.cnki_delay_max = normalize_cnki_delay_pair(
            self.cnki_delay_min, self.cnki_delay_max)
        self._normalize_downloads()

    def _normalize_downloads(self) -> None:
        """下载加速与外部下载器注册表（Wave 39A）。

        与 ``cnki_delay`` 同一条规矩：**显式构造/保存走严格版**——越界的并发数
        是配置错误，不能悄悄改成合规值让人以为"我设的 9 生效了"。读旧
        ``settings.json`` 的那条路径走 :func:`_safe_bounded_int`，坏值退回默认。
        """
        self.download_concurrency = normalize_download_concurrency(self.download_concurrency)
        self.download_segments = normalize_download_segments(self.download_segments)
        self.download_segment_min_mb = normalize_download_segment_min_mb(
            self.download_segment_min_mb)
        self.external_downloader_enabled = _truthy_bool(self.external_downloader_enabled,
                                                        False)
        self.external_downloader_min_mb = normalize_external_downloader_min_mb(
            self.external_downloader_min_mb)
        self.downloaders = normalize_downloaders(self.downloaders)
        self.default_downloader_id = self._normalize_default_downloader()

    def _normalize_default_downloader(self) -> str:
        """默认下载器必须是"存在且可用"的那个，否则退回 ``motrix``。

        与 Agent 同一条理由：一个 disabled 的默认项会让每个"用外部下载器下载"
        的按钮都点出一个必然失败的请求。
        """
        wanted = str(self.default_downloader_id or "").strip().casefold()
        entries = effective_downloaders(self)
        known = {item["id"] for item in entries}
        if wanted not in known:
            return "motrix" if "motrix" in known else (entries[0]["id"] if entries else "motrix")
        for item in entries:
            if item["id"] == wanted and not item.get("enabled", True):
                return "motrix" if "motrix" in known else wanted
        return wanted

    def _normalize_default_agent(self) -> str:
        wanted = str(self.default_agent_id or "").strip().casefold()
        known = {preset["id"] for preset in BUILTIN_AGENT_PRESETS}
        known.update(entry["id"] for entry in self.agents)
        if wanted not in known:
            return "codebuddy"
        # A disabled default would strand every "open the agent" button.
        for entry in self.agents:
            if entry["id"] == wanted and not entry.get("enabled", True):
                return "codebuddy"
        return wanted

    def validate(self) -> "PortableConfig":
        """落盘/使用前再验一次，防住构造后直接改字段的调用方。"""
        self.workflow_mode = normalize_workflow_mode(self.workflow_mode)
        self.proxy_url = normalize_proxy_url(self.proxy_url)
        self.prefetch_concurrency = normalize_prefetch_concurrency(self.prefetch_concurrency)
        self.enabled_custom_sources = normalize_source_names(self.enabled_custom_sources)
        self._migrate_shadow_fallback()
        self.disabled_sources = normalize_source_names(self.disabled_sources)
        self.enable_shadow_library_fallback = bool(self.enable_shadow_library_fallback)
        self._normalize_ui()
        self.agents = normalize_agents(self.agents)
        self.default_agent_id = self._normalize_default_agent()
        self._normalize_downloads()
        self._normalize_web_ai()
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
            "enable_shadow_library_fallback": bool(self.enable_shadow_library_fallback),
            "prefetch_concurrency": self.prefetch_concurrency,
            "ui_theme": self.ui_theme,
            "ui_terminal_dock": self.ui_terminal_dock,
            "codebuddy_cli_path": self.codebuddy_cli_path,
            "codebuddy_config_dir": self.codebuddy_config_dir,
            "campus_lit_dir": self.campus_lit_dir,
            "campus_chrome_port": self.campus_chrome_port,
            "ui_stage3_notifications": bool(self.ui_stage3_notifications),
            "ui_language": self.ui_language,
            "ui_contrast": self.ui_contrast,
            "ui_font_family": self.ui_font_family,
            "ui_font_size": self.ui_font_size,
            "ui_theme_overrides": dict(self.ui_theme_overrides),
            # Wave 42A：布局与终端尺寸跟着 settings.json 走，见 UI_STATE_MAX_* 的注释。
            "ui_page_layouts": dict(self.ui_page_layouts),
            "ui_terminal_sizes": dict(self.ui_terminal_sizes),
            "ui_sound_enabled": bool(self.ui_sound_enabled),
            "ui_sound_volume": self.ui_sound_volume,
            "ui_motion": self.ui_motion,
            "default_agent_id": self.default_agent_id,
            "agents": [dict(entry) for entry in self.agents],
            "grobid_base": self.grobid_base,
            "grobid_launch_cmd": self.grobid_launch_cmd,
            "grobid_auto_start": bool(self.grobid_auto_start),
            "zotero_exe_path": self.zotero_exe_path,
            "zotero_data_dir": self.zotero_data_dir,
            "cnki_delay_min": self.cnki_delay_min,
            "cnki_delay_max": self.cnki_delay_max,
            # V4.3 Wave 39A：下载加速与外部下载器注册表。``rpc_secret_env`` 存的是
            # **变量名**，不是密钥——这是它唯一被允许出现在明文里的原因。
            "download_concurrency": self.download_concurrency,
            "download_segments": self.download_segments,
            "download_segment_min_mb": self.download_segment_min_mb,
            "external_downloader_enabled": bool(self.external_downloader_enabled),
            "default_downloader_id": self.default_downloader_id,
            "external_downloader_min_mb": self.external_downloader_min_mb,
            "downloaders": [dict(entry) for entry in self.downloaders],
            "web_ai_sites": [dict(entry) for entry in self.web_ai_sites],
            "web_ai_default_id": self.web_ai_default_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "PortableConfig":
        if not isinstance(data, dict):
            raise PortableError("E_CONFIG_SHAPE", "settings must be a JSON object")
        cnki_low, cnki_high = _safe_cnki_delays(data)
        return cls(
            # 旧文件里的 100 MiB 原样保留（向后兼容），缺键才用新默认值。
            temp_max_bytes=_safe_temp_max_bytes(data.get("temp_max_bytes")),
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
            enable_shadow_library_fallback=bool(
                data.get("enable_shadow_library_fallback", False)),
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
            ui_contrast=_safe_ui_contrast(data.get("ui_contrast", UI_CONTRAST_DEFAULT)),
            ui_font_family=_safe_ui_font_family(
                data.get("ui_font_family", UI_FONT_FAMILY_DEFAULT)),
            ui_font_size=_safe_ui_font_size(data.get("ui_font_size", UI_FONT_SIZE_DEFAULT)),
            # 手改坏的三色覆盖直接丢弃整份，绝不因为一个错键就打不开界面。
            ui_theme_overrides=_safe_ui_theme_overrides(data.get("ui_theme_overrides")),
            # Wave 42A：旧 settings.json 没有这两个键 → 空字典，零迁移成本；
            # 手改坏的（超限 / 敏感键 / 非对象）也只回退空字典，不阻塞启动。
            ui_page_layouts=_safe_ui_state(
                data.get("ui_page_layouts"), "E_CONFIG_UI_PAGE_LAYOUTS",
                "ui_page_layouts"),
            ui_terminal_sizes=_safe_ui_state(
                data.get("ui_terminal_sizes"), "E_CONFIG_UI_TERMINAL_SIZES",
                "ui_terminal_sizes"),
            # V4.0 Wave 26：三个装饰性偏好。读配置时一律走 safe 版本——手改坏的
            # 音量或动效名不该让程序起不来。
            ui_sound_enabled=_safe_ui_sound_enabled(
                data.get("ui_sound_enabled", UI_SOUND_DEFAULT)),
            ui_sound_volume=_safe_ui_sound_volume(
                data.get("ui_sound_volume", UI_SOUND_VOLUME_DEFAULT)),
            ui_motion=_safe_ui_motion(data.get("ui_motion", UI_MOTION_DEFAULT)),
            default_agent_id=data.get("default_agent_id", "codebuddy"),
            agents=list(data.get("agents") or []),
            # 手改过的 settings.json 里写了个远程地址时回退默认，绝不因此拒绝启动。
            grobid_base=_safe_grobid_base(data.get("grobid_base", DEFAULT_GROBID_BASE)),
            grobid_launch_cmd=data.get("grobid_launch_cmd", DEFAULT_GROBID_LAUNCH_CMD),
            grobid_auto_start=data.get("grobid_auto_start", DEFAULT_GROBID_AUTO_START),
            # Wave 17：旧配置没有这两个键 → 空字符串 → 自动探测，零迁移成本。
            zotero_exe_path=str(data.get("zotero_exe_path") or ""),
            zotero_data_dir=str(data.get("zotero_data_dir") or ""),
            # Wave 37A：旧配置没有这两个键 → 默认 3–6 秒。读配置一律走 safe 版本，
            # 手改坏的节流值不该让整个程序起不来（校验留给显式保存）。
            cnki_delay_min=cnki_low,
            cnki_delay_max=cnki_high,
            # Wave 39A：旧配置缺这七个键 → 全部取默认值，行为与升级前逐字节一致。
            # 读配置一律走 safe 版本（手改坏的并发数不该让整个程序起不来），
            # 严格校验留给显式保存。
            download_concurrency=_safe_bounded_int(
                data.get("download_concurrency"), DOWNLOAD_CONCURRENCY_DEFAULT,
                DOWNLOAD_CONCURRENCY_MIN, DOWNLOAD_CONCURRENCY_MAX),
            download_segments=_safe_bounded_int(
                data.get("download_segments"), DOWNLOAD_SEGMENTS_DEFAULT,
                DOWNLOAD_SEGMENTS_MIN, DOWNLOAD_SEGMENTS_MAX),
            download_segment_min_mb=_safe_bounded_int(
                data.get("download_segment_min_mb"), DOWNLOAD_SEGMENT_MIN_MB_DEFAULT,
                DOWNLOAD_SEGMENT_MIN_MB_MIN, DOWNLOAD_SEGMENT_MIN_MB_MAX),
            external_downloader_enabled=_truthy_bool(
                data.get("external_downloader_enabled"), False),
            default_downloader_id=str(data.get("default_downloader_id") or "motrix"),
            external_downloader_min_mb=_safe_bounded_int(
                data.get("external_downloader_min_mb"), EXTERNAL_DOWNLOADER_MIN_MB_DEFAULT,
                EXTERNAL_DOWNLOADER_MIN_MB_MIN, EXTERNAL_DOWNLOADER_MIN_MB_MAX),
            downloaders=_safe_downloaders(data.get("downloaders")),
            web_ai_sites=_safe_web_ai_sites(data.get("web_ai_sites")),
            web_ai_default_id=str(data.get("web_ai_default_id") or "").strip().casefold(),
        )


def _ui_state_depth(value, depth: int = 0) -> int:
    """最深的嵌套层数；一旦超过上限就立刻返回，避免被超深结构拖成栈溢出。"""
    if depth > UI_STATE_MAX_DEPTH:
        return depth
    if isinstance(value, dict):
        found = [_ui_state_depth(item, depth + 1) for item in value.values()]
        return max(found) if found else depth
    if isinstance(value, list):
        found = [_ui_state_depth(item, depth + 1) for item in value]
        return max(found) if found else depth
    return depth


def normalize_ui_state(value, *, code: str, name: str) -> dict:
    """界面状态（页面布局 / 终端尺寸）的严格净化器。

    它挡的不是"攻击"，是"某天一个前端 bug 往 settings.json 里写了 5 MB 布局状态，
    之后每次启动都卡在解析 JSON 上"。四条上限：顶级键数、序列化体积、嵌套深度、
    以及任何看起来像密钥的键名——界面状态里没有任何理由出现 token/secret。
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise PortableError(code, "%s must be a JSON object" % name)
    if len(value) > UI_STATE_MAX_KEYS:
        raise PortableError(code, "%s has more than %d keys" % (name, UI_STATE_MAX_KEYS))
    for key in value:
        if not isinstance(key, str):
            raise PortableError(code, "%s keys must be strings" % name)
        if SENSITIVE_KEY.search(key):
            raise PortableError("E_SECRET_FIELD",
                                "%s.%s looks like a credential" % (name, key))
    if _ui_state_depth(value) > UI_STATE_MAX_DEPTH:
        raise PortableError(code, "%s is nested deeper than %d"
                            % (name, UI_STATE_MAX_DEPTH))
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise PortableError(code, "%s is not JSON-serialisable (%s)"
                            % (name, type(exc).__name__)) from None
    if len(encoded.encode("utf-8")) > UI_STATE_MAX_BYTES:
        raise PortableError(code, "%s exceeds %d bytes" % (name, UI_STATE_MAX_BYTES))
    # 重新解析一遍：既做一次深拷贝，也顺手把 tuple 之类折成真正的 JSON 形态，
    # 保证落盘与内存里的值完全一致。
    return json.loads(encoded)


def _safe_ui_state(value, code: str, name: str) -> dict:
    """读配置专用：坏值一律回退空字典，绝不让手改坏的 settings.json 卡住启动。"""
    try:
        return normalize_ui_state(value, code=code, name=name)
    except PortableError:
        return {}


def _safe_ui_language(value) -> str:
    """读配置专用：非法值一律回退 ``auto``，把校验留给显式保存。"""
    try:
        return normalize_ui_language(value)
    except PortableError:
        return UI_LANGUAGE_DEFAULT


def _safe_grobid_base(value) -> str:
    """读配置专用：远程/畸形地址回退默认回环，把校验留给显式保存。"""
    try:
        return normalize_grobid_base(value)
    except PortableError:
        return DEFAULT_GROBID_BASE


def _safe_ui_contrast(value) -> str:
    try:
        return normalize_ui_contrast(value)
    except PortableError:
        return UI_CONTRAST_DEFAULT


def _safe_ui_font_family(value) -> str:
    try:
        return normalize_ui_font_family(value)
    except PortableError:
        return UI_FONT_FAMILY_DEFAULT


def _safe_ui_font_size(value) -> int:
    try:
        return normalize_ui_font_size(value)
    except PortableError:
        return UI_FONT_SIZE_DEFAULT


def _safe_ui_theme_overrides(value) -> dict:
    try:
        return normalize_ui_theme_overrides(value)
    except PortableError:
        return {}


def _safe_ui_sound_enabled(value) -> bool:
    try:
        return normalize_ui_sound_enabled(value)
    except PortableError:  # pragma: no cover - _truthy_bool 本身不会抛
        return UI_SOUND_DEFAULT


def _safe_ui_sound_volume(value) -> float:
    try:
        return normalize_ui_sound_volume(value)
    except PortableError:
        return UI_SOUND_VOLUME_DEFAULT


def _safe_ui_motion(value) -> str:
    try:
        return normalize_ui_motion(value)
    except PortableError:
        return UI_MOTION_DEFAULT


def _safe_cnki_delays(data: dict) -> tuple:
    """读配置专用：坏值回退默认，``max < min`` 就地交换而不是拒绝启动。

    交换而不是"整对丢弃"是有意的：用户把 2 秒 / 8 秒写反了，交换后仍是他的意图
    （一个 2–8 秒的区间）；整对丢弃会把他明确设过的节奏悄悄改回 3–6 秒。
    """
    low = _safe_cnki_delay(data.get("cnki_delay_min"), DEFAULT_CNKI_DELAY_MIN)
    high = _safe_cnki_delay(data.get("cnki_delay_max"), DEFAULT_CNKI_DELAY_MAX)
    return (low, high) if high >= low else (high, low)


def _safe_cnki_delay(value, fallback: float) -> float:
    try:
        return normalize_cnki_delay(value)
    except PortableError:
        return fallback


def _safe_bounded_int(value, fallback: int, low: int, high: int) -> int:
    """读配置专用：坏值/越界退回默认，**不报错**（旧文件必须能打开）。"""
    try:
        return _normalize_bounded_int(value, "E_CONFIG_SAFE", "value", low, high)
    except PortableError:
        return fallback


def _safe_downloaders(value) -> list:
    """读配置专用：坏条目逐条丢弃，一条手改坏的自定义下载器不该让整份配置失效。"""
    if not value:
        return []
    if not isinstance(value, (list, tuple)):
        return []
    kept: list = []
    for raw in value:
        try:
            kept.append(normalize_downloader_entry(raw))
        except PortableError:
            continue
    return kept


def find_sensitive(data, path="") -> list:
    """Return dotted paths of any sensitive-looking key that carries a value.

    以 ``_env`` 结尾的键是**例外**：它装的是环境变量名，不是密钥本身。
    ``rpc_secret_env="MOTRIX_RPC_SECRET"`` 必须能落盘，否则"零明文密钥"这条
    规矩会把唯一合法的密钥传递方式也一起禁掉。
    """
    hits = []
    if isinstance(data, dict):
        for key, value in data.items():
            here = "%s.%s" % (path, key) if path else str(key)
            env_name = isinstance(key, str) and key.casefold().endswith("_env")
            if (isinstance(key, str) and SENSITIVE_KEY.search(key) and not env_name
                    and value not in (None, "", [], {})):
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
