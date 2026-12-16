import asyncio
from copy import deepcopy
import json
from time import monotonic, perf_counter
from types import SimpleNamespace

import pytest

from game_automation_framework.contracts import ApiFault
from game_automation_framework.ports import ModelReply, PlannerPolicy
from game_automation_framework.registry import build_registry
from game_automation_framework.runtime.planner import plan_goal, validate_decision
from game_automation_framework.runtime.service import Execution
from game_automation_framework.game_packages.dnf.scenarios import ui
from game_automation_framework.game_packages.dnf.scenarios.xui_profiles import INVENTORY_PROFILE, LIST_PROFILE, PET_BEHAVIOR, PROFILES
from game_automation_framework.xui import observation as xui

LABELS = {"window": "背包", "pet_tab": "宠物"}


def project_decision(raw, *, profile=INVENTORY_PROFILE, **kwargs):
    return xui.project_decision(raw, profile=PROFILES[profile], presentation=LABELS, **kwargs)


async def observe_inventory(ctx, **kwargs):
    return await xui.observe_for_planning(ctx, ui.INVENTORY_PET_TAB, [], [],
                                          profile=PROFILES[INVENTORY_PROFILE], **kwargs)


def tab(ref, name="宠物", *, selected=False, generation=7, operations=("select",)):
    return {
        "type": "element", "name": "CNTab", "node_ref": ref, "native_node_id": f"native:{ref}:{generation}",
        "source_ref_status": "derived", "binding_generation": generation, "parent_ref": "tab-group",
        "runtime": {
            "role": "tab", "text": name, "supported_operations": list(operations),
            "selected": {"value": selected, "status": "known", "source": "runtime"},
            "enabled": {"value": True, "status": "known", "source": "runtime"},
            "effective_visible": {"value": True, "status": "known", "source": "runtime"},
        },
        "children": [],
    }


def envelope(snapshot="snap-1", children=None, *, cursor=None, complete=True):
    root = {
        "type": "element", "name": "window", "node_ref": "inventory",
        "runtime": {"role": "window", "text": "背包"},
        "children": [tab("pet"), tab("items", "物品", selected=True)] if children is None else children,
    }
    return {"snapshot_ref": snapshot, "coverage": {"complete": complete}, "next_cursor": cursor,
            "document": {"snapshot": {"id": snapshot, "client_epoch": "epoch-1"}, "root": root}}


def test_projection_preserves_required_unknowns_global_blockers_and_stable_refs():
    raw = envelope(children=[tab("pet"), tab("other")], cursor="page-2", complete=False)
    raw["document"]["root"]["children"][1]["runtime"].pop("selected")
    raw["document"]["root"]["children"][1]["parent_ref"] = "different-tab-group"
    decision = project_decision(raw, allow_actions=True, blocking_dialogs=[{"modal": "confirmation"}],
                                    pending=[{"operation_ref": "earlier"}], last_operation={"status": "unknown"})
    assert decision["context"]["blocking_dialogs"] == [{"modal": "confirmation"}]
    assert decision["context"]["pending_operations"] == [{"operation_ref": "earlier"}]
    assert decision["context"]["last_operation"] == {"status": "unknown"}
    assert [(item["ref"], item["parent"], item["text"], item["operations"]) for item in decision["targets"]] == [
        ("pet", "tab-group", "宠物", []), ("other", "different-tab-group", "宠物", []),
    ]
    assert "other/selected" in decision["coverage"]["unknown_required_fields"]
    assert not decision["coverage"]["scope_read_complete"]
    assert "native:pet" not in str(decision)
    assert decision["coverage"]["next_cursor"] == "page-2"


def test_unavailable_operation_ledger_disables_inventory_mutation():
    decision = project_decision(envelope(), allow_actions=True, blocking_dialogs=[], pending=None)
    assert decision["context"]["pending_operations"] == []
    assert "pending_operations" in decision["coverage"]["unknown_required_fields"]
    assert all(not target["operations"] for target in decision["targets"])


def test_ambiguous_pet_candidates_never_offer_an_operation():
    for children in ([tab("pet"), tab("other")], [tab("pet"), tab("pet", "物品")]):
        decision = project_decision(envelope(children=children), allow_actions=True, blocking_dialogs=[])
        assert all(not target["operations"] for target in decision["targets"])


