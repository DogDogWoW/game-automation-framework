"""Local mission journal. A batch lease alone does not prove a submission."""
import json
import tempfile
from pathlib import Path


def schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS plan_events(plan_id TEXT NOT NULL, stage TEXT NOT NULL,
            goal TEXT, submission_id TEXT, run_id TEXT, detail TEXT NOT NULL, stamp DEFAULT CURRENT_TIMESTAMP);
        CREATE INDEX IF NOT EXISTS mission_events ON plan_events(plan_id);
        CREATE TABLE IF NOT EXISTS plan_replays(plan_id TEXT, instance TEXT, batch TEXT,
            status TEXT NOT NULL, stamp DEFAULT CURRENT_TIMESTAMP);
    """)


def prepared(db, uid, adapter, profile, row):
    db.execute("INSERT INTO plans(id,version,build,profile,goal,fingerprint,status) VALUES(?,?,?,?,?,?,?)",
               (uid, adapter.version, adapter.build, profile, row["goal"], row["fingerprint"], "running"))
    db.execute("INSERT INTO plan_events(plan_id,stage,goal,detail) VALUES(?,'prepared',?,'{}')", (uid, row["goal"]))


def run_plan(db, home, opt, adapter, uid, batch, report, *, stream=None, case=None, fresh=False):
    from .dev import read, write
    from .dev_batch import execute
    from .dev_mission import audit_runs, last_step, reconcile
    from .dev_mission_history import charges

    def attach(instance, batch_id):
        with db:
            db.execute("BEGIN IMMEDIATE")
            if fresh and db.execute("SELECT 1 FROM submissions WHERE instance=?", (instance,)).fetchone():
                raise ValueError("An isolated rerun requires a new instance")
            db.execute("INSERT INTO submissions VALUES(?,?,?)", (uid, instance, batch_id))

    def checkpoint(stage, goal=None, submission=None, run=None, detail=None):
        with db:
            db.execute("""INSERT INTO plan_events(plan_id,stage,goal,submission_id,run_id,detail)
                VALUES(?,?,?,?,?,?)""", (uid, stage, goal, submission, run, json.dumps(detail or {})))

    opt.on_batch, opt.goal_stream, opt.checkpoint = attach, stream, checkpoint
    report["id"] = uid
    try:
        if case:
            opt.preflight_parameters = lambda cfg: {case.goal: case.parameters(cfg, report["binding"]["revision"])}
        with tempfile.TemporaryDirectory(dir=home/"tmp") as tmp:
            opt.request = Path(tmp)/"batch.json"
            write(opt.request, batch)
            opt.command, opt.operation = "batch", "run"
            result = execute(home, opt)
        report["receipt"] = result
        origin = db.execute("SELECT instance,batch FROM submissions WHERE plan_id=?", (uid,)).fetchone()
        if not origin or origin != (result.get("instance"), result.get("batch_id")) or result.get("closed") is not True:
            raise ValueError("Missing or inconsistent batch closure")
        instance, batch_id = origin
        root = home/"instances"/adapter.version/instance
        records = read(root/("batch-"+batch_id+".json"))
        runs = [r["run_id"] for r in records if r.get("run_id")]
        with db:
            db.execute("UPDATE plans SET runs=? WHERE id=?", (json.dumps(runs), uid))
        blocked = result.get("submitted") is False and all(r["status"] == "passed" for r in records[:-1])
        valid = result["status"] == "passed" and audit_runs(home, adapter, instance, records)
        if case:
            report["validation"] = case.report(root, records, adapter)
            valid = (valid and report["validation"]["status"] == "passed"
                     and case.workflow.matches_revision(root, records, report["binding"]["revision"]))
        if not valid and runs and records[-1].get("run_id"):
            report["last_step"] = last_step(root, records)
        with db:
            db.execute("BEGIN IMMEDIATE")
            if valid:
                if not reconcile(db, adapter, opt.profile, instance, batch_id, records, root=root):
                    raise ValueError("No matching plan")
                status = "passed"
            else:
                status = "failed" if blocked else "unknown"
                db.execute("UPDATE plans SET status=? WHERE id=?", (status, uid))
            db.execute("INSERT INTO plan_events(plan_id,stage,detail) VALUES(?,'verified',?)",
                       (uid, json.dumps(dict(status=status, validation=report.get("validation")))))
            db.execute("INSERT INTO plan_events(plan_id,stage,detail) VALUES(?,'closed',?)",
                       (uid, json.dumps(dict(status=status))))
        if blocked:
            report.update({k: result[k] for k in ("goal", "stage", "missing", "submitted")})
        return dict(report, status="blocked" if blocked else status, advisor_usage=charges(db))
    except (Exception, KeyboardInterrupt):
        # Never unlock a possibly submitted action. Preserve run IDs even if the summary failed.
        with db:
            events = db.execute("SELECT stage,run_id FROM plan_events WHERE plan_id=? ORDER BY rowid", (uid,)).fetchall()
            submitted = any(s == "submission_bound" for s, _ in events)
            runs = [r for s, r in events if s == "submitted"]
            status = "unknown" if submitted else "failed"
            changed = db.execute("UPDATE plans SET status=?,runs=coalesce(runs,?) WHERE id=? AND status='running'",
                                 (status, json.dumps(runs) if runs else None, uid))
            if changed.rowcount:
                db.execute("INSERT INTO plan_events(plan_id,stage,detail) VALUES(?,'interrupted',?)",
                           (uid, json.dumps(dict(status=status))))
        raise
    finally:
        if case:
            case.authorize(opt, None, None)
        for attr in ("on_batch", "goal_stream", "checkpoint", "preflight_parameters"):
            if hasattr(opt, attr):
                delattr(opt, attr)


def original_runs(db, root, adapter, opt, session):
    """Only the original bound IDs may fill a gap between the Runtime and its saved batch report."""
    from .dev import read
    from .dev_feedback import connect, receipt, verify_manifest
    file = root / ("batch-" + opt.task + ".json")
    records = read(file) if file.exists() else []
    plan = db.execute("""SELECT p.id,p.status,p.runs FROM plans p JOIN submissions s ON s.plan_id=p.id
        WHERE s.instance=? AND s.batch=? AND p.profile=? AND p.version=? AND p.build=?""",
        (opt.instance, opt.task, opt.profile, adapter.version, adapter.build)).fetchone()
    if not plan:
        return records, False
    uid, status, saved = plan
    frozen = json.loads(saved or "[]")
    events = db.execute("""SELECT stage,goal,submission_id,run_id FROM plan_events
        WHERE plan_id=? ORDER BY rowid""", (uid,)).fetchall()
    if not events or events[-1][0] == "closed":
        if frozen and frozen != [r.get("run_id") for r in records if r.get("run_id")]:
            raise ValueError("Original receipt sequence changed")
        # A completed unknown verdict cannot be upgraded by a newer implementation.
        return records, status != "passed"
    if session.get("recovery") or status not in ("unknown", "interrupted", "running", "passed"):
        return records, True
    bound = [(g, s) for stage, g, s, _ in events if stage == "submission_bound"]
    submitted = {s: r for stage, _, s, r in events if stage == "submitted"}
    if not bound or len(records) > len(bound):
        return records, True
    lifecycle = root / ("lifecycle-" + opt.task + ".json")
    if not lifecycle.is_file():
        return records, True
    life = read(lifecycle)
    if life.get("closed") is not True or life.get("batch_id") != opt.task:
        return records, True
    recovered = []
    with connect(root / "resident/runs.sqlite3") as ledger:
        for goal, submission in bound:
            row = ledger.execute("SELECT run_id,state,active,request FROM runs WHERE submission_id=?",
                                 (submission,)).fetchone()
            if not row or row[1] != "finished" or row[2] not in (None, "null"):
                return records, True
            run, request = row[0], json.loads(row[3])
            if (not submission or submitted.get(submission, run) != run or request["submission_id"] != submission
                    or request["target"]["client_instance_id"] != session.get("instance") or not verify_manifest(root, run)):
                return records, True
            item = receipt(root, run)
            if item.get("goal") != goal or item["run_id"] != run or item["status"] != "passed":
                return records, True
            recovered.append(dict(item, submission_id=submission))
    ids = [r["run_id"] for r in recovered]
    if (len(set(ids)) != len(ids) or ids[:len(frozen)] != frozen or life.get("runs") != ids[:len(records)]
            or any(a.get(k) != b.get(k) for a,b in zip(records, recovered)
                   for k in ("submission_id", "run_id", "goal", "status"))):
        return records, True
    if len(ids) > len(records) and session.get("last_submission") != bound[-1][1]:
        return records, True
    if ids != frozen and opt.operation == "replay":
        with db:
            db.execute("UPDATE plans SET runs=? WHERE id=? AND runs IS ?", (json.dumps(ids), uid, saved))
    return recovered, False
