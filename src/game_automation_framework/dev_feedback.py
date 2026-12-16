"""Offline review of owned Runtime receipts. Never index input, raw logs or character data."""
from contextlib import closing, contextmanager
from datetime import date
import hashlib
import inspect
from functools import lru_cache

from .dev_versions import resolve
from .dev_domain import base_version, shared_key, store
from .registry import build_registry
import json
from pathlib import Path
import re
import sqlite3
import subprocess

from .runtime.summary import project

PACKAGE = "game.dnf.local"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def connect(path):
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2))


def receipt(root, run_id):
    with connect(root / "resident/runs.sqlite3") as db:
        row = db.execute("SELECT view FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            raise ValueError("No such development run")
        view = json.loads(row[0])
        return project(view, view.get("_run_metrics", {}))


def evidence(root, run_id, *kinds):
    with connect(root / "resident/evidence/evidence.sqlite3") as db:
        return {k: [json.loads(row[0]) for row in db.execute(
            "SELECT bytes FROM artifacts WHERE run_id=? AND kind=? ORDER BY rowid", (run_id, k))] for k in kinds}


def verify_manifest(root, run_id):
    """Require the committed result, its owner and every referenced artifact to agree."""
    try:
        with connect(root / "resident/runs.sqlite3") as db:
            row = db.execute("SELECT request, view FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if not row:
                return False
            request, view = map(json.loads, row)
        with connect(root / "resident/evidence/evidence.sqlite3") as db:
            artifacts = {}
            for ref, kind, data, checksum in db.execute(
                    "SELECT ref,kind,bytes,sha256 FROM artifacts WHERE run_id=?", (run_id,)):
                if digest(data) != checksum:
                    return False
                artifacts[ref] = (kind, data)
        def unique(kind):
            ref, = (r for r, (k, _) in artifacts.items() if k == kind)
            return ref, json.loads(artifacts[ref][1])
        start, manifest = unique("manifest")
        result, record = unique("run_result")
        end, final = unique("manifest_result")
        refs = final["evidence_refs"]
        kind = manifest["kind"]
        return (view["run_id"] == run_id and view["state"] == "finished"
                and view["kind"] == kind and view["runtime_instance_id"] == manifest["runtime_instance_id"]
                and view["target"] == manifest["target"]["target"] == request["target"]
                and view["submission_id"] == request["submission_id"]
                and request == dict(manifest["request"], kind=kind)
                and record["result"] == view[("action" if kind == "behavior" else kind) + "_result"]
                and start == final["manifest_ref"] and result == final["result_ref"]
                and {start, result} <= set(refs) <= artifacts.keys()
                and view["evidence_refs"][:len(refs)+1] == [*refs, end]
                and all(r in refs or r == end or k == "timing" or
                        (k == "operation" and json.loads(data)["phase"] == "recovery_status")
                        for r, (k, data) in artifacts.items()))
    except (OSError, sqlite3.Error, TypeError, KeyError, IndexError, ValueError):
        return False


def module_for(reason, stage, missing=()):
    owners = {item.get("owner") for item in missing}
    if len(owners) == 1 and owners <= {"Driver", "Environment", "Framework", "Knowledge"}:
        return owners.pop()
    if reason in ("MODEL_UNAVAILABLE", "INVALID_PLAN") or stage == "planning":
        return "Planner"
    if reason in ("KNOWLEDGE_UNAVAILABLE", "knowledge_unavailable", "KNOWLEDGE_REVOKED"):
        return "Knowledge"
    if reason in ("UNSUPPORTED_CAPABILITY", "missing_capability", "event_source_gap"):
        return "Driver"
    if reason in ("CONTROL_BUSY", "LEASE_EXPIRED", "STORAGE_UNAVAILABLE", "evidence_commit_failed"):
        return "Environment"
    if reason in ("RESULT_UNKNOWN", "result_unknown", "INVALID_ARGUMENT", "INTERNAL_ERROR"):
        return "Framework"
    if reason == "server_anomaly":
        return "Server"
    return "Unclassified"


def record_failure(history, root, adapter, summary, gap):
    from datetime import datetime, timezone
    reason, stage = gap["reason"], gap.get("stage") or "admission"
    goal, run = summary["goal"], summary["run_id"]
    missing = gap.get("missing", [])
    problem = ""
    revision = None
    if run and (root / "resident/evidence/evidence.sqlite3").exists():
        data = evidence(root, run, "runtime_error", "manifest")
        errors = data["runtime_error"]
        problem = (errors[-1].get("message") if errors else "") or ""
        if data["manifest"]:
            revision = data["manifest"][0].get("learning")
    signature = (adapter.build, goal, stage, reason, problem)
    if missing:
        signature += (json.dumps(missing, sort_keys=True),)
    key = digest(str(signature).encode())[:16]
    prior = history.get(key, {})
    when = datetime.now(timezone.utc).isoformat()
    occurrences = list(prior.get("occurrences", []))
    if prior and not occurrences:
        occurrences.append({k: prior.get(k) for k in ("instance", "run_id", "evidence", "status",
                                                        "regression", "fix_commit")})
    if run and any(r.get("run_id") == run and r.get("instance") == str(root) for r in occurrences):
        return
    occurrences.append(dict(instance=str(root), run_id=run, seen=when, evidence=summary["evidence_refs"],
                            validator=revision, status="open"))
    history[key] = dict(version=adapter.build, game_version=adapter.version, goal=goal, stage=stage,
                        instance=str(root), module=module_for(reason, stage, missing), expected="satisfied",
                        actual=reason, status="open", run_id=run, validator=revision, missing=missing,
                        evidence=summary["evidence_refs"], regression=None, fix_commit=None,
                        first_seen=prior.get("first_seen", when if not prior else None), last_seen=when,
                        count=len(occurrences), occurrences=occurrences, reviews=prior.get("reviews", []),
                        condition=dict(stage=stage, code=reason, build=adapter.build,
                                       requires="same_signature_post_fix_proof" if run else "capability_preflight"),
                        error_fingerprint=digest(problem.encode()),
                        prior_runs=list(dict.fromkeys([*prior.get("prior_runs", []),
                                                       *[r["run_id"] for r in occurrences[:-1] if r.get("run_id")]])))


@lru_cache
def registry(driver):
    return build_registry([driver])


def registration(adapter, goal, manifest=None):
    entries = registry(adapter.driver)
    if manifest:
        ref = manifest["registration"]
        if ref["name"] == goal and manifest["kind"] in entries.entries:
            return entries.get(manifest["kind"], ref)
        return None
    return entries.entries["goal"].get((goal, "1.0"))


def check_proof(summary, records, adapter=None):
    adapter = adapter or resolve({})
    if summary["status"] != "passed" or records.get("runtime_error"):
        return False
    try:
        manifest, = records["manifest"]
        target = manifest["target"]
        adapter.check(target)
        entry = registration(adapter, summary["goal"], manifest)
        if not entry or not entry.learning or target["target"]["environment_id"] != adapter.environment:
            return False
        rule = entry.learning
        stages = {r["stage"] for r in records.get("business_check", [])}
        return bool(rule.evidence and all(records.get(k) for k in rule.evidence)
                    and set(rule.stages) <= stages and rule.assertions.items() <= summary["assertions"].items()
                    and rule.verify(records))
    except (ValueError, TypeError, KeyError, IndexError):
        return False


def index(root):
    from automation_knowledge_system.engine import KnowledgeEngine
    root = store(root)
    return KnowledgeEngine(root / "knowledge/knowledge-index.sqlite3", root / "packages")


def active_units(engine):
    with engine.index.connect() as db:
        packages = engine.index.stored_packages(db, engine.index.active(db))
        return {u["id"]: u for p in packages if p.manifest["package"]["id"] == PACKAGE for u in p.units}


def unit_id(adapter, goal):
    return f"{adapter.game}.{adapter.driver}.local." + goal.removeprefix(adapter.driver + ".")


def source(fn):
    repo = Path(__file__).resolve().parents[2]
    name = Path(inspect.getsourcefile(fn)).resolve().relative_to(repo).as_posix()
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.DEVNULL)
    commit = git("rev-parse", "HEAD").decode().strip()
    content = git("show", commit + ":" + name)
    if content.replace(b"\r\n", b"\n") != (repo / name).read_bytes().replace(b"\r\n", b"\n"):
        raise ValueError("Uncommitted workflow, keep candidate pending")
    return {"repository": "game-automation-framework", "commit": commit, "path": name,
            "content_hash": digest(content), "type": "workflow"}


def previous_proof(root, unit):
    proof = unit["governance"]["verified_by"][0]["content_hash"]
    if re.fullmatch("[a-f0-9]{64}", proof):
        path = store(root) / "verified" / (proof + ".json")
        if path.is_file() and digest(data := path.read_bytes()) == proof:
            return json.loads(data)
    return {}


def revoked(adapter, goal, entry=None):
    from automation_knowledge_system.corrections import blocked_ids
    ids = {"dnf.domain", shared_key(goal), unit_id(adapter, goal)}
    if entry:
        ids.update((*entry.mandatory_knowledge, *entry.optional_knowledge))
    return blocked_ids([dict(knowledge_id=k) for k in ids if k],
                       game_version=adapter.version, build=adapter.build)


def applicable(home, adapter):
    """A pinned proof is retained on disk while a changed verifier awaits a new readback."""
    from automation_knowledge_system import corrections
    engine = index(home)
    with engine.index.connect() as db:
        _, snapshot = engine.index.snapshot(db)
    effective, hidden = corrections.apply(snapshot, dict(game_id=adapter.game, game_version=adapter.version,
                                                        client_build=adapter.build))
    result = {}
    for key, unit in active_units(engine).items():
        name = unit["title"]
        if adapter.version not in unit["scope"]["game_versions"]:
            continue
        entry = next((items[(name, "1.0")] for items in registry(adapter.driver).entries.values()
                      if (name, "1.0") in items and items[name, "1.0"].learning), None)
        if not entry or key in hidden or hidden.intersection(
                (shared_key(name), *entry.mandatory_knowledge, *entry.optional_knowledge)):
            continue
        if effective[key].get("correction_id"):
            if effective[key]["summary"] == entry.learning.summary:
                result[name] = key
            continue
        data = previous_proof(home, unit)
        if (data.get("fingerprint") and data["fingerprint"] == entry.learning.fingerprint(entry.execute)
                and data.get("verdict") == "supported" and data.get("goal") == name):
            result[name] = key
    return result


def next_local_version(root, engine, base):
    prefix = base.rsplit(".", 1)[0] + "."
    versions = [int(p["version"].split(".")[-1]) for p in engine.list_packages(all_versions=True)
                if p["id"] == PACKAGE and p["version"].startswith(prefix)]
    versions.extend(int(p.name.split(".")[-1]) for p in (root / "local-versions").glob(prefix + "*")
                    if p.is_dir() and p.name.split(".")[-1].isdigit())
    return f"{prefix}{max(versions, default=0)+1}"


def promote(root, engine, adapter, goal, text, proof, sources, *, supersedes=None):
    units = active_units(engine)
    key = unit_id(adapter, goal)
    if supersedes is not None:
        if units.get(key, {}).get("revision") != supersedes:
            raise ValueError("Prior revision changed")
    elif key in units:
        if units[key]["summary"] != text:
            raise ValueError("Conflicting candidate, review required")
        return engine.status()["active_generation"]
    base = base_version(engine)
    version = next_local_version(root, engine, base)
    folder = root / "local-versions" / version
    docs = []
    units[key] = dict(schema_version="1.0", id=key, revision=(supersedes or 0)+1, type="workflow", title=goal,
        scope=dict(domains=["game"], game_ids=[adapter.game], game_versions=[adapter.version],
                   client_builds=[adapter.build]), summary=text,
        relations=dict(depends_on=[adapter.game + ".domain"]),
        activation=dict(triggers=[goal], default_projection="summary",
                        projections=["summary", "operational", "detailed", "source"]),
        governance=dict(status="verified", confidence="supported", last_verified=date.today().isoformat(),
                        source_refs=sources, verified_by=[dict(type="local_readback", content_hash=proof,
                                                              path=f"verified/{proof}.json")]))
    versions = set()
    for identity, unit in units.items():
        versions.update(unit["scope"]["game_versions"])
        md = f"content/{identity}.md"
        doc = {k: v for k, v in unit.items() if k not in (
            "body", "package_id", "package_version", "asset_path", "package_compatibility")}
        doc["content"] = dict(format="markdown", path=md)
        docs.extend([(f"units/{identity}.yaml", doc),
                     (md, unit.get("body") or "# " + unit["title"] + "\n\n" + unit["summary"] + "\n")])
    manifest = dict(schema_version="1.0", package=dict(id=PACKAGE, name="本机复验", kind="game", version=version),
                    compatibility=dict(game_ids=["dnf"], game_versions=sorted(versions)),
                    dependencies=dict(packages=[{"id": "game.dnf", "version_range": base}]),
                    contents=[dict(path=f, knowledge_ids=[d["id"]]) for f, d in docs if f.endswith(".yaml")])
    for path, data in [*docs, ("manifest.yaml", manifest)]:
        dest = folder / path
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), encoding="utf-8")
    engine.validate_package(folder)
    engine.import_package(folder)
    return engine.activate_package(PACKAGE, version)["generation"]