def test_profile_incomplete_list_keeps_all_loaded_candidates_and_next_cursor():
    row = {"node_ref": "visible-row", "runtime": {"role": "row", "text": "sample", "content": {"price": 9}}}
    observation = project_decision(envelope(children=[row], cursor="page-2", complete=False),
                                       profile=LIST_PROFILE, blocking_dialogs=[])
    assert observation["coverage"]["scope_read_complete"] is False
    assert observation["coverage"]["unknown_required_fields"] == ["total_count", "remaining_pages"]
    assert observation["targets"][0]["state"]["content"]["value"] == {"price": 9}
    assert observation["targets"][0]["operations"] == []
    last_page = envelope(children=[row])
    last_page["coverage"].update(captured=21, returned=1, candidates_complete=True)
    assert not project_decision(last_page, profile=LIST_PROFILE)["coverage"]["scope_read_complete"]
    complete = envelope(children=[row])
    assert not project_decision(complete, profile=LIST_PROFILE)["coverage"]["scope_read_complete"]
    complete["coverage"]["candidates_complete"] = True
    assert project_decision(complete, profile=LIST_PROFILE)["coverage"]["scope_read_complete"]


def test_unknown_tab_flags_require_live_parent_chain_and_explicit_native_guard():
    pet = tab("pet")
    runtime = pet["runtime"]
    runtime.pop("effective_visible")
    runtime.pop("enabled")
    runtime["guarded_active_scope"] = True
    group = {"node_ref": "tab-group", "parent_ref": "inventory", "runtime": {"role": "tab_list"}, "children": [pet]}
    raw = envelope(children=[group])
    window = raw["document"]["root"]["runtime"]
    window["effective_visible"] = True

    def project():
        return project_decision(raw, blocking_dialogs=[], allow_actions=True)["targets"][0]

    assert project()["operations"] == [PET_BEHAVIOR]
    assert project()["state"]["enabled"]["status"] == "unknown"
    assert ui.pet_binding(raw, LABELS)[3]
    runtime["guarded_active_scope"] = False
    assert project()["operations"] == []
    runtime["guarded_active_scope"] = True
    window["effective_visible"] = False
    assert project()["operations"] == []
    window["effective_visible"] = True
    runtime["enabled"] = False
    assert project()["operations"] == []


def test_proposal_must_match_snapshot_epoch_ref_generation_and_operation():
    document = project_decision(envelope(), blocking_dialogs=[], allow_actions=True)
    registration = ui.INVENTORY_PET_TAB
    projection = build_registry().planning_observations[registration.observation_profile]
    entries = {(PET_BEHAVIOR, "1.0"): ui.SELECT_PET_TAB}
    observation = {"fields": {xui.FACT_PATH: {"value": document}}}
    params = {"snapshot_id": "snap-1", "client_epoch": "epoch-1", "node_ref": "pet", "binding_generation": 7}
    proposal = {"schema_version": "planner-decision/1", "decision": "execute", "steps": [
        {"behavior": PET_BEHAVIOR, "version": "1.0", "parameters": params},
    ]}

    def check(candidate, *, used=()):
        return validate_decision(candidate, entries, registration, {"parameters": {}}, set(), [], used,
                                 observation=observation, projection=projection)

    assert check(proposal) == proposal
    for name, value in zip(params, ("snap-2", "epoch-2", "items", 8)):
        bad = deepcopy(proposal)
        bad["steps"][0]["parameters"][name] = value
        with pytest.raises(ValueError, match="outside"):
            check(bad)
    with pytest.raises(ValueError, match="repeating"):
        check(proposal, used=entries)
    document["targets"][0]["operations"] = []
    with pytest.raises(ValueError, match="unavailable"):
        check(proposal)


class Client:
    def __init__(self, ctx):
        self.ctx = ctx

    async def xui_action(self, target, *, snapshot_ref, node_ref, binding_generation, expected_binding, deadline):
        runtime = xui.document_ref(self.ctx.cache[snapshot_ref], node_ref)
        assert xui.binding(runtime) == binding_generation
        assert xui.binding_identity(runtime) == expected_binding
        return {"kind": "click", "node": f"xui_guarded:{runtime['native_node_id']}"}


