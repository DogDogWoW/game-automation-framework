"""Development knowledge utilities. Migration operates on an isolated snapshot."""
from contextlib import closing
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time

BASE = "game.dnf"
LOCAL = BASE + ".local"


def shared_key(name):
    prefix, _, goal = name.partition(".")
    if prefix != "s9a5":
        return None
    domain = {"ensure_town": "scene", "verify_inventory": "inventory", "ensure_main": "equipment",
              "run_dungeon": "dungeon", "verify_dungeon_return": "dungeon", "verify_settlement": "dungeon", "recorded_route": "dungeon"}.get(goal)
    return "dnf.shared." + domain if domain else None


def layered_keys(name, game_version):
    version = game_version.lower()
    shared = shared_key(name)
    domain = shared.rsplit(".", 1)[-1] if shared else {
        "accept_quest": "quest", "progress_dialogue": "quest", "progress_mainline": "quest",
        "verify_skills": "skill", "verify_wearables": "equipment", "ensure_window": "inventory",
        "run_dungeon": "dungeon", "ensure_town": "scene", "verify_inventory": "inventory",
        "ensure_main": "equipment", "verify_item": "item", "talk_to_npc": "npc",
    }.get(name.partition(".")[2])
    keys = ["dnf.shared.overview", "dnf.profile." + version]
    if domain:
        keys += ["dnf.shared." + domain]
        if domain in ("equipment", "inventory", "item", "quest", "dungeon"):
            keys.append(f"dnf.topic.{version}.{domain}")
    if version == "s9a5":
        keys.append("dnf.world.shared.basics")
        if domain in ("scene", "npc", "equipment"):
            keys.append("dnf.world.shared.services")
        if (domain in ("scene", "quest", "dungeon") or domain == "item"
                or domain in ("equipment", "inventory") and version == "s9a5"):
            keys.append(f"dnf.world.{version}.{domain}")
    return keys


def store(home):
    # Include existing snapshots as well as versions discovered from new manifests.
    markers = (p for p in home.glob("domain-v*/migration.json") if p.is_file()
               and not p.parent.is_symlink() and re.fullmatch(r"domain-v[0-9][\w.+-]*", p.parent.name))
    latest = max(markers, key=lambda p: p.stat().st_mtime_ns, default=None)
    return latest.parent if latest else home


def versions(engine):
    return {p["id"]: p["version"] for p in engine.list_packages() if p["active"]}


def base_version(engine):
    version = versions(engine).get(BASE)
    if not isinstance(version, str) or not version:
        raise ValueError("No active domain knowledge package")
    return version


def backup(src, dest):
    if src.is_symlink():
        raise ValueError("Unexpected link in knowledge data")
    if src.is_dir():
        dest.mkdir()
        for child in src.iterdir():
            if not child.name.endswith(("-wal", "-shm", "-journal")):
                backup(child, dest / child.name)
    elif src.suffix == ".sqlite3":
        with closing(sqlite3.connect(src.as_uri()+"?mode=ro", uri=True)) as a, closing(sqlite3.connect(dest)) as b:
            a.backup(b)
            if b.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("Invalid SQLite snapshot")
    else:
        shutil.copy2(src, dest)


def retire_previous(previous, upgraded, version):
    """A generation rollback must not restore a superseded operational workflow."""
    from automation_knowledge_system import corrections
    with previous.index.connect() as db:
        _, old = previous.index.snapshot(db)
    with upgraded.index.connect() as db:
        _, current = upgraded.index.snapshot(db)
    retired = []
    for key, unit in current.items():
        if (unit["package_id"] != BASE or unit["governance"]["status"] != "deprecated"
                or version not in unit["scope"].get("game_versions", ())
                or key not in old or old[key]["governance"]["status"] != "verified"
                or version not in old[key]["scope"].get("game_versions", ())):
            continue
        corrections.report(previous, knowledge_id=key, game_version=version, revision=old[key]["revision"],
                           reason="新包已废弃此操作依据，旧代次仅供历史审计",
                           evidence=f"{BASE}@{unit['package_version']}:{key}:r{unit['revision']}")
        retired.append(key)
    return retired