def collect(root, engine, db, adapter, goal, rule, value, sources, valid):
    from automation_knowledge_system.development import collect as intake
    from automation_knowledge_system import corrections
    key = unit_id(adapter, goal)
    if adapter.game == "dnf" and (adapter.version not in corrections.DNF_VERSIONS or
            revoked(adapter, goal, registration(adapter, goal))):
        return "quarantined"
    prior = active_units(engine).get(key)
    verdict = "supported" if valid else "pending"
    supersedes = None
    if prior:
        old = previous_proof(root, prior)
        if prior["summary"] != rule.summary:
            if not (valid and rule.revision.isdecimal() and str(old.get("validator")).isdecimal()
                    and int(rule.revision) > int(old["validator"])):
                verdict = "conflict"
            else:
                supersedes = prior["revision"]
        elif value.get("fingerprint") and value["fingerprint"] != old.get("fingerprint"):
            supersedes = prior["revision"]
    if rule.review_required and verdict == "supported":
        verdict = "pending"  # The checklist reviewer is not a knowledge publisher.
    data = dict(game_id=adapter.game, game_version=adapter.version, driver_id=adapter.driver,
                client_build=adapter.build, domains=["game"])
    blob = json.dumps(dict(scope=data, goal=goal, validator=rule.revision, verdict=verdict,
                           summary=rule.summary, supersedes=supersedes, **value), sort_keys=True).encode()
    proof = digest(blob)
    folder = root / "verified"
    folder.mkdir(exist_ok=True)
    (folder / (proof + ".json")).write_bytes(blob)
    result = intake(db, root / "knowledge", engine, proof=proof, title=goal, summary=rule.summary,
                    scope=data, identity=key, verdict=verdict, verified_pending=bool(valid and verdict == "pending"))
    if verdict != "supported" or result["status"] != "validated":
        return result["status"]
    generation = promote(root, engine, adapter, goal, rule.summary, proof, sources, supersedes=supersedes)
    if rule.dependencies:
        from .dev_common_review import record_candidate
        record_candidate(adapter, goal, proof, rule)
    return generation


