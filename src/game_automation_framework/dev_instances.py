"""Short registry transactions. Each environment owns a separate control lock."""
from contextlib import contextmanager, ExitStack
import ctypes
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
from uuid import uuid4

from .bootstrap import owner_lock
from .contracts import ApiFault
from .dev_versions import deployment, resolve


@contextmanager
def serial(path, timeout=45):
    end = time.monotonic() + timeout
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(owner_lock(path))
                break
            except ApiFault:
                if time.monotonic() >= end:
                    raise
                time.sleep(.1)
        yield


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def listing(home):
    from .dev import birth
    rows = []
    for path in sorted((home / "registry").glob("*.json")):
        row = read(path)
        state = home / "instances" / row["version"] / row["instance"] / "session.json"
        data = read(state) if state.exists() else {}
        live, unverified = {}, []
        for name, proc in data.get("processes", {}).items():
            if proc.get("stopped"):
                continue
            try:
                if proc["birth"] and birth(proc["pid"]) == proc["birth"]:
                    live[name] = proc["pid"]
            except PermissionError:
                # A protected process may have reused an old PID. Never claim or stop it.
                unverified.append(name)
        rows.append(dict(row, live=live, owner=data.get("owner", row["owner"]),
                         retired=bool(data.get("retired")),
                         unverified=unverified, busy=bool(unverified or data.get("pending_experiment") or data.get("recovery")),
                         last_used=data.get("last_used", row["created"])))
    return rows


def ports(count, rows, udp=()):
    used = {p for row in rows for p in row["ports"]}
    result = []
    for _ in range(max(128, 4 * count)):
        mode = socket.SOCK_DGRAM if len(result) in udp else socket.SOCK_STREAM
        with socket.socket(type=mode) as a, socket.socket(type=mode) as b:
            a.bind(("127.0.0.1", 0))
            port = a.getsockname()[1]
            if port in used:
                continue
            try:
                b.bind(("127.0.0.2", port))
            except OSError:
                continue
            result.append(port)
            used.add(port)
            if len(result) == count:
                return result
    raise ValueError("No available loopback ports")


