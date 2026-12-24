"""Local test design. The model chooses a registered objective, never actors or actions."""
import asyncio
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import re
import json
import os
import sqlite3
from time import monotonic
from uuid import uuid4

from . import dev_mission_batch as batches, dev_mission_history as history
from .config import _planner_policy
from .dev_domain import inspection_contracts
from .dev_versions import deployment, resolve, mission_routes
from .models import HttpModelService
from .ports import ModelRequest


def routes(adapter):
    return getattr(adapter, "missions", None) or mission_routes(adapter.version.lower())


PROMPT = """你为国服 DNF 隔离档挑选下一项服务端验证。先处理仍待验证的失败，再覆盖未测目标。
只从 candidates 选择一个 goal。Runtime 负责前置、实际参数、操作、原提交确认与最终双端验收。
不能重放未决操作。返回一个 JSON 对象，恰有 goal 和 focus。focus 必须取自所选目标的 evidence 列表。"""


def ledger(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS plans(id TEXT PRIMARY KEY, version, build, profile, goal, fingerprint,
            status, runs, stamp DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS submissions(plan_id TEXT PRIMARY KEY, instance TEXT, batch TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS itineraries(plan_id TEXT PRIMARY KEY, objective TEXT, proposal TEXT,
            knowledge TEXT, started INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS client_reviews(id TEXT PRIMARY KEY, binding TEXT NOT NULL, result TEXT);
        CREATE TABLE IF NOT EXISTS reviewed_runs(plan_id TEXT PRIMARY KEY, review_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS fresh_runs(plan_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS charges(id TEXT PRIMARY KEY, reserved INTEGER, measured INTEGER, usage TEXT);
    """)
    batches.schema(db)


def catalog(db, version, profile, allowed, *, retired=None, readback=False):
    from automation_knowledge_system.pvf import BUILDS
    options = mission_routes(version.lower()).profiles.get(profile) if version in BUILDS else None
    if not options or not isinstance(allowed, list) or not allowed or any(
            not isinstance(g, str) or g not in options for g in allowed) or len(set(allowed)) != len(allowed):
        raise ValueError("Expected distinct authorized objectives for this version and fixture")
    entries = inspection_contracts([version])[version]["goals"]
    data = {r["goal"]: r for r in entries if r["automatic"] and r["fingerprint"]}
    prefix = version.lower()+"."
    goals = []
    key = version, BUILDS[version], profile
    if not readback:
        pending = db.execute("SELECT id,status FROM plans WHERE version=? AND build=? AND profile=? "
                             "AND status IN ('running','unknown','interrupted')", key)
        if any(status != "unknown" or uid not in (retired or ()) for uid, status in pending):
            raise ValueError("Resolve the prior submission before another plan")
    for name in allowed:
        goal = prefix+name
        row = data.get(goal)
        if not row or prefix+"ensure_town" not in data:
            raise ValueError("Missing registered verifier")
        revision = sha256((data[prefix+"ensure_town"]["fingerprint"]+row["fingerprint"]).encode()).hexdigest()
        history = db.execute("SELECT status FROM plans WHERE version=? AND build=? AND profile=? AND goal=? "
                             "AND fingerprint=? ORDER BY rowid DESC LIMIT 8", (*key,goal,revision)).fetchall()
        goals.append(dict(goal=goal, fingerprint=revision, evidence=row["evidence"],
                          history=[r[0] for r in history]))
    return sorted(goals, key=lambda g: (0 if g["history"] and g["history"][0]=="failed" else
                                         1 if not g["history"] else 2, g["history"].count("passed"), g["goal"]))


def validate_choice(choices, proposal):
    if not isinstance(proposal, dict) or set(proposal) != {"goal", "focus"}:
        raise ValueError("Unexpected plan structure")
    row = next((r for r in choices if r["goal"] == proposal["goal"]), None)
    if not row or proposal["focus"] not in row["evidence"]:
        raise ValueError("Unregistered objective or evidence")
    return row


async def advise(db, choices, cap, *, transport=None):
    # Only public, fixed objective names, evidence categories and bounded status enums leave this process.
    public = [dict(goal=row["goal"], evidence=row["evidence"],
                   history=[v for v in row["history"][:8] if v in ("passed", "failed")]) for row in choices]
    schema = {"type":"object","required":["goal","focus"],"additionalProperties":False,
              "properties":{"goal":{"type":"string"},"focus":{"type":"string"}}}
    output, billing = await request_flash(db, PROMPT, dict(candidates=public), schema, cap, transport=transport)
    validate_choice(choices, output)
    return output, billing


async def request_flash(db, prompt, payload, schema, cap, *, max_output=2048, transport=None, effort="low", reserve=None):
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    profile = dict(adapter="deepseek_responses", model="deepseek-flash", base_url="https://api.deepseek.com",
                   credential_env="DEEPSEEK_API_KEY", reasoning_effort=effort, max_output_tokens=max_output)
    policy = _planner_policy("advisor", profile)
    cost = (len(prompt.encode())+len(body.encode())+2048)*2 + policy.max_output_tokens*8
    uid = uuid4().hex
    if type(cap) is not int or cap <= 0 or not os.getenv("DEEPSEEK_API_KEY"):
        raise ValueError("Explicit micro-CNY cap and ephemeral key required")
    with db:
        db.execute("BEGIN IMMEDIATE")
        used = db.execute("SELECT coalesce(sum(reserved),0) FROM charges").fetchone()[0]
        if used+cost > cap:
            raise ValueError("Insufficient remaining planning budget")
        if reserve:
            key, binding = reserve
            db.execute("INSERT INTO client_reviews(id,binding) VALUES(?,?)", (key, json.dumps(binding)))
        db.execute("INSERT INTO charges(id,reserved) VALUES(?,?)", (uid,cost))
    model = HttpModelService(profile, profile_ref="advisor", transport=transport)
    try:
        request = ModelRequest(uid, uid, "advisor", (dict(role="system",content=prompt),
                              dict(role="user",content=body)), schema,
                              dict(total_deadline_ms=policy.total_deadline_ms, max_output_tokens=policy.max_output_tokens))
        reply = await model.generate(request, deadline=monotonic()+policy.total_deadline_ms/1000)
    finally:
        await model.close()
    usage = reply.usage
    price = None
    if all(type(usage.get(k)) is int and usage[k] >= 0 for k in ("output_tokens", "uncached_tokens", "cached_tokens")):
        price = (usage["uncached_tokens"]*2 + usage["output_tokens"]*8 + (usage["cached_tokens"]+24)//25)
    with db:
        db.execute("UPDATE charges SET measured=?, usage=? WHERE id=?", (price,json.dumps(usage),uid))
    if reply.status != "completed" or price is None or price > cost:
        raise ValueError("Unconfirmed advisor request, reservation retained")
    return reply.output, dict(usage=usage, reserved_microcny=cost, peak_microcny=price,
                              measured_microcny=price, request_id=uid)


def audit_runs(home, adapter, instance, records):
    """Re-read independent registered evidence, not just the planner or batch verdict."""
    from .dev_domain import independent, receipt_policy
    from .dev_feedback import check_proof, evidence, receipt, registration, verify_manifest

    if (not records or not instance or Path(instance).name != instance or instance in (".", "..")
            or any(not re.fullmatch("[0-9a-f]{32}", r.get("run_id") or "") for r in records)
            or len({r["run_id"] for r in records}) != len(records)):
        return False
    root = (home/"instances"/adapter.version/instance).resolve()
    if root.parent != (home/"instances"/adapter.version).resolve():
        return False
    for record in records:
        entry = registration(adapter, record["goal"])
        if not entry or not entry.learning:
            return False
        rule = entry.learning
        kinds = set(rule.evidence).union(receipt_policy(record["goal"],rule))
        data = evidence(root,record["run_id"],"manifest","business_check","runtime_error",*kinds)
        summary = receipt(root,record["run_id"])
        if (len(data["manifest"]) != 1 or not verify_manifest(root, record["run_id"])
                or data["manifest"][0].get("request", {}).get("submission_id") != record.get("submission_id")
                or summary["goal"] != record["goal"]
                or summary["run_id"] != record["run_id"] or record["status"] != "passed"
                or data["manifest"][0].get("learning") != rule.fingerprint(entry.execute)
                or not check_proof(summary,data,adapter) or not independent(record["goal"],rule,data)):
            return False
    return True


def reconcile(db, adapter, profile, instance, batch_id, records, *, root=None):
    """Called after proof checks. Only the recorded submission may close an interrupted plan."""
    prior = db.execute("""SELECT p.id,p.goal,p.fingerprint,p.status,p.runs FROM plans p
        JOIN submissions s ON s.plan_id=p.id WHERE p.version=? AND p.build=? AND p.profile=?
        AND s.instance=? AND s.batch=?""", (adapter.version, adapter.build, profile, instance, batch_id)).fetchone()
    if prior is None:
        return False
    uid, goal, fingerprint, status, runs_before = prior
    if runs_before and json.loads(runs_before) != [r["run_id"] for r in records]:
        raise ValueError("Receipt sequence differs from plan")
    itinerary = db.execute("SELECT proposal FROM itineraries WHERE plan_id=?", (uid,)).fetchone()
    if itinerary:
        from .dev import read
        provider = routes(adapter).itinerary
        if not itinerary[0] or root is None or not provider:
            raise ValueError("Missing original itinerary")
        actor = read(root / "machine.json")["profiles"][profile]["character"]
        provider.confirm_sequence(root, records, json.loads(itinerary[0])["steps"], actor)
    else:
        case = routes(adapter).checklist(goal=goal)
        expected = case.steps if case else (adapter.driver + ".ensure_town", goal)
        if tuple(r["goal"] for r in records) != expected:
            raise ValueError("Receipt sequence differs from plan")
    runs = json.dumps([r["run_id"] for r in records])
    current, = catalog(db, adapter.version, profile, [goal.split(".")[-1]], readback=True)
    if current["fingerprint"] != fingerprint:
        raise ValueError("Changed validation contract")
    if status != "passed":
        db.execute("UPDATE plans SET status='passed',runs=? WHERE id=?", (runs, uid))
    return True


def last_step(root, records):
    """Read-only diagnostic. The last observed stage is not a success verdict."""
    from .dev_feedback import evidence, receipt
    run = records[-1]["run_id"]
    row = receipt(root, run)
    checks = evidence(root, run, "business_check")["business_check"]
    return dict(run_id=run, goal=row["goal"], status=row["status"], actions=row.get("actions"),
                last_stage=checks[-1].get("stage") if checks else None)


def replay(db, home, adapter, opt):
    """Re-evaluate an owned local batch against current checks; no live operation is submitted."""
    from .dev import read
    from .dev_instances import locate
    if not opt.instance or opt.instance == "auto" or not re.fullmatch("[0-9a-f]{32}", opt.task or ""):
        raise ValueError("Specify the original instance and batch id")
    root = locate(home,opt)
    if root != home/"instances"/adapter.version/opt.instance or not (root/"machine.json").is_file():
        raise ValueError("Unregistered replay root")
    machine = read(root/"machine.json")
    session = read(root/"session.json")
    if (session.get("profile") != opt.profile or machine.get("game_version") != adapter.version
            or session.get("sandbox_lease_id") or not opt.owner or opt.owner != session.get("owner")):
        raise ValueError("Wrong owner, fixture or active lease")
    records, locked = batches.original_runs(db, root, adapter, opt, session)
    if locked and (not records or not records[-1].get("run_id")):
        return dict(status="unverified", recorded=False, reason="unconfirmed_submission")
    if not records or any(not re.fullmatch("[0-9a-f]{32}", r.get("run_id") or "") for r in records):
        raise ValueError("Missing receipts")
    review = db.execute("""SELECT r.review_id FROM reviewed_runs r JOIN submissions s ON s.plan_id=r.plan_id
                           WHERE s.instance=? AND s.batch=?""", (opt.instance, opt.task)).fetchone()
    route = routes(adapter)
    case = route.checklist(goal=records[-1]["goal"])
    if review:
        if not case or case.profile != opt.profile:
            raise ValueError("Missing registered checklist")
        case.workflow.bound_review(db, root, adapter, opt, machine, records, review[0])
    elif any(route.checklist(goal=r["goal"]) for r in records):
        raise ValueError("Missing original checklist approval")
    if opt.operation == "analyze":
        if not review:
            raise ValueError("Unknown client checklist")
        return case.workflow.analyze(db, home, opt, adapter, records, root, review[0])
    proof = audit_runs(home,adapter,opt.instance,records)
    extra = {}
    if review:
        extra = dict(review_id=review[0], validation=case.report(root, records, adapter))
        proof = proof and extra["validation"]["status"] == "passed"
    if not proof or locked:
        closed = bool(route.itinerary and route.itinerary.closed_read_failure(
            db, home, adapter, opt, records, session))
        result = dict(extra, status="unverified", recorded=False, closed_read_failure=closed,
                      last_step=last_step(root, records))
        if route.itinerary and db.execute(
                """SELECT 1 FROM plans p JOIN submissions s ON p.id=s.plan_id JOIN itineraries i ON p.id=i.plan_id
                WHERE p.version=? AND p.build=? AND p.profile=? AND s.instance=? AND s.batch=?
                AND p.status='unknown' AND i.proposal IS NOT NULL""",
                (adapter.version,adapter.build,opt.profile,opt.instance,opt.task)).fetchone():
            if observed := route.itinerary.observations(root,session,machine,records,adapter):
                result["observations"] = observed
        return result
    linked = db.execute("""SELECT goal FROM plans p JOIN submissions s ON p.id=s.plan_id
        WHERE s.instance=? AND s.batch=? AND p.version=? AND p.build=? AND p.profile=?""",
        (opt.instance, opt.task, adapter.version, adapter.build, opt.profile)).fetchone()
    goal = linked[0] if linked else records[-1]["goal"]
    eligible = goal.removeprefix(adapter.driver+".") in route.profiles.get(opt.profile, ())
    if eligible:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if reconcile(db, adapter, opt.profile, opt.instance, opt.task, records, root=root):
                return dict(extra, status="passed", goal=goal, count=len(records), eligible=True)
    # Unlinked legacy batches remain diagnostic. Replay never creates a new plan.
    return dict(status="passed", goal=goal, count=len(records), eligible=eligible, recorded=False)


def requirements(adapter, goals, parameters):
    from .dev_feedback import registration
    result = {}
    for goal in goals:
        entry = registration(adapter, goal["name"])
        if entry:
            result[goal["name"]] = {k.removeprefix("required_"): list(value)
                                    for k, value in vars(entry).items() if k.startswith("required_") and value}
            if entry.parameter_requirements:
                extra = entry.parameter_requirements(parameters.get(goal["name"], goal.get("parameters", {})))
                result[goal["name"]]["parameters"] = {k: sorted(v) for k, v in extra.items()}
    return result


def mission(home, opt):
    from .dev import read
    version, profile = opt.game_version, opt.profile
    if opt.operation in ("history", "inspect"):
        return history.archive(home, opt)
    machine = read(home/"machine.json")
    adapter = resolve(machine, version)
    route = routes(adapter)
    archived = opt.operation == "replay" and profile in route.itinerary_only
    if not version or not archived and profile not in deployment(machine,adapter)["profiles"]:
        raise ValueError("Explicit registered version and fixture required")
    with closing(sqlite3.connect(home/"validation-plans.sqlite3")) as db:
        ledger(db)
        if opt.operation == "analyze":
            return dict(replay(db, home, adapter, opt), advisor_usage=history.charges(db))
        if opt.operation == "replay":
            result = replay(db, home, adapter, opt)
            with db:
                db.execute("""INSERT INTO plan_replays(plan_id,instance,batch,status)
                    SELECT plan_id,instance,batch,? FROM submissions WHERE instance=? AND batch=?""",
                    (result["status"], opt.instance, opt.task))
            return result
        if opt.operation == "run" and (not opt.owner or opt.instance != "auto" or opt.server or opt.lab
                or opt.lease_id or opt.qwen or opt.goal or opt.reuse or opt.full or opt.renewable
                or opt.resources not in (None,"full")):
            raise ValueError("Only independent full-resource fixture batches are permitted")
        if opt.operation not in ("preview","run") or not opt.request:
            raise ValueError("Use mission preview, run, history, inspect, replay or analyze")
        if opt.accept_3170 != (profile in route.story_consent):
            raise ValueError("Explicit --accept-3170 required only for a registered story contract")
        policy = read(opt.request)
        if isinstance(policy, dict) and "objective" in policy:
            if not route.itinerary:
                raise ValueError("Unsupported itinerary")
            return route.itinerary.run(db, home, opt, deployment(machine, adapter), adapter, policy)
        if profile in route.itinerary_only:
            raise ValueError("Opening quest requires an explicit itinerary")
        case = case_policy = None
        if isinstance(policy, dict) and "case_id" in policy:
            case = route.checklist(name=policy["case_id"])
            if not case or profile != case.profile:
                raise ValueError("Unsupported checklist for this version or fixture")
            case_policy, policy = policy, dict(allowed=[case.goal.split(".")[-1]])
        elif isinstance(policy, dict) and isinstance(policy.get("allowed"), list) and any(
                c.goal.split(".")[-1] in policy["allowed"] for c in route.cases):
            raise ValueError("Use a reviewed checklist")
        if (not isinstance(policy, dict) or "allowed" not in policy
                or set(policy) - {"allowed", "advisor", "budget_microcny"}
                or policy.get("advisor", "local") not in ("local", "flash")):
            raise ValueError("Invalid mission policy")
        if getattr(opt, "fresh_after", None) and not case_policy:
            raise ValueError("Fresh isolation requires an explicit checklist")
        retired = []
        if case_policy:
            case.workflow.validate(case_policy)
            retired = case.workflow.retired_chain(db, home, opt, deployment(machine, adapter), adapter,
                                                   case_policy["revision"])
        parent = retired[0] if retired else None
        rows = catalog(db,version,profile,policy["allowed"], retired=retired)
        billing = None
        if policy.get("advisor") == "flash":
            try:
                proposal,billing = asyncio.run(advise(db,rows,policy.get("budget_microcny")))
            finally:
                os.environ.pop("DEEPSEEK_API_KEY",None)
        else:
            proposal = dict(goal=rows[0]["goal"], focus=rows[0]["evidence"][0])
        selected = validate_choice(rows,proposal)
        batch = dict(game_version=version, profile=profile, resources="full",
                     goals=[dict(name=adapter.driver+".ensure_town"),dict(name=selected["goal"])])
        if case:
            batch["goals"] = [dict(name=name) for name in case.steps]
        if opt.accept_3170:
            batch["goals"][-1]["parameters"] = {"accept_3170": True}
        if getattr(opt, "accept_unverified_cost", False):
            from .dev_feedback import registration

            for goal in batch["goals"]:
                entry = registration(adapter, goal["name"])
                if entry and "accept_unverified_cost" in entry.descriptor["parameters_schema"]["properties"]:
                    goal.setdefault("parameters", {})["accept_unverified_cost"] = True
        draft = dict(proposal=proposal, batch=batch, billing=billing, checks=selected["evidence"])
        if case_policy:
            details = case.workflow.review(db, home, opt, deployment(machine, adapter), adapter,
                                             case_policy, selected["fingerprint"])
            draft.update(details)
        if opt.operation == "preview":
            params = {case.goal: case.parameters(deployment(machine, adapter), case_policy["revision"])} if case else {}
            draft["requirements"] = requirements(adapter, batch["goals"], params)
            draft["advisor_usage"] = history.charges(db)
            return draft
        uid = uuid4().hex
        with db:
            db.execute("BEGIN IMMEDIATE")
            if rows != catalog(db,version,profile,policy["allowed"], retired=retired):
                raise ValueError("Plan invalidated, history or contract changed")
            batches.prepared(db, uid, adapter, profile, selected)
            if case_policy:
                db.execute("INSERT INTO reviewed_runs VALUES(?,?)", (uid, draft["review_id"]))
                if parent:
                    db.execute("INSERT INTO fresh_runs VALUES(?,?)", (uid, parent))
                    draft["fresh_after"] = opt.fresh_after

        stream = case.stream(db, home, opt, adapter, case_policy, selected["fingerprint"], draft) if case else None
        return batches.run_plan(db, home, opt, adapter, uid, batch, draft, stream=stream, case=case,
                                fresh=bool(parent))
