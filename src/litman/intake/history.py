"""历史记录解析（只读输入，非语料，不产 item）。

历史条目一律视为**未核实**（``verified=false``）：命中只能说明"这个键在历史里
出现过"，**不能**推断已下载 / 已归档 / 可跳过（R03-1/R03-2/N8）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import doi as doi_mod


@dataclass
class History:
    keys: dict[str, int] = field(default_factory=dict)  # key -> 首次出现的行号
    lines: int = 0
    lines_ignored: int = 0
    sha256: str = ""

    @property
    def key_count(self) -> int:
        return len(self.keys)


def load(path, digest: str = "") -> History:
    """按与语料完全相同的 S0–S7 链解析历史文件，只保留键与行号。"""
    return from_bytes(Path(str(path)).read_bytes(), digest)


def from_bytes(data: bytes, digest: str = "") -> History:
    """Parse the exact bytes of an explicit history snapshot."""
    text, _ = doi_mod.decode_bytes(data)
    history = History(sha256=digest)
    for line_no, raw in enumerate(doi_mod.split_lines(text), start=1):
        if raw.strip() == "":
            continue
        history.lines += 1
        keys = doi_mod.extract_line_keys(raw)
        if not keys:
            history.lines_ignored += 1
            continue
        for key in keys:
            history.keys.setdefault(key, line_no)
    return history
