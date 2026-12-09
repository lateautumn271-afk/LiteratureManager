"""Declarative theme plugin engine (V3.0-M1).

A theme is a directory under ``<portable_root>/themes/<theme-id>/`` containing

* ``theme.json`` — schema ``lm.theme.v1``; metadata plus a flat token map;
* ``theme.css`` — optional extra rules, scanned for injection vectors.

The tokens are CSS custom properties. Their names must start with ``--lm-`` and
their values are held to a tiny grammar: colours, gradients, shadows and font
stacks. Anything that can fetch or execute (``url(http…)``, ``expression(``,
``javascript:``, a stray ``;`` that would break out of the declaration) is
rejected outright rather than sanitised — a theme pack is data, not code.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from litman.portable import (
    PortableConfig,
    PortableError,
    init_portable_root,
    load_config,
    save_config,
)

SCHEMA = "lm.theme.v1"
THEME_DIRNAME = "themes"
DEFAULT_TEMPLATE_ID = "custom-win11-sample"

BASES = ("light", "dark")
BACKDROPS = ("mica", "acrylic", "solid")

_TOKEN_KEY = re.compile(r"^--lm-[a-z0-9-]{1,48}$")
# Anything able to reach the network, run script, or escape the declaration.
_TOKEN_FORBIDDEN = ("url(http", "url(https", "url(//", "expression(", "javascript:",
                    ";", "<", ">", "\\")
# 规则级禁词：只在剥离合法注释之后检查——主题作者有权利在注释里解释"不要写
# url(http://…)"，我们不该因此拒绝一个毫无问题的包。
_CSS_FORBIDDEN = ("@import", "url(http://", "url(https://", "url(//", "javascript:",
                  "expression(")
# HTML 逃逸向量：必须在**原文**上查，注释也不例外。`/* </style><script> */`
# 一旦被浏览器当成注释剥离，标签就活过来了。
_CSS_HTML_FORBIDDEN = ("<script", "</style")
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_THEME_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

MAX_JSON_BYTES = 128 * 1024
MAX_CSS_BYTES = 256 * 1024

_LIGHT_TOKENS = {
    "--lm-bg": "#f3f3f3",
    "--lm-bg-layer": "rgba(255, 255, 255, 0.72)",
    "--lm-bg-card": "rgba(255, 255, 255, 0.86)",
    "--lm-bg-subtle": "#e9e9e9",
    "--lm-fg": "#1b1b1b",
    "--lm-fg-muted": "#5c5c5c",
    "--lm-accent": "#0067c0",
    "--lm-accent-fg": "#ffffff",
    "--lm-border": "rgba(0, 0, 0, 0.09)",
    "--lm-shadow": "0 2px 8px rgba(0, 0, 0, 0.10)",
    "--lm-terminal-bg": "#f9f9f9",
    "--lm-terminal-fg": "#1b1b1b",
    "--lm-terminal-cursor": "#0067c0",
}

_DARK_TOKENS = {
    "--lm-bg": "#202020",
    "--lm-bg-layer": "rgba(32, 32, 32, 0.72)",
    "--lm-bg-card": "rgba(45, 45, 45, 0.86)",
    "--lm-bg-subtle": "#2c2c2c",
    "--lm-fg": "#ffffff",
    "--lm-fg-muted": "#b3b3b3",
    "--lm-accent": "#4cc2ff",
    "--lm-accent-fg": "#00243d",
    "--lm-border": "rgba(255, 255, 255, 0.10)",
    "--lm-shadow": "0 2px 10px rgba(0, 0, 0, 0.48)",
    "--lm-terminal-bg": "#141414",
    "--lm-terminal-fg": "#e6e6e6",
    "--lm-terminal-cursor": "#4cc2ff",
}

BUILTIN_THEMES: tuple[dict, ...] = (
    {
        "id": "win11-system",
        "name": "Win11 跟随系统",
        "version": "1.0.0",
        "author": "LiteratureManager",
        "base": "light",
        "backdrop": "mica",
        "system_auto": True,
        "tokens": dict(_LIGHT_TOKENS),
        "tokens_dark": dict(_DARK_TOKENS),
    },
    {
        "id": "win11-light",
        "name": "Win11 浅色",
        "version": "1.0.0",
        "author": "LiteratureManager",
        "base": "light",
        "backdrop": "mica",
        "system_auto": False,
        "tokens": dict(_LIGHT_TOKENS),
    },
    {
        "id": "win11-dark",
        "name": "Win11 深色",
        "version": "1.0.0",
        "author": "LiteratureManager",
        "base": "dark",
        "backdrop": "mica",
        "system_auto": False,
        "tokens": dict(_DARK_TOKENS),
    },
    # ---------------------------------------------------------- Wave 10 ----
    # 社区配色内置化：值与键集与 win11-* 完全一致（bg / bg-layer / bg-card /
    # bg-subtle / fg / fg-muted / accent / accent-fg / border / shadow /
    # terminal-bg / terminal-fg / terminal-cursor）。全部是本地 hex/rgba，
    # 不含任何 url() 或外部引用——主题包是数据，不是代码。
    {
        "id": "dracula",
        "name": "Dracula 德古拉",
        "version": "1.0.0",
        "author": "LiteratureManager",
        "base": "dark",
        "backdrop": "mica",
        "system_auto": False,
        "tokens": {
            "--lm-bg": "#282a36",
            "--lm-bg-layer": "rgba(40, 42, 54, 0.74)",
            "--lm-bg-card": "rgba(52, 54, 70, 0.88)",
            "--lm-bg-subtle": "#343746",
            "--lm-fg": "#f8f8f2",
            "--lm-fg-muted": "#b8bbca",
            "--lm-accent": "#bd93f9",
            "--lm-accent-fg": "#1f1b2e",
            "--lm-border": "rgba(248, 248, 242, 0.12)",
            "--lm-shadow": "0 2px 12px rgba(0, 0, 0, 0.50)",
            "--lm-terminal-bg": "#21222c",
            "--lm-terminal-fg": "#f8f8f2",
            "--lm-terminal-cursor": "#50fa7b",
        },
    },
    {
        "id": "nord",
        "name": "Nord 北境",
        "version": "1.0.0",
        "author": "LiteratureManager",
        "base": "dark",
        "backdrop": "mica",
        "system_auto": False,
        "tokens": {
            "--lm-bg": "#2e3440",
            "--lm-bg-layer": "rgba(46, 52, 64, 0.74)",
            "--lm-bg-card": "rgba(59, 66, 82, 0.88)",
            "--lm-bg-subtle": "#3b4252",
            "--lm-fg": "#eceff4",
            "--lm-fg-muted": "#b3bccb",
            "--lm-accent": "#88c0d0",
            "--lm-accent-fg": "#1b2430",
            "--lm-border": "rgba(236, 239, 244, 0.12)",
            "--lm-shadow": "0 2px 12px rgba(0, 0, 0, 0.46)",
            "--lm-terminal-bg": "#272c36",
            "--lm-terminal-fg": "#e5e9f0",
            "--lm-terminal-cursor": "#88c0d0",
        },
    },
    {
        "id": "tokyo-night",
        "name": "Tokyo Night 东京夜",
        "version": "1.0.0",
        "author": "LiteratureManager",
        "base": "dark",
        "backdrop": "mica",
        "system_auto": False,
        "tokens": {
            "--lm-bg": "#1a1b26",
            "--lm-bg-layer": "rgba(26, 27, 38, 0.74)",
            "--lm-bg-card": "rgba(36, 40, 59, 0.88)",
            "--lm-bg-subtle": "#24283b",
            "--lm-fg": "#c0caf5",
            "--lm-fg-muted": "#9aa3c7",
            "--lm-accent": "#7aa2f7",
            "--lm-accent-fg": "#14151f",
            "--lm-border": "rgba(192, 202, 245, 0.13)",
            "--lm-shadow": "0 2px 12px rgba(0, 0, 0, 0.52)",
            "--lm-terminal-bg": "#16161e",
            "--lm-terminal-fg": "#c0caf5",
            "--lm-terminal-cursor": "#7dcfff",
        },
    },
    {
        "id": "catppuccin-mocha",
        "name": "Catppuccin 摩卡",
        "version": "1.0.0",
        "author": "LiteratureManager",
        "base": "dark",
        "backdrop": "mica",
        "system_auto": False,
        "tokens": {
            "--lm-bg": "#1e1e2e",
            "--lm-bg-layer": "rgba(30, 30, 46, 0.74)",
            "--lm-bg-card": "rgba(49, 50, 68, 0.88)",
            "--lm-bg-subtle": "#313244",
            "--lm-fg": "#cdd6f4",
            "--lm-fg-muted": "#a6adc8",
            "--lm-accent": "#cba6f7",
            "--lm-accent-fg": "#181825",
            "--lm-border": "rgba(205, 214, 244, 0.13)",
            "--lm-shadow": "0 2px 12px rgba(0, 0, 0, 0.52)",
            "--lm-terminal-bg": "#181825",
            "--lm-terminal-fg": "#cdd6f4",
            "--lm-terminal-cursor": "#89dceb",
        },
    },
    {
        "id": "one-dark",
        "name": "One Dark 暗色",
        "version": "1.0.0",
        "author": "LiteratureManager",
        "base": "dark",
        "backdrop": "mica",
        "system_auto": False,
        "tokens": {
            "--lm-bg": "#21252b",
            "--lm-bg-layer": "rgba(33, 37, 43, 0.74)",
            "--lm-bg-card": "rgba(44, 49, 58, 0.88)",
            "--lm-bg-subtle": "#2c313a",
            "--lm-fg": "#d7dae0",
            "--lm-fg-muted": "#9aa0aa",
            "--lm-accent": "#61afef",
            "--lm-accent-fg": "#13181f",
            "--lm-border": "rgba(215, 218, 224, 0.12)",
            "--lm-shadow": "0 2px 12px rgba(0, 0, 0, 0.50)",
            "--lm-terminal-bg": "#1b1f24",
            "--lm-terminal-fg": "#d7dae0",
            "--lm-terminal-cursor": "#98c379",
        },
    },
    {
        "id": "github-light",
        "name": "GitHub 浅色",
        "version": "1.0.0",
        "author": "LiteratureManager",
        "base": "light",
        "backdrop": "solid",
        "system_auto": False,
        "tokens": {
            "--lm-bg": "#ffffff",
            "--lm-bg-layer": "rgba(255, 255, 255, 0.78)",
            "--lm-bg-card": "rgba(246, 248, 250, 0.94)",
            "--lm-bg-subtle": "#f0f3f6",
            "--lm-fg": "#1f2328",
            "--lm-fg-muted": "#59636e",
            "--lm-accent": "#0969da",
            "--lm-accent-fg": "#ffffff",
            "--lm-border": "rgba(31, 35, 40, 0.12)",
            "--lm-shadow": "0 2px 8px rgba(31, 35, 40, 0.10)",
            "--lm-terminal-bg": "#f6f8fa",
            "--lm-terminal-fg": "#1f2328",
            "--lm-terminal-cursor": "#0969da",
        },
    },
    {
        "id": "solarized-light",
        "name": "Solarized 浅色",
        "version": "1.0.0",
        "author": "LiteratureManager",
        "base": "light",
        "backdrop": "solid",
        "system_auto": False,
        "tokens": {
            "--lm-bg": "#fdf6e3",
            "--lm-bg-layer": "rgba(253, 246, 227, 0.78)",
            "--lm-bg-card": "rgba(238, 232, 213, 0.92)",
            "--lm-bg-subtle": "#eee8d5",
            "--lm-fg": "#073642",
            "--lm-fg-muted": "#586e75",
            "--lm-accent": "#268bd2",
            "--lm-accent-fg": "#ffffff",
            "--lm-border": "rgba(7, 54, 66, 0.14)",
            "--lm-shadow": "0 2px 8px rgba(7, 54, 66, 0.12)",
            "--lm-terminal-bg": "#002b36",
            "--lm-terminal-fg": "#eee8d5",
            "--lm-terminal-cursor": "#2aa198",
        },
    },
)

BUILTIN_IDS = tuple(theme["id"] for theme in BUILTIN_THEMES)


# --------------------------------------------------------------------------- #
# 首帧主题（Wave 11）：服务端算好 :root 变量，浏览器画第一帧时就已经是正确配色。
#
# 与 ui/src/theme.ts 是**同一套算法**的两次实现：前端在 applyTheme 时写内联样式，
# 服务端在返回 index.html 时把同样的值写进 <style id="lm-boot-theme">。两边的
# 派生规则必须逐字一致，否则用户会先看到 A 配色再跳到 B——这正是"闪烁"。
# 纯 CSS/HTML 属性，不增加任何内联 <script>，CSP 的 script-src 'self' 保持严格。
# --------------------------------------------------------------------------- #

FONT_STACKS = {
    "system": '"Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", '
              '"PingFang SC", system-ui, -apple-system, sans-serif',
    "segoe": '"Segoe UI", "Segoe UI Variable Text", "Microsoft YaHei UI", '
             'system-ui, sans-serif',
    "yahei": '"Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", '
             '"Segoe UI", system-ui, sans-serif',
    "inter": '"Inter", "Segoe UI Variable Text", "Segoe UI", '
             '"Microsoft YaHei UI", system-ui, sans-serif',
    "mono": '"Cascadia Mono", Consolas, "Sarasa Mono SC", ui-monospace, monospace',
}

FONT_SIZE_MIN = 12
FONT_SIZE_MAX = 16

#: WCAG AA 正文线。低于它的前景/背景组合一律重派生，不问用户是否愿意。
#: 与 ``ui/src/theme.ts::MIN_READABLE_CONTRAST`` 同值。
MIN_READABLE_CONTRAST = 4.5

_HEX6 = re.compile(r"^#?([0-9a-fA-F]{6})$")
_HEX3 = re.compile(r"^#?([0-9a-fA-F]{3})$")
#: 一个值要么整段是安全字符，要么整条不写进 CSS。分号/花括号/尖括号是逃逸
#: 向量，``url(`` 是外链向量——主题包我们已经在 validate 时拒过一次，这里是
#: 第二道闸（render_boot_style 也可能被测试或未来的调用方直接喂 dict）。
_UNSAFE_CSS = (";", "{", "}", "<", ">", "\\", "url(", "expression(", "javascript:",
               "@import", "</style")


def system_prefers_dark() -> bool:
    """Windows ``AppsUseLightTheme``; ``True`` when the answer is unknown.

    Same rule as ``gui/launcher._system_prefers_dark``: a wrong guess in the dark
    direction is invisible, a wrong guess in the light direction is a white flash.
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