class Context:
    dispatch_xui = Execution.dispatch_xui
    has_pending_action = Execution.has_pending_action

    def __init__(self, *, readback=True, generation=7, modal=None, operations=("select",)):
        self.runtime = SimpleNamespace(client=Client(self))
        self.target = "mock"
        self.context_ref = "context-1"
        self.knowledge_context = None
        self.root_operation_id = "op-1"
        self.target_description = {
            "actions": ["click"], "observations": ["ui"], "xui_capability": {"guarded_actions": True},
            "xui_scopes": {"inventory": "ui/fixtures/alternate_inventory.xui"},
            "version_properties": {"inventory_presentation": LABELS},
        }
        self.active = None
        self.scenario_state = {}
        self.deadline = monotonic() + 5
        self.cache = {}
        self.refs = []
        self.evidence = []
        self.samples = []
        self.dispatched = []
        self.selected = False
        self.readback = readback
        self.generation = generation
        self.modal = modal
        self.operations = operations

    def guard(self):
        assert monotonic() < self.deadline

    def save(self, kind, details):
        ref = f"ref:{len(self.refs)}"
        self.refs.append(ref)
        self.evidence.append((kind, details))
        return ref

    def span(self, *_args, **_options):
        pass

    async def observe(self, fields):
        return {"fields": {"/modal": {"availability": "known", "value": self.modal}}}, "modal"

    async def observe_xui(self, selector, *, snapshot_ref=None, **options):
        assert selector == {"kind": "xui", "id": "ui/fixtures/alternate_inventory.xui"}
        self.samples.append(snapshot_ref)
        if snapshot_ref is None:
            snapshot_ref = f"snap-{len(self.samples)}"
            self.cache[snapshot_ref] = envelope(snapshot_ref, [
                tab("pet", generation=self.generation, selected=self.selected, operations=self.operations),
            ])
        if snapshot_ref not in self.cache:
            raise ApiFault("SNAPSHOT_EXPIRED", "Expired fixture")
        return self.cache[snapshot_ref], snapshot_ref

    async def scene_state(self, fields):
        return {"context_ref": self.context_ref, "_received_perf_counter": perf_counter(),
                "values": {"/scene": "town", "/modal": self.modal}}, "scene"

    async def describe(self, **options):
        return self.target_description

    async def native_action(self, action, **options):
        self.dispatched.append(action)
        self.selected = self.readback
        return SimpleNamespace(receipt={"status": "observed", "detail": {"selected": True}})


def test_same_snapshot_and_fresh_observation_preserve_old_new_and_field_evidence():
    async def run():
        ctx = Context()
        initial, _ = await observe_inventory(ctx)
        decision = initial["fields"][xui.FACT_PATH]["value"]
        query = {"observation_id": decision["observation_id"], "consistency": "same_snapshot",
                 "target_ref": "pet", "fields": ["checked"]}
        xui.validate_query(query, decision)
        same, _ = await observe_inventory(ctx, previous=initial, query=query)
        result = same["fields"][xui.FACT_PATH]["value"]["context"]["query_result"]
        assert result["snapshot_id"] == result["previous_snapshot_id"] == initial["snapshot_ref"]
        assert result["actual_target"] == "pet"
        assert result["fields"]["checked"]["status"] == "unknown"
        ctx.generation += 1
        fresh, _ = await observe_inventory(ctx, previous=initial, query={**query, "consistency": "fresh"})
        result = fresh["fields"][xui.FACT_PATH]["value"]["context"]["query_result"]
        assert result["snapshot_id"] != result["previous_snapshot_id"]
        assert result["actual_target"] is None
        assert ctx.samples == [None, initial["snapshot_ref"], None]

    asyncio.run(run())


@pytest.mark.parametrize("branch", ("execute", "finish", "knowledge-expand", "repeat-query", "expired-query",
                                   "unsupported-query", "same-after-fresh"))
