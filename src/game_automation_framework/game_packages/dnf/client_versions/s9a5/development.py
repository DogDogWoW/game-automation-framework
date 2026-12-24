"""Local S9A5 deployment."""
from pathlib import Path
import subprocess
import sys

from game_automation_framework import dev_sandbox_files as files
from game_automation_framework.dev import DriverFailure, free, read, wait, write
from game_automation_framework.dev_supervisor import new_clients
from game_automation_framework.dev_versions import VersionAdapter, deployment
from . import CLIENT_BUILD
from .verification import Fixture as verification
from . import regression
from .experiment import experiment
from .costs import compare_cost

ADAPTER = VersionAdapter(
    "dnf", "S9A5", "s9a5", CLIENT_BUILD,
    ("driver", "server", "client", "fixture", "verification", "knowledge", "packet", "resources"),
    sys.modules[__name__],
    tuple("dnf.s9a5." + u for u in "inventory wear lifecycle rooms quests story workshop recovery".split()),
    ("s9a5.ensure_main",), ("s9a5.progress_mainline",))
ENV = {"GAME_DRIVER_S9A5_ROOM_TEST": "1"}
SANDBOX_VERSION = ADAPTER.version


def check_tools(root, cfg):
    return {"settlement_reader": (root / "settlement-window.exe").is_file()}


def profile_config(root, profile):
    base = root / profile
    cfg = read(root / "machine.json")
    sandbox = cfg.get("sandbox_path")
    client = files.slot(sandbox, SANDBOX_VERSION) if sandbox else Path(cfg.get("fixed_client", root / "client"))
    config = read(base / "server.json")
    launch = read(base / "launch.json")["launch"]
    args = launch["args"][0].split("?")
    ports = [config[k] for k in ("directory", "ordinary", "gm", "island")]
    if (len(set(ports)) != 4 or min(ports) < 1024 or args[1] not in ("127.0.0.1", "127.0.0.2")
            or int(args[2]) != ports[0] or launch.get("mode") != ("visible_no_activate" if sandbox or cfg.get("fixed_client") else "background")
            or Path(launch["command"]).resolve() != (client / "DNF.exe").resolve()
            or Path(config["run_directory"]).resolve() != base.resolve()
            or Path(config["database"]).resolve() != (base / "fixture.sqlite3").resolve()
            or not (base / "fixture.sqlite3").is_file() or not base.resolve().is_relative_to(root.resolve())):
        raise ValueError("Not an isolated development fixture")
    return ports


def goal_request(session):
    opt = session.opt
    if opt.request:
        return read(opt.request)
    actor = session.cfg["profiles"][opt.profile]
    params = {"character": actor["character"]}
    if opt.goal in ("s9a5.ensure_main", "s9a5.verify_wearables"):
        args = actor.get("goal_parameters", {}).get(opt.goal) or getattr(opt, "batch_parameters", None)
        if not args:
            raise ValueError("Supply exact approved slot parameters via --request or profile.goal_parameters")
        params.update(args, character=actor["character"], character_id=actor["character_id"])
        return {"goal_profile": {"name": opt.goal, "version": "1.0"}, "parameters": params}
    if opt.goal != "s9a5.ensure_town":
        params["character_id"] = actor["character_id"]
    if opt.goal == "s9a5.run_dungeon" and opt.profile == "ordinary":
        params.update(dungeon_id=100003221, difficulty_index=0)
    elif opt.goal == "s9a5.progress_mainline" and opt.profile == "story":
        params["quest_id"] = 3169
        if opt.accept_3170:
            params["accept_3170"] = True
    elif opt.goal != "s9a5.ensure_town":
        raise ValueError("Use a matching goal profile or supply a request file with exact parameters")
    if opt.goal in ("s9a5.run_dungeon", "s9a5.progress_mainline") and getattr(opt, "accept_unverified_cost", False):
        params["accept_unverified_cost"] = True
    return {"goal_profile": {"name": opt.goal, "version": "1.0"}, "parameters": params}


def resources(session):
    cfg = session.cfg
    env = {"DNF_RESOURCE_PROFILE": cfg.get("resources", "full")}
    if cfg.get("resource_trace") is True:
        env["DNF_RESOURCE_TRACE"] = "1"
    if cfg.get("cache"):
        env["DNF_RESOURCE_CACHE"] = str(session.home / "shared/resource-cache" / ADAPTER.version)
    return env