def preflight(home, limits, *, measure_only=False):
    available = {"disk_mb": shutil.disk_usage(home).free // 1048576}
    if hasattr(ctypes, "windll"):
        data = (ctypes.c_ulonglong * 8)()
        data[0] = ctypes.sizeof(data)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(data)):
            available["memory_mb"] = data[2] // 1048576
            available["commit_mb"] = data[4] // 1048576
        if limits.get("gpu_mb"):
            text = subprocess.check_output(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                                           timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
            available["gpu_mb"] = int(text.splitlines()[0])
        if limits.get("cpu_idle"):
            def sample():
                values = [ctypes.c_ulonglong() for _ in range(3)]
                if not ctypes.windll.kernel32.GetSystemTimes(*[ctypes.byref(v) for v in values]):
                    raise RuntimeError("CPU unavailable")
                return [v.value for v in values]
            first = sample()
            time.sleep(.2)
            idle, kernel, user = [b - a for a, b in zip(first, sample())]
            available["cpu_idle"] = 100 * idle // max(1, kernel + user)
    if measure_only:
        return available
    for key, minimum in limits.items():
        if minimum and available.get(key, -1) < minimum:
            raise RuntimeError("Insufficient resources: " + key)
    return available


def match(rows, adapter, opt):
    for row in sorted(rows, key=lambda r: r["owner"] != opt.owner):
        if (row["version"] == adapter.version and row["build"] == adapter.build
                and row["driver"] == adapter.driver and row["ready"] and not row["busy"] and not row["retired"]
                and row["profile"] == opt.profile and row["lab"] == opt.lab
                and row["resources"] in (opt.resources or "full", "full")
                and (not getattr(opt, "no_cache", False) or row.get("cache") is False)
                and {"server", "client", "runtime"} <= row["live"].keys()
                and (row["owner"] == opt.owner or opt.reuse)):
            return row


def locate(home, opt, registry=None):
    from .dev import write
    cfg = read(home / "machine.json")
    adapter = resolve(cfg, opt.game_version, registry=registry)
    cfg = deployment(cfg, adapter)
    # A request to rejoin a batch supplies a lease id but no new slot reservation.
    needs_slot = getattr(opt, "lease_id", None) or hasattr(adapter.provider, "SANDBOX_VERSION")
    can_create = (opt.command in ("start", "run") and opt.profile and opt.owner
                  and (not needs_slot or getattr(opt, "sandbox_path", None)))
    fixed = opt.command == "fixed"
    if fixed:
        can_create = opt.operation == "prepare" and opt.fixed_client and opt.fixed_db and opt.owner and opt.profile
    if opt.instance == "auto":
        if not can_create:
            raise ValueError("Auto selection requires a profile and owner")
        adapter.require("fixture")
        profile = getattr(adapter.provider, "select_profile", None)
        if profile:
            opt.resources = profile(home, opt)
        chosen = match(listing(home), adapter, opt)
        if chosen:
            opt.instance = chosen["instance"]
            opt.resources = chosen["resources"]
        else:
            opt.instance = "auto-" + uuid4().hex[:12]
    name = opt.instance
    if not re.fullmatch("[a-z0-9][a-z0-9_-]{0,47}", name):
        raise ValueError("Use lowercase ASCII instance names")
    directory = home / "instances" / adapter.version / name
    if directory.resolve() != directory.absolute():
        raise ValueError("Instance outside development home")
    record = home / "registry" / f"{adapter.version}.{name}.json"
    with serial(home / "registry/index.lock"):
        rows = listing(home)
        if record.exists():
            row = read(record)
            adapter.check(row)
            if bool(row.get("fixed_client")) != fixed:
                raise ValueError("Fixed and managed instances must use different names")
            if row["version"] != adapter.version or row["instance"] != name:
                raise ValueError("Wrong instance registration")
            if getattr(opt, "reserved_ports", None) and row["ports"] != opt.reserved_ports:
                raise ValueError("Reserved instance ports changed")
            if opt.profile and opt.profile != row["profile"]:
                raise ValueError("Instance profile mismatch")
            if opt.resources and opt.resources != row["resources"]:
                raise ValueError("Resource profile mismatch")
            if opt.lab and not row["lab"]:
                raise ValueError("Start a separate --lab instance")
            if (directory / "machine.json").exists():
                machine = read(directory / "machine.json")
                if machine.get("game_version", adapter.version) != adapter.version:
                    raise ValueError("Wrong instance version")
                if getattr(opt, "server", None) and Path(machine["server"]).resolve() != opt.server.resolve():
                    raise ValueError("Named server does not match --server")
                if getattr(opt, "no_cache", False) and machine.get("cache"):
                    raise ValueError("Existing instance has cache enabled")
                return directory
            if not can_create or row["owner"] != opt.owner or row["ready"]:
                raise ValueError("Instance configuration missing or provisioning in progress")
        else:
            if not can_create:
                raise ValueError("Start a named fixture with --profile and --owner first")
            if directory.exists():
                raise ValueError("Unregistered instance directory")
            provider = adapter.require("fixture")
            active = sum(bool(r["live"] or r.get("unverified")) or r.get("starting_until", 0) > time.time() for r in rows)
            if cfg.get("max_instances") and active >= cfg["max_instances"]:
                raise RuntimeError("Instance limit reached")
            count, udp = (provider.port_plan(home, cfg, opt.profile) if hasattr(provider, "port_plan")
                          else (provider.PORT_COUNT, ()))
            row = dict(version=adapter.version, driver=adapter.driver, build=adapter.build, instance=name,
                       profile=opt.profile, resources=opt.resources or "full", owner=opt.owner,
                       lab=opt.lab, cache=not getattr(opt, "no_cache", False), created=time.time(), ready=False, starting_until=time.time() + 180,
                       ports=getattr(opt, "reserved_ports", None) or ports(count, rows, udp))
            if fixed:
                row["fixed_client"] = str(opt.fixed_client)
            if len(row["ports"]) != count or any(set(row["ports"]).intersection(r["ports"]) for r in rows):
                raise ValueError("Reserved instance ports changed")
            write(record, row)
    with serial(directory / "dev.lock"):
        if any(child.name != "dev.lock" for child in directory.iterdir()):
            raise ValueError("Refusing to overwrite an existing fixture")
        try:
            row["available"] = getattr(opt, "reserved_available", None) or preflight(
                home, cfg.get("minimum_free", {"disk_mb": 1600, "memory_mb": 3000}))
            adapter.require("fixture").provision(home, directory, row["profile"], row["ports"], opt)
            row["ready"] = True
        finally:
            with serial(home / "registry/index.lock"):
                row["starting_until"] = 0
                write(record, row)
    return directory


@contextmanager
def reservation(session):
    from .dev import write
    home = session.home
    if home == session.root or not session.opt.profile or session.opt.command not in ("start", "run"):
        yield
        return
    file = home / "registry" / f"{session.adapter.version}.{session.root.name}.json"
    with serial(home / "registry/index.lock"):
        row = read(file)
        if not session.live("server"):
            limit = read(home / "machine.json").get("max_instances")
            others = [r for r in listing(home) if (r["version"], r["instance"]) != (row["version"], row["instance"])]
            if limit and sum(bool(r["live"] or r.get("unverified")) or r.get("starting_until", 0) > time.time() for r in others) >= limit:
                raise RuntimeError("Instance limit reached")
            row["starting_until"] = time.time() + 420
            write(file, row)
    try:
        yield
    finally:
        with serial(home / "registry/index.lock"):
            row["starting_until"] = 0
            write(file, row)


def release_idle(home, opt):
    from .dev import Session
    if not opt.owner or opt.idle_seconds < 1 or opt.instance or opt.all:
        raise ValueError("Use stop --idle-seconds N --owner OWNER")
    stopped = []
    for row in listing(home):
        if ((opt.game_version and row["version"] != opt.game_version) or row["owner"] != opt.owner
                or row.get("fixed_client") or row["busy"] or not row["live"] or time.time() - row["last_used"] < opt.idle_seconds):
            continue
        directory = home / "instances" / row["version"] / row["instance"]
        try:
            with owner_lock(directory / "dev.lock"):
                session = Session(directory, opt)
                if (session.state.get("owner") == opt.owner and not session.state.get("sandbox_lease_id")
                        and not session.state.get("recovery")
                        and not session.state.get("pending_experiment")
                        and time.time() - session.state.get("last_used", time.time()) >= opt.idle_seconds):
                    session.stop(False)
                    stopped.append([row["version"], row["instance"]])
        except ApiFault as exc:
            if exc.code != "CONTROL_BUSY":
                raise
    return stopped
