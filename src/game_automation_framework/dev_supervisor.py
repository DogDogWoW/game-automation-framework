"""One detached monitor per occupied client directory. The controller owns dev.lock during work."""
import ctypes
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

from .bootstrap import owner_lock
from .contracts import ApiFault
from .dev import Session, birth, read, wait
from . import dev_sandbox as pool_api


class _Process(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("uses", ctypes.c_uint32), ("pid", ctypes.c_uint32),
                ("heap", ctypes.c_size_t), ("fields", ctypes.c_uint32 * 5), ("name", ctypes.c_wchar * 260)]


def _client_pids():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel.CreateToolhelp32Snapshot(2, 0))  # TH32CS_SNAPPROCESS
    if handle.value == ctypes.c_void_p(-1).value:
        raise ctypes.WinError()
    try:
        row = _Process(size=ctypes.sizeof(_Process))
        found = kernel.Process32FirstW(handle, ctypes.byref(row))
        while found:
            if row.name.casefold() == "dnf.exe":
                yield row.pid
            found = kernel.Process32NextW(handle, ctypes.byref(row))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError()
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def _image(pid, *, terminate=False):
    """Pin the original process while verifying its path and creation time."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel.OpenProcess(0x1000 | int(terminate), False, pid))
    if not handle:
        if ctypes.get_last_error() != 87:  # exited after snapshot
            raise ctypes.WinError()
        yield None, None, None
        return
    try:
        name = ctypes.create_unicode_buffer(32768)
        size = ctypes.c_uint32(len(name))
        stamps = [ctypes.c_uint64() for _ in range(4)]
        if (not kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size))
                or not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in stamps))):
            raise ctypes.WinError()
        yield Path(name.value).resolve(), stamps[0].value, handle
    finally:
        kernel.CloseHandle(handle)


def check_vacant(path):
    """Also cover the gap between creating the game process and persisting its PID."""
    expected = path.resolve() / "DNF.exe"
    try:
        for pid in _client_pids():
            with _image(pid) as (image, _, _):
                if image == expected:
                    raise RuntimeError("Sandbox client is still running")
    except OSError as exc:
        raise RuntimeError("Cannot verify client directory occupancy") from exc


def new_clients(path, excluded=()):
    """Return newly observed clients matching one isolated directory."""
    expected = Path(path).resolve()
    ignored = set(excluded)
    found = []
    for pid in _client_pids():
        if pid in ignored:
            continue
        with _image(pid) as (image, stamp, _):
            if image == expected and stamp:
                found.append((pid, stamp))
    return found


def _current(pool, lease):
    row = pool_api.read_lease(pool, lease["version"], lease["sandbox_id"])
    if (not lease.get("lease_id") or row.get("lease_id") != lease["lease_id"]
            or row.get("owner") != lease.get("owner") or row["status"] == "idle"):
        raise RuntimeError("Sandbox lease changed")
    return row


def _verify(session, pool, lease, *, require_live=False):
    row = _current(pool, lease)
    path = pool / row["version"] / str(row["sandbox_id"])
    if (session.borrowed or row["owner"] != session.opt.owner or row["owner"] != session.state.get("owner")
            or row["lease_id"] != session.state.get("sandbox_lease_id")
            or Path(row["instance_root"]) != session.root or session.adapter.version != row["game_version"]
            or row["build"] != session.adapter.build or row["version"] != session.adapter.provider.SANDBOX_VERSION
            or session.cfg.get("client_lease_id") != row["lease_id"] or Path(session.cfg.get("sandbox_path", "")) != path
            or path != Path(session.state.get("sandbox_path", "")) or path.resolve() != path):
        raise RuntimeError("Unverified sandbox owner or directory")
    for name in ("client", "runtime", "server"):
        process = session.owned.get(name, {})
        if require_live and (not row.get(name + "_pid") or not row.get(name + "_birth") or not session.live(name)):
            raise RuntimeError("Batch process identity changed")
        if row.get(name + "_pid") and any(process.get(k) != row[name + "_" + k] for k in ("pid", "birth")):
            raise RuntimeError("Process registration changed")
    if require_live or session.live("client"):
        client = session.owned["client"]
        with _image(client["pid"]) as (image, stamp, _):
            if image != path / "DNF.exe" or stamp != client["birth"]:
                raise RuntimeError("Client image or creation time changed")
    return path


def verify_current(session, pool, lease):
    """A resumed batch must retain all three live processes, unlike cleanup after a crash."""
    return _verify(session, pool, lease, require_live=True)


def _jobs(session):
    """A vanished Runtime may leave unfinished rows. Never force a client exit in that case."""
    from .dev_feedback import connect
    pending = bool(session.state.get("pending_experiment") or session.state.get("recovery"))
    journal = session.root / "room-action.json"
    if journal.exists() and read(journal).get("status") != "confirmed":
        pending = True
    submission = session.state.get("last_submission")
    ledger = session.root / "resident/runs.sqlite3"
    if not ledger.exists():
        return False, pending or bool(submission)
    with connect(ledger) as db:
        active = db.execute("SELECT 1 FROM runs WHERE state NOT IN ('finished','interrupted') LIMIT 1").fetchone()
        if (db.execute("SELECT 1 FROM runs WHERE active IS NOT NULL AND active <> 'null' LIMIT 1").fetchone()
                or submission and not db.execute("SELECT 1 FROM runs WHERE submission_id=?", (submission,)).fetchone()):
            pending = True
    return bool(active and session.live("runtime")), bool(active or pending)


def _finish_client(session, pool, lease):
    path = _verify(session, pool, lease)
    client = session.owned["client"]
    if session.live("runtime") or any(_jobs(session)):
        raise RuntimeError("Cannot force an unconfirmed client exit")
    with _image(client["pid"], terminate=True) as (image, stamp, handle):
        if image != path / "DNF.exe" or stamp != client["birth"]:
            raise RuntimeError("Client identity changed during shutdown")
        _current(pool, lease)
        if not ctypes.WinDLL("kernel32", use_last_error=True).TerminateProcess(handle, 1):
            raise ctypes.WinError()
    wait(lambda: not session.live("client"), 8, "Client exit unconfirmed")
    session.state["forced_client_exit"] = True
    session.save()


def close_owned(session, pool, lease):
    """Called under the instance controller lock. Only the caller releases the lease."""
    from .dev_sandbox_files import archive
    path = _verify(session, pool, lease)
    active, pending = _jobs(session)
    if active:
        raise RuntimeError("Run still in progress")
    if pending:
        session.state["retired"] = True
        session.opt.retire = True
        session.save()
    try:
        session.stop(False)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        timed_out = (str(exc) == "Client close unconfirmed"
                     or isinstance(exc, subprocess.TimeoutExpired) and "close" in exc.cmd)
        if not timed_out or pending:
            raise
        if session.live("client"):
            _finish_client(session, pool, lease)
        session.stop(False)
    if any(session.live(name) for name in ("client", "runtime", "server", "supervisor")):
        raise RuntimeError("Owned process is still running")
    _current(pool, lease)
    check_vacant(path)
    archive(session, path, lease["lease_id"])


def _due(row, now):
    if row["status"] == "waiting":
        if pool_api.expired(row, now):
            return True
        if row.get("renewable"):
            return False
        return any(row.get(name + "_pid") and birth(row[name + "_pid"]) != row.get(name + "_birth")
                   for name in ("client", "server", "runtime"))
    pid = row.get("controller_pid")
    return not (pid and row.get("controller_birth") and birth(pid) == row["controller_birth"])


def _recover_locked(pool, row):
    if not _due(row, time.time()):
        return row["status"]
    root = Path(row["instance_root"])
    if (not root.is_absolute() or root.resolve() != root or root.name != row["instance"]
            or root.parent.name != row["game_version"] or root.parent.parent.name != "instances"):
        raise RuntimeError("Unverified sandbox instance directory")
    path = pool_api.checked(pool, row["version"], str(row["sandbox_id"]))
    registered = any(row.get(name + key) for name in ("client", "server", "runtime") for key in ("_pid", "_birth"))
    if row.get("vacant_only") or not root.exists():
        # Occupancy failed before binding. Never touch a pre-existing instance with that name.
        if registered:
            raise RuntimeError("Missing sandbox instance")
        check_vacant(path)
    else:
        with owner_lock(root / "dev.lock"):
            row = _current(pool, row)
            if not _due(row, time.time()):
                return row["status"]
            if not (root / "machine.json").exists() or row.get("sync_only"):
                if registered or (root / "session.json").exists():
                    raise RuntimeError("Missing sandbox machine configuration")
                check_vacant(path)
            else:
                options = SimpleNamespace(owner=row["owner"], game_version=row["game_version"], skill_dir=None)
                session = Session(root, options)
                if _jobs(session)[0]:
                    return "busy"
                pool_api.update(pool, row, status="closing")
                close_owned(session, pool, row)
                session.state.pop("sandbox_lease_id", None)
                session.save()
    pool_api.release(pool, row)
    return "idle"


def _recover(pool, lease):
    try:
        return {"status": _recover_locked(pool, _current(pool, lease))}
    except ApiFault as exc:
        if exc.code == "CONTROL_BUSY":
            return {"status": "busy"}
        raise
    except Exception as exc:
        reason = str(exc)[:128] if isinstance(exc, RuntimeError) else type(exc).__name__
        try:
            pool_api.update(pool, lease, status="blocked", reason=reason)
        except ValueError:
            reason = "Sandbox lease changed"
        return {"status": "blocked", "reason": reason}


def recover(pool, lease):
    """A live monitor owns the slot exclusively. Reattach only after its lock is gone."""
    try:
        with owner_lock(pool_api.slot_lock(pool, lease["version"], lease["sandbox_id"])):
            result = _recover(pool, lease)
    except ApiFault as exc:
        if exc.code != "CONTROL_BUSY":
            raise
        return {"status": "busy", "reason": "Supervisor active"}
    if result["status"] not in ("blocked", "idle"):
        start(pool, lease)
    return result


def _monitor(pool, version, number, lease_id, launch):
    with owner_lock(pool_api.slot_lock(pool, version, number)):
        row = pool_api.read_lease(pool, version, number)
        if row.get("lease_id") != lease_id:
            return
        pid = os.getpid()
        pool_api.update(pool, row, supervisor_pid=pid, supervisor_birth=birth(pid),
                        supervisor_launch=launch, heartbeat_at=time.time())
        heartbeat = time.monotonic() + 15
        inspect, phase = 0, None
        while True:
            time.sleep(.25)
            row = pool_api.read_lease(pool, version, number)
            if row.get("lease_id") != lease_id or row["status"] in ("idle", "blocked"):
                return
            now = time.monotonic()
            if now >= heartbeat:
                try:
                    pool_api.update(pool, row, heartbeat_at=time.time())
                except ValueError:
                    return  # released between the read and the heartbeat
                heartbeat = now + 15
            if now >= inspect or phase != row["status"]:
                if _recover(pool, row)["status"] in ("idle", "blocked"):
                    return
                phase, inspect = row["status"], now + 30
                if phase == "waiting":
                    left = pool_api.deadline(row) - time.time()
                    if left > 0:
                        inspect = min(inspect, now + left)


def start(pool, lease):
    name, number = lease["version"], lease["sandbox_id"]
    # A Windows venv launches a forwarding executable. Its PID differs from the lock holder.
    launch = uuid4().hex
    command = [sys.executable, "-B", "-m", "game_automation_framework.dev_supervisor",
               str(pool), name, str(number), lease["lease_id"], launch]
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]) + os.pathsep + os.getenv("PYTHONPATH", ""))
    with pool_api.checked(pool, "registry", name, f"{number}.monitor.log").open("ab") as out:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=out, creationflags=flags, env=env)

    def ready():
        if proc.poll() is not None:
            raise RuntimeError("Sandbox supervisor exited before startup")
        row = _current(pool, lease)
        pid = row.get("supervisor_pid")
        return (row.get("supervisor_launch") == launch and pid and row.get("supervisor_birth")
                and birth(pid) == row["supervisor_birth"])

    wait(ready, 15, "Sandbox supervision unavailable")
    return proc


if __name__ == "__main__":
    _monitor(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), sys.argv[4], sys.argv[5])