def migrate(home, adapter, port):
    from automation_knowledge_system import __file__ as module
    from automation_knowledge_system.development import writer
    from .dev import free, write
    from .dev_feedback import active_units, index, next_local_version, previous_proof
    from .dev_instances import listing
    if not port or not 1024 <= port <= 65535:
        raise ValueError("Specify --port for the independent knowledge service")
    source_home = store(home)
    import yaml
    src = Path(module).resolve().parents[2] / "packages/games/dnf"
    package_info = yaml.safe_load((src / "manifest.yaml").read_bytes())["package"]
    target_version = package_info["version"]
    if package_info["id"] != BASE or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][\w.+-]+)?", target_version):
        raise ValueError("Invalid migration package")
    dest = home / f"domain-v{target_version}"
    if dest.exists():
        raise ValueError("Migration target already exists")
    free(port)
    if any(r.get("live") or r.get("unverified") or r.get("starting_until", 0) > time.time() for r in listing(home)):
        raise ValueError("Wait for running instances before migration")
    with tempfile.TemporaryDirectory(dir=home / "tmp") as tmp, writer(source_home / "knowledge"):
        stage = Path(tmp) / "snapshot"
        stage.mkdir()
        for name in ("knowledge", "verified", "local-versions"):
            if (source_home / name).is_dir():
                backup(source_home / name, stage / name)
        (stage / "packages").mkdir()
        for name in ("driver", "framework"):
            backup(source_home / "packages" / name, stage / "packages" / name)
        package = stage / "packages/games/dnf"
        shutil.copytree(src, package)
        engine = index(stage)
        before = versions(engine)
        previous = engine.status()["active_generation"]
        if base_version(engine) == target_version:
            raise ValueError("Unexpected migration source")
        original = active_units(engine)
        audit = []
        for key, unit in original.items():
            proof = previous_proof(stage, unit)
            if not proof:
                raise ValueError("Missing or mismatched local proof: " + key)
            audit.append(dict(id=key, revision=unit["revision"], validator=proof.get("validator"),
                              proof=unit["governance"]["verified_by"][0]["content_hash"],
                              verdict=proof.get("verdict", "legacy"), fingerprint=proof.get("fingerprint")))
        write(stage / "audit.json", audit)
        if any(u["scope"]["game_versions"] != [adapter.version] for u in original.values()):
            raise ValueError("Foreign local experience")
        roots = [package]
        if LOCAL in before:
            prior = stage / "local-versions" / before[LOCAL]
            local = prior.with_name(next_local_version(stage, engine, target_version))
            shutil.copytree(prior, local)
            path = local / "manifest.yaml"
            doc = json.loads(path.read_text(encoding="utf-8"))
            if doc["package"]["id"] != LOCAL or doc["package"]["version"] != before[LOCAL]:
                raise ValueError("Local manifest mismatch")
            doc["package"]["version"] = local.name
            doc["dependencies"]["packages"] = [{"id": BASE, "version_range": target_version}]
            write(path, doc)
            roots.append(local)
        engine.rebuild(roots, preserve_other=True)
        generation = engine.status()["active_generation"]
        after = versions(engine)
        def content(units):
            return {k: {f: v for f, v in u.items() if f != "package_version"} for k, u in units.items()}
        if (base_version(engine) != target_version or content(original) != content(active_units(engine))
                or LOCAL in before and after.get(LOCAL) != local.name):
            raise ValueError("Upgrade changed prior experience")
        engine.rollback(previous)
        if versions(engine) != before:
            raise ValueError("Cannot restore previous generation")
        engine.rollback(generation)
        if versions(engine) != after:
            raise ValueError("Cannot restore upgraded generation")
        retired = retire_previous(index(home), engine, adapter.version)
        for directory in ("registry", "tmp", "logs"):
            (stage / directory).mkdir()
        write(stage / "machine.json", dict(game_version=adapter.version, knowledge_port=port))
        result = dict(version=adapter.version, previous=previous, generation=generation, before=before,
                      after=after, preserved_units=len(original), rollback_checked=True, retired=retired)
        write(stage / "migration.json", result)
        stage.rename(dest)
    return result


