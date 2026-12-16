import json
import sqlite3
from types import SimpleNamespace

import pytest

from game_automation_framework import dev_feedback as feedback, dev_sandbox_feedback as learning
from game_automation_framework.dev import read, write
from game_automation_framework.dev_versions import resolve


@pytest.fixture
def batch(tmp_path, monkeypatch):
    adapter = resolve({}, "S9A5")
    root, pool = tmp_path / "instance", tmp_path / "pool"
    path = pool / "S9A5/1"
    source = tmp_path / "source"
    (source / "ImagePacks2").mkdir(parents=True)
    for key in ("client.ini", "DNF.exe"):
        (source / key).touch()
    sync = learning.files.sync(source, path, adapter)
    lease = dict(schema_version=1, status="closing", version="S9A5", sandbox_id=1,
                 game_version=adapter.version, build=adapter.build, instance_root=str(root),
                 owner="private-owner", batch_id="private-batch", lease_id="private-lease",
                 reused=False, sync=sync)
    runs = ["a" * 32, "b" * 32]
    state = dict(owner=lease["owner"], sandbox_lease_id=lease["lease_id"], instance="private-client",
                 last_run=runs[-1], last_submission="sub1", sandbox_runs=runs, processes={})
    for i, key in enumerate(("client", "runtime", "server"), 1):
        state["processes"][key] = dict(pid=10000 + i, birth=i, stopped=True)
        lease[key + "_pid"], lease[key + "_birth"] = 10000 + i, i
    folder = root / "client-data/private-lease/archive/logs"
    folder.mkdir(parents=True)
    log = folder / "client-10001-test.log"
    log.write_bytes(b"private-character")
    write(root / "machine.json", dict(game_version=adapter.version, sandbox_path=str(path),
          client_lease_id=lease["lease_id"]))
    write(root / "session.json", state)
    (pool / "registry/S9A5").mkdir(parents=True)
    write(pool / "registry/S9A5/1.json", lease)
    assert learning.pool.listing(pool, adapter.version) == [lease]
    with pytest.raises(ValueError):
        learning.pool.slot_lock(pool, "../S9A5", 1)
    monkeypatch.setattr(learning.pool, "POOL", pool)
    monkeypatch.setattr(learning, "birth", lambda _: None)

    entry = feedback.registration(adapter, "s9a5.ensure_main")
    target = dict(environment_id=adapter.environment, client_instance_id=state["instance"])
    common = dict(kind="goal", registration=entry.descriptor, runtime_instance_id="runtime",
                  target=dict(driver=adapter.driver, build=adapter.build, target=target),
                  learning=entry.learning.fingerprint(entry.execute))
    manifests = {run: dict(common, request=dict(target=target, submission_id=f"sub{i}",
                     parameters=dict(character="private-character"))) for i, run in enumerate(runs)}
    def evidence(_, run, *kinds):
        data = dict(manifest=[manifests[run]])
        if run == runs[0]:
            data["pair_readback"] = [dict(group="main", before=[1, None, None], after=[None, 1, None], rune=False)]
        return {key: data.get(key, []) for key in kinds}
    monkeypatch.setattr(feedback, "evidence", evidence)
    monkeypatch.setattr(feedback, "receipt", lambda _, run: dict(
        run_id=run, status="passed", goal="s9a5.ensure_main", assertions={}, actions=int(run == runs[0])))
    return SimpleNamespace(session=SimpleNamespace(root=root, home=tmp_path, adapter=adapter), lease=lease,
                           runs=runs, manifests=manifests, log=log, state=state)


def test_matching_batch_and_zero_action_repeat_are_sanitized(batch):
    sample = learning._sample(batch.session, batch.lease, batch.runs)
    assert learning.verified(sample) and len(sample["goals"]) == 2
    assert all(word not in json.dumps(sample) for word in ("private", "10001", str(batch.session.root), batch.runs[0]))


@pytest.mark.parametrize("reason", ["lease", "log", "running", "exit", "target", "runtime", "parameters", "proof", "partial"])
def test_unverified_or_unrelated_receipts_stay_pending(batch, monkeypatch, reason):
    second = batch.manifests[batch.runs[1]]
    if reason == "lease":
        batch.lease["lease_id"] = "wrong"
    if reason == "log":
        batch.log.unlink()
    if reason == "running":
        monkeypatch.setattr(learning, "birth", lambda pid: pid - 10000)
    if reason == "exit":
        batch.state["processes"]["server"]["stopped"] = False
        write(batch.session.root / "session.json", batch.state)
    if reason == "partial":
        batch.state["sandbox_incomplete"] = True
        write(batch.session.root / "session.json", batch.state)
    if reason == "target":
        second["request"]["target"] = {"client_instance_id": "another"}
    if reason == "runtime":
        second["runtime_instance_id"] = "other"
    if reason == "parameters":
        second["request"]["parameters"]["equipped"] = False
    if reason == "proof":
        second["learning"] = "uncommitted"
    candidates = []
    def intake(_, name, contract, sample):
        candidates.append(contract.verify(sample))
    monkeypatch.setattr(feedback, "external", intake)
    assert learning.record(batch.session, batch.lease, batch.runs) == "pending"
    assert candidates == [False]


def test_real_local_intake_deduplicates_and_keeps_inputs_private(batch, monkeypatch):
    pytest.importorskip("automation_knowledge_system.development")
    folder = batch.session.home
    engine = feedback.index(folder)
    source = folder / "domain"
    source.mkdir()
    ref = {"type": "workflow", "repository": "test", "path": "domain.md", "commit": "a" * 40}
    write(source / "manifest.yaml", dict(schema_version="1.0",
          package=dict(id="game.dnf", name="domain", kind="game", version="1.0.7"),
          compatibility=dict(game_ids=["dnf"], game_versions=["S9A5"]),
          contents=[dict(path="domain.yaml", knowledge_ids=["dnf.domain"])]))
    write(source / "domain.yaml", dict(schema_version="1.0", id="dnf.domain", revision=1, type="guidance",
          title="domain", summary="test", scope=dict(domains=["game"], game_ids=["dnf"], game_versions=["S9A5"]),
          content=dict(format="markdown", path="domain.md"), relations=dict(depends_on=[]),
          activation=dict(triggers=["domain"], default_projection="summary", projections=["summary"]),
          governance=dict(status="verified", confidence="supported", source_refs=[ref])))
    (source / "domain.md").write_text("# Domain\n", encoding="utf-8")
    engine.import_package(source)
    baseline = engine.activate_package("game.dnf", "1.0.7")["generation"]
    monkeypatch.setattr(feedback, "source", lambda _: ref)
    for _ in range(2):
        assert learning.record(batch.session, batch.lease, batch.runs) == baseline + 1
    assert len(feedback.active_units(engine)) == 1
    db = sqlite3.connect(folder / "knowledge/intake.sqlite3")
    assert db.execute("SELECT COUNT(*) FROM intake").fetchone()[0] == 1
    db.close()
    proof, = (folder / "verified").glob("*.json")
    record = read(proof)
    assert record["verdict"] == "supported" and record["scope"]["game_version"] == "S9A5"
    assert "private" not in json.dumps(record)
    engine.rollback(baseline)
    assert not feedback.active_units(engine)
