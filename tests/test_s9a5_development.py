from pathlib import Path
from types import SimpleNamespace

import pytest

from game_automation_framework import dev_mission
from game_automation_framework.dev import write
from game_automation_framework.game_packages.dnf.client_versions.s9a5 import development as adapter


def test_s9a5_resource_trace_is_opt_in_and_cache_remains_available(tmp_path):
    session = SimpleNamespace(cfg={"resources": "full", "cache": True}, home=tmp_path)
    env = adapter.resources(session)
    assert "DNF_RESOURCE_TRACE" not in env
    assert env["DNF_RESOURCE_PROFILE"] == "full"
    assert env["DNF_RESOURCE_CACHE"] == str(tmp_path / "shared/resource-cache" / adapter.ADAPTER.version)

    session.cfg["resource_trace"] = True
    assert adapter.resources(session)["DNF_RESOURCE_TRACE"] == "1"


def test_s9a5_resource_trace_requires_boolean_true(tmp_path):
    session = SimpleNamespace(cfg={"resource_trace": "true"}, home=Path(tmp_path))
    assert "DNF_RESOURCE_TRACE" not in adapter.resources(session)


@pytest.mark.parametrize("profile,goal", [("ordinary", "run_dungeon"), ("story", "progress_mainline")])
def test_s9a5_explicit_cost_consent_in_goal_and_mission(tmp_path, monkeypatch, profile, goal):
    name = "s9a5." + goal
    cfg = {"game_version": "S9A5", "profiles": {profile: {"character": "Example", "character_id": 1}}}
    policy = tmp_path / "policy.json"
    write(tmp_path / "machine.json", cfg)
    write(policy, {"allowed": [goal]})
    monkeypatch.setattr(dev_mission, "catalog", lambda *args, **kwargs: [{"goal": name, "evidence": ["readback"]}])
    opt = SimpleNamespace(profile=profile, goal=name, request=None, accept_3170=profile == "story",
                          game_version="S9A5", operation="preview")
    session = SimpleNamespace(opt=opt, cfg=cfg)
    for consent in (False, True):
        opt.accept_unverified_cost = consent
        opt.request = None
        params = adapter.goal_request(session)["parameters"]
        assert ("accept_unverified_cost" in params) is consent
        opt.request = policy
        batch = dev_mission.mission(tmp_path, opt)["batch"]
        params = batch["goals"][-1].get("parameters", {})
        assert ("accept_unverified_cost" in params) is consent
        assert ("accept_3170" in params) is (profile == "story")
