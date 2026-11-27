"""DOI 提取：内容头部 + 文件名，归一化**只**经 002（不重写、不自剥前缀）。

合同 §7：
- 内容：``decode_bytes(head)`` → ``split_lines`` → 逐行 ``normalize_line`` 取首键，
  ``doi_raw`` 取承载该键的**整行**原文；
- 文件名：``stem = name.rsplit(".", 1)[0]`` 当单行送同一函数（S3 解 ``%2F``）；
- 截断致解码失败 ⇒ 去尾部 1–3 字节重试（TAIL_HEAL），仍失败才 ``E_UNDECODABLE``。
"""

from __future__ import annotations

from typing import NamedTuple

# G9 的置位点在 ``litman/__init__.py``（父包先执行）。
from litman.intake.doi import (  # noqa: E402
    FileUndecodable,
    decode_bytes,
    normalize_line,
    split_lines,
)

TAIL_HEAL = (1, 2, 3)


class Hit(NamedTuple):
    """一次成功命中：原文、归一化键、方法、来源。"""

    raw: str
    key: str
    method: str
    source: str


def _decode_head(head: bytes, truncated: bool) -> tuple[str | None, str | None]:
    """S0 + TAIL_HEAL；返回 ``(text, failure)``，二者恰一为 None。"""
    try:
        return decode_bytes(head)[0], None
    except FileUndecodable:
        pass
    if truncated:
        for cut in TAIL_HEAL:
            if len(head) - cut <= 0:
                break
            try:
                return decode_bytes(head[: len(head) - cut])[0], None
            except FileUndecodable:
                continue
    return None, "E_UNDECODABLE"


def content_hit(head: bytes, truncated: bool) -> tuple[Hit | None, str | None]:
    """内容头部取首键（每文件至多 1 条，多键丢弃，见 JOINT J10）。"""
    text, failure = _decode_head(head, truncated)
    if failure is not None:
        return None, failure
    for lineno, line in enumerate(split_lines(text or ""), 1):
        for item in normalize_line(line):
            if item.key is not None:
                return Hit(line, item.key, "CONTENT_NORMALIZED", "content:line:%d" % lineno), None
    return None, None


def filename_hit(name: str) -> Hit | None:
    """文件名取词干原文当单行送同一归一化链。"""
    stem = name.rsplit(".", 1)[0]
    for item in normalize_line(stem):
        if item.key is not None:
            return Hit(stem, item.key, "FILENAME_TOKEN", "filename")
    return None


def extract(head: bytes, name: str, truncated: bool) -> tuple[Hit | None, str]:
    """内容优先、文件名兜底；无键 ⇒ ``E_NO_DOI``（JOINT J8）。"""
    hit, failure = content_hit(head, truncated)
    if hit is not None:
        return hit, ""
    if failure is not None:
        return None, failure
    named = filename_hit(name)
    if named is not None:
        return named, ""
    return None, "E_NO_DOI"