def test_planner_query_dispatch_and_finish_use_registered_goal(branch):
    async def run():
        ctx = Context()
        seen = []
        knowledge_enabled = branch in ("finish", "knowledge-expand")

        async def generate(request, *, deadline):
            payload = json.loads(request.messages[1]["content"])
            fact, = payload["facts"]
            if knowledge_enabled:
                # Independent references in one layer are ordered by knowledge_id.
                expected = [added_reference, reference] if branch == "knowledge-expand" and seen else [reference]
                assert payload["knowledge_references"] == expected
                assert payload["knowledge_context"]["context_revision"] == len(expected)
                assert fact["fact_ref"] != reference["knowledge_id"]
            else:
                assert "knowledge_references" not in payload
            doc = fact["values"][xui.FACT_PATH]["value"]
            assert [item["name"] for item in payload["query_catalog"]] == [
                "goal.observe", xui.QUERY_NAME, *(["knowledge.expand"] if knowledge_enabled else []),
            ]
            assert [item["name"] for item in payload["behavior_catalog"]] == [PET_BEHAVIOR]
            seen.append(doc)
            if len(seen) == 1 and branch == "expired-query":
                ctx.cache.clear()
            if len(seen) == 1 and branch == "unsupported-query":
                async def unavailable(*args, **kwargs):
                    raise ApiFault("UNSUPPORTED_CAPABILITY", "Fixture capability was removed")
                ctx.observe_xui = unavailable
            if branch == "knowledge-expand" and len(seen) == 1:
                decision = {"decision": "observe", "queries": [{
                    "query": "knowledge.expand", "version": "1.0",
                    "parameters": {"query": "more rules", "knowledge_ids": ["framework.additional"]},
                }]}
            elif len(seen) == 1 or branch == "repeat-query" or branch == "same-after-fresh" and len(seen) <= 3:
                decision = {"decision": "observe", "queries": [{
                    "query": xui.QUERY_NAME, "version": "1.0", "parameters": {
                        "observation_id": doc["observation_id"],
                        "consistency": "fresh" if branch == "same-after-fresh" and len(seen) == 2 else "same_snapshot",
                        "target_ref": "pet", "fields": ["checked"],
                    },
                }]}
            elif branch in ("finish", "same-after-fresh"):
                decision = {"decision": "finish", "evidence_refs": [fact["fact_ref"]]}
            else:
                pet, = doc["targets"]
                decision = {"decision": "execute", "steps": [{
                    "behavior": PET_BEHAVIOR, "version": "1.0", "parameters": {
                        "snapshot_id": doc["snapshot_id"], "client_epoch": doc["context"]["client_epoch"],
                        "node_ref": pet["ref"], "binding_generation": pet["binding_generation"],
                    },
                }]}
            metadata = {"profile_ref": request.profile_ref, "requested_model": "fixture",
                        "effective_settings": {}, "version_pinned": False}
            return ModelReply(request.model_request_id, request.attempt_id, "completed",
                              {"schema_version": "planner-decision/1", **decision}, None, 0,
                              {"measurement": "unknown"}, metadata)

        ctx.guard = lambda: None
        ctx.run_id = "run-1"
        ctx.context_epoch = "ctx-1"
        ctx.runtime.models = {"fixture": SimpleNamespace(generate=generate)}
        reference = {"knowledge_id": "framework.planner.observation_authority", "revision": 1,
                     "package_id": "framework.core", "package_version": "0.1.0",
                     "projection": "summary", "source_refs": [], "content": "规则说明"}
        added_reference = {**reference, "knowledge_id": "framework.additional"}

        class KnowledgeContext:
            session_id = "fixture"
            owner = "fixture"
            bundle = {"knowledge_references": [reference]}

            async def expand(self, **request):
                if request["query"] == "more rules":
                    assert request["optional"] == (reference["knowledge_id"], added_reference["knowledge_id"])
                    self.bundle = {"knowledge_references": [reference, added_reference]}
                else:
                    assert request["optional"] == (reference["knowledge_id"],)
                return self.bundle["knowledge_references"]

            async def usage(self, *args, **kwargs):
                pass

            def metadata(self):
                revision = len(self.bundle["knowledge_references"])
                return {"context_revision": revision, "generation": 1, "token_usage": {"estimated": 1, "budget": 10}}

        async def start(*, scope, **_):
            context = KnowledgeContext()
            context.scope = scope
            return context

        ctx.runtime.knowledge = SimpleNamespace(start=start) if knowledge_enabled else None
        ctx.runtime.knowledge_scope = {"framework_version": "0.1.0"}
        ctx.runtime.registry = build_registry()
        ctx.runtime.planner_policies = {"fixture": PlannerPolicy(max_requests_per_run=4)}
        ctx.runtime.change = lambda *args, **kwargs: None
        result = await plan_goal(ctx, ui.INVENTORY_PET_TAB, {"parameters": {}, "policy_ref": "fixture"})
        if branch in ("expired-query", "unsupported-query"):
            status = {"expired-query": "snapshot_expired", "unsupported-query": "unsupported_capability"}[branch]
            assert result["termination_reason"] == status
            assert len(seen) == 1
            assert [data["status"] for kind, data in ctx.evidence if kind == "xui_query_result"] == [status]
            assert not ctx.dispatched
            return
        if branch == "same-after-fresh":
            assert len(seen) == 4
            assert seen[0]["snapshot_id"] == seen[1]["snapshot_id"] != seen[2]["snapshot_id"] == seen[3]["snapshot_id"]
            assert result["completion"] == "not_satisfied"
            assert not ctx.dispatched
            return
        assert len(seen) == 2
        if branch == "knowledge-expand":
            assert result["completion"] == "satisfied"
            assert len(ctx.dispatched) == 1
            assert [data["context_revision"] for kind, data in ctx.evidence if kind == "knowledge_context"] == [1, 2]
            return
        assert seen[1]["context"]["query_result"]["snapshot_id"] == seen[0]["snapshot_id"]
        if branch == "execute":
            assert result["completion"] == "satisfied"
            assert len(ctx.dispatched) == 1
        elif branch == "finish":
            assert result["completion"] == "not_satisfied"
            assert ctx.dispatched == []
        else:
            assert result["termination_reason"] == "xui_query_limit_or_repeat"
            assert ctx.dispatched == []

    asyncio.run(run())


