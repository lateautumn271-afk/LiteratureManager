"""只读环境变量查找：先 ``os.environ``，Windows 上再回退到注册表。

存在的理由很具体：用户在 Windows「用户环境变量」里新建 ``MOTRIX_RPC_SECRET``
之后，**已经在运行**的 litman 进程不会自动继承它——``os.environ`` 是进程启动那一刻
的快照。用户于是看到"我明明配了，它却说没有"。

这个模块只做一件事：能读到就读到，读不到就返回空串。它**永远不写**任何东西，
也永远不把读到的值交给日志、异常或配置——调用方只允许拿它做 HTTP 头/URL 参数，
或者只回传"读到没读到"这个布尔态。
"""

from __future__ import annotations

import os
import sys

#: Windows 上两个可能存着用户/系统环境变量的注册表位置（顺序即优先级）。
#: 只有 ``winreg`` 会用它们，其它平台上一行都不会执行。
HKCU_ENVIRONMENT = r"Environment"
HKLM_ENVIRONMENT = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"


def _from_registry(name: str) -> str:
    """按 HKCU → HKLM 的顺序读一个环境变量；任何异常都当成"没有"。"""
    try:
        import winreg
    except ImportError:  # pragma: no cover - 非 Windows 走不到这里
        return ""
    for hive, subkey in ((winreg.HKEY_CURRENT_USER, HKCU_ENVIRONMENT),
                         (winreg.HKEY_LOCAL_MACHINE, HKLM_ENVIRONMENT)):
        try:
            with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as key:
                value, kind = winreg.QueryValueEx(key, name)
        except OSError:
            continue
        except Exception:  # noqa: BLE001 - 注册表访问失败不许影响下载
            continue
        if not isinstance(value, str):
            continue
        # REG_EXPAND_SZ 里可能写着 ``%USERPROFILE%\...``；只在需要时展开，
        # 展开失败也照样返回原值（大多数密钥里没有 % 号）。
        if kind == winreg.REG_EXPAND_SZ:
            try:
                value = os.path.expandvars(value)
            except Exception:  # noqa: BLE001
                pass
        return value.strip()
    return ""


def read_env_var(name: str) -> str:
    """读一个环境变量，返回去空白后的字符串；没有就返回 ``""``。

    **``name in os.environ`` 优先，哪怕值是空串。** 这条规则不是风格问题：
    测试用 ``mock.patch.dict(os.environ, {"MOTRIX_RPC_SECRET": ""})`` 把变量显式
    设空时，必须完全屏蔽宿主注册表里的真实值，否则用例会读到开发机上的密钥。
    """
    key = str(name or "").strip()
    if not key:
        return ""
    if key in os.environ:
        return (os.environ[key] or "").strip()
    if sys.platform == "win32":
        return _from_registry(key)
    return ""


def first_env(names, environ=None, *, registry: bool = False) -> str:
    """按优先级取第一个非空环境变量（去首尾空白）；全空返回 ``""``。

    与 :func:`read_env_var` 的分工刻意不同，避免测试被宿主环境污染：

    * **显式传入 ``environ``**：只读那份映射，绝不看 ``os.environ`` 或注册表；
    * **``environ=None``（默认）**：只读 ``os.environ``，**不回落注册表**。
      任何 ``mock.patch.dict(os.environ, ..., clear=True)`` 的测试因此都读不到
      开发机 Windows 注册表里的真实密钥；判定口径与 ``read_env_var`` 一致——
      ``name in os.environ`` 优先，显式设空串也算"已配置但为空"；
    * 确实需要"运行中刚写入用户环境变量也立即生效"的调用方显式传
      ``registry=True``：Windows 上才会在 ``os.environ`` 缺键时回退注册表。
    """
    if isinstance(names, str):
        names = (names,)
    for name in names or ():
        key = str(name or "").strip()
        if not key:
            continue
        if environ is not None:
            try:
                value = environ.get(key) or ""
            except Exception:  # noqa: BLE001 - 注入的假 environ
                continue
        elif key in os.environ:
            value = os.environ.get(key) or ""
        elif registry and sys.platform == "win32":
            value = _from_registry(key)
        else:
            value = ""
        text = str(value).strip()
        if text:
            return text
    return ""


def env_var_state(name: str) -> tuple[bool, bool]:
    """返回 ``(是否配置了变量名, 是否读到非空值)``——只有布尔，绝不含值。

    给 ``POST /api/downloaders/{id}/test`` 这类接口用：前端要展示"你配了名字但
    值没读到"和"值读到了但被拒"两种完全不同的引导，而这两种判断都不需要密钥本身。
    """
    key = str(name or "").strip()
    if not key:
        return False, False
    return True, bool(read_env_var(key))
