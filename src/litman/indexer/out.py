"""输出写入器（合同 §8 / G7 / G12）。

- 与 ``scan.py`` 严格分离：扫描器零写入，写入器只写 ``out_dir``（默认
  ``E:\\_test\\LM_S25A_INDEXER_001\\out``）；
- G7：``out`` 与扫描根双向不得构成「前缀 + 分隔符」，否则 ``E_OUT_INSIDE_ROOT``
  且**零文件创建**（校验在 ``makedirs`` 之前）；
- G12：``index.partial.jsonl.tmp`` 二进制追加、逐条 ``flush``；
  ``finish() = fsync → close → os.replace``。中断后 tmp 每行皆完整 JSON。
"""

from __future__ import annotations

import json
import ntpath
import os
from dataclasses import asdict

from litman.indexer import ScanRefused
from litman.indexer import paths

DEFAULT_OUT_DIR = r"E:\_test\LM_S25A_INDEXER_001\out"
TMP_NAME = "index.partial.jsonl.tmp"
FINAL_NAME = "index.jsonl"


class OutWriter:
    """把 ``Candidate`` 逐条落盘；终态文件只在 ``finish()`` 时出现。"""

    def __init__(self, out_dir: str = DEFAULT_OUT_DIR, *, root: str) -> None:
        out = ntpath.normpath(str(out_dir))
        scan_root = ntpath.normpath(str(root))
        # G7：双向隔离（写在扫描根下会让"零写入"与快照比对同时失真）。
        if paths.is_nested(out, scan_root) or paths.is_nested(scan_root, out):
            raise ScanRefused("E_OUT_INSIDE_ROOT", "%s vs %s" % (out, scan_root))
        os.makedirs(out, exist_ok=True)
        self.out_dir = out
        self._tmp = os.path.join(out, TMP_NAME)
        self._final = os.path.join(out, FINAL_NAME)
        self._fh = open(self._tmp, "wb")
        self.lines = 0

    def add(self, record) -> None:
        payload = json.dumps(asdict(record), ensure_ascii=False).encode("utf-8") + b"\n"
        self._fh.write(payload)
        self._fh.flush()
        self.lines += 1

    def finish(self) -> str:
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self._fh.close()
        os.replace(self._tmp, self._final)
        return self._final

    def abort(self) -> None:
        if not self._fh.closed:
            self._fh.close()
