import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from game_automation_framework import dev
from game_automation_framework.config import read_settings
from game_automation_framework.contracts import validate_request
from game_automation_framework.knowledge import HttpKnowledgeContext
from game_automation_framework.runtime.summary import RunMetrics, project


def test_local_profile_is_explicit_and_only_uses_loopback(tmp_path):
    path = tmp_path / "runtime.toml"
    path.write_text(dev.runtime_config(tmp_path, {"knowledge_port": 19501, "qwen_port": 19502}, 51))
    settings = read_settings(path)
    assert settings.knowledge["mode"] == "explicit"
    assert settings.targets[0]["pipe"].endswith("driver-51")
    assert list(settings.model_profiles) == ["qwen_local"]
    assert settings.planner_policies["qwen_local"].max_requests_per_run == 3


def test_session_checks_owner_and_creation_not_just_pid(tmp_path, monkeypatch):
    dev.write(tmp_path / "machine.json", {})
    session = dev.Session(tmp_path, SimpleNamespace(owner="first"))
    monkeypatch.setattr(dev, "birth", lambda _: 34)
    session.claim()
    session.track("server", 1)
    session.opt.owner = "second"
    with pytest.raises(RuntimeError):
        session.claim()
    monkeypatch.setattr(dev, "birth", lambda _: 35)
    assert not session.live("server")
    session.claim()


def test_idle_profile_can_be_borrowed_without_transfer_or_stop(tmp_path, monkeypatch):
    dev.write(tmp_path / "machine.json", {})
    monkeypatch.setattr(dev, "birth", lambda pid: pid + 42)
    session = dev.Session(tmp_path, SimpleNamespace(owner="first"))
    session.claim()
    session.state["profile"] = "story"
    for pid, name in enumerate(("client", "server", "runtime", "knowledge"), 1):
        session.track(name, pid)
    opt = SimpleNamespace(owner="second", command="run", reuse=True, profile="story")
    borrower = dev.Session(tmp_path, opt)
    borrower.claim()
    assert borrower.borrowed and not borrower.status()["owned"]
    with pytest.raises(RuntimeError):
        borrower.stop(True)
    assert dev.read(session.file)["owner"] == "first"
    opt.profile = "wear"
    with pytest.raises(RuntimeError):
        dev.Session(tmp_path, opt).claim()


def test_same_knowledge_reused_until_explicit_detail_expansion():
    async def run():
        context = dict(session_id="s", context_revision=0, scope={}, owner_principal_id="owner", generation=1)
        calls = []
        async def request(method, path, body=None, **_):
            if method == "POST":
                calls.append(body)
                return {"context_revision": len(calls)}
            return {**context, "context_revision": len(calls), "knowledge_references": [],
                    "token_usage": {"estimated": 1, "budget": 100}}
        provider = SimpleNamespace(mode="explicit", projections={"unit": "summary"}, budget=100,
                                   _request=AsyncMock(side_effect=request))
        client = HttpKnowledgeContext(provider, context, {})
        for detailed in (False, False, True):
            await client.expand(query="wear", optional=["unit"], deadline=10, expand_detail=detailed)
        assert [c["projection_overrides"] for c in calls] == [{"unit": "summary"}, {"unit": "operational"}]
        assert [c["revision"] for c in calls] == [0, 1]

    asyncio.run(run())


def test_compact_summary_preserves_unknown_usage_and_unresolved_effect():
    validate_request("get_run", {"view": "summary", "run_id": "demo"})
    view = dict(state="finished", run_id="demo", goal_result={"completion": "satisfied"}, model_call_count=1,
                evidence_refs=["evidence:xyz"] * 600)
    m = RunMetrics()
    m.record("model_attempt", {"reply": {"status": "completed", "usage": {"measurement": "unknown"}}})
    m.record("business_check", {"assertions": {"large": "x" * 4000}})
    result = project(view, m.finish("goal", 1, 1))
    assert result["status"] == "passed" and len(json.dumps(result).encode()) < 2048
    assert result["model_usage"]["input_tokens"] is None
    assert project(dict(view, active_operation_id="pending"), {})["status"] == "unknown"
