"""Diagnostics facade and persistent evidence references."""

import asyncio
import base64
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from stat import S_ISREG
from threading import Lock, RLock
from uuid import uuid4

from ..contracts import ApiFault
from ._files import anchor, file_bookmark, generation, parse, scan_context, scan_file, source_paths


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _utc(value):
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None


def _coverage(gaps, cursor=None, complete=False):
    return {"status": "partial" if gaps else ("complete" if complete else "unknown"),
            "gaps": gaps, "through_cursor": cursor}


def _gap(reason, instance=None):
    return {"reason": reason, "source_instance_id": instance, "from_cursor": None, "to_cursor": None}


def _page(items, cursor, gaps, *, complete=False):
    return {"items": items, "next_cursor": cursor,
            "coverage": _coverage(gaps, cursor, complete), "limit_reached": cursor is not None}


class Diagnostics:
    def __init__(self, root, sources=()):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.sources = {source["source_ref"]: dict(source) for source in sources}
        if len(self.sources) != len(sources):
            raise ApiFault("INVALID_ARGUMENT", "duplicate diagnostic source_ref")
        self.cursors = OrderedDict()
        self.cursor_lock = Lock()
        self._write_lock = RLock()
        self._writer = None
        self._batch = None
        self.workers = asyncio.Semaphore(4)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS artifacts(
                    ref TEXT PRIMARY KEY, run_id TEXT, kind TEXT NOT NULL, bytes BLOB NOT NULL,
                    media_type TEXT NOT NULL, encoding TEXT NOT NULL, sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operations(
                    seq INTEGER PRIMARY KEY, operation_id TEXT NOT NULL, run_id TEXT NOT NULL,
                    parent_operation_id TEXT, target TEXT NOT NULL, native_action_id TEXT,
                    phase TEXT NOT NULL, detail TEXT NOT NULL, ref TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS operations_id ON operations(operation_id, seq);
                CREATE INDEX IF NOT EXISTS operations_run ON operations(run_id, seq);
                CREATE TABLE IF NOT EXISTS log_refs(
                    ref TEXT PRIMARY KEY, source_ref TEXT NOT NULL, instance TEXT NOT NULL,
                    offset INTEGER NOT NULL, record TEXT NOT NULL
                );
            """)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.root / "evidence.sqlite3")
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        except sqlite3.Error as error:
            raise ApiFault("STORAGE_UNAVAILABLE", "evidence database unavailable") from error
        finally:
            db.close()

    def open_writer(self):
        with self._write_lock:
            if self._writer is not None:
                return
            db = None
            try:
                db = sqlite3.connect(self.root / "evidence.sqlite3", check_same_thread=False)
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
            except sqlite3.Error as error:
                if db is not None:
                    db.close()
                raise ApiFault("STORAGE_UNAVAILABLE", "Evidence writer could not be opened") from error
            self._writer = db

    def close_writer(self):
        with self._write_lock:
            if self._writer is not None:
                self._writer.close()
                self._writer = None

    @contextmanager
    def _write(self):
        with self._write_lock:
            if self._batch is not None:
                yield self._batch
            elif self._writer is None:
                with self._db() as db:
                    yield db
            else:
                try:
                    with self._writer as db:
                        yield db
                except sqlite3.Error as error:
                    raise ApiFault("STORAGE_UNAVAILABLE", "Evidence write failed") from error

    @contextmanager
    def batch(self):
        # A batch only groups synchronous writes on the same call stack.
        with self._write() as db:
            previous, self._batch = self._batch, db
            try:
                yield
            finally:
                self._batch = previous

    async def _background(self, method, p):
        await self.workers.acquire()
        task = asyncio.create_task(asyncio.to_thread(method, p))

        def finish(done):
            self.workers.release()
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finish)
        return await asyncio.shield(task)

    @staticmethod
    def _store(db, ref, run_id, kind, data, media_type, encoding):
        db.execute("INSERT OR IGNORE INTO artifacts VALUES(?,?,?,?,?,?,?,?)",
                   (ref, run_id, kind, data, media_type, encoding, hashlib.sha256(data).hexdigest(),
                    datetime.now(timezone.utc).isoformat()))

    def put(self, *, run_id, kind, data):
        ref = "evidence:" + uuid4().hex
        if isinstance(data, bytes):
            content, media, encoding = data, "application/octet-stream", "base64"
        elif isinstance(data, str):
            content, media, encoding = data.encode(), "text/plain", "utf-8"
        else:
            content, media, encoding = _json(data).encode(), "application/json", "utf-8"
        with self._write() as db:
            self._store(db, ref, run_id, kind, content, media, encoding)
        return ref

    def operation(self, binding, *, run_id, phase, detail):
        ref = "evidence:" + uuid4().hex
        payload = {"binding": binding, "run_id": run_id, "phase": phase, "detail": detail}
        with self._write() as db:
            self._store(db, ref, run_id, "operation", _json(payload).encode(), "application/json", "utf-8")
            db.execute("""INSERT INTO operations(operation_id,run_id,parent_operation_id,target,native_action_id,
                          phase,detail,ref) VALUES(?,?,?,?,?,?,?,?)""",
                       (binding["operation_id"], run_id, binding.get("parent_operation_id"),
                        _json(binding["target"]), binding.get("action_id"), phase, _json(detail), ref))
        return ref

    async def read_artifact(self, p):
        return await self._background(self._read_artifact, p)

    def _read_artifact(self, p):
        reference = p["reference"]
        offset, limit = p.get("offset_bytes", 0), p.get("limit_bytes", 65536)
        if not 0 <= offset or not 1 <= limit <= 65536:
            raise ApiFault("INVALID_ARGUMENT", "invalid evidence byte range")
        with self._db() as db:
            row = db.execute("""SELECT length(bytes) AS size, media_type, encoding, substr(bytes,?,?) AS block
                                FROM artifacts WHERE ref=?""", (offset + 1, max(4, limit), reference)).fetchone()
        if row is None:
            raise ApiFault("NOT_FOUND", "evidence is missing or outside its retention range")
        if offset > row["size"]:
            raise ApiFault("INVALID_ARGUMENT", "evidence offset beyond end")
        block = row["block"][:limit]
        encoding = row["encoding"]
        if encoding == "utf-8":
            if block and block[0] & 0xC0 == 0x80:
                raise ApiFault("INVALID_ARGUMENT", "offset splits a UTF-8 character")
            try:
                data = block.decode("utf-8")
            except UnicodeDecodeError as error:
                if error.reason != "unexpected end of data":
                    raise ApiFault("STORAGE_UNAVAILABLE", "stored UTF-8 evidence is invalid") from error
                if error.start == 0:
                    raise ApiFault("INVALID_ARGUMENT", "byte limit is smaller than the next UTF-8 character") from error
                block = block[:error.start]
                data = block.decode("utf-8")
        else:
            data = base64.b64encode(block).decode("ascii")
        return {"artifact_ref": reference, "media_type": row["media_type"], "encoding": encoding,
                "offset_bytes": offset, "next_offset_bytes": offset + len(block),
                "eof": offset + len(block) == row["size"], "data": data}

    def _cursor(self, token, fingerprint):
        if token is None:
            return None
        with self.cursor_lock:
            entry = self.cursors.get(token)
        if entry is None:
            raise ApiFault("CURSOR_EXPIRED", "diagnostic cursor is no longer retained")
        original, value = entry
        if original != fingerprint:
            raise ApiFault("INVALID_ARGUMENT", "diagnostic query changed")
        return value

    def _remember(self, fingerprint, state):
        with self.cursor_lock:
            token = uuid4().hex
            self.cursors[token] = (fingerprint, state)
            if len(self.cursors) > 128:
                self.cursors.popitem(last=False)
        return token

    @staticmethod
    def _operation_rows(db, run_id=None, operation_id=None):
        clauses = []
        arguments = []
        for field, value in (("run_id", run_id), ("operation_id", operation_id)):
            if value is not None:
                clauses.append(field + "=?")
                arguments.append(value)
        if not clauses:
            return []
        return db.execute("SELECT * FROM operations WHERE " + " AND ".join(clauses) +
                          " ORDER BY seq", arguments).fetchall()

    @staticmethod
    def _request_ids(rows):
        ids = set()
        for row in rows:
            detail = json.loads(row["detail"])
            if isinstance(detail, dict):
                for request_id in detail.get("business_request_ids", ()):
                    if isinstance(request_id, str):
                        ids.add(request_id)
        return ids

    @staticmethod
    def _log_correlation(record, ids):
        matched = sorted(set(record["request_ids"]).intersection(ids))
        return {"grade": "heuristic" if matched else "none",
                "basis": ["business_request_id_without_connection_identity"] if matched else [],
                "matched_keys": matched}

    def _log_ref(self, db, source, instance, offset, raw, record, run_id):
        ref = "log:" + hashlib.sha256(
            _json([source["source_ref"], instance, offset]).encode() + raw).hexdigest()
        raw_ref = "evidence:" + ref[4:]
        try:
            raw.decode("utf-8")
            encoding = "utf-8" if source.get("encoding", "utf-8").lower() == "utf-8" else "base64"
        except UnicodeDecodeError:
            encoding = "base64"
        self._store(db, raw_ref, run_id, "log", raw, "text/plain", encoding)
        result = dict(record, source=source["source"], source_instance_id=instance,
                      log_ref=ref, raw_ref=raw_ref, text_complete=encoding == "utf-8")
        db.execute("INSERT OR IGNORE INTO log_refs VALUES(?,?,?,?,?)",
                   (ref, source["source_ref"], instance, offset,
                    _json(dict(result, correlation=self._log_correlation(result, ())))))
        return result

    @staticmethod
    def _bounded(record, room):
        raw = record["text"].encode()
        if len(raw) <= room:
            return record
        return dict(record, text=raw[:room].decode("utf-8", errors="ignore"), text_complete=False)

    async def describe_sources(self, target):
        return await self._background(self._describe_sources, target)

    def _describe_sources(self, target):
        result = []
        for source in self.sources.values():
            if (source["environment_id"] != target["environment_id"]
                    or source.get("client_instance_id") not in (None, target["client_instance_id"])):
                continue
            state = "unreadable"
            for path in source_paths(source):
                try:
                    with path.open("rb") as handle:
                        if S_ISREG(os.fstat(handle.fileno()).st_mode):
                            state = "available"
                            break
                except OSError:
                    continue
            result.append({"source_ref": source["source_ref"], "source": source["source"], "state": state})
        return result

    async def query_logs(self, p):
        return await self._background(self._query_logs, p)

    def _query_logs(self, p):
        scope = p["scope"]
        run_id, target = scope.get("run_id"), scope.get("target")
        operation_id = p.get("operation_id")
        fingerprint = _json({key: value for key, value in p.items()
                             if key not in {"cursor", "limit_bytes", "limit_records"}})
        previous = self._cursor(p.get("cursor"), fingerprint)
        max_records, room = p.get("limit_records", 200), p.get("limit_bytes", 65536)
        requested = set(p.get("sources", ()))
        explicit_requests = set(p.get("request_ids", ()))
        since, until = (_utc(p.get("from_utc")), _utc(p.get("to_utc")))
        if ("from_utc" in p and since is None or "to_utc" in p and until is None
                or since is not None and until is not None and since > until):
            raise ApiFault("INVALID_ARGUMENT", "log time bounds require ordered, timezone-aware timestamps")
        items = []
        with self._db() as db:
            rows = self._operation_rows(db, run_id, operation_id)
            targets = [json.loads(row["target"]) for row in rows] if run_id else ([target] if target else [])
            sources = [source for source in self.sources.values()
                       if (source["environment_id"] == scope.get("environment_id")
                           or any(source["environment_id"] == value["environment_id"]
                                  and source.get("client_instance_id") in (None, value["client_instance_id"])
                                  for value in targets))
                       and (not requested or source["source"] in requested)]
            unavailable = requested - {source["source"] for source in sources}
            gaps = [_gap("source_unavailable:" + value) for value in sorted(unavailable)]
            ids = self._request_ids(rows) if previous is None else previous[-1]
            if (run_id or operation_id) and not ids and not explicit_requests:
                return _page([], None, gaps + [_gap("log_correlation_unavailable")])
            if not sources:
                return _page([], None, gaps, complete=False)
            if previous is None:
                entries = []
                for source in sources:
                    seen = set()
                    for path in source_paths(source):
                        try:
                            first = file_bookmark(path)
                        except OSError as error:
                            if not isinstance(error, FileNotFoundError) or path == Path(source["path"]):
                                gaps.append(_gap("source_unavailable"))
                            continue
                        if first["generation"] not in seen:
                            entries.append((source["source_ref"], first))
                            seen.add(first["generation"])
                entries = tuple(entries)
                index, bookmark = 0, None
            else:
                entries, index, bookmark, previous_gaps, _ = previous
                gaps.extend(gap for gap in previous_gaps if gap not in gaps)
            # A continuation walks only the retained file windows from the initial query.
            while index < len(entries):
                source_ref, first = entries[index]
                source = self.sources[source_ref]
                window = bookmark if bookmark is not None else first
                try:
                    path = next(candidate for candidate in source_paths(source)
                                if self._is_generation(candidate, window["generation"]))
                    records, position, reason = scan_file(path, window)
                except StopIteration:
                    records, position, reason = [], None, "log_generation_lost"
                except OSError:
                    records, position, reason = [], None, "source_unavailable"
                if reason:
                    gaps.append(_gap(reason, window["generation"]))
                if position is None:
                    index += 1
                    bookmark = None
                    continue
                for offset, raw, header in records:
                    record = parse(raw, header, source.get("encoding", "utf-8"))
                    request_keys = set(record["request_ids"])
                    if explicit_requests and not explicit_requests.intersection(request_keys):
                        continue
                    if ids and not ids.intersection(request_keys):
                        continue
                    timestamp = _utc(record["occurred_at"])
                    if (since or until) and timestamp is None:
                        missing_time = _gap("timestamp_unavailable", position["generation"])
                        if missing_time not in gaps:
                            gaps.append(missing_time)
                        continue
                    if (since and timestamp < since) or (until and timestamp >= until):
                        continue
                    if p.get("levels") and record["level"] not in p["levels"]:
                        continue
                    if p.get("logger") and p["logger"] != record["logger"]:
                        continue
                    if p.get("text") and p["text"] not in record["text"]:
                        continue
                    if len(items) >= max_records or room <= 0:
                        try:
                            with path.open("rb") as handle:
                                if generation(os.fstat(handle.fileno())) != position["generation"]:
                                    raise OSError("log rotated")
                                bookmark = dict(position, offset=offset, anchor=anchor(handle, offset))
                        except OSError:
                            gaps.append(_gap("log_generation_lost", position["generation"]))
                            return _page(items, self._remember(fingerprint, (entries, index + 1, None, tuple(gaps), ids)), gaps)
                        return _page(items, self._remember(fingerprint, (entries, index, bookmark, tuple(gaps), ids)), gaps)
                    record["correlation"] = self._log_correlation(record, ids or explicit_requests)
                    saved = self._log_ref(db, source, position["generation"], offset, raw, record, run_id)
                    items.append(self._bounded(saved, room))
                    room -= len(items[-1]["text"].encode())
                if position["offset"] < position["end"]:
                    return _page(items, self._remember(fingerprint, (entries, index, position, tuple(gaps), ids)), gaps)
                index += 1
                bookmark = None
        # A file slice does not establish retention or temporal coverage outside the scan.
        return _page(items, None, gaps, complete=False)

    @staticmethod
    def _is_generation(path, instance):
        try:
            return generation(path.stat()) == instance
        except OSError:
            return False

    async def read_log_context(self, p):
        return await self._background(self._read_log_context, p)

    def _read_log_context(self, p):
        ref = p["log_ref"]
        before, after = p.get("before", 30), p.get("after", 80)
        fingerprint = _json(["context", ref, before, after])
        state = self._cursor(p.get("cursor"), fingerprint)
        room = p.get("limit_bytes", 65536)
        with self._db() as db:
            if state is None:
                entries, gaps = self._context_records(db, ref, before, after)
                refs, index = tuple(record["log_ref"] for record in entries), 0
            else:
                refs, index, stored_gaps = state
                gaps = list(stored_gaps)
                entries = []
                rows = db.execute("SELECT ref, record FROM log_refs WHERE ref IN (SELECT value FROM json_each(?))",
                                  (_json(refs[index:]),)).fetchall()
                by_ref = {row["ref"]: row["record"] for row in rows}
                for item in refs[index:]:
                    if item not in by_ref:
                        raise ApiFault("CURSOR_EXPIRED", "saved diagnostic context is no longer retained")
                    entries.append(json.loads(by_ref[item]))
            items = []
            for record in entries:
                if room <= 0:
                    break
                items.append(self._bounded(record, room))
                room -= len(items[-1]["text"].encode())
            next_index = index + len(items)
            token = self._remember(fingerprint, (refs, next_index, tuple(gaps))) if next_index < len(refs) else None
            return _page(items, token, gaps, complete=not gaps and token is None)

    def _context_records(self, db, ref, before, after):
        selected = db.execute("SELECT * FROM log_refs WHERE ref=?", (ref,)).fetchone()
        if selected is None:
            raise ApiFault("NOT_FOUND", "log reference is not registered")
        source = self.sources.get(selected["source_ref"])
        retained = json.loads(selected["record"])
        instance = selected["instance"]
        if before == after == 0:
            return [retained], []
        gaps = []
        if source:
            for path in source_paths(source):
                if not self._is_generation(path, instance):
                    continue
                try:
                    records, position, reason = scan_context(path, selected["offset"],
                                                              structured=retained["occurred_at"] is not None)
                except OSError:
                    continue
                if reason:
                    gaps.append(_gap(reason, instance))
                if not position or position["generation"] != instance:
                    continue
                for i, (offset, raw, _) in enumerate(records):
                    if offset != selected["offset"]:
                        continue
                    ref_hash = hashlib.sha256(_json([source["source_ref"], instance, offset]).encode() + raw).hexdigest()
                    if "log:" + ref_hash != ref:
                        break
                    chosen = records[max(0, i - before):i + after + 1]
                    entries = []
                    for record_offset, content, header in chosen:
                        record = parse(content, header, source.get("encoding", "utf-8"))
                        record["correlation"] = self._log_correlation(record, ())
                        entries.append(self._log_ref(db, source, instance, record_offset, content, record, None))
                    if (i < before and position["start"] > 0
                            or i + after >= len(records) and position["offset"] < position["file_end"]):
                        gaps.append(_gap("context_outside_bounded_scan", instance))
                    return entries, gaps
        return [retained], gaps + [_gap("source_context_unavailable", instance)]

    async def get_operation_trace(self, p):
        return await self._background(self._get_operation_trace, p)

    def _get_operation_trace(self, p):
        operation_id = p["operation_id"]
        with self._db() as db:
            root = self._operation_rows(db, operation_id=operation_id)
            if not root:
                raise ApiFault("NOT_FOUND", "operation has no recorded trace")
            run_id = root[0]["run_id"]
            rows = self._operation_rows(db, run_id=run_id)
        descendants = {operation_id}
        children = {}
        for row in rows:
            children.setdefault(row["parent_operation_id"], set()).add(row["operation_id"])
        remaining = [operation_id]
        while remaining:
            found = children.get(remaining.pop(), set()) - descendants
            descendants.update(found)
            remaining.extend(found)
        selected = [row for row in rows if row["operation_id"] in descendants]
        records = [{"operation_id": row["operation_id"], "parent_operation_id": row["parent_operation_id"],
                    "action_id": row["native_action_id"], "phase": row["phase"],
                    "detail": json.loads(row["detail"]), "evidence_ref": row["ref"]} for row in selected]
        ids = self._request_ids(selected)
        known = [{"request_id": value, "correlation": {"grade": "exact",
                  "basis": ["recorded_business_request_id"], "matched_keys": [value]}}
                 for value in sorted(ids)]
        target = json.loads(root[0]["target"])
        log_refs = []
        if known:
            source_ids = [ref for ref, source in self.sources.items()
                          if source["environment_id"] == target["environment_id"] and
                          source.get("client_instance_id", target["client_instance_id"]) == target["client_instance_id"]]
            with self._db() as db:
                saved = db.execute("""
                    SELECT DISTINCT log.record FROM log_refs AS log, json_each(log.record, '$.request_ids') AS ids
                    WHERE log.source_ref IN (SELECT value FROM json_each(?))
                      AND ids.value IN (SELECT value FROM json_each(?))
                    LIMIT 201
                """, (_json(source_ids), _json([value["request_id"] for value in known]))).fetchall()
            for row in saved[:200]:
                record = json.loads(row["record"])
                link = {key: record[key] for key in ("log_ref", "raw_ref", "source_instance_id")}
                link["correlation"] = self._log_correlation(record, ids)
                log_refs.append(link)
        gaps = [] if known else [_gap("no_business_request_link")]
        if known and len(saved) > 200:
            gaps.append(_gap("trace_log_reference_limit"))
        return {"operation_id": operation_id, "run_id": run_id, "target": target,
                "operations": records, "business_requests": known, "related_logs": log_refs,
                "evidence_refs": [record["evidence_ref"] for record in records],
                "coverage": _coverage(gaps)}