def arguments(parser):
    for name in ("domain", "build", "issue", "evidence", "suggestion", "correction-id"):
        parser.add_argument("--" + name)
    parser.add_argument("--id", "--knowledge-id", dest="knowledge_id")
    parser.add_argument("--kind", default="rule", choices=("rule", "behavior", "fact", "timeout", "conflict"))
    parser.add_argument("--revision", type=int)
    parser.add_argument("--port", type=int)


def revalidate(engine, home, adapter, opt):
    from .dev_instances import locate
    if not opt.instance or not opt.run_id or not opt.correction_id:
        raise ValueError("Specify --correction-id, --instance and --run-id")
    return apply_receipt(engine, locate(home, opt), adapter, opt.run_id, opt.correction_id, opt.suggestion)


def apply_receipt(engine, root, adapter, run_id, correction_id, suggestion=None, *, automatic=False):
    from datetime import datetime
    from math import isfinite
    from automation_knowledge_system import corrections
    from .dev_feedback import check_proof, evidence, receipt, registration, source, unit_id, verify_manifest
    if not verify_manifest(root, run_id):
        raise ValueError("Incomplete or inconsistent evidence manifest")
    summary = receipt(root, run_id)
    goal = summary["goal"]
    manifest, = evidence(root, run_id, "manifest")["manifest"]
    entry = registration(adapter, goal, manifest)
    if not entry or not entry.learning or summary["run_id"] != run_id:
        raise ValueError("No matching registered revalidation contract")
    rule = entry.learning
    additional = set(receipt_policy(goal, rule)).difference(rule.evidence) if automatic else ()
    records = evidence(root, run_id, "manifest", "runtime_error", "business_check", *rule.evidence, *additional)
    fingerprint = rule.fingerprint(entry.execute)
    if records["manifest"] != [manifest] or not fingerprint or manifest.get("learning") != fingerprint:
        raise ValueError("Receipt or validator changed")
    if automatic and not independent(goal, rule, records):
        raise ValueError("Independent evidence required")
    for fn in rule.sources(entry.execute):
        source(fn)

    def validate(row, proof):
        timestamp = manifest.get("knowledge_checked_at")
        if automatic and (row["status"] != "pending" or row["kind"] not in ("behavior", "rule")
                          or row["knowledge_id"] != unit_id(adapter, goal)):
            return False
        return (type(timestamp) in (int, float) and isfinite(timestamp)
                and timestamp >= datetime.fromisoformat(row["created_at"]).timestamp()
                and row["knowledge_id"] in (unit_id(adapter, goal), shared_key(goal),
                                            *entry.optional_knowledge, *entry.mandatory_knowledge)
                and row["replacement"] == rule.summary and proof["evidence_id"] == run_id
                and check_proof(summary, records, adapter))

    return corrections.verify(engine, correction_id=correction_id, game_version=adapter.version,
                              build=adapter.build, validator=validate, proof=dict(evidence_id=run_id),
                              replacement=None if automatic else suggestion or rule.summary)


def _receipts(goal):
    from importlib import import_module
    from .game_packages.dnf import client_versions

    driver, sep, _ = goal.partition(".")
    if not sep or not driver.isidentifier():
        return None
    package = f"{client_versions.__name__}.{driver}"
    try:
        return import_module(package + ".receipts")
    except ModuleNotFoundError as error:
        if error.name not in (package, package + ".receipts"):
            raise
        return None


def receipt_policy(goal, rule):
    """Only an installed version-specific proof can enable automatic approval."""
    provider = _receipts(goal)
    return provider.receipt_policy(goal, rule) if provider and rule else ()


