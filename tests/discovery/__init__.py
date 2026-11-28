"""DOFE v7.11 后端引擎的离线回归测试（v2.0 迁入）。

这些用例来自 DOFE 原仓库，覆盖解析精度、五源检索契约、LLM 裁决/兜底/重识别、
PDF A/B/C 分级与存储安全。迁入时只做了三件事：导入改成 ``litman.discovery.*``、
夹具路径改成 ``tests/discovery/qa/``、去掉依赖界面模块（``doi_tui`` / ``doi_menu``）
的用例——界面融合在 T3。

全部离线：网络调用一律被 stub 或 ``unittest.mock`` 拦下，夹具只有纯文本。
"""
import sys
from pathlib import Path

# 与 tests/ 下其他用例同样的引导：把 src 放进 sys.path，`litman` 才能解析。
_SOURCE = Path(__file__).resolve().parents[2] / "src"
if str(_SOURCE) not in sys.path:
    sys.path.insert(0, str(_SOURCE))
