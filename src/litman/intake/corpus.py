"""语料发现与逐行产出（S0 / S1 + 调用 S2–S7）。

- 文件序号 file_index 按**相对路径的 UTF-8 字节序**（R02-2），1-based；
- 行号在 ``\\r\\n`` → ``\\n`` 归一后 1-based；
- 空白行跳过、不产 item；行内出现 ``10.\\d`` 却取不出键按 SPEC §4 记近失；
- 与 ``--history`` 指向同一个文件时跳过它（否则历史记录会被当成语料）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import doi as doi_mod
from . import guard


@dataclass(frozen=True)
class Candidate:
    """一个 item 候选；disposition 与 first_seen 由 queue 决定。"""

    item_id: str
    file_index: int
    source_file: str
    line_no: int
    occurrence: int
    raw: str
    key: str | None
    reason_code: str | None
    flags: tuple[str, ...]


@dataclass
class Corpus:
    candidates: list[Candidate] = field(default_factory=list)
    files: list[dict] = field(default_factory=list)
    lines: int = 0
    lines_blank: int = 0
    lines_without_doi: int = 0
    files_undecodable: int = 0

    @property
    def relpaths(self) -> list[str]:
        return [entry["path"] for entry in self.files]


def _same_file(a, b) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def discover(in_root, exclude=()) -> list[Path]:
    """列出语料文件，按相对 POSIX 路径的 UTF-8 字节序排序。"""
    root = Path(str(in_root))
    found = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames:
            child = Path(dirpath) / name
            if guard.reparse_components(child):
                raise guard.GuardError(
                    "E_INPUT_ESCAPES_ROOT", "directory link inside --in: %s" % child
                )
        for name in filenames:
            path = Path(dirpath) / name
            if any(_same_file(path, other) for other in exclude):
                continue
            found.append(path)
    found.sort(key=lambda p: p.relative_to(root).as_posix().encode("utf-8"))
    return found


def scan(in_root, in_parts, exclude=()) -> Corpus:
    """把语料目录跑完 S0–S7，产出候选与统计（不含历史）。"""
    root = Path(str(in_root))
    corpus = Corpus()
    for index, path in enumerate(discover(root, exclude=exclude), start=1):
        guard.validate_input_entry(path, in_parts)
        rel = path.relative_to(root).as_posix()
        data = path.read_bytes()
        digest = guard.sha256_file(path)
        entry = {
            "index": index,
            "path": rel,
            "sha256": digest,
            "bytes": len(data),
            "encoding": None,
            "lines": 0,
            "items": 0,
        }
        try:
            text, encoding = doi_mod.decode_bytes(data)
        except doi_mod.FileUndecodable:
            corpus.files_undecodable += 1
            entry["encoding"] = "undecodable"
            corpus.files.append(entry)
            continue

        entry["encoding"] = encoding
        lines = doi_mod.split_lines(text)
        entry["lines"] = len(lines)
        corpus.lines += len(lines)
        for line_no, raw in enumerate(lines, start=1):
            if raw.strip() == "":
                corpus.lines_blank += 1
                continue
            items = doi_mod.normalize_line(raw)
            if not items:
                corpus.lines_without_doi += 1
                continue
            for occurrence, item in enumerate(items, start=1):
                item_id = "f%04d:l%04d" % (index, line_no)
                if occurrence >= 2:
                    item_id += "#%d" % occurrence
                corpus.candidates.append(
                    Candidate(
                        item_id=item_id,
                        file_index=index,
                        source_file=rel,
                        line_no=line_no,
                        occurrence=occurrence,
                        raw=raw,
                        key=item.key,
                        reason_code=item.reason_code,
                        flags=item.flags,
                    )
                )
                entry["items"] += 1
        corpus.files.append(entry)

    corpus.candidates.sort(key=lambda c: (c.file_index, c.line_no, c.occurrence))
    return corpus
