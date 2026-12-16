"""Machine-wide client slots. The slot lock belongs to the supervisor."""
from pathlib import Path
from uuid import uuid4
import math
import os
import re
import socket
import subprocess
import time

from .bootstrap import owner_lock
from .contracts import ApiFault
from .dev import birth, read, write
from .dev_instances import serial, ports, preflight

POOL = Path(os.environ.get("GAME_AUTOMATION_POOL", Path.cwd() / ".local" / "sandbox")).absolute()
SCHEMA = 1
RENEW_SECONDS = 600
MAX_LEASE_SECONDS = 3600


def checked(pool, *parts):
    path = pool.joinpath(*parts)
    if ".." in path.parts or not path.is_relative_to(pool) or pool.resolve() != pool.absolute():
        raise ValueError("Unexpected link or path outside the sandbox pool")
    current = pool
    for part in path.relative_to(pool).parts:
        current = current / part
        try:
            attrs = current.lstat()
        except FileNotFoundError:
            break
        if getattr(attrs, "st_reparse_tag", 0) or current.is_symlink():
            raise ValueError("Unexpected link in sandbox pool")
    return path


def slot_lock(pool, version, sandbox_id):
    if not re.fullmatch(r"S[1-9][0-9]*A[1-9][0-9]*[A-Z]?", version) or type(sandbox_id) is not int or sandbox_id < 1:
        raise ValueError("Invalid sandbox version or number")
    return checked(pool, "locks", version, f"{sandbox_id}.lock")


def _file(pool, version, number):
    slot_lock(pool, version, number)
    return checked(pool, "registry", version, f"{number}.json")


def read_lease(pool, version, sandbox_id):
    row = read(_file(pool, version, sandbox_id))
    if (row.get("schema_version"), row.get("version"), row.get("sandbox_id")) != (SCHEMA, version, sandbox_id):
        raise ValueError("Sandbox record does not match its slot")
    return row


def listing(pool, version=None):
    rows = []
    for file in checked(pool, "registry").glob("S*A*/*.json"):
        v = file.parent.name
        if version is not None and v != version:
            continue
        try:
            rows.append(read_lease(pool, v, int(file.stem)))
        except (ValueError, OSError, AttributeError):
            rows.append(dict(version=v, sandbox_id=int(file.stem) if file.stem.isdecimal() else 0,
                             status="blocked", reason="invalid registry record"))
    return sorted(rows, key=lambda r: (r["version"], r["sandbox_id"]))


def allocation(pool):
    return serial(checked(pool, "locks", "allocation.lock"))


def _variant_paths(pool, row):
    version, name = row["version"], str(row["sandbox_id"])
    root = Path(row["instance_root"])
    if (not root.is_absolute() or root.resolve() != root or root.name != row["instance"]
            or root.parent.name != row["game_version"] or root.parent.parent.name != "instances"
            or not re.fullmatch("[0-9a-f]{32}", row["lease_id"])):
        raise ValueError("Unexpected private sandbox location")
    home = root.parents[2]
    return (checked(pool, version, name), checked(home, "slot-cache", version, name),
            checked(home, "slot-cache", version, "original-" + row["lease_id"]))


def enter_variant(pool, lease):
    """Swap only a vacant, exclusively leased slot. Keep the original tree intact."""
    with allocation(pool):
        row = read_lease(pool, lease["version"], lease["sandbox_id"])
        if (row.get("status") != "preparing" or row.get("variant") or
                any(row.get(k) != lease[k] for k in ("lease_id", "owner", "instance_root"))):
            raise ValueError("Inactive or already prepared sandbox")
        path, cached, original = _variant_paths(pool, row)
        cached.parent.mkdir(parents=True, exist_ok=True)
        if original.exists() or (path.exists() and not path.is_dir()):
            raise ValueError("Unexpected sandbox backup")
        row["variant"] = "restore" if path.exists() else "empty"
        write(_file(pool, row["version"], row["sandbox_id"]), row)
        if path.exists():
            path.rename(original)
        if cached.exists():
            cached.rename(path)


def _leave_variant(pool, row, incomplete):
    path, cached, original = _variant_paths(pool, row)
    if row["variant"] == "restore" and not original.exists():
        if not path.is_dir():
            raise RuntimeError("Missing original sandbox")
        return
    if path.exists():
        if incomplete:
            cached = checked(cached.parent, "incomplete-" + row["lease_id"])
        if cached.exists():
            raise RuntimeError("Private sandbox cache occupied")
        path.rename(cached)
    if original.exists():
        original.rename(path)


def deadline(row):
    if row.get("renewable"):
        return min(row["expires_at"], row["hard_deadline"])
    return row["last_activity"] + row.get("idle_seconds", 180)


def expired(row, now):
    return now >= deadline(row)


