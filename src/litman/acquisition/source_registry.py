"""来源注册中心：内置源清单、自定义插件校验/导入/启停、链装配（V2.3-T1）。

三条硬边界，写在最前面：

1. **查看列表不等于执行代码**。`list_sources()` 对"未启用"的自定义模块只做 AST
   字面量提取（`ast.literal_eval`），绝不为了一行展示就去 `import` 一段未知代码；
   只有 `validate_plugin_file()` 与**已启用**的自定义源才会真正加载模块。
2. **导入后默认停用**。`import_plugin_file()` 只负责落盘 + 校验，不碰
   `enabled_custom_sources`；要跑起来必须用户显式 `enable`。
3. **插件拿不到超出契约的能力**。装配时只给 :class:`SourceContext`（传输 + 白名单
   环境变量 + 脱敏工具），并用 :class:`SafePluginAdapter` 兜住协议/脱敏/异常。

`scihub` 是 L2 最后备选（ADR-0005 v2），不是禁用：唯一的开关是
``PortableConfig.enable_shadow_library_fallback``（默认关闭），打开它必须先输出风险告知
（`SHADOW_FALLBACK_RISK_NOTICE`）。开关打开只是"允许尝试"，真正发起镜像解析还要
调用方明示 ``l1_exhausted=True``（L1 全部跑完且失败留痕）；解析内核在
:mod:`litman.acquisition.shadow_scihub`，命中验证码只会回 ``CAPTCHA_REQUIRED``，
绝不识别或绕过，MCP 入口更是强制把开关压回 ``False``。
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import os
import sys
import time
from pathlib import Path

from ..portable import (
    LAST_RESORT_SOURCES,
    SHADOW_FALLBACK_RISK_NOTICE,
    PortableConfig,
    PortableError,
    last_resort_order,
    normalize_source_names,
    save_config,
)
from ..runtime_log import write_runtime_log
from . import builtin_sources
from .source_sdk import (
    RESERVED_SOURCE_NAMES,
    SOURCE_NAME_RE,
    PluginValidationError,
    SafePluginAdapter,
    SourceContext,
    parse_manifest,
)
from .sources import HttpTransport, LastResortShadowAdapter, SourceChain

MAX_PLUGIN_BYTES = 512 * 1024
MANIFEST_NAME = "PLUGIN_MANIFEST"


class _NullTransport:
    """校验期的哑传输：任何联网尝试都立刻失败（校验必须零网络）。"""

    mode = "OFFLINE_NULL"

    def open_stream(self, url, headers=None):  # noqa: ARG002
        raise RuntimeError("E_PLUGIN_OFFLINE: 校验阶段不允许联网")

    def get(self, origin, path, request, cancelled):  # noqa: ARG002
        raise RuntimeError("E_PLUGIN_OFFLINE: 校验阶段不允许联网")


def _log(paths, level: str, event: str, detail: str = "") -> None:
    write_runtime_log(paths, level, event, detail)


def _plugin_dir(paths) -> Path:
    return Path(paths.source_plugins)


def _plug_path(paths, name: str) -> Path:
    return _plugin_dir(paths) / ("%s.py" % name)


# --------------------------------------------------------------------------- #
# 读取与 AST 检查（绝不执行代码）
# --------------------------------------------------------------------------- #
def _read_source(path: Path) -> tuple:
    """返回 ``(text, sha256, error_code)``；只读、上限 512 KiB、UTF-8。"""
    if not path.exists():
        return None, None, "E_PLUGIN_PATH"
    if not path.is_file():
        return None, None, "E_PLUGIN_PATH"
    if path.suffix.casefold() != ".py":
        return None, None, "E_PLUGIN_EXT"
    try:
        raw = path.read_bytes()
    except OSError:
        return None, None, "E_PLUGIN_READ"
    if len(raw) > MAX_PLUGIN_BYTES:
        return None, None, "E_PLUGIN_TOO_LARGE"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, None, "E_PLUGIN_ENCODING"
    return text, hashlib.sha256(raw).hexdigest(), None


def _manifest_literal(tree: ast.Module):
    """从 AST 取 ``PLUGIN_MANIFEST`` 的字面量；动态表达式返回 ``None``（不执行）。"""
    for node in tree.body:
        targets, value = [], None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        for target in targets:
            if isinstance(target, ast.Name) and target.id == MANIFEST_NAME:
                try:
                    return ast.literal_eval(value)
                except (ValueError, SyntaxError, TypeError):
                    return None
    return None


def _ast_check(tree: ast.Module) -> tuple:
    """返回 ``(has_manifest, has_factory, has_fetch_function)``。"""
    has_manifest = False
    has_factory = False
    has_fetch = False
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == MANIFEST_NAME:
                    has_manifest = True
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == MANIFEST_NAME:
                has_manifest = True
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "create_source":
                has_factory = True
            elif node.name == "fetch":
                has_fetch = True
    return has_manifest, has_factory, has_fetch


def _parse_tree(text: str):
    try:
        return ast.parse(text), None
    except SyntaxError:
        return None, "E_PLUGIN_SYNTAX"


# --------------------------------------------------------------------------- #
# 加载（只有 validate / 已启用源会走到这里）
# --------------------------------------------------------------------------- #
def _exec_module(path: Path, *, tag: str = "plugin"):
    """用唯一模块名加载，加载完立刻从 ``sys.modules`` 摘除（不污染进程）。"""
    module_name = "lm_source_%s_%s_%d" % (
        tag, hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:12],
        int(time.time() * 1000) % 100000)
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise PluginValidationError("E_PLUGIN_LOAD", "无法为该文件创建加载器")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(module_name, None)
    return module


def _reserved_names() -> set:
    return set(builtin_sources.BUILTIN_NAMES) | set(RESERVED_SOURCE_NAMES)


def _build_plugin(path: Path, *, transport=None, proxy_url: str | None = None,
                  tag: str = "plugin"):
    """加载插件并装配成 ``SafePluginAdapter``；返回 ``(adapter, manifest, error)``。"""
    text, _sha, read_error = _read_source(path)
    if read_error:
        return None, None, read_error
    tree, syntax_error = _parse_tree(text)
    if tree is None:
        return None, None, syntax_error
    has_manifest, has_factory, has_fetch = _ast_check(tree)
    if not has_manifest:
        return None, None, "E_PLUGIN_MANIFEST"
    if not (has_factory or has_fetch):
        return None, None, "E_PLUGIN_CONTRACT"

    try:
        module = _exec_module(path, tag=tag)
    except PluginValidationError as exc:
        return None, None, exc.code
    except Exception:  # noqa: BLE001 - 插件顶层炸了也只是这一个源不可用
        return None, None, "E_PLUGIN_LOAD"

    raw = getattr(module, MANIFEST_NAME, None)
    try:
        manifest = parse_manifest(raw, builtin=False, reserved_names=_reserved_names())
    except PluginValidationError as exc:
        return None, None, exc.code

    context = SourceContext(transport if transport is not None else _NullTransport(),
                            proxy_url=proxy_url, allowed_env=manifest.env_names,
                            source_name=manifest.name)
    factory_used = hasattr(module, "create_source")
    try:
        if factory_used:
            source = module.create_source(context)
        else:
            # 简写形态：模块级 `fetch(doi, context)` 本身就是可调用对象。
            source = getattr(module, "fetch")
    except PluginValidationError as exc:
        return None, manifest, exc.code
    except Exception:  # noqa: BLE001
        return None, manifest, "E_PLUGIN_FACTORY"

    if factory_used:
        if not callable(getattr(source, "fetch", None)):
            return None, manifest, "E_PLUGIN_CONTRACT"
    elif not callable(source):
        return None, manifest, "E_PLUGIN_CONTRACT"
    return SafePluginAdapter(source, manifest, context), manifest, None


# --------------------------------------------------------------------------- #
# 1. 校验
# --------------------------------------------------------------------------- #
def validate_plugin_file(path) -> dict:
    """纯校验：读文件 → AST 检查 → 隔离加载 → 清单/工厂契约。**零网络**。"""
    target = Path(path).expanduser()
    report = {"ok": False, "manifest": None, "errors": [], "warnings": [],
              "sha256": None, "path": str(target)}

    text, digest, read_error = _read_source(target)
    if read_error:
        report["errors"].append(read_error)
        return report
    report["sha256"] = digest

    tree, syntax_error = _parse_tree(text)
    if tree is None:
        report["errors"].append(syntax_error)
        return report

    has_manifest, has_factory, has_fetch = _ast_check(tree)
    if not has_manifest:
        report["errors"].append("E_PLUGIN_MANIFEST")
    if not (has_factory or has_fetch):
        report["errors"].append("E_PLUGIN_CONTRACT")
    if report["errors"]:
        return report

    adapter, manifest, error = _build_plugin(target, tag="validate")
    if error:
        report["errors"].append(error)
        return report

    report["manifest"] = manifest.as_dict()
    report["ok"] = True
    missing = [name for name in manifest.required_env if not (os.environ.get(name) or "").strip()]
    if missing:
        report["warnings"].append("缺少必需环境变量：%s（启用后该源会被跳过）" % ", ".join(missing))
    if getattr(adapter, "enabled", True) is False:
        report["warnings"].append("适配器当前处于禁用状态（可能需要邮箱或 API Key）")
    return report


# --------------------------------------------------------------------------- #
# 2. 导入（默认停用）
# --------------------------------------------------------------------------- #
def import_plugin_file(paths, source_file, *, overwrite: bool = False) -> dict:
    target_source = Path(source_file).expanduser()
    report = validate_plugin_file(target_source)
    if not report["ok"]:
        return {"ok": False, "error": report["errors"][0] if report["errors"]
                else "E_PLUGIN_INVALID",
                "errors": list(report["errors"]), "manifest": None,
                "path": str(target_source)}

    manifest = report["manifest"]
    name = manifest["name"]
    destination = _plug_path(paths, name)
    if destination.exists() and not overwrite:
        return {"ok": False, "error": "E_PLUGIN_EXISTS", "name": name,
                "path": str(destination),
                "detail": "同名插件已存在；确认覆盖请加 --overwrite",
                "manifest": manifest}

    try:
        raw = target_source.read_bytes()
        _plugin_dir(paths).mkdir(parents=True, exist_ok=True)
        tmp = destination.with_name(destination.name + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, destination)
    except OSError as exc:
        return {"ok": False, "error": "E_PLUGIN_WRITE", "detail": type(exc).__name__,
                "name": name, "manifest": manifest}

    _log(paths, "INFO", "source_plugin_imported",
         "name=%s sha256=%s enabled=%s" % (name, report["sha256"], False))
    return {"ok": True, "name": name, "path": str(destination),
            "sha256": report["sha256"], "manifest": manifest,
            "enabled": False, "note": "导入后默认停用，需显式 enable 才会参与下载链"}


# --------------------------------------------------------------------------- #
# 3. 列表（未启用 → 只做 AST，不执行）
# --------------------------------------------------------------------------- #
def _missing_env(names) -> list:
    return [name for name in names if not (os.environ.get(name) or "").strip()]


def _builtin_missing(spec) -> list | None:
    """内置模块若提供 ``missing_required_env``，用它算缺哪些环境变量。

    V2.9：机构 TDM 的凭证有多个等价别名（``WILEY_TDM_TOKEN`` /
    ``WILEY_TDM_CLIENT_TOKEN`` / ``TDM_API_TOKEN``，``ELSEVIER_API_KEY`` /
    ``ELSEVIER_KEY``）。清单里只能声明一个 ``required_env``，直接按清单名检查会把
    "配了别名"误判成"缺 Key"，于是 ``litman sources list`` 与 TUI 会显示错误的
    ``missing_env`` 和 ``effective_enabled=False``。模块自己最清楚别名规则，
    这里只负责调用；没有该钩子的模块维持旧行为（返回 ``None``）。
    """
    resolver = getattr(spec["module"], "missing_required_env", None)
    if not callable(resolver):
        return None
    try:
        return [str(name) for name in (resolver() or ())]
    except Exception:  # noqa: BLE001 - 别名判定失败退回清单口径，绝不炸列表命令
        return None


def _builtin_entry(spec, config: PortableConfig, order_index: int) -> dict:
    manifest = parse_manifest(spec["module"].PLUGIN_MANIFEST, builtin=True)
    disabled = manifest.name in config.disabled_sources
    missing = _builtin_missing(spec)
    if missing is None:
        missing = _missing_env(manifest.required_env)
    return {
        "name": manifest.name,
        "display_name": manifest.display_name,
        "version": manifest.version,
        "description": manifest.description,
        "kind": "builtin",
        "enabled": not disabled,
        "effective_enabled": (not disabled) and not missing,
        "last_resort": False,
        "required_env": list(manifest.required_env),
        "optional_env": list(manifest.optional_env),
        "missing_env": missing,
        "order_index": order_index,
        "file_path": "",
        "load_error": "",
        "needs_validation": False,
    }


def _custom_entry(path: Path, config: PortableConfig, order_index: int) -> dict:
    name = path.stem
    enabled = name in config.enabled_custom_sources
    manifest = None
    load_error = ""
    needs_validation = False

    text, _sha, read_error = _read_source(path)
    if read_error:
        load_error = read_error
    else:
        tree, syntax_error = _parse_tree(text)
        if tree is None:
            load_error = syntax_error
        else:
            literal = _manifest_literal(tree)
            if literal is not None:
                try:
                    manifest = parse_manifest(literal, builtin=False,
                                              reserved_names=_reserved_names()).as_dict()
                except PluginValidationError as exc:
                    load_error = exc.code
            else:
                needs_validation = True   # 动态清单：不执行就不敢下结论

    if enabled:
        # 已启用的源本来就要跑，这里加载顺带把真实清单补上
        report = validate_plugin_file(path)
        if report["ok"]:
            manifest = report["manifest"]
            load_error = ""
            needs_validation = False
        else:
            load_error = report["errors"][0] if report["errors"] else "E_PLUGIN_INVALID"

    manifest = manifest or {}
    required = list(manifest.get("required_env") or [])
    optional = list(manifest.get("optional_env") or [])
    missing = _missing_env(required)
    effective = bool(enabled and not load_error and not missing)
    return {
        "name": str(manifest.get("name") or name),
        "display_name": str(manifest.get("display_name") or name),
        "version": str(manifest.get("version") or ""),
        "description": str(manifest.get("description") or ""),
        "kind": "custom",
        "enabled": bool(enabled),
        "effective_enabled": effective,
        "last_resort": False,
        "required_env": required,
        "optional_env": optional,
        "missing_env": missing,
        "order_index": order_index,
        "file_path": str(path),
        "load_error": load_error,
        "needs_validation": needs_validation,
    }


def _last_resort_entry(name: str, config: PortableConfig, order_index: int) -> dict:
    """L2 源的列表行（Wave 39A：三个，不再是 scihub 一个）。

    ``enabled`` 是"当下真的会尝试"的合成结论：总开关打开 **且** 这个名字不在
    ``disabled_sources`` 里。界面上的拨动因此永远对得上实际行为。
    """
    global_on = bool(config.enable_shadow_library_fallback)
    disabled = {str(item).strip().casefold()
                for item in (getattr(config, "disabled_sources", []) or [])}
    effective = global_on and name not in disabled
    if name == "scihub":
        display_name = "Sci-Hub（L2 最后备选）"
        description = ("影子库：默认关闭；经风险告知确认手动开启、且 L1 合法渠道全部失败"
                       "并留痕后，才作为最后备选尝试镜像解析下载。不绕过验证码，不开放给 MCP。")
        optional_env = ["SCIHUB_MIRRORS"]
    else:
        manifest = builtin_sources.manifest_for(name) or {}
        display_name = manifest.get("display_name") or name
        description = manifest.get("description") or ""
        optional_env = list(manifest.get("optional_env") or [])
    return {
        "name": name,
        "display_name": display_name,
        "version": "",
        "description": description,
        "kind": "last_resort",
        "enabled": effective,
        "effective_enabled": effective,
        "last_resort": True,
        "required_env": [],
        "optional_env": optional_env,
        "missing_env": [],
        "order_index": order_index,
        "file_path": "",
        "load_error": "",
        "needs_validation": False,
    }


def list_sources(paths, config: PortableConfig) -> list:
    """列出全部来源：3 个 L2 最后备选 → 14 个内置 → 自定义模块。

    L2 的顺序仍由 :func:`litman.portable.last_resort_order` 决定，所以有
    ``ANNAS_ARCHIVE_SECRET_KEY`` 时第二行会是 Anna's Archive 而不是 LibGen。
    """
    wanted = [spec["name"] for spec in builtin_sources.LAST_RESORT_SPECS]
    entries = [_last_resort_entry(name, config, index)
               for index, name in enumerate(last_resort_order(names=wanted))]
    start = len(entries)
    for index, spec in enumerate(builtin_sources.BUILTIN_SPECS, start=start):
        entries.append(_builtin_entry(spec, config, index))

    directory = _plugin_dir(paths)
    custom_index = start + len(builtin_sources.BUILTIN_SPECS)
    if directory.is_dir():
        for path in sorted(directory.glob("*.py")):
            entries.append(_custom_entry(path, config, custom_index))
            custom_index += 1
    return entries


# --------------------------------------------------------------------------- #
# 4. 启停
# --------------------------------------------------------------------------- #
#: L1 的先后顺序，随每个 L2 拒绝/开启响应一起返回，避免"确认无果"无从判定。
L1_CHANNEL_ORDER = (
    "L1 顺序：期刊/出版商 OA 页面 → 预印本库（arXiv / bioRxiv / bioRxiv / ChinaXiv）→ "
    "开放获取聚合 API（OpenAlex / Europe PMC / Unpaywall / OpenAIRE / Semantic Scholar / "
    "CORE / BHL）→ 本校图书馆数据库与机构订阅 → 馆际互借（ILL）与 NSTL → 作者主页与机构库。")

# 与 portable.PortableConfig 的默认 source_order 保持一致；清理残留后回退到它。
DEFAULT_SOURCE_ORDER = ["scihub", "openalex"]


def _clone(config: PortableConfig) -> PortableConfig:
    return PortableConfig.from_dict(config.to_dict())


def _is_builtin(name: str) -> bool:
    return builtin_sources.spec_for(name) is not None


def _is_safe_source_name(name: str) -> bool:
    """自定义源名必须能安全拼进文件名：``../x`` 之类的路径穿越一律拒绝。"""
    return bool(SOURCE_NAME_RE.match(str(name or "")))


def _required_env(name: str, manifest: dict | None = None) -> list:
    spec = builtin_sources.spec_for(name)
    if spec is not None:
        return list(parse_manifest(spec["module"].PLUGIN_MANIFEST,
                                   builtin=True).required_env)
    return list((manifest or {}).get("required_env") or [])


def _effective(config: PortableConfig, name: str, required_env=()) -> bool:
    """实际会参与运行 = 配置里启用 + 必需环境变量齐全。"""
    if _is_builtin(name):
        if name in config.disabled_sources:
            return False
        # 别名感知：清单里的 required_env 只是"规范名"，模块的钩子更准。
        spec = builtin_sources.spec_for(name)
        missing = _builtin_missing(spec) if spec is not None else None
        if missing is not None:
            return not missing
    elif name not in config.enabled_custom_sources:
        return False
    return not _missing_env(required_env)


def set_source_enabled(paths, config: PortableConfig, name: str,
                       enabled: bool, *, acknowledge_risk: bool = False) -> tuple:
    """启用/停用一个来源；返回 ``(new_config, result)``，失败时 config 原样返回。"""
    key = str(name or "").strip().casefold()
    if not key:
        return config, {"ok": False, "error": "E_SOURCE_UNKNOWN", "name": "",
                        "detail": "缺少来源名"}

    if key in LAST_RESORT_SOURCES:
        # 影子库唯一的"总"开关是 config.enable_shadow_library_fallback（不是第二条
        # 名单）；打开它必须先经过风险告知：没有 acknowledge_risk 就拒绝，并把告知
        # 原样带回。Wave 39A：三个 L2 源还各自可以被 ``disabled_sources`` 单独停用，
        # 但它只能"关"，不能绕过总开关把某一个重新"开"起来——开启必须走这里的告知。
        new_config = _clone(config)
        if enabled:
            if not config.enable_shadow_library_fallback:
                if not acknowledge_risk:
                    return config, {"ok": False, "error": "E_SHADOW_RISK_ACK_REQUIRED",
                                    "name": key, "detail": L1_CHANNEL_ORDER,
                                    "risk_notice": SHADOW_FALLBACK_RISK_NOTICE}
                new_config.enable_shadow_library_fallback = True
            # 重新开启某一个 L2 源 => 把它从停用名单里摘出来，其余源保持原状。
            new_config.disabled_sources = [n for n in new_config.disabled_sources
                                           if n != key]
        else:
            new_config.disabled_sources = normalize_source_names(
                list(new_config.disabled_sources) + [key])
            if key == "scihub":
                # ``scihub`` 是 ADR-0005 里被点名的那一个，也是 CLI/界面历史上唯一的
                # 那个开关：停用它仍然等价于"关掉影子库兜底"。另外两个只做逐源停用
                # ——这既是向后兼容，也是最保守的默认。
                new_config.enable_shadow_library_fallback = False
        try:
            new_config.validate()
            save_config(paths, new_config)
        except PortableError as exc:
            return config, {"ok": False, "error": exc.code, "name": key,
                            "detail": exc.detail}
        _log(paths, "INFO", "shadow_fallback_toggled",
             "name=%s enabled=%s" % (key, bool(enabled)))
        effective = bool(new_config.enable_shadow_library_fallback) and \
            key not in set(new_config.disabled_sources)
        return new_config, {"ok": True, "name": key, "enabled": bool(enabled),
                            "effective_enabled": effective, "last_resort": True,
                            "shadow_fallback": bool(new_config.enable_shadow_library_fallback),
                            "risk_notice": (SHADOW_FALLBACK_RISK_NOTICE if enabled else "")}

    new_config = _clone(config)
    manifest_hint = None
    if _is_builtin(key):
        if enabled:
            new_config.disabled_sources = [n for n in new_config.disabled_sources
                                           if n != key]
        else:
            new_config.disabled_sources = normalize_source_names(
                list(new_config.disabled_sources) + [key])
    else:
        # 自定义源名要拼进 <config>/source_plugins/<name>.py，先挡住路径穿越。
        if not _is_safe_source_name(key):
            return config, {"ok": False, "error": "E_SOURCE_UNKNOWN", "name": key,
                            "detail": "来源名非法或不存在"}
        path = _plug_path(paths, key)
        if not path.is_file():
            return config, {"ok": False, "error": "E_SOURCE_UNKNOWN", "name": key,
                            "detail": "既不是内置源，也没有同名自定义模块"}
        if enabled:
            report = validate_plugin_file(path)
            if not report["ok"]:
                return config, {"ok": False, "error": report["errors"][0],
                                "name": key, "errors": list(report["errors"]),
                                "detail": "自定义模块未通过契约校验，拒绝启用"}
            manifest_hint = report["manifest"]
            new_config.enabled_custom_sources = normalize_source_names(
                list(new_config.enabled_custom_sources) + [key])
        else:
            new_config.enabled_custom_sources = [
                n for n in new_config.enabled_custom_sources if n != key]

    try:
        new_config.validate()
        save_config(paths, new_config)
    except PortableError as exc:
        return config, {"ok": False, "error": exc.code, "name": key, "detail": exc.detail}

    _log(paths, "INFO", "source_toggled", "name=%s enabled=%s" % (key, bool(enabled)))
    return new_config, {"ok": True, "name": key, "enabled": bool(enabled),
                        "effective_enabled": _effective(
                            new_config, key, _required_env(key, manifest_hint))}


# --------------------------------------------------------------------------- #
# 5. 删除自定义源
# --------------------------------------------------------------------------- #
def remove_custom_source(paths, config: PortableConfig, name: str) -> tuple:
    key = str(name or "").strip().casefold()
    if not key:
        return config, {"ok": False, "error": "E_SOURCE_UNKNOWN", "name": "",
                        "detail": "缺少来源名"}
    if _is_builtin(key) or key in LAST_RESORT_SOURCES:
        return config, {"ok": False, "error": "E_BUILTIN_SOURCE", "name": key,
                        "detail": "内置/策略来源不可删除；请改用 disable"}
    if not _is_safe_source_name(key):
        return config, {"ok": False, "error": "E_SOURCE_UNKNOWN", "name": key,
                        "detail": "来源名非法或不存在"}

    path = _plug_path(paths, key)
    if not path.is_file():
        return config, {"ok": False, "error": "E_SOURCE_UNKNOWN", "name": key,
                        "detail": "没有这个自定义来源"}

    new_config = _clone(config)
    new_config.enabled_custom_sources = [n for n in new_config.enabled_custom_sources
                                         if n != key]
    # 删掉模块后，配置里也不该再留着它的痕迹（禁用名单、来源顺序）。
    new_config.disabled_sources = [n for n in new_config.disabled_sources if n != key]
    remaining_order = [n for n in new_config.source_order if n != key]
    new_config.source_order = remaining_order or list(DEFAULT_SOURCE_ORDER)
    try:
        path.unlink()
        new_config.validate()
        save_config(paths, new_config)
    except OSError as exc:
        return config, {"ok": False, "error": "E_PLUGIN_WRITE", "name": key,
                        "detail": type(exc).__name__}
    except PortableError as exc:
        return config, {"ok": False, "error": exc.code, "name": key, "detail": exc.detail}

    _log(paths, "INFO", "source_removed", "name=%s" % key)
    return new_config, {"ok": True, "name": key, "removed": True,
                        "path": str(path)}


def _last_resort_adapters(transport, config: PortableConfig) -> list:
    """按 ``portable.last_resort_order()`` 装配 L2 适配器（Wave 39A）。

    三道门控在这里落成三个 ``enabled`` 布尔值：

    * 总开关 ``enable_shadow_library_fallback``（默认关 → 三个全关）；
    * ``disabled_sources`` 里的逐个开关（任一个可独立停用）；
    * 内核里那条 ``l1_exhausted``（不在装配期，在每次 fetch 时）。

    顺序只由 :func:`litman.portable.last_resort_order` 决定：默认
    ``scihub → libgen → annas_archive``；``ANNAS_ARCHIVE_SECRET_KEY`` 非空时
    Anna's Archive 提到 LibGen 之前（有 key 的 Fast Download API 比页面解析更稳）。
    """
    global_enabled = bool(getattr(config, "enable_shadow_library_fallback", False))
    disabled = {str(name).strip().casefold()
                for name in (getattr(config, "disabled_sources", []) or [])}
    wanted = [spec["name"] for spec in builtin_sources.LAST_RESORT_SPECS]
    adapters: list = []
    for name in last_resort_order(names=wanted):
        enabled = global_enabled and name not in disabled
        if name == "scihub":
            from .shadow_scihub import mirrors_from_env

            adapters.append(LastResortShadowAdapter(
                enabled=enabled, transport=transport, mirrors=mirrors_from_env()))
            continue
        spec = builtin_sources.last_resort_spec_for(name)
        if not spec or spec["adapter"] is None:
            continue
        try:
            adapter = spec["adapter"](enabled=enabled, transport=transport)
        except Exception as exc:  # noqa: BLE001 - 单个 L2 装配失败不拖垮整链
            _log(None, "WARN", "last_resort_build_failed",
                 "name=%s error=%s" % (name, type(exc).__name__))
            continue
        adapters.append(adapter)
    return adapters


# --------------------------------------------------------------------------- #
# 6. 装配下载链
# --------------------------------------------------------------------------- #
def build_source_chain(paths, config: PortableConfig, *,
                       proxy_url: str | None = None) -> SourceChain:
    """按配置装配：L2 最后备选 + 内置 L1 源 + 已启用的自定义源。

    L2 适配器与 L1 共用同一个 ``transport``（默认 TLS 校验级别），但它们的
    ``enabled`` 只由 ``enable_shadow_library_fallback``（外加逐源
    ``disabled_sources``）决定，且即使开启也还要调用方传 ``l1_exhausted=True``
    才会真的解析镜像。
    """
    transport = HttpTransport(proxy_url=proxy_url or config.proxy_url)
    adapters = _last_resort_adapters(transport, config)

    for spec in builtin_sources.BUILTIN_SPECS:
        manifest = parse_manifest(spec["module"].PLUGIN_MANIFEST, builtin=True)
        context = SourceContext(transport, proxy_url=proxy_url or config.proxy_url,
                                allowed_env=manifest.env_names,
                                source_name=manifest.name)
        try:
            adapter = spec["module"].create_source(context)
        except Exception as exc:  # noqa: BLE001 - 单个内置源装配失败不拖垮整链
            _log(paths, "WARN", "builtin_source_build_failed",
                 "name=%s error=%s" % (manifest.name, type(exc).__name__))
            continue
        # 保留适配器自己的判定：没配 UNPAYWALL_EMAIL / CORE_API_KEY / BHL_API_KEY 时
        # 它在构造时就是 enabled=False，绝不能被这里强行翻成 True。
        adapter.enabled = (bool(getattr(adapter, "enabled", True))
                           and manifest.name not in config.disabled_sources)
        adapters.append(adapter)

    if paths is not None:
        for name in config.enabled_custom_sources:
            path = _plug_path(paths, name)
            if not path.is_file():
                _log(paths, "WARN", "custom_source_missing", "name=%s" % name)
                continue
            adapter, manifest, error = _build_plugin(
                path, transport=transport,
                proxy_url=proxy_url or config.proxy_url, tag="chain")
            if error or adapter is None:
                _log(paths, "WARN", "custom_source_load_failed",
                     "name=%s error=%s" % (name, error or "unknown"))
                continue
            adapters.append(adapter)
            _log(paths, "INFO", "custom_source_loaded", "name=%s" % name)

    return SourceChain(adapters, config, sleep=lambda _s: None,
                       min_interval_seconds=0)


__all__ = [
    "MAX_PLUGIN_BYTES",
    "validate_plugin_file",
    "import_plugin_file",
    "list_sources",
    "set_source_enabled",
    "remove_custom_source",
    "build_source_chain",
]