def parse_hex(value) -> tuple | None:
    text = str(value or "").strip()
    six = _HEX6.match(text)
    if six:
        body = six.group(1)
        return (int(body[0:2], 16), int(body[2:4], 16), int(body[4:6], 16))
    three = _HEX3.match(text)
    if three:
        body = three.group(1)
        return (int(body[0] * 2, 16), int(body[1] * 2, 16), int(body[2] * 2, 16))
    return None


def _clamp(value: float) -> int:
    return max(0, min(255, int(round(value))))


def to_hex(rgb) -> str:
    return "#%02x%02x%02x" % (_clamp(rgb[0]), _clamp(rgb[1]), _clamp(rgb[2]))


def _mix(a, b, weight: float):
    t = max(0.0, min(1.0, weight))
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t)


_WHITE = (255, 255, 255)
_BLACK = (0, 0, 0)
_INK = (11, 13, 16)


def relative_luminance(rgb) -> float:
    """WCAG 2.1 relative luminance — the same numbers the frontend uses."""
    def channel(value: float) -> float:
        v = _clamp(value) / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2])


def contrast_ratio(a, b) -> float:
    la, lb = relative_luminance(a), relative_luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def is_dark(rgb) -> bool:
    return relative_luminance(rgb) < 0.35


def _rgba(rgb, alpha: float) -> str:
    return "rgba(%d, %d, %d, %s)" % (_clamp(rgb[0]), _clamp(rgb[1]), _clamp(rgb[2]),
                                     ("%g" % alpha))


