"""Reading existing file logs without changing their write path."""

import hashlib
import os
from pathlib import Path
import re

_HEADER = re.compile(
    rb"^\[?(?P<time>\d{4}-\d{2}-\d{2}[T ][\d:.]+(?:Z|[+-]\d\d:?\d\d)?)\]?\s+"
    rb"(?:\[(?P<level_bracket>[A-Z]+)\]|(?P<level_plain>[A-Z]+))"
    rb"(?:\s+\[(?P<logger>[^\]]+)\])?"
)
_REQUEST = re.compile(r"\b(?:requestId|request_id)\s*[=:]\s*([\w.:-]+)")
_SCAN_BYTES = 256 * 1024
_MAX_RECORD = 1024 * 1024


def source_paths(source):
    return [Path(path) for path in [*source.get("rotated_paths", []), source["path"]]]


def generation(stat):
    return f"{stat.st_dev:x}-{stat.st_ino:x}"


def anchor(handle, offset):
    handle.seek(max(0, offset - 256))
    return hashlib.sha256(handle.read(min(256, offset))).hexdigest()


def _bookmark(handle, stat, offset, end):
    return {"generation": generation(stat), "offset": offset, "end": end,
            "anchor": anchor(handle, offset), "end_anchor": anchor(handle, end)}


def file_bookmark(path):
    with path.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        return _bookmark(handle, stat, 0, stat.st_size)


def scan_context(path, position, *, structured):
    """Read a bounded neighborhood around an already registered physical offset."""
    with path.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        if position >= stat.st_size:
            return (), None, "source_context_unavailable"
        start = max(0, position - _SCAN_BYTES)
        if start:
            handle.seek(start - 1)
            if handle.read(1) != b"\n":
                start += len(handle.readline(position - start))
        end = min(stat.st_size, position + _MAX_RECORD + _SCAN_BYTES)
        bookmark = _bookmark(handle, stat, start, end)
        records, next_position, reason = _scan(handle, bookmark, end - start, structured and start > 0)
        if next_position is not None:
            next_position["start"] = start
            next_position["file_end"] = stat.st_size
        return records, next_position, reason


def scan_file(path, bookmark):
    """Yield complete records in a bounded slice of a frozen file window."""
    with path.open("rb") as handle:
        return _scan(handle, bookmark, _SCAN_BYTES)


def _scan(handle, bookmark, budget, skip_unheaded=False):
    stat = os.fstat(handle.fileno())
    instance = generation(stat)
    offset, end = bookmark["offset"], bookmark["end"]
    if (instance != bookmark["generation"] or stat.st_size < end
            or anchor(handle, offset) != bookmark["anchor"]
            or anchor(handle, end) != bookmark["end_anchor"]):
        return [], None, "log_generation_lost"
    start = offset
    handle.seek(offset)
    records = []
    raw = bytearray()
    record_start = offset
    pending = None
    reason = None
    while offset < end:
        room = min(end - offset, _MAX_RECORD - len(raw) + 1)
        line = handle.readline(room)
        if not line:
            reason = "log_read_interrupted"
            offset = record_start
            raw.clear()
            break
        header = _HEADER.match(line)
        if skip_unheaded and header is None:
            offset += len(line)
            record_start = offset
            continue
        skip_unheaded = False
        if raw and (header or pending is None):
            records.append((record_start, bytes(raw), pending))
            raw.clear()
            record_start = offset
            if offset - start >= budget:
                break
        if not raw:
            pending = header
        if len(raw) + len(line) > _MAX_RECORD:
            reason = "log_record_exceeds_adapter_budget"
            offset = end
            raw.clear()
            break
        raw.extend(line)
        offset += len(line)
    if raw:
        if raw.endswith(b"\n"):
            records.append((record_start, bytes(raw), pending))
        else:
            reason = "log_record_incomplete"
    next_bookmark = dict(bookmark, offset=offset, anchor=anchor(handle, offset))
    if os.fstat(handle.fileno()).st_size < end or anchor(handle, end) != bookmark["end_anchor"]:
        return [], None, "log_generation_lost"
    return records, next_bookmark, reason


def parse(raw, header, encoding):
    text = raw.decode(encoding, errors="replace")
    timestamp = header["time"].decode("ascii") if header else None
    level = (header["level_bracket"] or header["level_plain"]).decode("ascii") if header else None
    logger = header["logger"].decode(encoding, errors="replace") if header and header["logger"] else None
    return {"text": text, "occurred_at": timestamp, "level": level, "logger": logger,
            "request_ids": list(dict.fromkeys(_REQUEST.findall(text)))}
