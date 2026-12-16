"""Learn only from a completed lease while its controller still holds the slot."""
from dataclasses import replace
import json
from pathlib import Path
import re

from . import dev_feedback as feedback, dev_sandbox as pool, dev_sandbox_files as files
from .dev import birth, read
from .runtime.registry import LearningContract


def verified(sample):
    return all(sample.get(key) is True for key in ("identity", "files", "archived", "stopped", "business"))


SANDBOX = LearningContract(
    "按版本和构建选择编号沙箱，复核静态资源链接与独立客户端配置。任务完成后核对专属进程退出和本轮日志归档。",
    {}, (), ("identity", "files", "archived", "stopped", "business"), verified)


def _business(session, state, runs):
    """Use the original registered verifiers even when the CLI returned a full view."""
    if (not runs or state["sandbox_runs"] != runs or state.get("sandbox_incomplete")
            or state["last_run"] != runs[-1] or len(set(runs)) != len(runs)):
        raise ValueError("Incomplete batch")
    target = dict(environment_id=session.adapter.environment, client_instance_id=state["instance"])
    prior, goals, runtime_ids, submissions = None, [], set(), set()
    for run in runs:
        if not re.fullmatch("[a-f0-9]{32}", run):
            raise ValueError("Invalid run")
        summary = feedback.receipt(session.root, run)
        manifest, = feedback.evidence(session.root, run, "manifest")["manifest"]
        session.adapter.check(manifest["target"])
        goal = summary["goal"]
        entry = feedback.registration(session.adapter, goal, manifest)
        request = manifest["request"]
        if (summary["status"] != "passed" or summary["run_id"] != run or not entry or not entry.learning
                or request["target"] != target or manifest["target"]["target"] != target
                or not manifest["runtime_instance_id"] or not request["submission_id"]
                or not manifest.get("learning") or entry.learning.fingerprint(entry.execute) != manifest["learning"]):
            raise ValueError("Mismatched run")
        records = feedback.evidence(session.root, run, "runtime_error", "business_check", *entry.learning.evidence)
        records["manifest"] = [manifest]
        identity = (manifest["kind"], goal, json.dumps(request["parameters"], sort_keys=True))
        if feedback.check_proof(summary, records, session.adapter):
            prior = identity
        elif identity != prior or summary["actions"] != 0 or records["runtime_error"]:
            raise ValueError("Missing independent readback")
        goals.append(goal)
        runtime_ids.add(manifest["runtime_instance_id"])
        submissions.add(request["submission_id"])
    if (len(runtime_ids) != 1 or len(submissions) != len(runs)
            or state["last_submission"] != request["submission_id"]):
        raise ValueError("Mixed Runtime receipts")
    return goals


def _sample(session, lease, runs):
    spec = session.adapter
    state = read(session.root / "session.json")
    cfg = read(session.root / "machine.json")
    version = spec.provider.SANDBOX_VERSION
    row = pool.read_lease(pool.POOL, version, lease["sandbox_id"])
    path = files.slot(pool.POOL / version / str(row["sandbox_id"]), version)
    if (row["status"] != "closing" or row["instance_root"] != str(session.root)
            or row["owner"] != state["owner"] or row["game_version"] != spec.version or row["build"] != spec.build
            or cfg["game_version"] != spec.version or cfg["sandbox_path"] != str(path)
            or row["lease_id"] != state["sandbox_lease_id"] or row["lease_id"] != cfg["client_lease_id"]
            or any(row[k] != lease[k] for k in ("lease_id", "owner", "batch_id"))
            or any(state.get(k) for k in ("retired", "forced_client_exit", "pending_experiment", "recovery"))):
        raise ValueError("Unconfirmed lease")
    for name in ("client", "runtime", "server"):
        proc = state["processes"][name]
        if (proc.get("stopped") is not True or proc["pid"] != row[name + "_pid"]
                or not proc["birth"] or proc["birth"] != row[name + "_birth"]
                or birth(proc["pid"]) == proc["birth"]):
            raise ValueError("Unconfirmed exit")
    data = files.task_dir(session.root, row["lease_id"], create=False)
    logs = (data / "archive/logs", data / "client/logs")
    archived = (data / "archive").is_dir() and any(
        f.stat().st_size > 0 and f.resolve().is_relative_to(data)
        for folder in logs for f in folder.glob(f"client-{row['client_pid']}-*.log"))
    manifest = read(path / ".sandbox/manifest.json")
    links = manifest["links"]
    private = ("DNF.exe", "client.ini")
    valid = (manifest["schema_version"] == 1 and manifest["build"] == spec.build
             and manifest["version"] == version and manifest["game_version"] == spec.version
             and "ImagePacks2" in links
             and files.verify_static(path, manifest)
             and all(not manifest["files"][k]["hardlink"] and (path / k).resolve() == path / k
                     and (path / k).stat().st_nlink == 1 for k in private))
    goals = _business(session, state, runs)
    sync = row["sync"]
    return dict(identity=True, stopped=True, archived=archived, files=valid, business=True,
                goals=goals, reused=row["reused"] is True and sync["reused"] > 0,
                evidence=feedback.digest(json.dumps(runs).encode()))


def record(session, lease, runs):
    """Called after close_owned, before release. Intake failures cannot retry a game action."""
    try:
        sample = _sample(session, lease, runs)
    except Exception as exc:
        sample = {"error": type(exc).__name__}
    try:
        contract, name = SANDBOX, "sandbox"
        if verified(sample):
            goals = sample["goals"]
            key = feedback.digest(json.dumps([session.adapter.build, goals, sample["reused"]]).encode())[:16]
            name += "_" + key
            reuse = "本轮复用了已有编号的未变文件。" if sample["reused"] else ""
            text = f"{session.adapter.provider.SANDBOX_VERSION} {session.adapter.build}。" + SANDBOX.summary
            contract = replace(SANDBOX, summary=text + reuse + "同一客户端已核验 " + " → ".join(goals) + "。")
        status = feedback.external(session, name, contract, sample)
        return status if verified(sample) else "pending"
    except Exception:
        return "pending"