def _readable_on(rgb) -> str:
    return "#ffffff" if contrast_ratio(rgb, _WHITE) >= contrast_ratio(rgb, _INK) else "#0b0d10"


def resolve_effective_theme(theme: dict, config: PortableConfig, *,
                            prefers_dark: bool | None = None) -> dict:
    """The token map actually in force, plus the resolved base/contrast/bg.

    Mirrors ``ui/src/theme.ts`` (``resolveTokens`` → ``deriveTokens`` →
    ``resolveBase``) so the server-rendered first frame and the React app that
    replaces it can never disagree about a single colour.
    """
    prefers_dark = system_prefers_dark() if prefers_dark is None else bool(prefers_dark)
    theme = theme or {}
    base = str(theme.get("base") or "light").strip().casefold()
    if base not in BASES:
        base = "light"

    # V4.0.1（Wave 28）：只有 ``system_auto`` 的主题才允许跟着系统走。
    #
    # 与 ``ui/src/theme.ts::followsSystem`` 是同一行规则的两处实现——服务端首帧与
    # React 应用必须逐字一致，否则用户先看到 A 配色再跳到 B（那正是"闪烁"）。
    # 旧实现一看到 ``prefers_dark`` 就翻面，于是深色 Windows 上显式选「Win11 浅色」
    # （``system_auto: False``）仍然是深色。
    system_auto = bool(theme.get("system_auto"))
    follows = system_auto and prefers_dark

    tokens = {key: value for key, value in (theme.get("tokens") or {}).items()
              if isinstance(key, str) and isinstance(value, str)}
    tokens_dark = theme.get("tokens_dark")
    if isinstance(tokens_dark, dict) and (base == "dark" or follows):
        tokens.update({key: value for key, value in tokens_dark.items()
                       if isinstance(key, str) and isinstance(value, str)})

    # resolveBase: a dark base stays dark; a light base follows the OS **only** when
    # the theme opted in.
    resolved = "dark" if base == "dark" or follows else "light"

    overrides = getattr(config, "ui_theme_overrides", None) or {}
    bg = parse_hex(overrides.get("--lm-bg")) if isinstance(overrides, dict) else None
    if bg:
        dark = is_dark(bg)
        resolved = "dark" if dark else "light"
        tokens["--lm-bg"] = to_hex(bg)
        if dark:
            tokens["--lm-bg-layer"] = _rgba(bg, 0.74)
            tokens["--lm-bg-card"] = _rgba(_mix(bg, _WHITE, 0.1), 0.9)
            tokens["--lm-bg-subtle"] = to_hex(_mix(bg, _WHITE, 0.07))
            tokens["--lm-terminal-bg"] = to_hex(_mix(bg, _BLACK, 0.18))
        else:
            tokens["--lm-bg-layer"] = _rgba(bg, 0.8)
            tokens["--lm-bg-card"] = _rgba(_mix(bg, _WHITE, 0.88), 0.94)
            tokens["--lm-bg-subtle"] = to_hex(_mix(bg, _BLACK, 0.05))
            tokens["--lm-terminal-bg"] = to_hex(_mix(bg, _WHITE, 0.45))

    fg = parse_hex(overrides.get("--lm-fg")) if isinstance(overrides, dict) else None
    if fg:
        on_dark = is_dark(bg) if bg else resolved == "dark"
        tokens["--lm-fg"] = to_hex(fg)
        tokens["--lm-fg-muted"] = to_hex(_mix(fg, bg if bg else (_BLACK if on_dark else _WHITE),
                                             0.36))
        tokens["--lm-terminal-fg"] = to_hex(fg)
        tokens["--lm-border"] = _rgba(fg, 0.14 if on_dark else 0.16)

    accent = parse_hex(overrides.get("--lm-accent")) if isinstance(overrides, dict) else None
    if accent:
        tokens["--lm-accent"] = to_hex(accent)
        tokens["--lm-accent-fg"] = _readable_on(accent)
        tokens["--lm-terminal-cursor"] = to_hex(accent)

    # V4.0.1（Wave 28）对比度兜底：只改了背景、没改前景时，前景必须跟着重算。
    # 与 ``ui/src/theme.ts::deriveTokens`` 是同一行规则——服务端首帧与 React 应用
    # 必须一致，否则用户会先看到白底白字再跳到修好的配色。用户显式给了 ``--lm-fg``
    # 就不动：那是本人的决定。
    if bg and not fg:
        current_fg = parse_hex(tokens.get("--lm-fg"))
        if current_fg is not None and contrast_ratio(current_fg, bg) < MIN_READABLE_CONTRAST:
            fixed = parse_hex(_readable_on(bg))
            if fixed is not None:
                on_dark = is_dark(bg)
                tokens["--lm-fg"] = to_hex(fixed)
                tokens["--lm-fg-muted"] = to_hex(_mix(fixed, bg, 0.36))
                tokens["--lm-terminal-fg"] = to_hex(fixed)
                tokens["--lm-border"] = _rgba(fixed, 0.14 if on_dark else 0.16)

    family = getattr(config, "ui_font_family", "system") or "system"
    tokens["--lm-font"] = FONT_STACKS.get(family, FONT_STACKS["system"])
    try:
        size = int(getattr(config, "ui_font_size", 14))
    except (TypeError, ValueError):
        size = 14
    tokens["--lm-font-size"] = "%dpx" % max(FONT_SIZE_MIN, min(FONT_SIZE_MAX, size))

    parsed_bg = parse_hex(tokens.get("--lm-bg"))
    if parsed_bg is None:
        tokens["--lm-bg"] = "#202020" if resolved == "dark" else "#f3f3f3"
        parsed_bg = parse_hex(tokens["--lm-bg"])

    return {
        "id": str(theme.get("id") or ""),
        "base": resolved,
        "contrast": "high" if getattr(config, "ui_contrast", "default") == "high" else "default",
        "backdrop": str(theme.get("backdrop") or "mica"),
        "font_family": family,
        "font_size": size,
        "bg_hex": to_hex(parsed_bg),
        "tokens": tokens,
    }


