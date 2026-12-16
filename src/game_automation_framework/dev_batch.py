"""One instance per batch, one independently verifiable receipt per goal."""
from contextlib import contextmanager
import json
import os
import subprocess
import time
from uuid import uuid4

from . import dev_sandbox as pool, dev_supervisor as supervisor
from .bootstrap import owner_lock
from .dev import Session, birth, goal_request, read, run, write
from .dev_instances import locate
from .dev_sandbox_files import check_plugins
from .dev_versions import deployment, resolve


def _before_submit(lease):
    if lease.get("renewable") and pool.expired(lease, time.time()):
        raise RuntimeError("Batch expired before submission")


def _current(session):
    opt = session.opt
    if not session.state.get("sandbox_lease_id"):
        raise ValueError("No active sandbox lease")
    row = pool.read_lease(pool.POOL, session.adapter.provider.SANDBOX_VERSION, session.state["sandbox_id"])
    if (not opt.lease_id or row.get("lease_id") != opt.lease_id
            or session.state.get("sandbox_lease_id") != opt.lease_id
            or row.get("owner") != opt.owner or row.get("instance") != opt.instance
            or row.get("status") != "waiting" or row.get("instance_root") != str(session.root)
            or row["game_version"] != opt.game_version or row["build"] != session.adapter.build):
        raise ValueError("Unknown, occupied or expired sandbox lease")
    if birth(row["supervisor_pid"]) != row["supervisor_birth"]:
        raise RuntimeError("Sandbox supervisor unavailable. Run sandbox recover")
    if pool.expired(row, time.time()):
        raise RuntimeError("Batch expired. Wait for recovery")
    if opt.command in ("packet", "run"):
        supervisor.verify_current(session, pool.POOL, row)
        if opt.command == "run" or opt.operation == "submit":
            check_plugins(_path(row), row["version"], deployment(read(session.home / "machine.json"), session.adapter),
                          session.cfg)
    return row


def _finish(session, lease):
    started = time.monotonic()
    try:
        pool.update(pool.POOL, lease, status="closing")
        supervisor.close_owned(session, pool.POOL, lease)
        lease["close_ms"] = round((time.monotonic() - started) * 1000)
        runs = session.state.pop("sandbox_runs", [])
        metrics = {k: lease.get(k) for k in ("batch_id", "version", "sandbox_id", "reused", "sync",
                   "available", "queue_ms", "startup_ms", "close_ms")}
        metrics.update(runs=runs, window=session.state.get("window"), closed=True)
        try:
            write(session.root / f"lifecycle-{lease['batch_id']}.json", metrics)
        except OSError:
            session.state["metrics_pending"] = True
        if runs and not session.state.get("retired"):
            try:
                from .dev_sandbox_feedback import record
                lease["feedback"] = record(session, lease, runs)
            except Exception as exc:
                lease["feedback"] = "pending:" + type(exc).__name__
        session.state.pop("sandbox_lease_id", None)
        session.save()
        pool.release(pool.POOL, lease)
    except Exception as exc:
        pool.update(pool.POOL, lease, status="recovery", controller_pid=None, reason=type(exc).__name__)
        raise


def control(session):
    lease = _current(session)
    opt = session.opt
    if opt.command == "batch" and opt.operation in ("renew", "restart"):
        if opt.sandbox and opt.sandbox != lease["sandbox_id"]:
            raise ValueError("Sandbox number mismatch")
        if opt.operation == "restart":
            from .dev_restart import restart
            return restart(session, lease)
        current = pool.renew(pool.POOL, lease)
        return dict(status="waiting", renewed=True, sandbox=current["sandbox_id"], instance=opt.instance,
                    expires_at=current["expires_at"], hard_deadline=current["hard_deadline"])
    if opt.command == "packet":
        if opt.operation not in ("capabilities", "preview", "submit", "status", "cancel", "compare"):
            raise ValueError("Unknown experiment operation")
        _before_submit(lease)
        result = session.adapter.require("packet").experiment(session)
        if opt.operation in ("submit", "cancel", "compare"):
            pool.update(pool.POOL, lease, last_activity=time.time())
        return result
    _finish(session, lease)
    return dict(status="idle", closed=True, sandbox=lease["sandbox_id"], instance=opt.instance,
                sandbox_feedback=lease.get("feedback"))


