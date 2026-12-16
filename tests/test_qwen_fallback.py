import asyncio
from dataclasses import replace

import pytest

from game_automation_framework.ports import ModelFault, PlannerPolicy
from game_automation_framework.registry import build_registry
from game_automation_framework.runtime import Runtime
import test_runtime as fixtures


@pytest.mark.parametrize(("threshold", "mode", "expected_moves", "expected_calls"), [
    (2, "invalid", 1, 2),
    (None, "invalid", 0, 2),
    (2, "fact_changed", 0, 2),
    (2, "context_changed", 0, 2),
    (2, "pending", 1, 3),
    (2, "unauthorized", 0, 1),
])
def test_registered_fallback(tmp_path, threshold, mode, expected_moves, expected_calls):
    async def run():
        client = fixtures.Client()
        evidence = fixtures.Evidence()
        model = fixtures.Model(client)
        model.mode = "invalid"
        registry = build_registry()
        key = fixtures.REF["name"], fixtures.REF["version"]
        goal = registry.entries["goal"][key]
        registry.entries["goal"][key] = replace(goal, model_fallback_after=threshold)
        original_generate = model.generate

        async def generate(request, *, deadline):
            if mode == "pending":
                model.mode = "valid" if not model.calls else "invalid"
                client.release = False
            reply = await original_generate(request, deadline=deadline)
            if mode == "unauthorized":
                raise ModelFault("SOURCE_UNAVAILABLE", "MODEL_PROVIDER_FAILURE", {
                    "http_status": 401, "metadata": {"submitted": True, "status": "provider_error"},
                })
            if len(model.calls) == 2 and mode in {"fact_changed", "context_changed"}:
                if mode == "fact_changed":
                    client.position = {"x": 1, "y": 0}
                else:
                    client.context = "world-2"
                raise ModelFault("SOURCE_UNAVAILABLE", "MODEL_PROVIDER_FAILURE", {
                    "http_status": 503, "metadata": {"submitted": True, "status": "provider_error"},
                })
            return reply

        model.generate = generate
        runtime = Runtime(database=tmp_path / "runs.sqlite3", client=client, evidence=evidence,
                          models={"qwen": model}, registry=registry, cleanup_grace_ms=150)
        runtime.planner_policies["qwen"] = PlannerPolicy(max_retries=1)
        await runtime.initialize()
        try:
            handle = await runtime.start_goal(fixtures.RuntimeTests.request(mode, "goal_profile", policy_ref="qwen"))
            query = {"run_id": handle["run_id"], "wait_timeout_ms": 100}
            async with asyncio.timeout(3):
                while (result := (await runtime.get_run(query))["run"])["state"] != "finished":
                    pass
            assert client.move_count == expected_moves
            assert result["model_call_count"] == expected_calls
            handoffs = [(f"artifact:{index}", data) for index, (_, kind, data) in enumerate(evidence.items, 1)
                        if kind == "planning_fallback"]
            if threshold and mode == "invalid":
                assert result["goal_result"]["completion"] == "satisfied"
                [(ref, handoff)] = handoffs
                assert len(handoff["failure_refs"]) == 2
                assert {ref, *handoff["failure_refs"]} <= set(result["goal_result"]["evidence_refs"])
            else:
                assert result["goal_result"]["completion"] == "unknown"
                assert handoffs == []
        finally:
            await runtime.close()

    asyncio.run(run())
