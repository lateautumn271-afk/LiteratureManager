"""intake 子包：DOI 导入切片。

模块职责：
- ``doi``     仅此一处 import ``scihub_dl``，且只做 NORMALISATION_SPEC 的 S0–S7；
- ``corpus``  语料文件发现（UTF-8 字节序）、S0 解码、S1 行切分、逐行产候选；
- ``history`` 历史记录解析（同一条 S0–S7 链，只取键与行号）；
- ``queue``   分发（INVALID → DUP_IN_BATCH → DUP_IN_HISTORY → ACCEPTED）与 5 个产物序列化；
- ``guard``   Tier 1 判定（路径规范化、只读输入、reparse point 越界）；
- ``cli``     命令行与退出码。
"""

from __future__ import annotations
