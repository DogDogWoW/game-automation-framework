"""Compare measured Debug startups for a fixed fixture and independently checked business runs."""
from contextlib import closing
import hashlib
import re
import sqlite3

from game_automation_framework.dev import read
from game_automation_framework.dev_feedback import check_proof, evidence, external, receipt
from game_automation_framework.runtime.registry import LearningContract


def same_checkpoint(paths):
    def snapshot(path):
        digest = hashlib.sha256()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            for table in ("characters", "character_assets", "character_items", "character_progress", "solo_runs"):
                for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
                    digest.update(repr(row).encode())
        return digest.digest()
    return len({snapshot(p) for p in paths}) == 1


def faster(sample):
    base, warm, light = sample["metrics"]
    return (sample["checkpoint"] and sample["business"] and not base.get("cache_hit")
            and warm.get("cache_hit") == light.get("cache_hit") == 1 and light.get("tutorial_disabled") == 1
            and not base.get("tutorial_disabled") and not warm.get("tutorial_disabled")
            and all(0 < warm[k] < base[k] and 0 < light[k] < base[k] for k in ("cpu_ms", "ready_ms")))


COST = LearningContract("在相同初始存档对照完整、缓存和免教程启动。分别检查职业与装备命中、进程 CPU、监听就绪和业务回执。",
                        {}, (), ("metrics", "checkpoint", "business"), faster)


def compare_cost(session):
    opt = session.opt
    profile = session.state["profile"]
    paths = []
    for label in opt.samples:
        if not re.fullmatch(r"[a-z0-9_-]+", label):
            raise ValueError("Expected three local acceptance sample names")
        suite, iteration = label.rsplit("-", 1)
        if not suite or not iteration.isdigit():
            raise ValueError("Expected label-iteration")
        path = session.home / "acceptance" / suite / (profile + "-" + iteration)
        if not path.resolve().is_relative_to((session.home / "acceptance").resolve()):
            raise ValueError("Not a local sample")
        paths.append(path)
    metrics = [read(p / "metrics.json") for p in paths]
    configs = [read(p / "server.json") for p in paths]
    volatile = {"run_directory", "database", "ordinary", "directory", "gm", "island"}
    scopes = [dict((k, v) for k, v in c.items() if k not in volatile) for c in configs]
    if not all(m["profile"] == profile for m in metrics) or not scopes[0] == scopes[1] == scopes[2]:
        raise ValueError("Mismatched resource sample")
    reference, run = opt.reference_run, opt.run_id
    if not reference or not run:
        raise ValueError("Provide --reference-run and --run-id")
    a, b = receipt(session.home, reference), receipt(session.root, run)
    records = evidence(session.root, run, "manifest", "business_check", "verification_read",
                       "pair_readback", "town_readback", "runtime_error")
    original = evidence(session.home, reference, "manifest", "verification_read", "business_check", "runtime_error")
    proven = (check_proof(b, records, session.adapter) and check_proof(a, original, session.adapter)
              and a["goal"] == b["goal"] and a["assertions"] == b["assertions"]
              and original["manifest"][0]["request"]["parameters"] == records["manifest"][0]["request"]["parameters"])
    checkpoint = same_checkpoint([p / "fixture.sqlite3" for p in paths])
    sample = dict(metrics=metrics, checkpoint=checkpoint, business=proven, reference=reference, run=run)
    return dict(ready_ms=[v["ready_ms"] for v in metrics], cpu_ms=[v["cpu_ms"] for v in metrics],
                same_checkpoint=checkpoint, same_business=proven, feedback=external(session, "resource_" + profile, COST, sample))
