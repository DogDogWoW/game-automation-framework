"""Local Windows development session. One explicit owner and one isolated profile at a time."""
import argparse
import asyncio
import ctypes
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from uuid import uuid4

import httpx

from .bootstrap import owner_lock, serve
from .config import read_settings
from .dev_versions import adapters, deployment, resolve
from .dev_domain import store
from .dev_instances import listing, locate, serial, reservation, release_idle
from .contracts import ApiFault
from .entrypoints.connection import ConnectionFailure, RuntimeClient

ROOT = Path(os.environ.get("DNF_AUTOMATION_ROOT", os.environ.get("GAME_AUTOMATION_ROOT", Path.cwd() / ".local"))).resolve()
MODULE = "game_automation_framework.dev"
MODEL = os.environ.get("GAME_AUTOMATION_MODEL", "local-model")


class DriverFailure(RuntimeError):
    """A Driver error with the original JSON reply retained for recovery."""

    def __init__(self, command, reply):
        error = reply.get("error", {})
        detail = f" (Windows {error['osError']})" if isinstance(error.get("osError"), int) else ""
        super().__init__(f"Driver {command[0]} failed: {error.get('code')}{detail}")
        self.reply = reply
        self.code = error.get("code")


def read(file):
    return json.loads(file.read_text(encoding="utf-8-sig"))


def write(file, data):
    pending = file.with_suffix(".pending")
    pending.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    pending.replace(file)