def test_projection_byte_budget_repaginates_the_original_capture(monkeypatch):
    monkeypatch.setattr(xui, "MAX_ITEMS", 2)
    monkeypatch.setattr(xui, "MAX_BYTES", 5000)

    async def run():
        ctx = Context()
        raw = envelope(children=[tab("row-1", "a" * 1100), tab("row-2", "b" * 1100)])
        calls = []

        async def observe_xui(selector, *, max_items, snapshot_ref=None):
            calls.append((snapshot_ref, max_items))
            if max_items == 2:
                return raw, "raw"
            sliced = deepcopy(raw)
            sliced["document"]["root"]["children"].pop()
            sliced.update(coverage={"complete": False, "returned": 1, "captured": 2}, next_cursor="page-2")
            return sliced, "sliced"

        ctx.observe_xui = observe_xui
        observation, _ = await observe_inventory(ctx)
        decision = observation["fields"][xui.FACT_PATH]["value"]
        assert calls == [(None, 2), ("snap-1", 1)]
        assert decision["coverage"]["next_cursor"] == "page-2"
        assert not decision["coverage"]["scope_read_complete"]
        assert decision["targets"][0]["state"]["text"]["value"] == "a" * 1100

    asyncio.run(run())


@pytest.mark.parametrize("case", ("changed_binding", "expired_snapshot", "unsupported", "modal", "wrong_action"))
def test_preconditions_reject_before_native_dispatch(case):
    async def run():
        ctx = Context(operations=() if case == "unsupported" else ("select",))
        initial, _ = await ui.pet_snapshot(ctx)
        proposal, _, _, _ = ui.pet_binding(initial, LABELS)
        if case == "changed_binding":
            ctx.generation += 1
        if case == "expired_snapshot":
            ctx.cache.clear()
        if case == "modal":
            ctx.modal = "confirm"
        if case == "wrong_action":
            async def wrong_action(*args, **kwargs):
                return {"kind": "click", "node": "xui_guarded:other-tab"}

            ctx.runtime.client.xui_action = wrong_action
        assert (await ui.select_pet_tab(ctx, proposal))["status"] == "rejected"
        assert [data["status"] for kind, data in ctx.evidence if kind == "xui_action_stage"] == ["rejected"]
        assert ctx.dispatched == []
        assert ctx.scenario_state == {}

    asyncio.run(run())


@pytest.mark.parametrize("readback", (True, False))
def test_fixed_path_and_finish_require_independent_readback(readback):
    async def run():
        ctx = Context(readback=readback)
        before = await ui.check_pet_goal(ctx, {}, [])
        result = await ui.fixed_pet_goal(ctx, {})
        assert before["completion"] == "not_satisfied"
        assert len(ctx.dispatched) == 1
        operations = [details["status"] for kind, details in ctx.evidence if kind == "xui_action_stage"]
        if readback:
            assert result["completion"] == "satisfied"
            assert operations == ["accepted", "completed", "effect_observed", "verified", "verified"]
        else:
            assert result["completion"] == "not_satisfied"
            assert operations == ["accepted", "completed", "unknown"]

    asyncio.run(run())
