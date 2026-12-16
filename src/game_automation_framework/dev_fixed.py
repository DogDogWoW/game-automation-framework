"""Persistent local clients. Only manage lifecycle here; the operator or Driver owns input."""
from pathlib import Path

from .bootstrap import owner_lock
from .dev import Session, read
from .dev_instances import locate
from .dev_supervisor import check_vacant
from .dev_versions import deployment, resolve


def execute(home, opt):
    operation = opt.operation
    if operation not in ("prepare", "start", "status", "close-client", "restart-client", "stop"):
        raise ValueError("Expected fixed prepare, start, status, close-client, restart-client or stop")
    if not opt.game_version or not opt.owner or not opt.instance or opt.instance == "auto":
        raise ValueError("Specify --game-version, --owner and a fixed --instance name")
    if (opt.qwen or opt.lab or opt.renewable or opt.sandbox is not None or opt.lease_id or opt.reuse
            or opt.goal or opt.request or opt.resources not in (None, "full")):
        raise ValueError("Fixed clients support manual and direct Driver control only")
    if operation == "prepare":
        machine = read(home / "machine.json")
        spec = resolve(machine, opt.game_version)
        if (not opt.profile or not opt.profile.isidentifier() or opt.profile in getattr(spec.provider, "EXPLICIT_CHECK_PROFILES", ())
                or opt.profile not in deployment(machine, spec)["profiles"]):
            raise ValueError("Specify a configured game profile")
        if not all(p and p.is_absolute() for p in (opt.fixed_client, opt.fixed_db)):
            raise ValueError("Specify absolute --fixed-client and --fixed-db paths")
        opt.fixed_client = opt.fixed_client.resolve(strict=True)
        opt.fixed_db = opt.fixed_db.resolve(strict=True)
        if not (opt.fixed_client / "DNF.exe").is_file() or (opt.fixed_client / ".sandbox").exists():
            raise ValueError("Expected a standalone client directory")
        if not opt.fixed_db.is_file() or any(opt.fixed_db.parent.glob(opt.fixed_db.name + "-*")):
            raise ValueError("Expected an offline SQLite snapshot without sidecars")
    elif opt.fixed_client or opt.fixed_db or opt.server:
        raise ValueError("Only fixed prepare accepts client, database and server paths")

    root = locate(home, opt)
    with owner_lock(root / "dev.lock"):
        session = Session(root, opt)
        cfg = session.cfg
        if not cfg.get("fixed_client") or cfg.get("sandbox_path") or session.state.get("sandbox_lease_id"):
            raise ValueError("Not a fixed client instance")
        client = Path(cfg["fixed_client"])
        if operation == "prepare" and (client != opt.fixed_client or Path(cfg["fixed_db"]) != opt.fixed_db):
            raise ValueError("Existing instance uses a different client or snapshot")
        profile, = cfg["profiles"]
        provider = session.adapter.require("client")
        if operation != "status":
            session.claim()
            with owner_lock(client.parent / f".{client.name}.fixed.lock"):
                if operation == "stop":
                    session.stop(False)
                elif operation == "prepare":
                    provider.profile_config(root, profile)
                else:
                    if operation in ("close-client", "restart-client"):
                        provider.close_client(session)
                    if operation != "close-client":
                        if not session.live("client"):
                            check_vacant(client)
                        local = root / "client-data"
                        local.mkdir(exist_ok=True)
                        session.local.update(LOCALAPPDATA=str(local), GAME_DRIVER_LOG="1")
                        session.fixture(profile)

        result = dict(session.status(), version=opt.game_version, instance=opt.instance, profile=profile,
                      ports=read(home / "registry" / f"{opt.game_version}.{opt.instance}.json")["ports"])
        pid = result["live"].get("client")
        if pid and session.state.get("instance") and result["owned"]:
            if session.ctl("--pid", pid, "ping")["instanceId"] != session.state["instance"]:
                raise RuntimeError("Fixed client identity changed")
            state = session.ctl("--pid", pid, "state")["snapshot"]
            details = state.get("details", {})
            result.update(driver_instance=session.state["instance"], scene=state.get("scene"),
                          dungeon_id=details.get("dungeon_id"), map_index=details.get("map_index"),
                          window=details.get("client_window"))
        return result