def birth(pid):
    """Windows creation time rejects PID reuse, including for the detached model."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel.OpenProcess(0x1000, False, pid))
    if not handle:
        if ctypes.get_last_error() == 5:
            raise PermissionError(f"Cannot verify process {pid}")
        return None
    try:
        times = [ctypes.c_uint64() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            raise ctypes.WinError()
        return times[0].value if not times[1].value else None
    finally:
        kernel.CloseHandle(handle)


def wait(readiness, seconds, reason):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = readiness()
            if result:
                return result
        except (FileNotFoundError, json.JSONDecodeError, httpx.HTTPError, ConnectionFailure):
            pass
        time.sleep(.35)
    raise RuntimeError(reason)


def free(port):
    with socket.socket() as listener:
        # Probe the exact interface the knowledge service and Qwen will bind.
        try:
            listener.bind(("127.0.0.1", port))
        except OSError as error:
            raise RuntimeError(f"Local service port unavailable: {port}") from error


class Session:
    def __init__(self, root, options):
        self.root, self.opt = root, options
        self.cfg = read(root / "machine.json")
        self.adapter = resolve(self.cfg, getattr(options, "game_version", None))
        self.cfg = deployment(self.cfg, self.adapter)
        self.home = Path(self.cfg.get("home", root))
        self.knowledge_home = store(self.home)
        if self.knowledge_home != self.home:
            meta = read(self.knowledge_home / "machine.json")
            if meta["game_version"] != self.adapter.version:
                raise ValueError("Knowledge deployment mismatch")
            self.cfg["knowledge_port"] = meta["knowledge_port"]
        self.file = root / "session.json"
        self.state = read(self.file) if self.file.exists() else {}
        self.borrowed = False
        self.owned = self.state.setdefault("processes", {})
        self.endpoint = root / "resident/endpoint.json"
        self.local = dict(os.environ, GAME_DRIVER_LOG_DIR=str(root / "logs"), **getattr(self.adapter.provider, "ENV", {}))

    def save(self):
        self.state["last_used"] = time.time()
        write(self.file, self.state)

    def live(self, key):
        row = self.owned.get(key)
        return bool(row and not row.get("stopped") and row["birth"] and birth(row["pid"]) == row["birth"])

    def track(self, key, pid):
        stamp = birth(pid)
        if not stamp:
            raise RuntimeError(f"{key} exited before registration")
        self.owned[key] = {"pid": pid, "birth": stamp}
        self.save()
        if key in ("client", "runtime", "server") and getattr(self, "lease", None):
            from .dev_sandbox import POOL, update
            self.lease.update(update(POOL, self.lease, **{key + "_pid": pid, key + "_birth": stamp}))

    def spawn(self, key, cmd, cwd=None):
        with (self.root / "logs" / (key + ".log")).open("ab") as log:
            proc = subprocess.Popen(cmd, cwd=cwd or self.root, env=self.local, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW)
        self.track(key, proc.pid)

    def ctl(self, *args):
        proc = subprocess.run([self.cfg["ctl"], *map(str, args)], env=self.local, capture_output=True,
                              encoding="utf-8", timeout=155, creationflags=subprocess.CREATE_NO_WINDOW)
        reply = json.loads(proc.stdout)
        if not reply.get("ok"):
            raise DriverFailure(args, reply)
        return reply["result"]

    def api(self, name, params):
        async def call():
            async with httpx.AsyncClient(trust_env=False) as http:
                client = RuntimeClient(self.endpoint, http, skill_dir=self.opt.skill_dir)
                return await client.call(name, params)
        reply = asyncio.run(call())
        if not reply["ok"]:
            error = reply["error"]
            if name.startswith("start_") and error["code"] == "UNSUPPORTED_CAPABILITY":
                raise ApiFault(error["code"], error.get("message", ""), error.get("details"))
            raise RuntimeError(f"{name}: {reply['error']['code']} {reply['error'].get('message', '')[:180]}")
        return reply["data"]

    def claim(self):
        if not self.opt.owner:
            raise ValueError("Set --owner to a stable unique session ID")
        if self.state.get("owner") != self.opt.owner and any(self.live(k) for k in self.owned):
            # dev.lock is held throughout a run. Sharing never grants lifecycle control.
            if (self.state.get("owner") and getattr(self.opt, "reuse", False) and self.opt.command in ("run", "start")
                    and self.opt.profile and self.opt.profile == self.state.get("profile")
                    and all(self.live(k) for k in ("server", "client", "runtime"))):
                self.borrowed = True
                return
            raise RuntimeError("Another session owns the local services")
        self.state["owner"] = self.opt.owner
        self.save()

    def shared(self, service):
        home = self.knowledge_home if service == "knowledge" else self.home
        with serial(home / "registry/services.lock", timeout=90):
            parent = Session(home, self.opt)
            if not parent.live(service):
                with owner_lock(home / "dev.lock"):
                    parent = Session(home, self.opt)
                    if not parent.live(service) and (not parent.state.get("owner")
                                                     or service == "knowledge" and home != self.home):
                        parent.state["owner"] = self.opt.owner
                    result = getattr(parent, service)()
            else:
                result = getattr(parent, service)()
            if service == "knowledge":
                self.cfg["knowledge_port"] = parent.cfg["knowledge_port"]
            for key in ("DNF_DEV_TOKEN", "DNF_DEV_LOCAL_VERSION", "DNF_DEV_DOMAIN"):
                if key in parent.local:
                    self.local[key] = parent.local[key]
            return result

    def knowledge(self):
        from .knowledge import package_inventory
        if self.knowledge_home != self.root:
            return self.shared("knowledge")
        port = self.cfg["knowledge_port"]
        key = self.root / "knowledge.key"
        if not key.exists():
            if self.live("knowledge"):
                raise RuntimeError("Missing owner credential")
            key.write_text(secrets.token_hex(32), encoding="ascii")
        token = key.read_text(encoding="ascii")
        self.local["DNF_DEV_TOKEN"] = token
        if not self.live("knowledge"):
            free(port)
            principals = self.root / "principals.json"
            write(principals, {"principals": [{"principal_id": "dev", "agent_id": "dev", "roles": ["agent"],
                    "workspace_id": "local", "project_ids": ["dnf-dev"], "scopes": [],
                    "package_ids": ["game.dnf", "framework.core", "driver.core", "game.dnf.local"],
                    "token_sha256": hashlib.sha256(token.encode()).hexdigest()}]})
            self.spawn("knowledge", [sys.executable, "-B", "-m", "automation_knowledge_system.cli", "serve",
                "--port", str(port), "--principals", principals, "--data-dir", self.root / "knowledge",
                "--packages", self.root / "packages",
                *([] if (self.root / "knowledge/knowledge-index.sqlite3").is_file() else ["--build-index"])])
        with httpx.Client(trust_env=False, timeout=3) as http:
            def packages():
                if not self.live("knowledge"):
                    raise RuntimeError("Knowledge startup failed, see knowledge.log")
                result = http.get(f"http://127.0.0.1:{port}/api/v1/packages",
                                  headers={"Authorization": "Bearer " + token}).raise_for_status().json()
                return package_inventory(result)
            data = wait(packages, 40, "Knowledge not ready")
            active = {row["id"]: row["version"] for row in data["items"] if row["active"]}
            self.local["DNF_DEV_LOCAL_VERSION"] = active.get("game.dnf.local", "")
            self.local["DNF_DEV_DOMAIN"] = active.get("game.dnf", "")
            return data

    def qwen(self):
        if self.home != self.root:
            return self.shared("qwen")
        port = self.cfg["qwen_port"]
        if not self.live("qwen"):
            if self.borrowed:
                raise RuntimeError("Owner must start the model before sharing")
            free(port)
            self.spawn("qwen", [self.cfg["llama"], "-m", self.cfg["model"], "-c", "16384", "-np", "1",
                       "--host", "127.0.0.1", "--port", str(port), "--alias", MODEL, "--reasoning", "off",
                       "--sleep-idle-seconds", "600", "--no-webui", "--temp", "0", "-ngl", "99"])
        with httpx.Client(trust_env=False, timeout=3) as http:
            def ready():
                if not self.live("qwen"):
                    raise RuntimeError("Qwen startup failed, see qwen.log")
                data = http.get(f"http://127.0.0.1:{port}/v1/models").raise_for_status().json()
                return any(m["id"] == MODEL for m in data["data"])
            wait(ready, 55, "Local Qwen unavailable")

    def fixture(self, profile):
        if self.state.get("retired"):
            raise ValueError("Retired after an unresolved action. Use a fresh fixture")
        if profile not in self.cfg["profiles"]:
            raise ValueError("Unknown machine profile")
        if self.state.get("profile") != profile and any(self.live(k) for k in ("server", "client", "runtime")):
            raise RuntimeError("Stop the previous owned profile first")
        self.state["profile"] = profile
        self.save()
        if self.borrowed and not all(self.live(k) for k in ("client", "server", "runtime")):
            raise RuntimeError("Shared fixture expired")
        with reservation(self):
            self.adapter.require("server").start_server(self, profile)
        return self.adapter.require("client").bind_client(self, profile)

    def runtime(self, pid):
        config = self.root / "runtime.toml"
        text = runtime_config(self.root, self.cfg, pid, self.state["instance"])
        sources = Path(__file__).parent
        revision = [(str(f.relative_to(sources)), f.stat().st_mtime_ns)
                    for f in sorted(sources.rglob("*")) if f.suffix in (".py", ".json", ".txt")]
        fingerprint = hashlib.sha256((text + repr(revision) + self.local.get("DNF_DEV_LOCAL_VERSION", "")).encode()).hexdigest()
        if self.borrowed and (not self.live("runtime") or self.state.get("config") != fingerprint):
            raise RuntimeError("Owner must refresh the shared Runtime")
        if self.live("runtime") and self.state.get("config") != fingerprint:
            self.stop_runtime()
        if not self.live("runtime"):
            self.endpoint.unlink(missing_ok=True)
            (self.root / "runtime.stop").unlink(missing_ok=True)
            config.write_text(text, encoding="utf-8")
            self.state["config"] = fingerprint
            self.spawn("runtime", [sys.executable, "-B", "-m", MODULE, "--root", self.root, "_serve"])
        def target():
            if not self.live("runtime"):
                raise RuntimeError("Runtime exited, see runtime.log")
            rows = self.api("list_targets", {})["targets"]
            if len(rows) == 1 and rows[0]["target"] == {
                "environment_id": self.adapter.environment, "client_instance_id": self.state["instance"]
            }:
                if rows[0]["control_state"] != "available":
                    raise RuntimeError("Target still in use")
                negotiated = self.api("get_capabilities", {"target": rows[0]["target"], "sections": ["negotiated"]})
                self.adapter.check(negotiated)
                if negotiated["target"] != rows[0]["target"]:
                    raise ValueError("Client identity changed during preflight")
                self.target_description = {**rows[0], **negotiated["negotiated"]}
                return rows[0]
        return wait(target, 35, "Client handshake unavailable")

    def stop_runtime(self, *, retire=False):
        if self.borrowed:
            raise RuntimeError("A shared Runtime cannot be stopped")
        if not self.live("runtime"):
            return
        if self.endpoint.exists():
            for row in self.api("list_targets", {})["targets"]:
                if row["control_state"] != "available":
                    if not retire or self.root == self.home or self.state.get("owner") != self.opt.owner:
                        raise RuntimeError("Target still in use")
                    from .dev_feedback import connect
                    with connect(self.root / "resident/runs.sqlite3") as db:
                        if db.execute("SELECT 1 FROM runs WHERE state NOT IN ('finished','interrupted')").fetchone():
                            raise RuntimeError("Run still in progress")
                    self.state["retired"] = True
                    self.save()
        (self.root / "runtime.stop").touch()
        wait(lambda: not self.live("runtime"), 20, "Runtime has not stopped")

    def stop(self, all_services):
        self.stop_runtime(retire=getattr(self.opt, "retire", False))
        if getattr(self.opt, "retire", False):
            self.state["retired"] = True
            self.save()
        self.adapter.require("client").close_client(self)
        self.adapter.require("server").stop_server(self)
        for name in ("client", "server", "runtime"):
            if name in self.owned and not self.live(name):
                self.owned[name]["stopped"] = True
        self.save()
        if all_services and self.home == self.root:
            if any(r["live"] or r.get("unverified") or r.get("starting_until", 0) > time.time() for r in listing(self.home)):
                raise ValueError("Named instances are still using shared services")
            for name in ("qwen", "knowledge"):
                self.stop_shared(name)
        return self.status()

    def stop_shared(self, name):
        if not self.live(name):
            return
        if not self.opt.owner or self.state.get("owner") != self.opt.owner:
            raise ValueError("Another session owns the shared service")
        row = self.owned[name]
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel.OpenProcess(1, False, row["pid"]))
        if handle:
            try:
                if self.live(name):
                    kernel.TerminateProcess(handle, 0)
            finally:
                kernel.CloseHandle(handle)
        wait(lambda: not self.live(name), 8, name + " still active")
        row["stopped"] = True
        self.save()

    def status(self):
        return {"profile": self.state.get("profile"), "resources": self.cfg.get("resources", "full"), "owned": self.state.get("owner") == self.opt.owner,
                "live": {k: v["pid"] for k, v in self.owned.items() if self.live(k)}}


def runtime_config(root, cfg, pid, instance="fixture"):
    adapter = resolve(cfg)
    return f"""config_version = "1.0"