def _recover(version, automatic=False):
    results = []
    for row in pool.listing(pool.POOL, version):
        if not row.get("lease_id"):
            continue
        if automatic:
            if row["status"] == "blocked":
                continue
            pid = row.get("supervisor_pid")
            try:
                if time.time() - row["heartbeat_at"] < 90 and (
                        not pid or birth(pid) == row.get("supervisor_birth")):
                    continue
            except PermissionError:
                continue
        results.append(dict(version=row["version"], sandbox=row["sandbox_id"],
                            **supervisor.recover(pool.POOL, row)))
    return results


def _path(row):
    return pool.checked(pool.POOL, row["version"], str(row["sandbox_id"]))


def _allocate(home, opt, spec, cfg, sync=False):
    _recover(None, automatic=True)
    started = time.monotonic()
    if opt.instance == "auto":
        if hasattr(spec.provider, "select_profile") and not sync:
            opt.resources = spec.provider.select_profile(home, opt)
        opt.instance = "auto-" + uuid4().hex[:12]
    lease = pool.acquire(pool.POOL, home, opt, spec, cfg, sync_only=sync)
    try:
        lease.update(pool.update(pool.POOL, lease, queue_ms=round((time.monotonic() - started) * 1000)))
        process = supervisor.start(pool.POOL, lease)
    except Exception:
        pool.release(pool.POOL, lease)
        raise
    return lease, process


def _vacant(lease):
    path = _path(lease)
    try:
        supervisor.check_vacant(path)
    except (RuntimeError, OSError):
        pool.update(pool.POOL, lease, status="blocked", reason="Unverified directory occupancy",
                    reserved={}, controller_pid=None, vacant_only=True)
        lease["status"] = "blocked"
        raise
    return path


@contextmanager
def managed(home, opt, *, launcher=False):
    cfg = read(home / "machine.json")
    spec = resolve(cfg, opt.game_version)
    provider = spec.require("fixture")
    cfg = deployment(cfg, spec)
    if not opt.owner or opt.profile not in cfg["profiles"]:
        raise ValueError("A registered profile and stable owner are required")
    if launcher:
        opt.wait_seconds, opt.sandbox, opt.lease_id = 180, None, None
    opt.instance = opt.instance or "auto"
    if opt.lease_id:
        if opt.instance == "auto":
            raise ValueError("Use the original instance name with --lease-id")
        root = locate(home, opt)
        with owner_lock(root / "dev.lock"):
            session = Session(root, opt)
            lease = _current(session)
            if (session.state.get("recovery") or session.state.get("pending_experiment")
                    or session.state.get("retired") or bool(session.cfg.get("lab")) != opt.lab
                    or (opt.sandbox and opt.sandbox != lease["sandbox_id"])):
                raise ValueError("Incompatible batch or unresolved action")
            if not all(session.live(k) for k in ("server", "client", "runtime")):
                raise RuntimeError("Batch process identity changed")
            session.lease = lease
            pool.update(pool.POOL, lease, status="busy", controller_pid=os.getpid(),
                        controller_birth=birth(os.getpid()))
            keep = False
            try:
                yield session, lease
                keep = not session.state.get("retired")
            except Exception:
                if (lease.get("renewable") and not session.state.get("retired")
                        and not any(supervisor._jobs(session))):
                    session.state["sandbox_incomplete"] = True
                    session.save()
                    keep = True
                raise
            finally:
                if keep and (not lease.get("renewable") or not pool.expired(lease, time.time())):
                    pool.update(pool.POOL, lease, status="waiting", last_activity=time.time())
                else:
                    _finish(session, lease)
        return
    lease, monitor = _allocate(home, opt, spec, cfg)
    held = False
    claimed = False
    try:
        path = _vacant(lease)
        opt.sandbox_path, opt.lease_id = path, lease["lease_id"]
        opt.reserved_ports, opt.reserved_available = lease["ports"], lease["available"]
        pool.update(pool.POOL, lease, status="preparing")
        root = locate(home, opt)
        with owner_lock(root / "dev.lock"):
            session = Session(root, opt)
            if (session.state.get("retired") or session.state.get("recovery") or session.state.get("pending_experiment")
                    or session.state.get("sandbox_lease_id") or bool(session.cfg.get("lab")) != opt.lab
                    or any(session.live(k) for k in ("client", "runtime", "server", "supervisor"))):
                raise RuntimeError("Existing instance still active or needs recovery")
            session.claim()
            session.state.update(sandbox_id=lease["sandbox_id"], sandbox_lease_id=lease["lease_id"],
                                 sandbox_path=str(path), profile=opt.profile, sandbox_runs=[], sandbox_incomplete=False)
            session.lease = lease
            if cfg.get("private_template") is True:
                pool.enter_variant(pool.POOL, lease)
            sync = provider.prepare_sandbox(session, opt.profile, path, lease["lease_id"])
            session.save()
            claimed = True
            try:
                lease.update(pool.update(pool.POOL, lease, status="starting", sync=sync))
                yield session, lease
                if getattr(opt, "keep_open", False):
                    _before_submit(lease)
                    lease.update(pool.update(pool.POOL, lease, status="waiting", last_activity=time.time(), reserved={}))
                    if lease.get("renewable"):
                        lease.update(pool.renew(pool.POOL, lease))
                    held = True
            finally:
                if not held:
                    _finish(session, lease)
    finally:
        if not claimed and lease["status"] != "blocked":
            pool.release(pool.POOL, lease)
        if not held and pool.read_lease(pool.POOL, lease["version"], lease["sandbox_id"]).get("lease_id") != lease["lease_id"]:
            monitor.wait(timeout=10)