def _safe_declaration(name: str, value: str) -> str | None:
    if not _TOKEN_KEY.match(name):
        return None
    text = str(value or "").strip()
    if not text or len(text) > 400:
        return None
    lowered = text.casefold()
    for needle in _UNSAFE_CSS:
        if needle in lowered:
            return None
    return "%s: %s;" % (name, text)


def render_boot_style(theme: dict, config: PortableConfig, *,
                      prefers_dark: bool | None = None) -> tuple:
    """``(css_text, resolved_base, contrast, bg_hex)`` for the SSR ``<style>``.

    The CSS is a plain ``:root`` block plus one ``html`` rule that paints the
    real background: the Vite template's hardcoded ``html { background: #f3f3f3 }``
    sits earlier in ``<head>``, so this later sheet wins with no ``!important``
    and no script. Only whitelisted, injection-checked declarations are emitted;
    a token that fails the check is dropped, never escaped-and-hoped-for.
    """
    resolved = resolve_effective_theme(theme, config, prefers_dark=prefers_dark)
    lines = []
    for name, value in resolved["tokens"].items():
        declaration = _safe_declaration(name, value)
        if declaration:
            lines.append("  " + declaration)
    css = ":root {\n%s\n}\n" % "\n".join(sorted(lines))
    css += ("html {\n  background: %s;\n  color-scheme: %s;\n}\n"
            % (resolved["bg_hex"], resolved["base"]))
    extra = theme.get("css") if isinstance(theme, dict) else ""
    if extra:
        # Already through validate_theme_css at load time; re-checked here so a
        # hand-built dict cannot smuggle a </style> into the document head.
        css += validate_theme_css(str(extra))
    return css, resolved["base"], resolved["contrast"], resolved["bg_hex"]


