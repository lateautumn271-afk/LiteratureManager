"""Import explicit DOI sources into the PS-002 queue without external I/O."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from . import doi, queue
from .corpus import Candidate, Corpus
from .history import History

MAX_INPUT_BYTES = 1 << 20
MAX_CANDIDATES = 10_000
FORMATS = ("paste", "txt", "md", "csv", "json")


@dataclass(frozen=True)
class Source:
    name: str
    format: str
    data: bytes

    @classmethod
    def pasted(cls, text: str, name: str = "paste.txt") -> Source:
        return cls(name, "paste", text.encode("utf-8"))


@dataclass(frozen=True)
class Coordinate:
    source: str
    line_no: int | None = None
    json_index: int | None = None


class BatchError(ValueError):
    def __init__(self, code: str, detail: str, coordinate: Coordinate | None = None):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.coordinate = coordinate


@dataclass(frozen=True)
class BatchResult:
    target_library_id: str
    queue: queue.QueueResult
    coordinates: dict[str, Coordinate]
    products: dict[str, bytes]
    verified_archived: str = "NOT_CHECKED"


def _validate_csv_quotes(text: str, source: str) -> None:
    """Reject quotes outside a quoted field using the same dialect as csv.reader."""
    state = "field_start"
    record_line = 1
    for physical_line, line in enumerate(io.StringIO(text, newline=""), 1):
        for char in line:
            if state == "quoted":
                if char == '"':
                    state = "closed_quote"
                continue
            if char in "\r\n":
                state = "field_start"
                record_line = physical_line + 1
            elif char == ",":
                state = "field_start"
            elif char == '"':
                if state == "unquoted":
                    raise BatchError("E_CSV_STRUCTURE", "bare quote in an unquoted field",
                                     Coordinate(source, record_line))
                state = "quoted"
            elif state == "closed_quote":
                raise BatchError("E_CSV_STRUCTURE", "expected a delimiter after a closing quote",
                                 Coordinate(source, record_line))
            else:
                state = "unquoted"
    if state == "quoted":
        raise BatchError("E_CSV_STRUCTURE", "unterminated quoted field", Coordinate(source, record_line))


def _csv_rows(text: str, source: str):
    _validate_csv_quotes(text, source)
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    line = 1
    try:
        headers = next(reader, None)
        headers = [key.strip().casefold() for key in headers] if headers else []
        if not headers or "" in headers or len(set(headers)) != len(headers) or "doi" not in headers:
            raise BatchError("E_CSV_HEADER", "expected a unique DOI column", Coordinate(source, line))
        column = headers.index("doi")
        while True:
            line = reader.line_num + 1
            row = next(reader, None)
            if row is None:
                break
            if not row:
                continue
            coordinate = Coordinate(source, line)
            if len(row) != len(headers):
                raise BatchError("E_CSV_STRUCTURE", "record width differs from the header", coordinate)
            yield line, coordinate, row[column]
    except csv.Error as error:
        raise BatchError("E_CSV_STRUCTURE", str(error), Coordinate(source, line)) from error


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError(f"unsupported JSON constant {value}")


def _json_rows(text: str, source: str):
    try:
        document = json.loads(text, object_pairs_hook=_json_object, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as error:
        raise BatchError("E_JSON_STRUCTURE", error.msg, Coordinate(source, error.lineno)) from error
    except (ValueError, RecursionError) as error:
        raise BatchError("E_JSON_STRUCTURE", str(error), Coordinate(source)) from error
    if isinstance(document, dict):
        yield 1, Coordinate(source), document.get("doi")
        return
    if not isinstance(document, list):
        raise BatchError("E_JSON_STRUCTURE", "expected an object or an array of objects", Coordinate(source))
    for index, row in enumerate(document):
        coordinate = Coordinate(source, json_index=index)
        if not isinstance(row, dict):
            raise BatchError("E_JSON_STRUCTURE", "expected an object in the array", coordinate)
        yield index + 1, coordinate, row.get("doi")


def _field_item(value, coordinate):
    if not isinstance(value, str):
        raw = "" if value is None else json.dumps(value, ensure_ascii=True, separators=(",", ":"))
        return raw, (doi.Item(None, "E_DOI_FIELD_TYPE" if value is not None else "E_DOI_MISSING", ()),)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise BatchError("E_JSON_STRUCTURE", "DOI field contains an invalid Unicode surrogate", coordinate) from error
    if not value.strip():
        return value, (doi.Item(None, "E_DOI_MISSING", ()),)
    if "\r" in value or "\n" in value:
        return value, (doi.Item(None, "E_DOI_FIELD_SHAPE", ()),)
    items = doi.normalize_line(value)
    if len(items) != 1:
        return value, (doi.Item(None, "E_DOI_FIELD_SHAPE", ()),)
    return value, items


def _source_candidates(source: Source, file_index: int, corpus: Corpus, coordinates):
    try:
        text, encoding = doi.decode_bytes(source.data)
    except doi.FileUndecodable as error:
        raise BatchError("E_FILE_UNDECODABLE", str(error), Coordinate(source.name)) from error
    lines = doi.split_lines(text)
    entry = {"index": file_index, "path": source.name, "sha256": hashlib.sha256(source.data).hexdigest(),
             "bytes": len(source.data), "encoding": encoding, "lines": len(lines), "items": 0}
    corpus.files.append(entry)
    corpus.lines += len(lines)
    corpus.lines_blank += sum(not line.strip() for line in lines)

    if source.format in ("csv", "json"):
        parse_rows = _csv_rows if source.format == "csv" else _json_rows
        rows = parse_rows(text, source.name)
    else:
        rows = ((i, Coordinate(source.name, i), line) for i, line in enumerate(lines, 1) if line.strip())

    for ordinal, coordinate, value in rows:
        if source.format in ("csv", "json"):
            raw, items = _field_item(value, coordinate)
        else:
            raw, items = value, doi.normalize_line(value)
            if not items:
                corpus.lines_without_doi += 1
        for occurrence, item in enumerate(items, 1):
            if len(corpus.candidates) >= MAX_CANDIDATES:
                raise BatchError("E_CANDIDATE_LIMIT", "batch exceeds 10,000 candidates", coordinate)
            item_id = f"f{file_index:04d}:l{ordinal:04d}"
            if occurrence > 1:
                item_id += f"#{occurrence}"
            corpus.candidates.append(Candidate(item_id, file_index, source.name, ordinal, occurrence,
                                               raw, item.key, item.reason_code, item.flags))
            coordinates[item_id] = coordinate
            entry["items"] += 1


def ingest(sources: Sequence[Source], *, target_library_id: str,
           histories: Mapping[str, History | None]) -> BatchResult:
    """Return a complete in-memory batch using the explicitly supplied library snapshot."""
    if not isinstance(target_library_id, str) or not target_library_id.strip():
        raise BatchError("E_TARGET_LIBRARY", "provide a target library identifier")
    history = histories.get(target_library_id)
    if not isinstance(history, History):
        raise BatchError("E_HISTORY_UNAVAILABLE", "provide a history snapshot for the target library")

    size = 0
    for source in sources:
        path = PurePosixPath(source.name)
        if (not path.parts or path.is_absolute() or ".." in path.parts
                or any(char in source.name for char in ("\\", ":", "\x00"))):
            raise BatchError("E_SOURCE_NAME", "use a relative POSIX source name")
        if source.format not in FORMATS or not isinstance(source.data, bytes):
            raise BatchError("E_SOURCE_FORMAT", "provide bytes in a supported format", Coordinate(source.name))
        size += len(source.data)
        if size > MAX_INPUT_BYTES:
            raise BatchError("E_INPUT_LIMIT", "batch exceeds 1 MiB of input", Coordinate(source.name))

    corpus = Corpus()
    coordinates = {}
    for index, source in enumerate(sources, 1):
        _source_candidates(source, index, corpus, coordinates)
    if not corpus.candidates:
        raise BatchError("E_NO_ITEMS", "no DOI candidates were found")

    result = queue.build(corpus, history)
    products = {
        queue.QUEUE_JSON: queue.render_queue(result).encode("utf-8"),
        queue.PENDING_TXT: queue.render_pending(result).encode("utf-8"),
        queue.INVALID_TSV: queue.render_invalid(result).encode("utf-8"),
        queue.DUPLICATE_TSV: queue.render_duplicate(result).encode("utf-8"),
    }
    return BatchResult(target_library_id, result, coordinates, products)


def main(argv=None, *, stdin=None, stdout=None, stderr=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", required=True, choices=FORMATS)
    parser.add_argument("--target-library-id", required=True)
    parser.add_argument("--empty-history", required=True, action="store_true",
                        help="explicitly attest that the synthetic history is empty")
    parser.add_argument("--output", choices=("queue", "pending"), default="queue")
    args = parser.parse_args(argv)
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout.buffer if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    try:
        data = stdin.read(MAX_INPUT_BYTES + 1)
        source = Source("paste.txt" if args.format == "paste" else "stdin." + args.format, args.format, data)
        result = ingest([source], target_library_id=args.target_library_id,
                        histories={args.target_library_id: History()})
    except BatchError as error:
        print(error, file=stderr)
        return 2
    product = queue.QUEUE_JSON if args.output == "queue" else queue.PENDING_TXT
    stdout.write(result.products[product])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