def _sandbox(home, opt):
    spec = resolve(read(home / "machine.json"), opt.game_version) if opt.game_version else None
    version = spec.require("client").SANDBOX_VERSION if spec else None
    if opt.operation == "recover":
        return {"recovery": _recover(version)}
    if opt.operation == "list":
        return {"sandboxes": [{k: row[k] for k in ("version", "sandbox_id", "status", "client_pid",
                               "owner", "instance", "current_goal", "reason") if k in row}
                              for row in pool.listing(pool.POOL, version)]}
    if opt.operation == "status":
        return pool.read_lease(pool.POOL, version, opt.sandbox)
    if opt.operation != "sync":
        raise ValueError("Unknown sandbox operation")
    cfg = deployment(read(home / "machine.json"), spec)
    opt.instance = "sync-" + uuid4().hex[:12]
    lease, monitor = _allocate(home, opt, spec, cfg, True)
    try:
        path = _vacant(lease)
        if cfg.get("private_template") is True:
            pool.update(pool.POOL, lease, status="preparing")
            pool.enter_variant(pool.POOL, lease)
        result = spec.provider.sync_sandbox(home, path)
        if cfg.get("private_template") is True:
            pool.update(pool.POOL, lease, status="closing")
        return dict(status="synced", sandbox=lease["sandbox_id"], sync=result)
    finally:
        if lease["status"] != "blocked":
            pool.release(pool.POOL, lease)
        monitor.wait(timeout=10)


def _goals(opt):
    body = read(opt.request) if opt.request else None
    if not isinstance(body, dict) or set(body) - {"game_version", "profile", "resources", "goals"}:
        raise ValueError("Expected a batch request")
    for key in ("game_version", "profile", "resources"):
        if key in body and (not isinstance(body[key], str) or not body[key]):
            raise ValueError("Invalid batch " + key)
        if body.get(key) and getattr(opt, key) and getattr(opt, key) != body[key]:
            raise ValueError("Incompatible batch " + key)
        if key in body:
            setattr(opt, key, body[key])
    goals = body.get("goals")
    if not isinstance(goals, list) or not goals or not all(
            isinstance(g, dict) and set(g) <= {"name", "parameters"} and isinstance(g.get("name"), str)
            and g["name"] and isinstance(g.get("parameters", {}), dict) for g in goals):
        raise ValueError("Supply registered batch goals")
    opt.request, opt.goal = None, goals[0]["name"]
    return goals