class ThemeError(RuntimeError):
    """Invalid theme pack or theme operation; ``code`` is stable."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


def _check_token_map(tokens: Any, field: str) -> dict:
    if not isinstance(tokens, dict) or not tokens:
        raise ThemeError("E_THEME_TOKENS", "%s must be a non-empty object" % field)
    clean: dict = {}
    for key, value in tokens.items():
        if not isinstance(key, str) or not _TOKEN_KEY.match(key):
            raise ThemeError("E_THEME_TOKEN_NAME",
                             "%s key %r must match --lm-<name>" % (field, key))
        if not isinstance(value, str):
            raise ThemeError("E_THEME_TOKEN_VALUE", "%s.%s must be a string" % (field, key))
        text = value.strip()
        if not text or len(text) > 400:
            raise ThemeError("E_THEME_TOKEN_VALUE",
                             "%s.%s must be 1..400 characters" % (field, key))
        lowered = text.casefold().replace(" ", "")
        for needle in _TOKEN_FORBIDDEN:
            if needle in lowered:
                raise ThemeError("E_THEME_TOKEN_INJECTION",
                                 "%s.%s contains %r" % (field, key, needle))
        clean[key] = text
    return clean


def validate_theme_payload(payload: Any, *, expected_id: str | None = None) -> dict:
    if not isinstance(payload, dict):
        raise ThemeError("E_THEME_SCHEMA", "theme.json must be a JSON object")
    if payload.get("schema") != SCHEMA:
        raise ThemeError("E_THEME_SCHEMA", "schema must be %r" % SCHEMA)

    theme_id = str(payload.get("id") or "").strip()
    if not _THEME_ID.match(theme_id):
        raise ThemeError("E_THEME_ID", "id must match %s" % _THEME_ID.pattern)
    if expected_id is not None and theme_id != expected_id:
        raise ThemeError("E_THEME_ID_MISMATCH",
                         "id %r does not match directory %r" % (theme_id, expected_id))

    for field in ("name", "version", "author"):
        value = str(payload.get(field) or "").strip()
        if not value or len(value) > 120:
            raise ThemeError("E_THEME_META", "%s must be 1..120 characters" % field)

    base = str(payload.get("base") or "").strip().casefold()
    if base not in BASES:
        raise ThemeError("E_THEME_BASE", "base must be one of %s" % (BASES,))

    backdrop = str(payload.get("backdrop") or "").strip().casefold()
    if backdrop not in BACKDROPS:
        raise ThemeError("E_THEME_BACKDROP", "backdrop must be one of %s" % (BACKDROPS,))

    theme = {
        "id": theme_id,
        "name": str(payload.get("name")).strip(),
        "version": str(payload.get("version")).strip(),
        "author": str(payload.get("author")).strip(),
        "base": base,
        "backdrop": backdrop,
        "system_auto": bool(payload.get("system_auto", False)),
        "tokens": _check_token_map(payload.get("tokens"), "tokens"),
    }
    if payload.get("tokens_dark") is not None:
        theme["tokens_dark"] = _check_token_map(payload["tokens_dark"], "tokens_dark")
    if theme["base"] == "dark" and "tokens_dark" in theme:
        raise ThemeError("E_THEME_TOKENS", "tokens_dark is only meaningful for light bases")
    return theme


def validate_theme_css(text: str) -> str:
    lowered = text.casefold()
    for needle in _CSS_HTML_FORBIDDEN:
        if needle in lowered:
            raise ThemeError("E_THEME_CSS_INJECTION", "theme.css contains %r" % needle)
    # 未闭合的 ``/*`` 不会被替换，剩余文本仍按规则检查——宁可误报也不放过。
    stripped = _CSS_COMMENT.sub("", text).casefold()
    for needle in _CSS_FORBIDDEN:
        if needle in stripped:
            raise ThemeError("E_THEME_CSS_INJECTION", "theme.css contains %r" % needle)
    return text


def _read_limited(path: Path, limit: int) -> str:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ThemeError("E_THEME_IO", "cannot stat %s" % path.name) from exc
    if size > limit:
        raise ThemeError("E_THEME_TOO_LARGE", "%s exceeds %d bytes" % (path.name, limit))
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ThemeError("E_THEME_IO", "%s is not readable UTF-8" % path.name) from exc


def load_theme_dir(directory: Path) -> dict:
    """Parse one pack directory. Raises :class:`ThemeError` on any violation."""
    if not directory.is_dir():
        raise ThemeError("E_THEME_MISSING", "%s is not a directory" % directory.name)
    manifest = directory / "theme.json"
    if not manifest.is_file():
        raise ThemeError("E_THEME_MISSING", "%s has no theme.json" % directory.name)
    try:
        payload = json.loads(_read_limited(manifest, MAX_JSON_BYTES))
    except ValueError as exc:
        raise ThemeError("E_THEME_JSON", "%s/theme.json is not valid JSON" % directory.name) from exc

    theme = validate_theme_payload(payload, expected_id=directory.name)
    theme["builtin"] = False
    theme["path"] = str(directory)
    css_path = directory / "theme.css"
    theme["css"] = (validate_theme_css(_read_limited(css_path, MAX_CSS_BYTES))
                    if css_path.is_file() else "")
    return theme


def themes_root(portable_root: Path | str) -> Path:
    return Path(portable_root).expanduser().resolve() / THEME_DIRNAME


def _builtin_theme(theme: dict) -> dict:
    clone = {key: value for key, value in theme.items()}
    clone["tokens"] = dict(theme["tokens"])
    if "tokens_dark" in theme:
        clone["tokens_dark"] = dict(theme["tokens_dark"])
    clone["builtin"] = True
    clone["path"] = ""
    clone["css"] = ""
    return clone


def scan_themes(portable_root: Path | str) -> list:
    """Built-ins first, then every external pack (invalid ones carry ``error``)."""
    found = [_builtin_theme(theme) for theme in BUILTIN_THEMES]
    root = themes_root(portable_root)
    if not root.is_dir():
        return found
    try:
        entries = sorted((item for item in root.iterdir() if item.is_dir()),
                         key=lambda item: item.name.casefold())
    except OSError:
        return found

    for entry in entries:
        if entry.name in BUILTIN_IDS:
            continue
        try:
            found.append(load_theme_dir(entry))
        except ThemeError as exc:
            found.append({
                "id": entry.name, "name": entry.name, "version": "", "author": "",
                "base": "light", "backdrop": "solid", "builtin": False,
                "path": str(entry), "tokens": {}, "css": "",
                "error": {"code": exc.code, "detail": exc.detail},
            })
    return found


class ThemeRegistry:
    """Themes on disk + the persisted selection in ``config/settings.json``."""

    def __init__(self, portable_root: Path | str) -> None:
        self.portable_root = Path(portable_root).expanduser().resolve()
        self._themes: list = []
        self.reload()

    # -- read --------------------------------------------------------------

    def reload(self) -> list:
        self._themes = scan_themes(self.portable_root)
        return self.summaries()

    def summaries(self) -> list:
        return [{key: theme.get(key) for key in
                 ("id", "name", "version", "author", "base", "backdrop",
                  "builtin", "system_auto", "error")}
                for theme in self._themes]

    def get(self, theme_id: str) -> dict | None:
        for theme in self._themes:
            if theme["id"] == theme_id:
                return theme
        return None

    def configured(self) -> str:
        try:
            return load_config(init_portable_root(self.portable_root)).ui_theme
        except (PortableError, OSError):
            return "win11-system"

    def active(self) -> dict:
        """Configured theme, falling back to the default when it is gone."""
        wanted = self.configured()
        theme = self.get(wanted)
        if theme is None or theme.get("error"):
            theme = self.get("win11-system")
        return theme or _builtin_theme(BUILTIN_THEMES[0])

    # -- write -------------------------------------------------------------

    def select(self, theme_id: str) -> dict:
        theme = self.get(theme_id)
        if theme is None:
            raise ThemeError("E_THEME_UNKNOWN", "no theme named %r" % theme_id)
        if theme.get("error"):
            raise ThemeError("E_THEME_INVALID", str(theme["error"].get("code")))
        paths = init_portable_root(self.portable_root)
        config = load_config(paths)
        config.ui_theme = theme_id
        save_config(paths, config)
        return theme

    def export_template(self, theme_id: str = DEFAULT_TEMPLATE_ID) -> Path:
        theme_id = str(theme_id or DEFAULT_TEMPLATE_ID).strip()
        if not _THEME_ID.match(theme_id):
            raise ThemeError("E_THEME_ID", "template id must match %s" % _THEME_ID.pattern)
        if theme_id in BUILTIN_IDS:
            raise ThemeError("E_THEME_EXISTS", "%s is a built-in id" % theme_id)
        directory = themes_root(self.portable_root) / theme_id
        if directory.exists():
            raise ThemeError("E_THEME_EXISTS", "%s already exists" % theme_id)
        directory.mkdir(parents=True)
        (directory / "theme.json").write_text(
            json.dumps(_template_manifest(theme_id), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8", newline="\n")
        (directory / "theme.css").write_text(_template_css(theme_id), encoding="utf-8",
                                             newline="\n")
        return directory


def _template_manifest(theme_id: str) -> dict:
    return {
        "_comment": [
            "LiteratureManager 主题插件 v1（schema = lm.theme.v1）。",
            "id 必须与本目录名一致；base 取 light/dark；backdrop 取 mica/acrylic/solid。",
            "tokens 的键必须以 --lm- 开头；值只能是颜色/渐变/阴影/字体，禁止 url(http…) 与分号。",
            "改完保存后，在 UI 的「外观与主题」里点「热重载」即可看到效果。",
        ],
        "schema": SCHEMA,
        "id": theme_id,
        "name": "自定义 Win11 示例",
        "version": "1.0.0",
        "author": "you",
        "base": "dark",
        "backdrop": "mica",
        "tokens": {
            "--lm-bg": "#1d1b26",
            "--lm-bg-layer": "rgba(35, 32, 46, 0.74)",
            "--lm-bg-card": "rgba(48, 44, 62, 0.86)",
            "--lm-bg-subtle": "#2a2735",
            "--lm-fg": "#f2eefb",
            "--lm-fg-muted": "#b9b2c9",
            "--lm-accent": "#b48cff",
            "--lm-accent-fg": "#1a1030",
            "--lm-border": "rgba(255, 255, 255, 0.12)",
            "--lm-shadow": "0 2px 12px rgba(0, 0, 0, 0.50)",
            "--lm-terminal-bg": "#15121d",
            "--lm-terminal-fg": "#e9e2f7",
            "--lm-terminal-cursor": "#b48cff",
        },
    }


def _template_css(theme_id: str) -> str:
    return (
        "/* %s — 可选样式补充。\n"
        " * 只允许本地规则：禁止远程样式引入、外链资源与脚本协议。\n"
        " * 选中的主题会把 tokens 写成 :root 上的 CSS 变量，这里可直接引用。\n"
        " */\n"
        "/* 例：\n"
        ".lm-card { border-radius: 10px; }\n"
        "*/\n" % theme_id
    )
