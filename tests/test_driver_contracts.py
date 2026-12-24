from copy import deepcopy

import pytest

from game_automation_framework.game_packages.dnf.driver_contracts import match_contract, select_contract
from game_automation_framework.game_packages.dnf.client_versions.roster import _roster_value
from game_automation_framework.contracts import ApiFault


def test_fixture_roster_preserves_partial_scope_without_relaxing_native_roster():
    rows = [{"name": "Driver QA", "index": 0, "key": 0}]
    reply = {"scope": {"scene": "character_select"}, "complete": False,
             "value": {"page": 0, "entries": rows}}
    assert _roster_value(reply, "1.0", True) == {**reply, "characters": rows}
    with pytest.raises(ApiFault, match="incomplete"):
        _roster_value(reply, "1.1", False)


def _params(properties, required):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


@pytest.fixture
def instance():
    text = {"type": "string", "minLength": 1}
    boolean = {"type": "boolean"}
    version = {"major": 1, "minor": 0}
    action_kind = "dnf.ui.set_panel_open"
    query = {"type": "query", "id": "ui.panel_state", "contractVersion": "1.0",
             "agentApi": ["1.2"], "implementation": "implemented", "assembly": "bound",
             "binding": {"method": "extension", "name": "dnf.query"},
             "params": _params({"panel": text}, ["panel"]), "scenes": ["town"],
             "result": {"type": "object", "properties": {
                 "value": {"type": "object", "properties": {"open": boolean}},
                 "scope": {"type": "object", "properties": {"character": text}}, "complete": boolean}}}
    action = {"type": "action", "id": "ui.set_panel_open", "contractVersion": "1.0",
              "agentApi": ["1.2"], "implementation": "implemented", "assembly": "bound",
              "binding": {"method": "act", "kind": action_kind}, "scenes": ["town"], "evidence": "observed",
              "params": _params({"panel": text, "open": boolean, "expectedOpen": boolean, "character": text},
                                ["panel", "open", "expectedOpen", "character"]), "result": {"type": "object"},
              "requires": [{"type": "query", "id": query["id"], "contractVersion": "1.0"}],
              "effect": {"query": query["id"], "contractVersion": "1.0", "args": {"panel": "panel"},
                         "identity": {"character": "/scope/character"}, "expected": {"expectedOpen": "/value/open"},
                         "target": {"open": "/value/open"}}, "options": {"waitFor": ["accepted", "effect"]}}
    info = {"apiVersion": {"major": 1, "minor": 2},
            "extensions": [{"name": name, "version": version} for name in ("dnf.contracts", "dnf.query")],
            "capabilities": ["act." + action_kind, "act.waitFor.accepted", "events.subscribe"],
            "actionCapabilities": [{"kind": action_kind, "evidence": "observed", "scenes": ["town"]}],
            "eventKinds": ["ui.panel_opened"], "eventCapabilities": [{"kind": "ui.panel_opened", "category": "ui"}]}
    return {"schemaVersion": 1, "contracts": [query, action]}, info