def _summary(receipts, file):
    usage = {}
    from .runtime.summary import COUNTERS, cache_ratio
    for key in ("calls", *COUNTERS, "elapsed_ms", "first_output_ms", "decision_ms", "timeouts", "retries", "failures", "fallbacks"):
        values = [row["model_usage"].get(key) for row in receipts]
        usage[key] = sum(values) if all(isinstance(n, int) for n in values) else None
    usage["cache_hit_ratio"] = cache_ratio(usage)
    result = dict(status=receipts[-1]["status"], model_usage=usage, receipt=file.name,
                  goals=[{k: item[k] for k in ("goal", "run_id", "status", "actions", "assertions", "capability_gaps",
                                                      "feedback_pending")
                          if item.get(k) is not None and item[k] != []} for item in receipts])
    if len(json.dumps(result, ensure_ascii=False).encode()) > 1550:
        result.update(completed=len(receipts), last_run=receipts[-1].get("run_id"),
                      passed=sum(row["status"] == "passed" for row in receipts))
        del result["goals"]
    if pending := [r.get("run_id") for r in receipts if r.get("feedback_pending")]:
        result["feedback_pending"] = pending
    if receipts[-1].get("submitted") is False:
        result.update({k: receipts[-1][k] for k in ("goal", "stage", "submitted", "missing")})
    return result


def _check_overrides(adapter, goals):
    """Validate supplied fields before borrowing a slot. The adapter fills omitted fields later."""
    from jsonschema import Draft202012Validator
    from .dev_feedback import registration
    for goal in goals:
        if not (values := goal.get("parameters")):
            continue
        entry = registration(adapter, goal["name"])
        if entry is None:
            continue
        schema = entry.descriptor["parameters_schema"]
        properties = schema.get("properties", {})
        for name, value in values.items():
            if name in properties:
                if not Draft202012Validator(properties[name]).is_valid(value):
                    raise ValueError(f"Invalid parameter for {goal['name']}: {name}")
            elif schema.get("additionalProperties") is False:
                raise ValueError(f"Unsupported parameter for {goal['name']}")


def _preflight(session, adapter, goals):
    """Check every declared goal before performing the first one. Runtime rechecks each submission."""
    from .dev import _blocked
    from .dev_feedback import registration
    target = getattr(session, "target_description", None)
    if not isinstance(target, dict):
        return None
    params = getattr(session.opt, "preflight_parameters", lambda _: {})(session.cfg)
    actor = session.cfg["profiles"][session.opt.profile]
    for goal in goals:
        name = goal["name"]
        entry = registration(adapter, name)
        if entry:
            configured = params.get(name, actor.get("goal_parameters", {}).get(name, {}))
            missing = entry.missing(target, {**configured, **goal.get("parameters", {})})
            if missing:
                return _blocked(session, adapter, name, missing)
    return None


def _save_receipt(session, file, previous, receipts, result):
    receipts.append(result)
    write(file, previous + receipts)
    if checkpoint := getattr(session.opt, "checkpoint", None):
        checkpoint("receipt_saved", result["goal"], result["submission_id"], result.get("run_id"),
                   {k: result[k] for k in ("status", "feedback_pending", "submitted", "missing") if k in result})
    # A later failure in the goal stream must not lose an earlier receipt.
    if result.get("run_id"):
        session.state.setdefault("sandbox_runs", []).append(result["run_id"])
    if result["status"] in ("unknown", "interrupted") or result.get("retire_instance"):
        session.state["retired"] = True
    session.save()