def inspection_contracts(versions):
    from automation_knowledge_system.pvf import BUILDS
    from .dev_feedback import registry, unit_id
    from .dev_versions import adapters
    targets = adapters()
    result = {}
    for version in versions:
        adapter = targets[version]
        if adapter.build != BUILDS[version]:
            raise ValueError("Validator and resource build mismatch")
        if not adapter.provider:
            result[version] = dict(mode="independent_project", goals=[])
            continue
        goals = []
        for (goal, revision), entry in sorted(registry(adapter.driver).entries["goal"].items()):
            rule = entry.learning
            proof = receipt_policy(goal, rule)
            goals.append(dict(goal=goal, revision=revision, unit=unit_id(adapter, goal) if rule else None,
                              evidence=sorted(set(rule.evidence).union(proof)) if rule else [],
                              fingerprint=rule.fingerprint(entry.execute) if rule else None,
                              automatic=bool(proof)))
        result[version] = dict(mode="existing_receipts", goals=goals)
    return result


def independent(goal, rule, records):
    provider = _receipts(goal)
    return bool(provider and rule and provider.independent(goal, rule, records))


def recheck(engine, home, adapter, opt):
    """Consume only existing, same-instance receipts. No scheduling or runtime actions."""
    import re
    import subprocess
    from automation_knowledge_system import corrections
    from .dev_feedback import connect, receipt, registration, unit_id, revoked
    from .dev_instances import locate
    if not opt.instance or opt.instance == "auto" or opt.suggestion or opt.correction_id:
        raise ValueError("Specify a registered --instance without a replacement or correction ID")
    root = locate(home, opt)
    scope = dict(game_version=adapter.version, build=adapter.build)
    pending = {r["knowledge_id"]: r for r in corrections.history(**scope, pending=True)
               if r["status"] == "pending" and r["kind"] in ("behavior", "rule")
               and r["build"] == adapter.build and r["replacement"]}
    matched, rejected = [], []
    runs = [opt.run_id] if opt.run_id else []
    if pending and not runs:
        with connect(root/"resident/runs.sqlite3") as db:
            runs = [r[0] for r in db.execute("SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 32")]
    seen = set()
    for run_id in runs:
        if not pending:
            break
        goal = None
        try:
            if not re.fullmatch("[0-9a-f]{32}", run_id):
                raise ValueError("Invalid run ID")
            summary = receipt(root, run_id)
            goal = summary["goal"]
            if not isinstance(goal, str) or not goal:
                raise ValueError("Unknown receipt goal")
            if goal in seen:
                continue
            key = unit_id(adapter, goal)
            row = pending.get(key)
            if not row:
                continue
            # A later failure or incomplete readback precludes falling back to an older success.
            seen.add(goal)
            entry = registration(adapter, goal)
            if (not entry or not entry.learning or row["replacement"] != entry.learning.summary
                    or summary["status"] != "passed"):
                raise ValueError("Unconfirmed registered result")
            if revoked(adapter, goal, entry) - {key}:
                raise ValueError("A required or shared rule remains quarantined")
            event = apply_receipt(engine, root, adapter, run_id, row["correction_id"], automatic=True)
            matched.append(dict(knowledge_id=key, revision=event["new_revision"], evidence_id=run_id))
            del pending[key]
        except (ValueError, KeyError, IndexError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            rejected.append(dict(reason=getattr(exc, "code", type(exc).__name__)))
            if not isinstance(goal, str) or not goal:
                break
    return dict(verified=matched, rejected=rejected, pending=[
        r["knowledge_id"] for r in corrections.history(**scope, pending=True)])


def command(home, opt):
    from automation_knowledge_system import corrections, __file__ as module
    from .dev import read
    from .dev_feedback import index
    from .dev_versions import adapters, resolve
    version, action = opt.game_version, opt.operation
    if version not in corrections.DNF_VERSIONS:
        raise ValueError("Specify a supported --game-version")
    adapter = adapters().get(version)
    build = adapter.build if adapter else None
    if opt.build and opt.build != build:
        raise ValueError("Unregistered client build")
    if adapter and adapter.provider:
        resolve(read(home / "machine.json"), version)
    if action in ("migrate", "verify", "recheck") and (not adapter or not adapter.provider):
        raise ValueError("Offline version has no validation adapter")
    if action == "migrate":
        return migrate(home, adapter, opt.port)
    if action in ("stop", "rollback"):
        from .dev import Session
        from .dev_instances import serial, listing
        from automation_knowledge_system.development import writer
        target = store(home)
        if target == home or not adapter or not adapter.provider or not opt.owner:
            raise ValueError("An owner and a migrated runtime are required")
        with serial(home / "registry/index.lock"), serial(target / "registry/services.lock"):
            if any(r["live"] or r["unverified"] or r.get("starting_until", 0) > time.time() for r in listing(home)):
                raise ValueError("Shared knowledge is still in use")
            session = Session(target, opt)
            if session.state.get("owner") not in (None, opt.owner):
                raise ValueError("Another session owns the knowledge service")
            if action == "stop":
                session.stop_shared("knowledge")
                return dict(stopped=not session.live("knowledge"))
            with writer(target / "knowledge"):
                engine = index(home)
                if opt.generation not in [g["generation"] for g in engine.status()["generations"]]:
                    raise ValueError("Unknown local generation")
                return engine.rollback(opt.generation)
    engine = index(home)
    scope = dict(game_version=version, build=build)
    key = opt.knowledge_id
    if action in ("history", "pending"):
        items = corrections.history(knowledge_id=key, pending=action == "pending", **scope)
        if action == "pending" and not key:
            from .dev_common_review import pending_reviews
            items.extend(pending_reviews(version))
        return items
    if action in ("recheck", "verify"):
        validate = recheck if action == "recheck" else revalidate
        return dict(validate(engine, home, adapter, opt), ledger=corrections.ledger_identity("business_correction"))
    if action == "report" and key:
        return corrections.report(engine, knowledge_id=key, revision=opt.revision, reason=opt.issue,
                                  game_version=version, build=opt.build, kind=opt.kind,
                                  replacement=opt.suggestion, evidence=opt.evidence, resolves=opt.correction_id)
    if action == "impact" and key:
        return corrections.impact(engine, knowledge_id=key, **scope)
    if action != "inspect":
        raise ValueError("Use inspect, pending, history, verify, recheck, migrate, stop, rollback or report/impact with --id")
    if opt.domain and key:
        raise ValueError("Choose one of --domain and --id")
    scope = dict(game_id="dnf", game_version=version)
    if build:
        scope["client_build"] = build
    key = key or ("dnf.shared." + opt.domain if opt.domain else "dnf.profile." + version.lower())
    unit = engine.get(key, scope=scope)
    if opt.revision is not None and unit["revision"] != opt.revision:
        raise ValueError("Requested revision is not active")
    result = {field: unit[field] for field in ("id", "revision", "summary", "package_version")}
    result.update(version=version, build=build)
    if opt.full:
        result.update(body=unit["content"].get("data", unit["body"]), governance=unit["governance"])
    if opt.domain:
        profile = engine.get("dnf.profile." + version.lower(), scope=scope)
        if profile.get("correction_id") or unit.get("correction_id"):
            result.update(profile=profile["summary"], matrix="pending revalidation")
        else:
            docs = Path(module).resolve().parents[2] / "docs/dnf"
            data = read(docs / (version + ".json"))
            result["matrix"] = profile["content"].get("data", {}).get("domains", data["domains"])[opt.domain]
            if (opt.full and version == "S9A5"
                    and opt.domain in ("item", "inventory", "equipment", "quest", "dungeon")):
                from automation_knowledge_system.pvf import BUILDS
                from automation_knowledge_system.engine import EngineError
                try:
                    topic = engine.get(f"dnf.topic.{version.lower()}.{opt.domain}",
                                       scope=dict(scope, client_build=build or BUILDS[version]))
                except EngineError as exc:
                    if exc.code != "knowledge_not_found":
                        raise
                else:
                    result["topic"] = topic["content"].get("data", topic["summary"])
            result["related"] = read(docs / "common.json")[opt.domain][-1]
            if opt.full:
                result["sources"] = [item for item in data["sources"] if item["id"] in result["matrix"]["sources"]]
    return result
