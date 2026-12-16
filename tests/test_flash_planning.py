"""Only simulated model, local readback and knowledge sessions."""
import asyncio
from dataclasses import replace
import json

import pytest

from game_automation_framework.config import _planner_policy
from game_automation_framework.registry import build_registry
from game_automation_framework.runtime import Runtime
from game_automation_framework.runtime.planner import validate_decision
import test_runtime as fixtures


class Books:
    bundle = None
    owner = session_id = "fixture"
    revision = 0

    async def start(self, *, scope, **_):
        self.scope = scope
        return self

    async def expand(self, *, query, **_):
        self.revision += 1
        refs = [dict(knowledge_id="guide", revision=1, package_id="fixture", package_version="1.0.0",
                     projection="summary", content="guide", source_refs=[])]
        if query.startswith("same"):
            refs[0]["revision"] = self.revision
        if query.startswith("expand"):
            refs[0].update(projection="detailed", content=query)
        self.bundle = dict(knowledge_references=refs)
        return refs

    def metadata(self):
        return dict(context_revision=self.revision, generation=1, token_usage=dict(estimated=5, budget=4096))

    async def usage(self, *_args, **_kwargs):
        pass

    async def close(self):
        pass


@pytest.mark.parametrize("mode,efforts,moves", [
    ("expand", ["low", "max", "low"], 1),
    ("unchanged", ["low", "low", "low"], 1),
    ("limited", ["low"], 0),
    ("none", ["none"], 0),
    ("satisfied", ["low"], 0),
    ("unknown", ["low"], 0),
    ("normal", ["low"], 1),
])
def test_flash_planning_with_runtime_readback(tmp_path, mode, efforts, moves):
    async def run():
        client = fixtures.Client()
        model = fixtures.Model(client)
        evidence = fixtures.Evidence()
        profile = dict(adapter="deepseek_responses", model="deepseek-flash", base_url="https://example.invalid")
        if mode == "none":
            profile["reasoning_mode"] = "off"
        elif mode == "limited":
            profile.update(max_cost_microusd=5000, attempt_cost_upper_bound_microusd=5000)
        policy = _planner_policy("flash", profile)
        original = model.generate

        async def generate(request, *, deadline):
            reply = await original(request, deadline=deadline)
            if mode in ("expand", "unchanged", "limited") and len(model.calls) <= 2:
                query = ("same" if mode == "unchanged" else "expand") + str(len(model.calls))
                return replace(reply, output=dict(schema_version="planner-decision/1", decision="observe",
                                                  queries=[dict(query="knowledge.expand", version="1.0",
                                                                parameters=dict(query=query))]))
            if mode == "satisfied":
                client.position = {"x": 10, "y": 0}
            if mode == "unknown":
                client.position_available = False
            return reply

        model.generate = generate
        runtime = Runtime(database=tmp_path / "runs.sqlite3", client=client, evidence=evidence, knowledge=Books(),
                          models={"flash": model}, registry=build_registry(), cleanup_grace_ms=150)
        runtime.planner_policies["flash"] = policy
        await runtime.initialize()
        try:
            handle = await runtime.start_goal(fixtures.RuntimeTests.request(mode, "goal_profile", policy_ref="flash"))
            query = {"run_id": handle["run_id"], "wait_timeout_ms": 100}
            async with asyncio.timeout(4):
                while (result := (await runtime.get_run(query))["run"])["state"] != "finished":
                    pass
            records = [v for _, kind, v in evidence.items if kind == "planning_request"]
            assert [r["reasoning_effort"] for r in records] == efforts, result
            assert client.move_count == moves and len(model.calls) == len(efforts)
            first = fixtures.RuntimeTests.payload(model.calls[0])
            assert "goal.operation_status" in model.calls[0].messages[0]["content"]
            assert all(req.limits["max_output_tokens"] == policy.max_output_tokens for req in model.calls)
            if mode == "none":
                assert [b["name"] for b in first["behavior_catalog"]] == [fixtures.VERIFY_REF["name"]]
                assert not any(kind == "planning_fallback" for _, kind, _ in evidence.items)
            elif mode == "normal":
                sample = next(c for c in first["constraints"] if c["id"] == "execute_example")
                assert json.loads(sample["text"])["steps"][0]["parameters"] == fixtures.PARAMETERS
            if moves or mode == "satisfied":
                assert result["goal_result"]["completion"] == "satisfied"
        finally:
            await runtime.close()

    asyncio.run(run())


def test_readonly_and_unresolved_reject_writes_and_premature_finish():
    registry = build_registry()
    key = fixtures.REF["name"], fixtures.REF["version"]
    goal = replace(registry.entries["goal"][key], read_only=True)
    proposal = dict(schema_version="planner-decision/1", decision="execute", steps=[
        dict(behavior=key[0], version=key[1], parameters=fixtures.PARAMETERS)])
    with pytest.raises(ValueError, match="Read-only"):
        validate_decision(proposal, registry.entries["behavior"], goal, {}, set(), [], set())
    finish = dict(schema_version="planner-decision/1", decision="finish", evidence_refs=["fact"])
    for response in (proposal, finish):
        with pytest.raises(ValueError, match="unresolved"):
            validate_decision(response, {}, goal, {}, {"fact"}, [{}], set())