def renew(pool, lease):
    """Use the persisted deadline, not the caller's possibly stale copy."""
    with allocation(pool):
        row = read_lease(pool, lease["version"], lease["sandbox_id"])
        identity = ("lease_id", "owner", "instance", "instance_root", "game_version", "build")
        if not row.get("lease_id") or any(row.get(k) != lease.get(k) for k in identity):
            raise ValueError("Stale sandbox lease")
        if not row.get("renewable") or row["status"] != "waiting" or row.get("controller_pid"):
            raise ValueError("Only a waiting renewable lease can be extended")
        now = time.time()
        if expired(row, now):
            raise RuntimeError("Batch expired. Wait for recovery")
        row.update(last_activity=now, expires_at=min(now + RENEW_SECONDS, row["hard_deadline"]))
        write(_file(pool, row["version"], row["sandbox_id"]), row)
        return row


def update(pool, lease, **changes):
    if changes.keys() & {"lease_id", "owner", "game_version", "build", "version", "sandbox_id", "instance_root",
                         "framework_root", "knowledge_revision", "instance", "batch_id",
                         "renewable", "expires_at", "hard_deadline"}:
        raise ValueError("Immutable lease identity")
    with allocation(pool):
        row = read_lease(pool, lease["version"], lease["sandbox_id"])
        if not row.get("lease_id") or any(row.get(k) != lease.get(k) for k in ("lease_id", "owner")):
            raise ValueError("Stale sandbox lease")
        if row.get("renewable"):
            if row["status"] == "waiting" and changes.get("status") == "busy" and expired(row, time.time()):
                raise RuntimeError("Batch expired. Wait for recovery")
            if changes.get("status") == "waiting":
                changes.update(controller_pid=None, controller_birth=None)
        incomplete = row["status"] == "preparing"
        row.update(changes)
        if row["status"] == "idle":
            if row.get("variant"):
                _leave_variant(pool, row, incomplete)
            row = {k: row[k] for k in ("schema_version", "version", "game_version", "sandbox_id", "build", "status")}
            row["released_at"] = time.time()
        write(_file(pool, row["version"], row["sandbox_id"]), row)
        return row


def release(pool, lease):
    return update(pool, lease, status="idle")


def _choose(pool, rows, adapter, version, requested):
    used = {r["sandbox_id"] for r in rows if r["version"] == version}
    for row in rows:
        n = row["sandbox_id"]
        if (row["version"] != version or row["status"] != "idle" or row.get("build") != adapter.build
                or row.get("game_version") != adapter.version or requested and requested != n):
            continue
        try:
            with owner_lock(slot_lock(pool, version, n)):
                checked(pool, version, str(n))
                return n, True
        except (ApiFault, ValueError):
            continue
    # Never adopt or overwrite directories without a matching registration.
    folder = checked(pool, version)
    if folder.exists():
        used.update(int(p.name) for p in folder.iterdir() if p.name.isdecimal())
    if requested:
        return None if requested in used else (requested, False)
    n = 1
    while n in used:
        n += 1
    return n, False


def _queue_head(queue, ticket):
    for prior in sorted(queue.glob("*.json")):
        if prior == ticket:
            return True
        data = read(prior)
        if birth(data["pid"]) == data["birth"]:
            return False
        prior.unlink(missing_ok=True)
    return False


def _admit(busy, available, limits, version, cap, total):
    instances = [r for r in busy if not r.get("sync_only")]
    if ((cap and sum(r["version"] == version for r in instances) >= cap)
            or (total and len(instances) >= total)):
        return "instance limit"
    for key, minimum in limits.items():
        reserved = sum(r.get("reserved", {}).get(key, 0) for r in busy)
        if minimum and available[key] - reserved < minimum:
            return key
    return None


def _assign_ports(home, adapter, opt, count, udp, busy, shared):
    if not count:
        return []
    local = home / "registry"
    prior = local / f"{adapter.version}.{opt.instance}.json"
    in_use = [dict(ports=shared)]
    for row in busy:
        in_use.append(dict(ports=row.get("ports", []) + row.get("shared_ports", [])))
    in_use.extend(read(p) for p in local.glob("*.json") if p != prior)
    if not prior.exists():
        return ports(count, in_use, udp)
    assigned = read(prior)["ports"]
    if (not isinstance(assigned, list) or len(assigned) != count
            or any(type(p) is not int or not 1024 <= p <= 65535 for p in assigned) or len(set(assigned)) != count):
        raise ValueError("Instance port plan changed")
    if any(set(assigned).intersection(row["ports"]) for row in in_use):
        return None
    # A stopped fixture may have had a port claimed by an unrelated local process.
    for index, port in enumerate(assigned):
        kind = socket.SOCK_DGRAM if index in udp else socket.SOCK_STREAM
        for address in ("127.0.0.1", "127.0.0.2"):
            with socket.socket(type=kind) as sock:
                try:
                    sock.bind((address, port))
                except OSError:
                    return None
    return assigned