def start_server(self, profile):
    base = self.root / profile
    ports = profile_config(self.root, profile)
    if not self.live("server"):
        if self.live("client"):
            raise RuntimeError("Client lost its server. Stop this fixture before recovery")
        for port in ports:
            free(port)
        for name in ("DNF_RESOURCE_CACHE", "DNF_RESOURCE_PROFILE", "DNF_RESOURCE_TRACE",
                     "DNF_LAB_KEY", "DNF_LAB_ROOT"):
            self.local.pop(name, None)
        self.local.update(resources(self))
        if self.cfg.get("lab"):
            import secrets
            key = secrets.token_hex(32)
            (base / "lab.key").write_text(key, encoding="ascii")
            self.local.update(DNF_LAB_KEY=key, DNF_LAB_ROOT=str(base))
        self.spawn("server", [self.cfg["server"], "serve", base / "server.json"], base)
        self.local.pop("DNF_LAB_KEY", None)
        self.local.pop("DNF_LAB_ROOT", None)

    def ready():
        if not self.live("server"):
            raise RuntimeError("Debug server exited")
        status = read(base / "ready.json")
        return status["pid"] == self.owned["server"]["pid"] and all(
            status[k] == p for k, p in zip(("directory", "ordinary", "gm", "island"), ports))
    wait(ready, 180, "Debug server readiness mismatch")


def _allow_manual_foreground(data):
    """An operator may focus a fixed client before the launch script finishes."""
    changed = False
    for step in data.get("steps", ()):
        if step.get("method") != "state" or not step.get("assert"):
            continue
        checks = step["assert"]
        keep = [check for check in checks if not (
            check.get("path") == "/snapshot/details/client_window/foreground" and check.get("equals") is False)]
        if len(keep) != len(checks):
            step["assert"] = keep
            changed = True
    return changed


def bind_client(self, profile):
    base = self.root / profile
    pending = self.state.get("client_pending")
    if pending and not self.live("client"):
        self.state.pop("client_pending", None)
        self.save()
        pending = None
    launching = not self.live("client")
    fresh = launching and pending is None
    starting = fresh or pending is not None
    if fresh:
        if self.live("runtime"):
            self.stop_runtime()
        if self.cfg.get("client_lease_id"):
            local = files.task_dir(self.root, self.cfg["client_lease_id"])
            self.local.update(LOCALAPPDATA=str(local), GAME_DRIVER_LOG="1")
        launch = base / "launch.json"
        if self.cfg.get("fixed_client"):
            data = read(launch)
            if _allow_manual_foreground(data):
                write(launch, data)
        executable = Path(self.cfg.get("fixed_client") or self.cfg["sandbox_path"]) / "DNF.exe"
        before = {pid for pid, _ in new_clients(executable)}
        try:
            pid = self.ctl("start", launch)["launchedPid"]
        except DriverFailure as error:
            summary = (error.reply.get("error") or {}).get("summary") or {}
            reported = summary.get("launchedPid")
            candidates = new_clients(executable, before)
            if isinstance(reported, int):
                candidates = [item for item in candidates if item[0] == reported]
            if len(candidates) != 1:
                raise
            pid, _ = candidates[0]
            self.track("client", pid)
            self.state["client_pending"] = {
                "pid": pid, "birth": self.owned["client"]["birth"], "code": error.code}
            self.save()
            raise
        self.track("client", pid)
        self.state["client_pending"] = {
            "pid": pid, "birth": self.owned["client"]["birth"]}
        self.save()
    pid = self.owned["client"]["pid"]
    info = self.ctl("--pid", pid, "info")
    ADAPTER.check(info)
    instance = self.ctl("--pid", pid, "ping")["instanceId"]
    if not starting and instance != self.state["instance"]:
        raise RuntimeError("Shared client changed")
    self.state["instance"] = instance
    self.save()
    if starting and (self.cfg.get("sandbox_path") or self.cfg.get("fixed_client")):
        def window():
            if not self.live("client"):
                raise RuntimeError("Test client exited before window readiness")
            snapshot = self.ctl("--pid", pid, "state")["snapshot"]
            state = snapshot.get("details", {}).get("client_window") or {}
            if (state.get("visible") is True and state.get("onScreen") is True
                    and (self.cfg.get("fixed_client") or state.get("foreground") is False)):
                return {k: state.get(k) for k in ("visible", "onScreen", "foreground", "ready")}
        self.state["window"] = wait(window, 90, "S9A5 window not ready for the selected launch mode")
    if starting:
        self.state.pop("client_pending", None)
        self.save()
    return pid


def close_client(self):
    if self.live("client"):
        pid = self.owned["client"]["pid"]
        if ((self.cfg.get("sandbox_path") or self.cfg.get("fixed_client"))
                and self.ctl("--pid", pid, "ping")["instanceId"] != self.state["instance"]):
            raise RuntimeError("Client identity changed")
        self.ctl("--pid", pid, "close", '{"timeoutMs":12000}')
        wait(lambda: not self.live("client"), 22, "Client close unconfirmed")