def execute(home, opt):
    if getattr(opt, "renewable", False) and (opt.command, opt.operation) != ("batch", "open"):
        raise ValueError("Use --renewable with batch open")
    if opt.command == "batch" and opt.operation not in ("open", "close", "run", "renew", "restart"):
        raise ValueError("Expected batch open, run, renew, restart or close")
    if opt.command == "sandbox" and opt.operation not in ("acquire", "release"):
        return _sandbox(home, opt)
    if opt.operation in ("close", "release", "renew", "restart"):
        if not opt.instance or not opt.lease_id:
            raise ValueError("Specify --instance and --lease-id")
        root = locate(home, opt)
        with owner_lock(root / "dev.lock"):
            return control(Session(root, opt))
    batch = opt.command == "batch" and opt.operation == "run"
    opt.keep_open = opt.command == "start" or opt.operation in ("open", "acquire")
    if not batch and not opt.keep_open and opt.command != "run":
        raise ValueError("Expected batch open, run or close")
    goals = _goals(opt) if batch else None
    adapter = resolve(read(home / "machine.json"), opt.game_version)
    if batch:
        _check_overrides(adapter, goals)
    if opt.resources and opt.resources not in getattr(adapter.provider, "RESOURCE_PROFILES",
                                                      ("full", "equipment", "packet", "scenario")):
        raise ValueError("Unknown resource profile")
    if opt.keep_open and (opt.lease_id or opt.request or opt.goal):
        raise ValueError("Open a new batch before submitting goals")
    if not opt.keep_open and (bool(opt.request) == bool(opt.goal) or opt.full and batch):
        raise ValueError("Supply one goal or request. Batch reports use summaries")
    opt.command = "start" if opt.keep_open else "run"
    existing = bool(opt.lease_id)
    started = time.monotonic()
    with managed(home, opt) as (session, lease):
        previously_incomplete = session.state.get("sandbox_incomplete", False)
        if not opt.keep_open:
            session.state["sandbox_incomplete"] = True
            session.save()
        try:
            session.knowledge()
            if opt.qwen and opt.keep_open:
                session.qwen()
            target = session.runtime(session.fixture(opt.profile))["target"]
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            if (not opt.keep_open or not lease.get("renewable") or pool.expired(lease, time.time())
                    or session.state.get("retired") or any(supervisor._jobs(session))):
                raise
            session.state["sandbox_incomplete"] = True
            session.save()
            reason = str(exc) if isinstance(exc, RuntimeError) else "Startup failed: " + type(exc).__name__
            result = dict(status="blocked", reason=reason[:180])
        else:
            if opt.keep_open:
                result = dict(status="waiting", target=target)
        if not existing:
            startup = round((time.monotonic() - started) * 1000) - lease.get("queue_ms", 0)
            lease["startup_ms"] = startup
            pool.update(pool.POOL, lease, reserved={}, status="busy", startup_ms=startup)
        if batch:
            receipts = []
            file = session.root / f"batch-{lease['batch_id']}.json"
            previous = read(file) if file.exists() else []
            if on_batch := getattr(opt, "on_batch", None):
                on_batch(opt.instance, lease["batch_id"])
            if gap := _preflight(session, adapter, goals):
                gap["submission_id"] = None
                _save_receipt(session, file, previous, receipts, gap)
                goals = ()
            elif stream := getattr(opt, "goal_stream", None):
                goals = stream(session, receipts)
            for goal in goals:
                opt.goal = goal["name"]
                params = goal.get("parameters", {})
                opt.batch_parameters = params
                request = goal_request(session)
                if any(k in params and params[k] != request["parameters"].get(k) for k in ("character", "character_id")):
                    raise ValueError("Batch character mismatch")
                request["parameters"].update(params)
                if receipts:
                    check_plugins(_path(lease), lease["version"], deployment(read(home / "machine.json"), adapter),
                                  session.cfg)
                if not all(session.live(k) for k in ("client", "server", "runtime")):
                    raise RuntimeError("Client or server changed in batch")
                pool.update(pool.POOL, lease, current_goal=opt.goal)
                _before_submit(lease)
                result = run(session, target, request)
                result["submission_id"] = request.get("submission_id") if result.get("submitted") is not False else None
                _save_receipt(session, file, previous, receipts, result)
                if result["status"] != "passed":
                    break
            result = _summary(receipts, file)
        elif not opt.keep_open:
            pool.update(pool.POOL, lease, current_goal=opt.goal or "request")
            _before_submit(lease)
            result = run(session, target)
        if not opt.keep_open:
            items = receipts if batch else [result]
            session.state["sandbox_incomplete"] = previously_incomplete or any(
                not r.get("run_id") or r.get("status") != "passed" for r in items)
            if not batch:
                if result.get("run_id"):
                    session.state.setdefault("sandbox_runs", []).append(result["run_id"])
                if result.get("status") in ("unknown", "interrupted") or result.get("retire_instance"):
                    session.state["retired"] = True
            session.save()
    held = (existing or opt.keep_open) and bool(session.state.get("sandbox_lease_id"))
    if lease.get("feedback") is not None:
        result["sandbox_feedback"] = lease["feedback"]
    result.update(instance=opt.instance, sandbox=lease["sandbox_id"], reused=lease["reused"],
                  batch_id=lease["batch_id"], client_starts=int(not existing), closed=not held,
                  total_ms=round((time.monotonic() - started) * 1000))
    if held:
        result["lease_id"] = lease["lease_id"]
        if lease.get("renewable"):
            result.update(renewable=True, expires_at=lease["expires_at"], hard_deadline=lease["hard_deadline"])
    return result