[machine]
data_root = {json.dumps(str(root / 'resident'))}
[runtime]
xui_enabled = {str(bool(getattr(adapter.provider, "XUI_ENABLED", False))).lower()}
rpc_timeout_ms = 5000
[[targets]]
environment_id = "{adapter.environment}"
game_id = "{adapter.game}"
game_version = "{adapter.version}"
expected_driver = "{adapter.driver}"
expected_build = "{adapter.build}"
expected_instance_id = {json.dumps(instance)}
pipe = '\\\\.\\pipe\\game-driver-{pid}'
[knowledge]
base_url = "http://127.0.0.1:{cfg['knowledge_port']}"
token_env = "DNF_DEV_TOKEN"
project_id = "dnf-dev"
{("inquiry_root = " + json.dumps(cfg["inquiry_root"])) if cfg.get("inquiry_root") else ""}
timeout_ms = 3000
mode = "explicit"
[knowledge.projection_overrides]
"dnf.domain" = "summary"
{chr(10).join(f'"{unit}" = "summary"' for unit in adapter.units)}
[model_profiles.qwen_local]
adapter = "llamacpp_chat"
model = "{MODEL}"
base_url = "http://127.0.0.1:{cfg['qwen_port']}/v1"
stream = false
temperature = 0
reasoning_mode = "off"
context_tokens = 16384
max_output_tokens = 512
max_requests_per_run = 3
max_retries = 1
total_deadline_ms = 24000
"""


def goal_request(session):
    adapter = resolve(session.cfg, getattr(session.opt, "game_version", None))
    return adapter.require("fixture").goal_request(session)


def _blocked(session, adapter, name, missing):
    from .dev_feedback import record
    gap = dict(status="blocked", goal=name, stage="admission", run_id=None, actions=0,
               submitted=False, missing=missing, evidence_refs=[], model_usage=dict(calls=0),
               capability_gaps=[dict(stage="admission", reason="UNSUPPORTED_CAPABILITY", missing=missing)])
    try:
        record(session.root, gap, adapter, getattr(session, "home", None))
    except Exception as error:
        gap["feedback_pending"] = type(error).__name__
    return gap


def run(session, target, request=None):
    opt = session.opt
    adapter = resolve(session.cfg, getattr(opt, "game_version", None))
    p = goal_request(session) if request is None else request
    if "target" in p and p["target"] != target:
        raise ValueError("Target changed")
    p["target"] = target
    p.setdefault("submission_id", uuid4().hex)
    p.setdefault("timeout_ms", 360000 if (p.get("goal_profile") or p.get("test") or {}).get("name") in adapter.long_goals else 180000)
    method = next(("start_" + k for k, field in (("goal", "goal_profile"), ("behavior", "behavior"), ("test", "test"))
                   if field in p), None)
    if not method:
        raise ValueError("Supply a registered behavior, test or goal request")
    field, section = {"start_goal": ("goal_profile", "goal_profiles"), "start_behavior": ("behavior", "behaviors"),
                      "start_test": ("test", "tests")}[method]
    entry = p[field]
    catalog = session.api("get_capabilities", {"target": target, "sections": [section]})
    adapter.check(catalog)
    if catalog["target"] != target:
        raise ValueError("Target identity changed")
    available = any(row["name"] == entry["name"] and row["version"] == entry["version"] for row in catalog[section])
    missing = []
    description = getattr(session, "target_description", None)
    if isinstance(description, dict) and description["target"] == target:
        from .dev_feedback import registry
        registration = registry(adapter.driver).get(method.removeprefix("start_"), entry)
        if registration:
            missing = registration.missing(description, p.get("parameters"))
    if missing or not available:
        return _blocked(session, adapter, entry["name"], missing or [dict(kind=section, name=entry["name"])])
    if p.get("policy_ref", "rules") not in ("rules", "qwen_local"):
        raise ValueError("Only local planning is enabled")
    if p.get("policy_ref") == "qwen_local":
        if p.get("goal_profile", {}).get("name") not in adapter.model_goals:
            raise ValueError("No verified local model candidates for this goal")
        session.qwen()
    if getattr(session, "lease", None) and session.lease.get("renewable"):
        from .dev_sandbox import expired
        if expired(session.lease, time.time()):
            raise RuntimeError("Lease expired before submission")
    checkpoint = getattr(opt, "checkpoint", None)
    if checkpoint:
        checkpoint("admitted", entry["name"])
    previous = session.state.get("last_submission")
    session.state["last_submission"] = p["submission_id"]
    session.save()
    def unbound():
        if previous is None:
            session.state.pop("last_submission", None)
        else:
            session.state["last_submission"] = previous
        session.save()

    if checkpoint:
        try:
            checkpoint("submission_bound", entry["name"], p["submission_id"])
        except Exception:
            unbound()
            raise
    try:
        handle = session.api(method, p)
    except ApiFault as error:
        if error.code != "UNSUPPORTED_CAPABILITY":
            raise
        # Explicit admission refusal, never clear the prior submission on a timeout.
        unbound()
        return _blocked(session, adapter, entry["name"], error.details.get("missing") or
                        [dict(kind=section, name=entry["name"])])
    except ConnectionFailure:
        receipt = session.api("lookup_submission", {"submission_id": p["submission_id"]})
        if receipt["status"] != "known":
            raise RuntimeError("Unresolved submission. Check last_submission before any new writes")
        handle = receipt["run"]
    run_id = handle["run_id"]
    if checkpoint:
        checkpoint("submitted", entry["name"], p["submission_id"], run_id)
    session.state["last_run"] = run_id
    session.save()
    query = {"run_id": run_id, "wait_timeout_ms": 8000, "event_limit": 5}
    while True:
        result = session.api("get_run", query)
        view = result["run"]
        if view["state"] in ("finished", "interrupted"):
            summary = session.api("get_run", {"run_id": run_id, "view": "summary"})
            # Feedback must never cause a completed action to be resubmitted.
            try:
                from .dev_feedback import evidence, record
                if summary["status"] != "passed":
                    errors = evidence(session.root, run_id, "runtime_error")["runtime_error"]
                    if any(e.get("details", {}).get("retire_instance") is True for e in errors):
                        summary["retire_instance"] = session.state["retired"] = True
                        session.save()
                summary["feedback"] = record(session.root, summary, adapter, session.home)
            except Exception as error:
                summary["feedback_pending"] = type(error).__name__
            if opt.full:
                return {**view, "run_id": run_id, "status": summary["status"],
                        **{k: summary[k] for k in ("feedback", "feedback_pending") if k in summary}}
            return summary
        if view.get("last_event_cursor"):
            query["cursor"] = view["last_event_cursor"]


def main(argv=None):
    # Embedded callers may run commands for multiple isolated roots in one process.
    key = "DNF_KNOWLEDGE_CORRECTIONS"
    supplied = key in os.environ
    try:
        return _main(argv)
    finally:
        if not supplied:
            os.environ.pop(key, None)


def _main(argv):
    parser = argparse.ArgumentParser(prog="game-automation-dev", allow_abbrev=False)
    parser.add_argument("command", choices=["versions", "check", "status", "start", "run", "stop", "review", "learn",
                                            "rollback", "gaps", "audit", "packet", "instances", "cost", "_serve",
                                            "sandbox", "batch", "knowledge", "fixed", "compare", "pvf", "research", "mission"])
    from .dev_domain import arguments
    arguments(parser)
    parser.add_argument("operation", nargs="?")
    parser.add_argument("--lease-id")
    parser.add_argument("--renewable", action="store_true", help="Keep an interactive debug slot for explicit renewal")
    parser.add_argument("--sandbox", type=int)
    parser.add_argument("--wait-seconds", type=int, default=180)
    parser.add_argument("--object")
    parser.add_argument("--object-id", type=int)
    parser.add_argument("--name")
    parser.add_argument("--attribute")
    parser.add_argument("--value", type=json.loads)
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--task")
    parser.add_argument("--fresh-after")
    parser.add_argument("--fix-commit")
    parser.add_argument("--review", choices=["local", "flash"], default="local")
    parser.add_argument("--experiment-id")
    parser.add_argument("--game-version")
    parser.add_argument("--instance")
    parser.add_argument("--fixed-client", type=Path)
    parser.add_argument("--fixed-db", type=Path)
    parser.add_argument("--server", type=Path)
    parser.add_argument("--resources", choices=["full", "packet", "equipment", "scenario", "launcher"])
    parser.add_argument("--lab", action="store_true")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--root", default=ROOT, type=Path)
    parser.add_argument("--owner", default=os.getenv("GAME_AUTOMATION_OWNER"))
    parser.add_argument("--reuse", action="store_true", help="Borrow an idle matching profile without stop rights")
    parser.add_argument("--profile")
    parser.add_argument("--request", type=Path)
    parser.add_argument("--goal")
    parser.add_argument("--accept-3170", action="store_true")
    parser.add_argument("--accept-unverified-cost", action="store_true")
    parser.add_argument("--run-id")
    parser.add_argument("--reference-run")
    parser.add_argument("--samples", nargs=3)
    parser.add_argument("--generation", type=int)
    parser.add_argument("--skill-dir", type=Path)
    parser.add_argument("--qwen", action="store_true")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--retire", action="store_true")
    parser.add_argument("--idle-seconds", type=int)
    options = parser.parse_args(argv)
    if options.command != "fixed" and (options.fixed_client or options.fixed_db):
        parser.error("Fixed client and database paths apply only to fixed prepare")
    root = options.root.resolve()
    if options.command == "research":
        from .dev_research import research
        if root == ROOT.resolve() or root.is_relative_to(ROOT.resolve()):
            parser.error("research requires a separate --root")
        result = research(root, options)
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 0
    if options.command == "pvf":
        from automation_knowledge_system.pvf import BUILDS
        from automation_knowledge_system.pvf.inspection import command as inspect_pvf
        if root == ROOT.resolve() or root.is_relative_to(ROOT.resolve()):
            parser.error("pvf requires a separate --root")
        version = options.game_version
        if options.build and options.build != BUILDS.get(version):
            parser.error("Mismatched build")
        if options.operation == "query" and (not options.object or options.reverse and options.object_id is None):
            parser.error("query requires --object and reverse requires --object-id")
        os.environ.setdefault("DNF_KNOWLEDGE_CORRECTIONS", str(root / "corrections.sqlite3"))
        result = inspect_pvf(root, options.operation, version, all_versions=options.all, kind=options.object,
                             code=options.object_id, name=options.name, attribute=options.attribute,
                             value=options.value, reverse=options.reverse)
        if options.operation == "weekly" and result.get("versions"):
            from .dev_domain import inspection_contracts
            from automation_knowledge_system.pvf.inspection import publish
            checks = inspection_contracts(result["versions"])
            publish(root, dict(time=result["time"], contracts=checks), "validators.json")
            for name, contract in checks.items():
                result["versions"][name]["automatic_contracts"] = sum(r["automatic"] for r in contract["goals"])
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok", True) else 1
    if options.command == "compare":
        from .dev_compare import compare, report
        if options.operation == "report":
            print(json.dumps(report(root)))
            return 0
        if options.operation not in ("offline", "live", "resume") or root == ROOT.resolve():
            parser.error("compare offline|live|resume|report requires a separate --root")
        result = asyncio.run(compare(root, live=options.operation != "offline", resume=options.operation == "resume"))
        print(json.dumps(result))
        return 0
    os.environ.setdefault("DNF_KNOWLEDGE_CORRECTIONS", str(root / "shared/corrections.sqlite3"))
    if options.command == "_serve":
        provider = resolve(read(root / "machine.json")).require("verification")
        supplemental = {}
        if os.getenv("DNF_DEV_LOCAL_VERSION"):
            from .dev_feedback import applicable
            supplemental = applicable(Path(read(root / "machine.json").get("home", root)), provider.ADAPTER)
        return asyncio.run(serve(read_settings(root / "runtime.toml"), stop_file=root / "runtime.stop",
                                 verification=provider.verification(root), supplemental_knowledge=supplemental))
    try:
        home = root
        if options.command == "fixed":
            from .dev_fixed import execute
            print(json.dumps(execute(home, options), ensure_ascii=False, separators=(",", ":")))
            return 0
        if options.command == "mission":
            from .dev_mission import mission
            result = mission(home, options)
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            return 0 if result.get("status") in (None, "passed") else 1
        if options.command == "knowledge":
            from .dev_domain import command
            result = command(home, options)
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            return 0
        if options.command != "versions" and not (options.command == "sandbox" and
                options.operation in ("list", "recover") and not options.game_version):
            machine = read(home / "machine.json")
            if len(machine.get("runtime_roots", {})) > 1 and not options.game_version:
                raise ValueError("Specify --game-version for a multi-version configuration")
            options.game_version = resolve(machine, options.game_version).version
        if options.resources or options.lab:
            spec = resolve(read(home / "machine.json"), options.game_version)
            if options.resources and options.resources not in getattr(spec.provider, "RESOURCE_PROFILES", ("full", "equipment", "packet", "scenario")):
                raise ValueError("Unsupported resource profile")
            if options.lab:
                spec.require("packet")
        if options.operation and options.command not in ("batch", "sandbox", "packet"):
            raise ValueError("Unexpected operation")
        if options.command in ("batch", "sandbox", "start", "run"):
            from .dev_batch import execute
            result = execute(home, options)
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            return 1 if result.get("status") in ("blocked", "failed", "unknown", "interrupted") else 0
        if options.instance:
            root = locate(home, options)
        elif options.command in ("start", "run", "packet") and read(home / "machine.json").get("versions"):
            raise ValueError("Use --instance with a multi-version configuration")
        if options.idle_seconds is not None:
            if options.command != "stop":
                raise ValueError("--idle-seconds only applies to stop")
            result = {"stopped": release_idle(home, options)}
        elif options.command == "instances":
            rows = [r for r in listing(home) if not options.game_version or r["version"] == options.game_version]
            result = {"instances": rows, "shared_users": sum(bool(r["live"]) for r in rows)}
        elif options.command == "versions":
            result = [a.describe() for a in adapters().values()]
        elif options.command == "review":
            from .dev_feedback import review
            result = review(root, options.run_id or read(root / "session.json")["last_run"])
        elif options.command == "audit":
            from .dev_gaps import audit
            result = audit(home, resolve(read(root / "machine.json"), options.game_version),
                           instance=root if options.instance else None, gap_id=options.task,
                           fix_commit=options.fix_commit, run_id=options.run_id)
        elif options.command == "gaps":
            adapter = resolve(read(root / "machine.json"), options.game_version)
            fields = ("goal", "stage", "actual", "status", "module", "run_id", "regression", "count",
                      "first_seen", "last_seen", "missing", "fix_commit", "condition", "instance")
            result = [dict(id=key, **{k: gap.get(k) for k in fields})
                      for path in sorted((home / "feedback").glob(adapter.driver + ".*.json"))
                      for key, gap in read(path).items() if gap.get("version") == adapter.build]
        elif options.command == "status":
            result = Session(root, options).status()
        elif options.command == "check":
            cfg = read(root / "machine.json")
            adapter = resolve(cfg, options.game_version)
            cfg = deployment(cfg, adapter)
            provider = adapter.require("fixture")
            profile_config = provider.profile_config
            if options.profile and options.profile not in cfg["profiles"]:
                raise ValueError("Unknown fixture profile")
            explicit = getattr(provider, "EXPLICIT_CHECK_PROFILES", ())
            profiles = (options.profile,) if options.profile else (
                name for name in cfg["profiles"] if options.all or name not in explicit)
            result = {"version": adapter.version, "tools": {key: Path(cfg[key]).is_file() for key in ("ctl", "server", "llama", "model", "python")},
                      **provider.check_tools(root, cfg),
                      "skill": bool(options.skill_dir and all((options.skill_dir / f).is_file()
                                                             for f in ("SKILL.md", "knowledge.toml"))),
                      "profiles": {p: profile_config(root, p) for p in profiles}}
        else:
            with owner_lock(root / "dev.lock"):
                session = Session(root, options)
                if (options.lease_id or session.state.get("sandbox_lease_id")) and options.command in ("stop", "packet"):
                    from .dev_batch import control
                    result = control(session)
                    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
                    return 0
                session.claim()
                if options.command == "stop" and session.borrowed:
                    raise ValueError("A borrower cannot stop an instance")
                if options.command == "cost":
                    if not options.instance or not options.samples:
                        raise ValueError("cost requires --instance and --samples BASELINE CACHE LIGHT")
                    result = session.adapter.require("resources").compare_cost(session)
                elif options.command == "packet":
                    if options.operation not in ("capabilities", "preview", "submit", "status", "cancel", "compare"):
                        raise ValueError("Specify packet operation")
                    result = session.adapter.require("packet").experiment(session)
                elif options.command == "stop":
                    result = session.stop(options.all)
                elif options.command in ("learn", "rollback"):
                    from .dev_feedback import index, receipt, record
                    if options.command == "learn":
                        result = {"feedback": record(root, receipt(root, options.run_id or session.state["last_run"]), session.adapter, session.home)}
                    else:
                        engine = index(home)
                        if options.generation not in [g["generation"] for g in engine.status()["generations"]]:
                            raise ValueError("Unknown local generation")
                        from automation_knowledge_system.development import writer
                        with writer(store(home) / "knowledge"):
                            result = engine.rollback(options.generation)
        if options.instance and isinstance(result, dict):
            result["instance"] = options.instance
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 0
    except (ApiFault, httpx.HTTPError, ConnectionFailure, OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)[:280]}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