def stop_server(self):
    if self.live("server"):
        path = self.root / self.state["profile"] / "server.json"
        if read(path.parent / "ready.json")["pid"] != self.owned["server"]["pid"]:
            raise RuntimeError("Server identity changed")
        subprocess.run([self.cfg["server"], "stop", path], check=True, capture_output=True, timeout=25)
        wait(lambda: not self.live("server"), 30, "Server still running")


PORT_COUNT = 4


def sync_sandbox(home, path):
    cfg = deployment(read(home / "machine.json"), ADAPTER)
    source = home / "client"
    extra = [name for name in ("Shader", "DNFWebImg") if (source / name).exists()
             and getattr((source / name).lstat(), "st_reparse_tag", 0) == 0xA0000003]
    return files.sync(source, path, ADAPTER, private_dirs=("plugin", "Shader", "DNFWebImg"),
                      extra_static=extra, hardlink_pvf=True,
                      overrides={"plugin/driver_s9a5.dll": cfg.get("sandbox_driver_dll")})


def prepare_sandbox(session, profile, path, lease_id):
    if session.live("client") or session.live("runtime"):
        raise RuntimeError("Stop existing client before changing its sandbox")
    stats = sync_sandbox(session.home, path)
    files.bind(session, profile, path, lease_id, deployment(read(session.home / "machine.json"), ADAPTER))
    return stats


def provision(root, dest, profile, ports, options):
    import shutil
    cfg = deployment(read(root / "machine.json"), ADAPTER)
    if profile not in cfg["profiles"]:
        raise ValueError("Unknown fixture")
    base, source = dest / profile, root / profile
    if getattr(options, "fixed_client", None):
        client, snapshot = options.fixed_client, options.fixed_db
        cfg.update(fixed_client=str(client), fixed_db=str(snapshot), ctl=cfg.get("sandbox_ctl") or cfg["ctl"])
    else:
        client, snapshot = files.slot(options.sandbox_path, SANDBOX_VERSION), source / "initial.sqlite3"
        cfg["sandbox_path"] = str(client)
    for folder in (base, dest / "logs", dest / "tmp", dest / "resident"):
        folder.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "settlement-window.exe", dest)
    shutil.copy2(snapshot, base / "fixture.sqlite3")
    config = read(source / "server.json")
    config.update(zip(("directory", "ordinary", "gm", "island"), ports))
    config.update(run_directory=str(base), database=str(base / "fixture.sqlite3"))
    write(base / "server.json", config)
    data = read(source / "launch.json")
    if cfg.get("fixed_client"):
        _allow_manual_foreground(data)
    launch = data["launch"]
    args = launch["args"][0].split("?")
    args[2] = str(ports[0])
    launch["args"][0] = "?".join(args)
    launch.update(command=str(client / "DNF.exe"), cwd=str(client), clientExe=str(client / "DNF.exe"),
                  mode="visible_no_activate")
    write(base / "launch.json", data)
    server = Path(options.server or cfg.get("debug_server", cfg["server"])).resolve()
    if not server.is_file() or not server.is_relative_to(root.resolve()) or server.name != "s9a5.exe":
        raise ValueError("Select an isolated Debug binary under the development home")
    cfg.update(home=str(root), game_version=ADAPTER.version, server=str(server), lab=options.lab,
               resources=options.resources or "full", cache=not options.no_cache,
               resource_trace=cfg.get("resource_trace") is True,
               profiles={profile: cfg["profiles"][profile]})
    write(dest / "machine.json", cfg)
    profile_config(dest, profile)


def select_profile(root, opt):
    import sqlite3
    from contextlib import closing
    if opt.profile not in deployment(read(root / "machine.json"), ADAPTER)["profiles"]:
        raise ValueError("Unknown fixture")
    resource = opt.resources or "full"
    if resource == "full":
        return resource
    if opt.request:
        request = read(opt.request)
        goal = request.get("goal_profile", {}).get("name")
    else:
        goal = opt.goal
    if (goal and goal not in {"s9a5.ensure_main", "s9a5.verify_wearables", "s9a5.ensure_town",
                              "s9a5.run_dungeon", "s9a5.progress_mainline"}) or (opt.request and not goal):
        return "full"
    path = root / opt.profile / "initial.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("""SELECT EXISTS(SELECT 1 FROM solo_runs) OR EXISTS(
                SELECT 1 FROM characters WHERE json_extract(state,'$.pending_tutorial') IS NOT NULL)""").fetchone()[0]:
            return "full"
    return resource


def learning(name, kind="goal", version="1.0"):
    from game_automation_framework.dev_feedback import registry
    entry = registry(ADAPTER.driver).entries[kind].get((name, version))
    return entry.learning if entry else None
