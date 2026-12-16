from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from ..contracts import ApiFault
from ..contracts import dump_json as dump


TERMINAL = {"finished", "interrupted"}
HANDLE_KEYS = ("run_id", "submission_id", "target", "state", "runtime_instance_id")


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def handle(view):
    return {key: view[key] for key in HANDLE_KEYS}


class Repository:
    def __init__(self, path: Path):
        self.path = path
        self.db = None
        self.owner = None

    def open(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.owner = self.path.with_suffix(self.path.suffix + ".owner").open("a+b")
            self.owner.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.owner.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.db = sqlite3.connect(self.path)
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=FULL;
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    submission_id TEXT UNIQUE NOT NULL,
                    target TEXT NOT NULL,
                    request TEXT NOT NULL,
                    state TEXT NOT NULL,
                    view TEXT NOT NULL,
                    active TEXT,
                    cancellation TEXT,
                    read_only INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS events (
                    run_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    event TEXT NOT NULL,
                    PRIMARY KEY (run_id, sequence)
                );
            """)
            with self.transaction():
                columns = self.db.execute("PRAGMA table_info(runs)").fetchall()
                if not any(column[1] == "read_only" for column in columns):
                    self.db.execute("ALTER TABLE runs ADD COLUMN read_only INTEGER NOT NULL DEFAULT 0")
                    self.db.execute("DROP INDEX IF EXISTS active_target")
                self.db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_target ON runs(target)
                    WHERE read_only=0 AND state IN ('queued', 'running', 'cancelling')""")
        except ApiFault:
            self.close()
            raise
        except (OSError, sqlite3.Error) as exc:
            self.close()
            raise ApiFault("STORAGE_UNAVAILABLE", "Runtime could not open its run ledger") from exc

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        if self.owner is not None:
            self.owner.close()
            self.owner = None

    @contextmanager
    def transaction(self):
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                yield
        except sqlite3.Error as exc:
            raise ApiFault("STORAGE_UNAVAILABLE", "Run ledger write failed") from exc

    def _row(self, column, key):
        try:
            row = self.db.execute(f"SELECT request,view,active,cancellation FROM runs WHERE {column}=?", (key,)).fetchone()
        except sqlite3.Error as exc:
            raise ApiFault("STORAGE_UNAVAILABLE", "Run ledger read failed") from exc
        if row is None:
            return None
        return row[0], json.loads(row[1]), json.loads(row[2] or "null"), json.loads(row[3] or "null")

    def run(self, run_id):
        row = self._row("run_id", run_id)
        if row is None:
            raise ApiFault("NOT_FOUND", "Run was not found", {"run_id": run_id})
        return row

    def submission(self, submission_id, fingerprint=None):
        row = self._row("submission_id", submission_id)
        if row is not None and fingerprint is not None and row[0] != fingerprint:
            raise ApiFault("IDEMPOTENCY_CONFLICT", "Submission has different parameters",
                           {"submission_id": submission_id, "existing_run_id": row[1]["run_id"]})
        return row

    def admit(self, submission_id, target, fingerprint, view, *, read_only=False):
        with self.transaction():
            old = self.submission(submission_id, fingerprint)
            if old is not None:
                return old[1], False
            busy = None if read_only else self.active_run(target)
            if busy:
                raise ApiFault("CONTROL_BUSY", "Target already has a controlling run", {"run_id": busy})
            self.db.execute("""INSERT INTO runs (run_id, submission_id, target, request, state, view, read_only)
                VALUES (?, ?, ?, ?, 'queued', ?, ?)""",
                (view["run_id"], submission_id, dump(target), fingerprint, dump(view), read_only))
            return self._update(view, "run.queued"), True

    def change(self, run_id, event, *, active=..., cancellation=..., **fields):
        with self.transaction():
            _, view, old_active, old_cancel = self.run(run_id)
            view.update(fields)
            return self._update(view, event, old_active if active is ... else active,
                                old_cancel if cancellation is ... else cancellation)

    def _update(self, view, event, active=None, cancellation=None):
        run_id = view["run_id"]
        sequence = self.sequence(run_id) + 1
        item = {
            "event_id": uuid4().hex, "type": event, "source_instance_id": view["runtime_instance_id"],
            "context_ref": view.get("context_ref"), "sequence": sequence, "occurred_at": now(),
            "payload": {"state": view["state"], "phase": view["phase"]},
            "evidence_refs": list(view["evidence_refs"]),
        }
        if view["active_operation_id"]:
            item["operation_id"] = view["active_operation_id"]
        view["last_event_cursor"] = self.cursor(run_id, sequence)
        self.db.execute("INSERT INTO events VALUES (?, ?, ?)", (run_id, sequence, dump(item)))
        self.db.execute("UPDATE runs SET state=?,view=?,active=?,cancellation=? WHERE run_id=?",
                        (view["state"], dump(view), None if active is None else dump(active), dump(cancellation), run_id))
        return view

    def sequence(self, run_id):
        return self.db.execute("SELECT COALESCE(MAX(sequence),0) FROM events WHERE run_id=?",
                               (run_id,)).fetchone()[0]

    @staticmethod
    def cursor(run_id, sequence):
        # This token is opaque to callers and bound to a single persisted run stream.
        return f"{run_id}.{sequence:x}"

    def page(self, run_id, cursor, limit):
        try:
            prefix, sequence = cursor.rsplit(".", 1) if cursor else (run_id, "0")
            start = int(sequence, 16)
            if prefix != run_id or start < 0 or start > self.sequence(run_id):
                raise ValueError
        except ValueError:
            raise ApiFault("CURSOR_EXPIRED", "Cursor is outside this run's event stream") from None
        rows = self.db.execute(
            "SELECT sequence,event FROM events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT ?",
            (run_id, start, limit)).fetchall()
        next_cursor = self.cursor(run_id, rows[-1][0] if rows else start)
        return {"items": [json.loads(row[1]) for row in rows], "next_cursor": next_cursor,
                "coverage": {"status": "complete", "gaps": [], "through_cursor": next_cursor}}

    def active_run(self, target):
        try:
            # Older ledgers stored an empty action as JSON null.
            row = self.db.execute(
                """SELECT run_id FROM runs WHERE target=?
                   AND ((read_only=0 AND state IN ('queued','running','cancelling')) OR active <> 'null')
                   ORDER BY state IN ('queued','running','cancelling') DESC, rowid DESC LIMIT 1""",
                (dump(target),)).fetchone()
        except sqlite3.Error as exc:
            raise ApiFault("STORAGE_UNAVAILABLE", "Run ledger read failed") from exc
        return row[0] if row else None

    def active_operations(self, target):
        if self.db is None:
            raise ApiFault("STORAGE_UNAVAILABLE", "Run ledger is closed")
        try:
            rows = self.db.execute(
                "SELECT active FROM runs WHERE target=? AND active IS NOT NULL AND active <> 'null'",
                (dump(target),),
            ).fetchall()
        except sqlite3.Error as exc:
            raise ApiFault("STORAGE_UNAVAILABLE", "Run ledger read failed") from exc
        return [json.loads(row[0]) for row in rows]

    def unfinished(self):
        return [row[0] for row in self.db.execute(
            "SELECT run_id FROM runs WHERE state IN ('queued','running','cancelling')")]
