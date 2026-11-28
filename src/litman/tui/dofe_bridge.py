"""TUI ↔ DOFE 便携存储的桥（ADR-0001 的界面侧收口）。

DOFE 的存储路径是**模块级全局绑定**（`doi_storage.bind_portable_paths`）。界面里
如果直接 `load_settings()`，读到的是"上一次绑定"的根——切换便携根之后就会读错
文件。所以这里统一做两件事：

1. 先把绑定对齐到当前 app 的便携根（幂等，只确保子目录存在）；
2. 再用显式路径读写 `config/dofe_settings.json`。

`savesettings` 侧复用 `doi_service.save_settings`，因此敏感字段与环境变量明文值
的落盘拦截（`_reject_secret_material`）原样生效——界面里没有任何"保存密钥"的通道。
"""

from __future__ import annotations

from pathlib import Path

from ..discovery import Settings, bind_portable_paths
from ..discovery import doi_storage
from ..discovery.doi_service import load_settings as _load
from ..discovery.doi_service import save_settings as _save


def config_path(app) -> Path | None:
    """把 DOFE 存储绑定到当前便携根，并返回其配置文件路径。"""
    paths = getattr(app, "paths", None)
    if paths is None:
        return None
    bind_portable_paths(paths)
    return doi_storage.config_file()


def load(app) -> tuple:
    """读 DOFE 配置：返回 ``(settings, warning)``；读不到就给默认值。"""
    target = config_path(app)
    if target is None:
        return Settings(), "便携目录尚未初始化，暂用默认值"
    try:
        return _load(target), ""
    except Exception as exc:  # noqa: BLE001 - 配置损坏不该挡住整个界面
        return Settings(), "DOFE 配置读取失败（%s），已退回默认值" % type(exc).__name__


def save(app, settings) -> tuple:
    """写 DOFE 配置：返回 ``(ok, message)``；敏感字段会被拒写。"""
    target = config_path(app)
    if target is None:
        return False, "便携目录尚未初始化，无法保存 DOFE 配置"
    try:
        _save(settings, target)
    except Exception as exc:  # noqa: BLE001
        return False, "DOFE 配置保存失败：%s" % exc
    return True, "DOFE 数据源开关已保存到 %s（不含任何密钥）" % target
