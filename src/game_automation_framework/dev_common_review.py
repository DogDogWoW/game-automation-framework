"""Cross-version evidence for local review only. Never activates a shared rule."""
from collections import defaultdict
from contextlib import closing, contextmanager
import hashlib
import inspect
import os
from pathlib import Path
import re
import sqlite3

from .dev_domain import shared_key
from .dev_feedback import registration, unit_id
from .dev_versions import adapters
from .game_packages.dnf import domain


@contextmanager
def _store(path, *, write=False):
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        if write:
            db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS common_evidence (
            version TEXT, build TEXT, goal TEXT, predicate TEXT, source TEXT, proof TEXT UNIQUE,
            PRIMARY KEY(version, build, goal, predicate, source))""")
        yield db


def _path():
    name = os.environ.get("DNF_KNOWLEDGE_CORRECTIONS")
    if not name:
        return None
    path = Path(name)
    if not path.is_absolute():
        raise ValueError("Expected an absolute local correction database path")
    return path.with_name("common-review.sqlite3")


def _contract(adapter, goal):
    from automation_knowledge_system import corrections
    if not goal.startswith(adapter.driver + ".") or not adapter.provider or adapter.game != "dnf":
        return None
    entry = registration(adapter, goal)
    if not entry or not entry.learning:
        return None
    rule = entry.learning
    common = [fn for fn in rule.dependencies if inspect.getmodule(fn) is domain]
    if not common:
        return None
    ids = {unit_id(adapter, goal), "dnf.domain", shared_key(goal), *entry.mandatory_knowledge,
           *entry.optional_knowledge} - {None}
    refs = [dict(knowledge_id=key) for key in ids]
    if corrections.blocked_ids(refs, game_version=adapter.version, build=adapter.build):
        return None
    source = rule.fingerprint(entry.execute)
    if not source:
        return None
    predicate = hashlib.sha256()
    for fn in sorted(common, key=lambda f: f.__qualname__):
        predicate.update(f"{fn.__module__}.{fn.__qualname__}\n{inspect.getsource(fn)}".encode())
    return rule, predicate.hexdigest(), source


def record_candidate(adapter, goal, proof, rule):
    """Called after deterministic intake validation, with its redacted evidence digest."""
    path = _path()
    if path is None:
        return
    from automation_knowledge_system.corrections import DNF_VERSIONS
    if adapter.version not in DNF_VERSIONS or not isinstance(proof, str) or not re.fullmatch("[0-9a-f]{64}", proof):
        raise ValueError("Expected a supported DNF version and a verified evidence digest")
    actual = adapters().get(adapter.version)
    if not actual or (actual.build, actual.driver) != (adapter.build, adapter.driver):
        raise ValueError("Unregistered development build")
    contract = _contract(actual, goal)
    if not contract or rule != contract[0]:
        return
    with _store(path, write=True) as db:
        db.execute("INSERT OR IGNORE INTO common_evidence VALUES(?,?,?,?,?,?)",
                   (actual.version, actual.build, goal, *contract[1:], proof))


def pending_reviews(version):
    """Recheck both registered sources and all affected references before showing a pair."""
    from automation_knowledge_system.corrections import DNF_VERSIONS
    if version not in DNF_VERSIONS:
        raise ValueError("Unsupported DNF version")
    path = _path()
    if not path or not path.exists():
        return []
    with _store(path) as db:
        rows = db.execute("SELECT version,build,goal,predicate,source,proof FROM common_evidence ORDER BY goal, version").fetchall()
    groups = defaultdict(dict)
    known = adapters()
    for target, build, goal, predicate, source, proof in rows:
        adapter = known.get(target)
        if not adapter or target not in DNF_VERSIONS or adapter.build != build:
            continue
        current = _contract(adapter, goal)
        if current and current[1:] == (predicate, source):
            groups[goal.removeprefix(adapter.driver + "."), predicate][target] = dict(
                game_version=target, build=build, source=source, proof=proof)
    return [dict(goal=goal, predicate=predicate, status="pending_review", evidence=list(group.values()))
            for (goal, predicate), group in sorted(groups.items())
            if version in group and len(group) >= 2 and len({r["proof"] for r in group.values()}) == len(group)]