def acquire(pool, home, opt, adapter, cfg, *, sync_only=False):
    """Reserve startup resources, a slot and ports together, before staging any files."""
    version = adapter.require("fixture").SANDBOX_VERSION
    renewable = getattr(opt, "renewable", False) is True
    if renewable and (sync_only or not getattr(opt, "keep_open", False)):
        raise ValueError("Renewable leases require an interactive batch")
    slot_lock(pool, version, opt.sandbox if opt.sandbox is not None else 1)
    if not opt.owner or not re.fullmatch("[a-z0-9][a-z0-9_-]{0,47}", opt.instance):
        raise ValueError("A valid owner and instance are required")
    directory = home / "instances" / adapter.version / opt.instance
    if directory.resolve() != directory.absolute():
        raise ValueError("Unexpected linked instance directory")
    limits = dict(cfg.get("minimum_free", {"disk_mb": 1600, "memory_mb": 3000}))
    if sync_only:
        limits = {"disk_mb": limits.get("disk_mb", 0)}
    if any(key not in {"cpu_idle", "memory_mb", "commit_mb", "gpu_mb", "disk_mb"}
           or type(v) not in (int, float) or not math.isfinite(v) or v < 0 or key == "cpu_idle" and v > 100
           for key, v in limits.items()):
        raise ValueError("Invalid minimum_free budget")
    shared = [cfg[k] for k in ("knowledge_port", "qwen_port") if cfg.get(k)] if not sync_only else []
    from .dev_domain import store
    if not sync_only and store(home) != home:
        shared.append(read(store(home) / "machine.json")["knowledge_port"])
    plan = adapter.provider
    count, udp = (0, ()) if sync_only else (plan.port_plan(home, cfg, opt.profile)
                 if hasattr(plan, "port_plan") else (plan.PORT_COUNT, ()))
    queue = checked(pool, "registry", "queue")
    queue.mkdir(parents=True, exist_ok=True)
    token = uuid4().hex
    pid = os.getpid()
    stamp = birth(pid)
    if not stamp:
        raise RuntimeError("Cannot identify requesting process")
    deadline = time.monotonic() + opt.wait_seconds
    with allocation(pool):
        ticket = queue / f"{time.time_ns()}-{token}.json"
        write(ticket, dict(pid=pid, birth=stamp, version=version))
    try:
        while True:
            # Only the FIFO head samples CPU and GPU. Never hold the registry lock during probes.
            with allocation(pool):
                head = _queue_head(queue, ticket)
                pending = {r["lease_id"] for r in listing(pool) if r.get("reserved")} if head else set()
            if not head:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Sandbox wait expired: queued")
                time.sleep(min(.1, max(0, deadline - time.monotonic())))
                continue
            try:
                available = preflight(pool, limits, measure_only=True)
            except (OSError, RuntimeError, ValueError, IndexError, subprocess.SubprocessError) as exc:
                raise RuntimeError("Resource probe unavailable") from exc
            for key, minimum in limits.items():
                if minimum and key not in available:
                    raise RuntimeError("Resource probe unavailable: " + key)
            with allocation(pool):
                rows = listing(pool)
                busy = [r for r in rows if r.get("lease_id")]
                if any(Path(r["instance_root"]) == directory for r in busy):
                    raise RuntimeError("Instance has an active lease")
                policy = pool / "limits.json"
                total = read(checked(pool, "limits.json")).get("max_instances") if policy.exists() else None
                reason = _admit(busy, available, limits, version, None if sync_only else cfg.get("max_instances"),
                                None if sync_only else total)
                if pending - {r["lease_id"] for r in busy if r.get("reserved")}:
                    # A startup completed during the sample. Re-read actual OS usage.
                    continue
                if not reason:
                    chosen = _choose(pool, rows, adapter, version, opt.sandbox)
                    if not chosen:
                        reason = "requested sandbox unavailable"
                if not reason:
                    number, reused = chosen
                    assigned = _assign_ports(home, adapter, opt, count, udp, busy, shared)
                    if assigned is None or any(set(shared).intersection(r.get("ports", [])) for r in busy):
                        reason = "instance ports unavailable"
                if not reason:
                    now = time.time()
                    row = dict(schema_version=SCHEMA, version=version, sandbox_id=number,
                               framework_root=str(Path(__file__).resolve().parents[2]),
                               knowledge_revision=os.getenv("DNF_KNOWLEDGE_REVISION"),
                               game_version=adapter.version, build=adapter.build, status="reserved",
                               lease_id=token, owner=opt.owner, instance=opt.instance,
                               instance_root=str(directory), batch_id=uuid4().hex, ports=assigned, shared_ports=shared,
                               last_activity=now, heartbeat_at=now, idle_seconds=180, reused=reused,
                               controller_pid=pid, controller_birth=stamp, sync_only=sync_only,
                               reserved=limits, available=available, profile=opt.profile)
                    if renewable:
                        row.update(renewable=True, idle_seconds=RENEW_SECONDS, expires_at=now + RENEW_SECONDS,
                                   hard_deadline=now + MAX_LEASE_SECONDS)
                    file = _file(pool, version, number)
                    file.parent.mkdir(parents=True, exist_ok=True)
                    write(file, row)
                    return row
            if time.monotonic() >= deadline:
                raise RuntimeError("Sandbox wait expired: " + reason)
            time.sleep(min(1, max(0, deadline - time.monotonic())))
    finally:
        with allocation(pool):
            ticket.unlink(missing_ok=True)
