import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from game_automation_framework.adapters.driver import component_scope
from game_automation_framework.contracts import ApiFault
from game_automation_framework.knowledge import HttpKnowledgeProvider, collect_for_registration


def test_package_inventory_accepts_independent_releases():
    from game_automation_framework.knowledge import package_inventory

    packages = [{"id": "framework.core", "version": "2.4.0", "active": True},
                {"id": "driver.core", "version": "3.1.0", "active": True}]
    assert package_inventory({"schema_version": "1.0", "result": {"items": packages}})["items"] == packages


def test_http_knowledge_session_keeps_identity_scope_and_revision(monkeypatch):
    monkeypatch.setenv("GAME_AUTOMATION_KNOWLEDGE_TOKEN", "fixture")
    endpoint = "/api/v1/context/sessions"
    scope = {"game_id": "dnf", "driver_id": "probe", "driver_version": "1.0.0", "protocol_version": "1.2.0"}
    item = {"knowledge_id": "fixture.rules", "revision": 1, "package_id": "fixture",
            "package_version": "1.0.0", "projection": "summary", "source_refs": [],
            "content": "Reference", "decision": "activated"}
    calls = []

    def request(req):
        assert req.headers["Authorization"] == "Bearer fixture"
        body = json.loads(req.content) if req.content else {}
        calls.append((req.method, req.url.path, body))
        results = {endpoint: {"session_id": "s", "context_revision": 0, "scope": scope,
                              "owner_principal_id": "verified-agent", "generation": 3},
                   f"{endpoint}/s/usage": {},
                   f"{endpoint}/s/close": {}}
        if req.url.path.endswith("/expand"):
            results[req.url.path] = {"context_revision": body["revision"] + 1}
        if req.url.path.endswith("/bundle"):
            revision = int(req.url.params["revision"])
            results[req.url.path] = {"session_id": "s", "context_revision": revision, "scope": scope, "generation": 3,
                                     "knowledge_references": [item], "token_usage": {"estimated": 10, "budget": 1000}}
        return httpx.Response(200, json={"schema_version": "1.0", "result": results[req.url.path]})

    async def run():
        provider = HttpKnowledgeProvider({"base_url": "https://knowledge.example",
                                          "token_env": "GAME_AUTOMATION_KNOWLEDGE_TOKEN",
                                          "project_id": "test"}, transport=httpx.MockTransport(request))
        try:
            deadline = asyncio.get_running_loop().time() + 2
            context = await provider.start(task_id="test-run", scope=scope, deadline=deadline)
            assert context.owner == "verified-agent"
            for query in ("rules", "more rules"):
                references = await context.expand(query=query, mandatory=("fixture.rules",),
                                                  skill_ids=("fixture-skill",), deadline=deadline)
            await context.usage("model-attempt", {"input_tokens": 20, "output_tokens": 4}, deadline=deadline)
            await context.close()
            return references
        finally:
            await provider.close()

    assert asyncio.run(run()) == [{key: value for key, value in item.items() if key != "decision"}]
    assert [(method, path) for method, path, _ in calls] == [
        ("POST", endpoint), ("POST", f"{endpoint}/s/expand"), ("GET", f"{endpoint}/s/bundle"),
        ("POST", f"{endpoint}/s/expand"), ("GET", f"{endpoint}/s/bundle"), ("POST", f"{endpoint}/s/usage"),
        ("POST", f"{endpoint}/s/close"),
    ]
    assert calls[0][2]["scope"] == calls[1][2]["scope"] == scope
    assert [calls[index][2]["revision"] for index in (1, 3, 5)] == [0, 1, 2]
    assert calls[1][2]["mandatory_ids"] == calls[3][2]["mandatory_ids"] == ["fixture.rules"]
    assert calls[1][2]["skill_ids"] == ["fixture-skill"]
    assert calls[5][2]["actual_tokens"] == 24


def test_optional_and_mandatory_knowledge_have_distinct_failure_paths():
    ctx = SimpleNamespace(runtime=SimpleNamespace(knowledge=None))
    entry = SimpleNamespace(mandatory_knowledge=(), optional_knowledge=("fixture.rules",))
    assert asyncio.run(collect_for_registration(ctx, entry, {}, include_optional=True, deadline=0)) == []
    with pytest.raises(ApiFault) as caught:
        asyncio.run(collect_for_registration(ctx, entry, {
            "skill_knowledge": {"skill_id": "fixture-skill", "mandatory_ids": ["fixture.rules"]},
        }, include_optional=False, deadline=0))
    assert caught.value.code == "SOURCE_UNAVAILABLE"
    assert caught.value.details == {"missing_ids": ["fixture.rules"]}


def test_component_scope_separates_negotiated_versions_and_checks_configuration():
    api = {"major": 1, "minor": 2}
    identity = {"gameId": "signal_garden", "gameVersion": "1.0.0", "driverId": "probe", "driverVersion": "2.0.0",
                "backendId": "loopback-tcp", "backendVersion": "3.0.0"}
    config = {"game_id": "signal_garden", "backend_id": "loopback-tcp", "knowledge_package_version": "4.0.0"}
    scope = component_scope(config, {"apiVersion": api, "identity": identity}, {"driver": "probe", "identity": identity})
    assert (scope["game_version"], scope["driver_version"], scope["backend_version"],
            scope["knowledge_package_version"], scope["protocol_version"]) == ("1.0.0", "2.0.0", "3.0.0", "4.0.0", "1.2.0")
    assert component_scope(config, {"apiVersion": api}, {"driver": "probe"}) == {
        **config, "driver_id": "probe", "protocol_version": "1.2.0",
    }
    with pytest.raises(ApiFault) as caught:
        component_scope({**config, "driver_version": "1.0.0"}, {"apiVersion": api}, {"driver": "probe", "identity": identity})
    assert caught.value.code == "VERSION_MISMATCH"
    assert caught.value.details["field"] == "driver_version"
