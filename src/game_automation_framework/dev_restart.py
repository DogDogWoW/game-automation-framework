"""Restart a stopped or partially exited debug batch while holding its instance lock."""
import os
import time

from . import dev_sandbox as pool, dev_supervisor as supervisor
from .dev import birth, read
from .dev_instances import preflight
from .dev_sandbox_files import check_plugins, task_dir
from .dev_versions import deployment


def restart(session, lease):
    profile = session.state["profile"]
    if (not lease.get("renewable") or lease.get("profile") != profile
            or session.opt.profile not in (None, profile) or session.opt.lease_id != lease["lease_id"]
            or session.opt.instance != lease["instance"] or session.opt.owner != lease["owner"]
            or getattr(session.opt, "retire", False)):
        raise ValueError("Restart requires the original renewable batch")
    path = supervisor._verify(session, pool.POOL, lease)
    if session.state.get("retired") or any(supervisor._jobs(session)):
        raise RuntimeError("Cannot restart a retired batch or one with unresolved actions")
    roles = ("client", "server", "runtime")
    if all(session.live(role) for role in roles):
        raise RuntimeError("Batch is still running")
    config = deployment(read(session.home / "machine.json"), session.adapter)
    check_plugins(path, lease["version"], config, session.cfg)
    lease.update(pool.renew(pool.POOL, lease))
    session.lease = lease
    lease.update(pool.update(pool.POOL, lease, status="busy", controller_pid=os.getpid(),
                             controller_birth=birth(os.getpid()), current_goal=None))
    try:
        # Stop gracefully only. A failed shutdown leaves the same owner in control.
        session.stop(False)
        if any(session.live(role) for role in roles) or any(supervisor._jobs(session)):
            raise RuntimeError("Previous batch processes or actions are still active")
        supervisor.check_vacant(path)
        preflight(session.home, config.get("minimum_free", {}))
        if pool.expired(lease, time.time()):
            raise RuntimeError("Batch expired during shutdown")
        # Resuming an instance does not provision a new fixture or re-copy its database.
        folder = task_dir(session.root, lease["lease_id"])
        session.local.update(LOCALAPPDATA=str(folder), GAME_DRIVER_LOG_DIR=str(folder / "logs"),
                             GAME_DRIVER_LOG="1")
        session.opt.command, session.opt.profile = "start", profile
        session.knowledge()
        target = session.runtime(session.fixture(profile))["target"]
        supervisor.verify_current(session, pool.POOL, lease)
    finally:
        lease.update(pool.update(pool.POOL, lease, status="waiting", last_activity=time.time()))
    lease.update(pool.renew(pool.POOL, lease))
    return dict(status="waiting", closed=False, target=target, lease_id=lease["lease_id"],
                instance=lease["instance"], sandbox=lease["sandbox_id"], batch_id=lease["batch_id"],
                client_starts=1, expires_at=lease["expires_at"], hard_deadline=lease["hard_deadline"])