@contextmanager
def feedback_writer(home):
    """Serialize local feedback and reviews independently of knowledge storage."""
    folder = home / "feedback"
    folder.mkdir(exist_ok=True)
    with closing(sqlite3.connect(folder / "writer.sqlite3", timeout=45)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield


def record(root, summary, adapter=None, home=None):
    adapter = adapter or resolve({})
    home = home or root
    goal, run = summary.get("goal"), summary["run_id"]
    admission = run is None and summary["status"] == "blocked"
    if not re.fullmatch(r"[a-z0-9_]+(?:\.[a-z0-9_]+)+", goal or "") or not (
            admission or re.fullmatch(r"[a-f0-9]{32}", run or "")):
        return "pending"
    from .dev import write
    key = goal
    if not goal.startswith(adapter.driver + "."):
        if not any((goal, "1.0") in group for group in registry(adapter.driver).entries.values()):
            return "pending"
        key = f"{adapter.driver}.{goal}"
    path = home / "feedback" / (key + ".json")
    if summary["status"] != "passed":
        with feedback_writer(home):
            history = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            for gap in summary["capability_gaps"]:
                record_failure(history, root, adapter, summary, gap)
            write(path, history)
        return "open"
    manifest = evidence(root, run, "manifest")["manifest"]
    entry = registration(adapter, goal, manifest[0]) if len(manifest) == 1 else None
    if not entry or not entry.learning:
        return "pending"
    if not summary.get("actions") and not entry.read_only and not entry.learning.stages:
        return "already_satisfied"
    rule = entry.learning
    if adapter.game == "dnf" and revoked(adapter, goal, entry):
        return "quarantined"
    data = evidence(root, run, "manifest", "runtime_error", "business_check", *rule.evidence)
    fingerprint = rule.fingerprint(entry.execute)
    valid = (fingerprint and fingerprint == manifest[0].get("learning")
             and verify_manifest(root, run) and check_proof(summary, data, adapter))
    sources = []
    if valid:
        try:
            sources = [source(fn) for fn in rule.sources(entry.execute)]
        except (ValueError, OSError, subprocess.CalledProcessError):
            valid = False
    value = dict(run=run, assertions=rule.assertions if valid else {}, fingerprint=fingerprint,
                 evidence=digest(json.dumps(data, sort_keys=True).encode()))
    from automation_knowledge_system.development import writer
    if valid and path.exists() and hasattr(adapter.provider, "regression"):
        from .dev_gaps import audit
        audit(home, adapter, instance=root, summary=summary)
    home = store(home)
    with writer(home / "knowledge") as db:
        return collect(home, index(home), db, adapter, goal, rule, value, sources, valid)


def review(root, run_id):
    summary = receipt(root, run_id)
    data = evidence(root, run_id, "runtime_error", "business_check")
    return {"summary": summary, "stage": [row["stage"] for row in data["business_check"][-3:]],
            "errors": [dict(code=e.get("code"), message=str(e.get("message", ""))[:180])
                       for e in data["runtime_error"][-2:]]}


def external(session, name, rule, sample):
    """Registered non-Runtime results (e.g. packet and startup verification)."""
    from automation_knowledge_system.development import writer
    home = store(getattr(session, "home", session.root))
    goal = session.adapter.driver + "." + name
    sources = []
    valid = bool(rule.verify(sample))
    if valid:
        try:
            sources.append(source(rule.verify))
        except (OSError, ValueError, subprocess.CalledProcessError):
            valid = False
    value = dict(evidence=digest(json.dumps(sample, sort_keys=True).encode()))
    with writer(home / "knowledge") as db:
        return collect(home, index(home), db, session.adapter, goal, rule, value, sources, valid)


def return_report(root, records, adapter):
    """Compatibility entry for registered case reports."""
    case = adapter.missions.checklist(goal=records[-1]["goal"])
    if not case:
        return dict(status="unverified")
    return case.report(root, records, adapter)