def test_panel_binding_keeps_scene_reference_and_rejects_incomplete_samples(instance):
    import asyncio
    from unittest.mock import AsyncMock
    from game_automation_framework.game_packages.dnf.client_versions import create_version

    catalog, info = instance
    query, action = catalog["contracts"]
    text = {"type": "string", "minLength": 1}
    action["contractVersion"] = "1.1"
    for key in ("scene", "sceneRef"):
        action["params"]["properties"][key] = text
        action["params"]["required"].append(key)
        action["effect"]["identity"][key] = "/scope/" + key
        query["result"]["properties"]["scope"]["properties"][key] = text
    info.update(contracts=catalog, driver="mock", build="fixture-v1")
    version = create_version({"expected_driver": info["driver"]}, info)
    normalize = version.reads["inventory_state"].normalize
    scope = {"character": "Example", "scene": "town", "sceneRef": "town-instance"}
    sample = {"value": {"open": False, "windowRef": None}, "scope": scope, "complete": True}
    action = {"kind": "set_panel_open", "panel": "inventory", "open": True}
    snapshot = {"character": "Example", "scene": "town", "modal": None}
    read = AsyncMock(return_value=normalize(sample))
    prepared = asyncio.run(version.prepare_action(action, snapshot, read))
    assert prepared == {"kind": "dnf.ui.set_panel_open", "contractVersion": "1.1",
                        "args": dict(scope, expectedOpen=False, open=True, panel="inventory")}
    with pytest.raises(ApiFault):
        normalize(dict(sample, complete=False))
    with pytest.raises(ApiFault):
        normalize(dict(sample, value={"open": True}))
    with pytest.raises(ApiFault):
        asyncio.run(version.prepare_action(action, dict(snapshot, character="Other"), read))
    with pytest.raises(ApiFault):
        asyncio.run(version.prepare_action(action, dict(snapshot, modal="busy"), read))
    read.return_value = normalize(dict(sample, scope=dict(scope, sceneRef="")))
    with pytest.raises(ApiFault):
        asyncio.run(version.prepare_action(action, snapshot, read))


def test_exact_and_numeric_versions_honor_required_arguments(instance):
    catalog, info = instance
    old, action = catalog["contracts"]
    newer = deepcopy(old)
    newer.update(contractVersion="1.2")
    highest = deepcopy(old)
    highest.update(contractVersion="1.10")
    highest["params"]["required"].append("sceneRef")
    highest["params"]["properties"]["sceneRef"] = {"type": "string", "minLength": 1}
    catalog["contracts"] = [highest, newer, action, old, dict(old, contractVersion="2.0")]
    key = "ui.panel_state"
    args = {"panel": "inventory"}
    assert select_contract(catalog, info, "query", key, args) is newer
    assert select_contract(catalog, info, "query", key, {**args, "sceneRef": "town-1"}) is highest
    assert select_contract(catalog, info, "query", key, args, "1.0") is old
    assert match_contract(catalog, info, "query", key, args, "1.10") == (None, "invalid_arguments")
    assert select_contract(catalog, info, "query", key, args, "2.0") is catalog["contracts"][-1]
    assert match_contract(catalog, info, "query", key, args, "2.1") == (None, "incompatible_contract")


def test_read_only_and_cross_instance_routes_are_independent(instance):
    catalog, info = instance
    query, action = catalog["contracts"]
    args = {"panel": "inventory", "open": True, "expectedOpen": False, "character": "fixture"}
    other = deepcopy(info)
    other["capabilities"].remove("act.dnf.ui.set_panel_open")
    assert select_contract(catalog, other, "query", query["id"], {"panel": "inventory"}) is query
    assert match_contract(catalog, other, "action", action["id"], args, scene="town") == (None, "invalid_binding")
    assert select_contract(catalog, info, "action", action["id"], args, scene="town", wait_for="accepted") is action
    assert match_contract(catalog, info, "action", action["id"], args, scene="dungeon") == (None, "restricted")
    assert match_contract(catalog, info, "action", action["id"], args) == (None, "restricted")


def test_duplicate_key_and_boolean_protocol_versions_are_rejected(instance):
    catalog, info = instance
    query, action = catalog["contracts"]
    args = {"panel": "inventory"}
    info["apiVersion"]["future"] = True
    assert select_contract(catalog, info, "query", query["id"], args) is query
    info["apiVersion"]["major"] = True
    assert match_contract(catalog, info, "query", query["id"], args) == (None, "incompatible_contract")
    info["apiVersion"]["major"] = 1
    catalog["contracts"].append(deepcopy(query))
    assert match_contract(catalog, info, "query", query["id"], args) == (None, "conflicting_contract")
    assert match_contract(catalog, info, "action", action["id"]) == (None, "missing_or_cyclic_dependency")


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("implementation", "not_implemented", "not_implemented"),
    ("implementation", "unsupported", "unsupported"),
    ("assembly", "disabled", "unbound"),
    ("assembly", "failed", "assembly_failed"),
    ("agentApi", ["1.1"], "incompatible_contract"),
])
def test_binding_failures_are_distinguishable(instance, field, value, reason):
    catalog, info = instance
    query = catalog["contracts"][0]
    query[field] = value
    assert match_contract(catalog, info, "query", query["id"], {}) == (None, reason)
    assert match_contract(catalog, info, "query", "ui.missing", {}) == (None, "missing_contract")


