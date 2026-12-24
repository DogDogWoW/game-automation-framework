import json
from types import SimpleNamespace

import pytest

from game_automation_framework import dev, dev_feedback as feedback


def test_development_version_never_defaults_to_a_specific_driver():
    adapter = object()
    registry = {"fixture": adapter}
    assert feedback.resolve({}, registry=registry) is adapter
    registry["S9A5"] = object()
    with pytest.raises(ValueError, match="game-version"):
        feedback.resolve({"ctl": "example"}, registry=registry)
    assert feedback.resolve({}, "fixture", registry=registry) is adapter


def test_gap_dedup_excludes_user_input_and_does_not_close_on_partial(tmp_path):
    item = {"goal": "s9a5.progress_mainline", "run_id": "a" * 32, "status": "unknown",
            "parameters": {"character": "private"}, "capability_gaps": [{"reason": "EVIDENCE_GAP", "stage": "claim"}],
            "evidence_refs": ["evidence:one"]}
    for _ in range(2):
        assert feedback.record(tmp_path, item) == "open"
    path = tmp_path / "feedback/s9a5.progress_mainline.json"
    assert "private" not in path.read_text()
    assert len(json.loads(path.read_text())) == 1
    assert feedback.record(tmp_path, dict(item, goal="other.progress_mainline")) == "pending"


@pytest.mark.parametrize("goal", ["s9a5.run_dungeon", "s9a5.progress_mainline"])
def test_local_promotion_needs_matching_build_assertions_and_receipts(goal):
    entry = feedback.registration(feedback.resolve({}), goal)
    summary = {"goal": goal, "assertions": entry.learning.assertions, "status": "passed"}
    target = {"build": feedback.resolve({}).build, "driver": "s9a5", "target": {"environment_id": "s9a5-local-debug"}}
    final = {"confirmed": [31, 34, 46, 72], "quest": [1, 1, 1], "next_quest": [1, 0, 0],
             "controls": {"next_task": True, "return_town": True}}
    data = {"manifest": [{"target": target, "kind": "goal", "registration": entry.descriptor}],
            "business_check": [{"stage": s} for s in entry.learning.stages], "verification_read": [final]}
    assert feedback.check_proof(summary, data)
    target["build"] = "different"
    assert not feedback.check_proof(summary, data)
    target["build"] = feedback.resolve({}).build
    final["confirmed"] = []
    assert not feedback.check_proof(summary, data)


def test_named_goal_keeps_fixture_scope():
    opt = SimpleNamespace(profile="ordinary", goal="s9a5.run_dungeon", request=None)
    session = SimpleNamespace(opt=opt, cfg={"profiles": {"ordinary": {"character": "A", "character_id": 1}}})
    assert dev.goal_request(session)["parameters"]["dungeon_id"] == 100003221
    opt.goal = "s9a5.progress_mainline"
    with pytest.raises(ValueError):
        dev.goal_request(session)


def test_missing_capability_is_recorded_before_submission(tmp_path):
    def api(name, params):
        assert name == "get_capabilities" and params["sections"] == ["goal_profiles"]
        return dict(driver="s9a5", build=feedback.resolve({}).build, target={}, goal_profiles=[])
    opt = SimpleNamespace(profile="ordinary", goal="s9a5.run_dungeon", request=None)
    session = SimpleNamespace(opt=opt, root=tmp_path, api=api,
                              cfg={"profiles": {"ordinary": {"character": "A", "character_id": 1}}})
    result = dev.run(session, {})
    assert result["status"] == "blocked" and result["run_id"] is None
    gap, = dev.read(tmp_path / "feedback/s9a5.run_dungeon.json").values()
    assert gap["module"] == "Driver" and gap["stage"] == "admission"


def test_main_swap_needs_two_distinct_observed_endpoints():
    rule = feedback.registration(feedback.resolve({}), "s9a5.ensure_main").learning
    row = dict(group="main", before=[1, None, None], after=[None, 1, None], rune=False)
    assert rule.verify({"pair_readback": [row]})
    row["after"][1] = None
    assert not rule.verify({"pair_readback": [row]})


def test_new_registered_contract_does_not_require_central_templates(monkeypatch):
    from game_automation_framework.runtime.registry import Registration, LearningContract, Registry
    from game_automation_framework.dev_versions import VersionAdapter
    adapter = VersionAdapter("demo", "TEST", "mock", "1")
    descriptor = {"version": "1.0", "name": "mock.test"}
    verify = lambda evidence: evidence["snapshot"] == [{"count": 2}]
    entry = Registration(descriptor, verify, learning=LearningContract(
        "summary", {"done": True}, ("finished",), ("snapshot",), verify))
    registry = Registry()
    registry.add("test", entry)
    monkeypatch.setattr(feedback, "registry", lambda driver: registry)
    manifest = dict(kind="test", registration=descriptor, target=dict(
        driver="mock", build="1", target={"environment_id": adapter.environment}))
    summary = dict(goal="mock.test", assertions={"done": True}, status="passed")
    data = dict(manifest=[manifest], business_check=[{"stage":"finished"}], snapshot=[{"count": 2}])
    assert feedback.check_proof(summary, data, adapter)
    data["business_check"] = []
    assert not feedback.check_proof(summary, data, adapter)
