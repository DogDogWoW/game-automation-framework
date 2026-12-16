"""Historical reads never load the current deployment or invoke a validator."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3


def readonly(file):
    # Avoid creating the database, running migrations or leaving SQLite sidecars.
    wal = Path(str(file) + "-wal")
    options = "?mode=ro"
    if not wal.exists() or not wal.stat().st_size:
        options += "&immutable=1"
    elif not Path(str(file) + "-shm").exists():
        raise ValueError("Archive has a detached WAL; use a closed snapshot")
    return closing(sqlite3.connect(file.resolve().as_uri() + options, uri=True))


def charges(db):
    count, reserved, measured, pending = db.execute("""SELECT count(*), coalesce(sum(reserved),0),
        sum(measured), count(*) - count(measured) FROM charges""").fetchone()
    return dict(requests=count, reserved_microcny=reserved, measured_microcny=measured if count else 0,
                unmeasured_requests=pending)


def archive(home, opt):
    from .dev import read
    inspect = opt.operation == "inspect"
    version, profile = opt.game_version, opt.profile
    if not re.fullmatch("[A-Za-z0-9_]+", version or "") or not profile:
        raise ValueError("Specify the original version and fixture")
    if inspect and (not re.fullmatch("[a-z0-9][a-z0-9_-]{0,47}", opt.instance or "")
                    or not re.fullmatch("[0-9a-f]{32}", opt.task or "") or not opt.owner):
        raise ValueError("Specify owner, original instance and batch id")
    file = home / "validation-plans.sqlite3"
    if not file.is_file() and not inspect:
        return dict(history=[])
    with readonly(file) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        filters = " AND s.instance=? AND s.batch=?" if inspect else ""
        args = (version, profile, opt.instance, opt.task) if inspect else (version, profile)
        rows = db.execute("""SELECT p.id,p.goal,p.status,p.runs,p.stamp,s.instance,s.batch,p.build
            FROM plans p LEFT JOIN submissions s ON s.plan_id=p.id
            WHERE p.version=? AND p.profile=?""" + filters + " ORDER BY p.rowid DESC LIMIT 32", args)
        results = []
        for uid, goal, status, runs, stamp, instance, batch, build in rows:
            item = dict(id=uid, goal=goal, status=status, runs=json.loads(runs or "[]"),
                        stamp=stamp, instance=instance, batch_id=batch, build=build)
            if "reviewed_runs" in tables:
                review = db.execute("SELECT review_id FROM reviewed_runs WHERE plan_id=?", (uid,)).fetchone()
                if review:
                    parent = db.execute("""SELECT s.batch FROM fresh_runs f JOIN submissions s
                        ON s.plan_id=f.parent_id WHERE f.plan_id=?""", (uid,)).fetchone() if "fresh_runs" in tables else None
                    item.update(review_id=review[0], fresh_after=parent[0] if parent else None)
            if "itineraries" in tables:
                route = db.execute("SELECT objective,proposal FROM itineraries WHERE plan_id=?", (uid,)).fetchone()
                if route:
                    item.update(objective=route[0], proposal=json.loads(route[1] or "null"))
            if "plan_events" in tables:
                events = db.execute("""SELECT stage,goal,submission_id,run_id,detail FROM plan_events
                    WHERE plan_id=? ORDER BY rowid""", (uid,)).fetchall()
                if events:
                    item["phase"] = events[-1][0]
                    original = next((json.loads(d).get("status") for s,_,_,_,d in events
                                     if s in ("interrupted", "closed")), None)
                    if original:
                        item["original_status"] = original
                    if inspect:
                        item["events"] = [dict(stage=s, goal=g, submission_id=k, run_id=r, detail=json.loads(d))
                                          for s,g,k,r,d in events]
            if inspect and "plan_replays" in tables:
                item["replays"] = [dict(status=s, stamp=t) for s,t in db.execute(
                    "SELECT status,stamp FROM plan_replays WHERE plan_id=? ORDER BY rowid", (uid,))]
            results.append(item)
        usage = charges(db) if "charges" in tables else None
    if not inspect:
        return dict(history=results, advisor_usage=usage)
    if len(results) != 1:
        raise ValueError("Unknown archived batch")
    item, = results
    root = home / "instances" / version / opt.instance
    if root.absolute() != root.resolve():
        raise ValueError("Wrong archive root")
    session = read(root / "session.json")
    if session.get("profile") != profile or session.get("owner") != opt.owner:
        raise ValueError("Wrong archived owner or fixture")
    batch = root / ("batch-" + opt.task + ".json")
    records = read(batch) if batch.is_file() else []
    if records and item["runs"] and [r["run_id"] for r in records if r.get("run_id")] != item["runs"]:
        raise ValueError("Archived receipt sequence mismatch")
    evidence = root / "resident/evidence/evidence.sqlite3"
    steps = []
    for record in records:
        step = {k: record[k] for k in ("goal", "status", "run_id", "actions", "feedback_pending",
                                      "capability_gaps", "submitted", "missing") if k in record}
        run = step.get("run_id")
        if step.get("status") != "passed":
            step["unconfirmed_stage"] = next((g.get("stage") for g in step.get("capability_gaps", [])
                                              if g.get("stage")), None)
        if run and evidence.is_file():
            with readonly(evidence) as db:
                stages = db.execute("SELECT bytes FROM artifacts WHERE run_id=? AND kind='business_check' ORDER BY rowid",
                                    (run,))
                step["stages"] = [json.loads(r[0]).get("stage") for r in stages]
                step["last_stage"] = step["stages"][-1] if step["stages"] else None
                step["errors"] = [json.loads(r[0]).get("code") for r in db.execute(
                    "SELECT bytes FROM artifacts WHERE run_id=? AND kind='runtime_error' ORDER BY rowid", (run,))]
                step["artifacts"] = dict(db.execute(
                    "SELECT kind,count(*) FROM artifacts WHERE run_id=? GROUP BY kind", (run,)))
                if step.get("status") != "passed":
                    step["unconfirmed_stage"] = step["unconfirmed_stage"] or step["last_stage"]
                    last = db.execute("""SELECT bytes FROM artifacts WHERE run_id=? AND kind='scene_event'
                                           ORDER BY rowid DESC LIMIT 1""", (run,)).fetchone()
                    if last and not (event := json.loads(last[0])).get("event"):
                        step["missing_event"] = event.get("requested_kind")
        steps.append(step)
    return dict(historical=True, plan=item, steps=steps, receipt_available=batch.is_file())