def test_scope_conflict_blocks_only_intersection_and_limits_are_instance_specific(instance):
    catalog, info = instance
    query = catalog["contracts"][0]
    query["params"]["properties"]["active"] = {"type": "boolean"}
    query["options"] = {"scopePolicy": "explicit", "limits": {"panel": {"enum": ["inventory"]}}}
    query["scopes"] = [
        {"match": {"panel": "inventory"}, "implementation": "implemented", "evidence": "fixture"},
        {"match": {"active": False}, "implementation": "unsupported", "evidence": "fixture"},
    ]
    key = query["id"]
    assert select_contract(catalog, info, "query", key, {"panel": "inventory"}) is query
    overlap = {"panel": "inventory", "active": False}
    assert match_contract(catalog, info, "query", key, overlap) == (None, "conflicting_scope")
    assert match_contract(catalog, info, "query", key, {"panel": "menu", "active": True}) == (None, "unknown")
    query["scopes"].append({"match": overlap, "implementation": "implemented", "evidence": "fixture"})
    assert select_contract(catalog, info, "query", key, overlap) is query
    other_catalog = deepcopy(catalog)
    other_catalog["contracts"][0]["options"]["limits"]["panel"]["enum"] = ["menu"]
    assert match_contract(other_catalog, info, "query", key, overlap) == (None, "restricted")


def test_action_requires_exact_effect_query_and_its_identity_fields(instance):
    catalog, info = instance
    query, action = catalog["contracts"]
    args = {"panel": "inventory", "open": True, "expectedOpen": False, "character": "fixture"}
    query["contractVersion"] = "1.1"
    assert match_contract(catalog, info, "action", action["id"], args, scene="town") == (
        None, "missing_or_cyclic_dependency")
    query["contractVersion"] = "1.0"
    query["options"] = {"limits": {"panel": {"enum": ["menu"]}}}
    assert match_contract(catalog, info, "action", action["id"], args, scene="town") == (None, "restricted")
    assert select_contract(catalog, info, "action", action["id"], args | {"panel": "menu"}, scene="town") is action
    scope = query["result"]["properties"]["scope"]
    scope["properties"].clear()
    args["panel"] = "menu"
    assert select_contract(catalog, info, "action", action["id"], args, scene="town") is action
    scope["additionalProperties"] = False
    assert match_contract(catalog, info, "action", action["id"], args, scene="town") == (None, "incompatible_contract")


def test_change_event_preserves_full_kind_and_checks_sparse_filter(instance):
    catalog, info = instance
    event = dict(catalog["contracts"][0], type="event", id="ui.panel_opened", category="ui",
                 binding={"method": "events.subscribe", "kind": "ui.panel_opened"}, params={"type": "object"},
                 result={"type": "object", "required": ["panel"], "properties": {"panel": {"type": "string"}}},
                 options={"limits": {"panel": {"enum": ["inventory"]}}})
    catalog["contracts"].append(event)
    assert select_contract(catalog, info, "event", event["id"], {"panel": "inventory"}) is event
    assert select_contract(catalog, info, "event", event["id"], {"panel": "inventory", "previousCharacter": "A"}) is event
    assert match_contract(catalog, info, "event", event["id"], {"panel": False}) == (None, "invalid_arguments")
    assert match_contract(catalog, info, "event", event["id"], {"panel": "menu"}) == (None, "restricted")
    info["eventCapabilities"][0]["category"] = "other"
    assert match_contract(catalog, info, "event", event["id"], {}) == (None, "invalid_binding")
