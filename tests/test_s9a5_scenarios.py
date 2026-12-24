import asyncio
from copy import deepcopy
import json
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from game_automation_framework.adapters._pipe import Connection
from game_automation_framework.adapters.driver import DriverAdapter
from game_automation_framework.config import _planner_policy
from game_automation_framework.contracts import ApiFault
from game_automation_framework.game_packages.dnf.client_versions import create_version
from game_automation_framework.game_packages.dnf.client_versions.s9a5 import CLIENT_BUILD as BUILD, quests, rooms
from game_automation_framework.ports import DriverRead, ModelReply
from game_automation_framework.registry import build_registry
from game_automation_framework.runtime import Runtime


REGISTRY = build_registry(["s9a5"])
SCOPE = {"game_id": "dnf", "game_version": "S9A5"}
PAIR = dict(character="Example", character_id=1, bag_slot=9, worn_slot="top", bag_item_id=100, worn_item_id=None)
VISIT = dict(dungeon_id=3, map_index=12, visit_id=1)
ORIGIN = dict(dungeonId=3, mapIndex=12, visitId=1, runId=9, cell=[0, 0])


def entry(name):
    return REGISTRY.entries["behavior"]["s9a5." + name, "1.0"]


def test_s9a5_damage_preflight_checks_only_the_requested_action():
    damage = entry("damage")
    kill_action = "s9a5_kill_monsters"
    damage_action = "s9a5_damage_monsters"
    target = {"actions": [kill_action], "observations": ["state"], "semantic_reads": ["room"],
              "version_properties": {"s9a5": True},
              "driver_capabilities": ["state.native_scene"]}
    assert not damage.read_only
    assert damage.available(target)
    assert not damage.available(dict(target, actions=[]))
    assert not damage.available(dict(target, actions=[damage_action]), {"kill": True})
    assert damage.available(dict(target, actions=[damage_action]), {"damage": 1})
    assert not [gap for gap in damage.missing(target, {"kill": True}) if gap["kind"] == "action"]
    assert [gap["name"] for gap in damage.missing(target, {"damage": 1}) if gap["kind"] == "action"] == [damage_action]
    story = REGISTRY.entries["goal"]["s9a5.progress_mainline", "1.0"]
    assert kill_action in story.required_actions
    assert damage_action not in story.required_actions


def panel(name, key, value):
    row = {"slot": key, "itemId": value, "occupancy": "empty" if value is None else "occupied"}
    return {"ok": True, "panel": name, "snapshot": {"panel": name, "character": "Example",
                                                     "status": "loaded", "slots": [row]}}


def panels(bag=100, worn=None):
    return {"sameFrame": True, "panels": [panel("inventory", "9", bag), panel("equipment", "top", worn)]}


def adapter(names, replies):
    config = {"environment_id": "test", "expected_driver": "s9a5", "expected_build": BUILD,
              "pipe": r"\\.\pipe\ga-test"}
    client = DriverAdapter([config], None, version_factory=create_version, xui_enabled=False)
    target = client.targets[0]
    extensions = [{"name": name, "version": {"major": 1, "minor": 0}} for name in ("dnf.contracts", "dnf.query")]
    target.info = {"driver": "s9a5", "build": BUILD,
                   "extensions": extensions + [{"name": "s9a5." + n} for n in names],
                   "capabilities": ["state.native_scene", "panels.read", "panels.read.sameFrame",
                                    "act.wear_inventory_item"]}
    target.session = {**target.info, "instanceId": "fixture", "apiVersion": {"major": 1, "minor": 2},
                      "driverApiVersion": {"major": 1, "minor": 0}}
    target.version = create_version(config, target.info)
    target.component_identity = SCOPE
    client.instances[("test", "fixture")] = target
    client._connect = AsyncMock(return_value=SimpleNamespace(call=AsyncMock(side_effect=replies)))
    return client, target


def test_extension_rpc_only_accepts_the_correlated_response():
    async def run():
        reader = asyncio.StreamReader()
        frames = []
        writer = SimpleNamespace(is_closing=lambda: False, write=frames.append, drain=AsyncMock(), close=lambda: None)
        connection = Connection(reader, writer, None, 1024)
        deadline = asyncio.get_running_loop().time() + 3
        response = asyncio.create_task(connection.call("extension", {}, deadline, request_id="action-1"))
        await asyncio.sleep(0)
        with pytest.raises(ValueError, match="Duplicate"):
            await connection.call("extension", {}, deadline, request_id="action-1")
        assert len(frames) == 1 and json.loads(frames[0])["requestId"] == "action-1"
        reader.feed_data(b'{"requestId":"other","ok":true,"result":{"operationId":8}}\n')
        reader.feed_data(b'{"requestId":"action-1","ok":true,"result":{"operationId":9}}\n')
        reader.feed_eof()
        assert await response == {"operationId": 9}
        await connection.task
        assert not connection.pending

    asyncio.run(run())


def test_module_action_binding_shortcut_projection_and_ground_coverage():
    from game_automation_framework.game_packages.dnf.client_versions import s9a5

    binding = dict(bindingId="I84", binding={"key": 12})
    assert s9a5._binding(dict(value=binding, scope={"bindingId": "I84"}, complete=True)) == binding
    with pytest.raises(ApiFault):
        s9a5._binding(dict(value=binding, scope={"bindingId": "K10"}, complete=True))
    bar = dict(page=1, slots=[None, 41] + [None] * 12, levels=[None] * 14)
    observed = s9a5._skill_bar(dict(value=bar, scope={"character": "Hero"}, complete=False))
    assert observed["page"] == 1 and len(observed["slots"]) == 14
    assert observed["slots"][:2] == [{"slot": 0, "skill_id": None}, {"slot": 1, "skill_id": 41}]
    with pytest.raises(ApiFault):
        s9a5._skill_bar(dict(value=dict(bar, slots=[41]), scope={}, complete=True))
    scope = dict(character="Hero", mapIndex=12, runId=10, visitId=2)
    value = dict(scope, coverage="partial", items=[])
    assert rooms.ground_sample(dict(value=value, scope=scope, complete=False)) == value
    for target in (dict(scope, visitId=3), dict(scope, runId=11)):
        with pytest.raises(ApiFault):
            rooms.ground_sample(dict(value=value, scope=target, complete=False))
    with pytest.raises(ApiFault):
        rooms.ground_sample(dict(value=value, scope=scope, complete=True))


def test_lifecycle_only_target_does_not_expose_gameplay_without_native_scene():
    client, target = adapter([], [])
    target.version.reads["room"] = DriverRead({"binding": {"name": "dnf.query", "method": "extension"}})
    client._state = AsyncMock(return_value=({"scene": "dungeon"}, 1))
    assert entry("room").available(asyncio.run(client.describe(target.reference)))
    target.info["capabilities"].remove("state.native_scene")
    assert not entry("room").available(asyncio.run(client.describe(target.reference)))


@pytest.mark.parametrize("advertised", [False, True])
def test_dnf_state_description_preserves_negotiated_diagonal_movement(advertised):
    client, target = adapter([], [])
    target.info["capabilities"] += ["act.move.native"]
    if advertised:
        target.info["capabilities"] += ["act.dnf.input.move.diagonal"]
    target.version.contract_actions["move"] = {"binding": {"kind": "dnf.input.move"}}
    client._state = AsyncMock(return_value=({"scene": "town"}, 1))

    assert asyncio.run(client.describe(target.reference))["diagonal_movement"] is advertised


def test_retired_extensions_cannot_advertise_reads_or_actions():
    async def run():
        client, target = adapter(["quest_book", "character_create", "room_operation"], [])
        target.info["extensions"].append({"name": "xui.snapshot/1"})
        target.info["capabilities"].extend(["xui.snapshot/1", "xui.guarded_actions/1", "act.move.native"])
        assert not target.xui_layouts()
        assert not target.has_xui_capability("ui.xui_snapshot")
        assert not target.has_xui_capability("guard_inventory_generation")
        assert not target.action_feature("move", "native")
        deadline = perf_counter() + 3
        for name in ("quest_book", "creation_panel", "room_operation"):
            with pytest.raises(ApiFault, match="not registered"):
                await client.native_query(target.reference, "semantic.read", {"name": name},
                                          deadline=deadline, operation_id=None)
        state = {"scene": "town"}
        client._state = AsyncMock(return_value=(state, 1))
        binding = {"action": {"kind": "s9a5_quest_book"}, "target": target.reference,
                   "context_ref": target.context_for(state), "operation_id": "op", "action_id": "request-1"}
        with pytest.raises(ApiFault, match="not advertised"):
            await client.submit(binding, deadline=deadline)
        client._connect.return_value.call.assert_not_awaited()

    asyncio.run(run())


def context(name, replies, *, scene="town", dispatched=None, status="dispatched"):
    async def act(body, **kwargs):
        detail = {"keyPublished": True, "released": True, "releaseInterrupted": False}
        if body["kind"].startswith("s9a5_"):
            detail = dispatched
        return SimpleNamespace(receipt={"actionId": "id", "status": status, "detail": detail})

    state = {"context_ref": "c", "values": {"/scene": scene, "/modal": "unknown"},
             "_received_perf_counter": perf_counter()}
    return SimpleNamespace(registration=entry(name), context_ref="c", root_operation_id="op", refs=[],
                           deadline=perf_counter()+10, target_description={}, describe=AsyncMock(),
                           scene_state=AsyncMock(return_value=(state, "ref")), native_action=AsyncMock(side_effect=act),
                           native_query=AsyncMock(side_effect=[(r, "ref") for r in replies]))


@pytest.mark.parametrize("failure", ["stale", "frame", "owner", "unknown"])
def test_wear_rejects_unreliable_or_stale_pairs_before_dispatch(failure):
    view = panels(200 if failure == "stale" else 100)
    if failure == "frame":
        view["sameFrame"] = False
    if failure == "owner":
        view["panels"][1]["snapshot"]["character"] = "Other"
    if failure == "unknown":
        view["panels"][0]["snapshot"]["slots"][0]["occupancy"] = "unknown"
    ctx = context("wear_main", [view])
    with pytest.raises(ApiFault):
        asyncio.run(ctx.registration.execute(ctx, PAIR))
    ctx.native_action.assert_not_awaited()


def test_rune_removal_counts_all_stacks_instead_of_assuming_a_return_slot():
    def runes(mounted):
        return {"container": "talisman", "characterId": 1, "inventory": {
            "sockets": [{"part": "rune_2", "occupied": mounted, "itemId": 55 if mounted else None}],
            "talismans": [], "worn": [], "runes": [{"slot": 81, "count": 1 if mounted else 2, "itemId": 55}]}}
    ctx = context("wear_talisman", [runes(True), runes(False)])
    params = dict(character_id=1, bag_slot=0, worn_slot="rune_2", bag_item_id=None, worn_item_id=55)
    assert ctx.registration.validate_parameters(params)
    assert not ctx.registration.validate_parameters({**params, "bag_slot": 81})
    assert asyncio.run(ctx.registration.execute(ctx, params))["status"] == "succeeded"
    assert ctx.native_action.await_args.args[0]["bagSlot"] == 0


def test_secondary_weapon_change_must_preserve_the_main_weapon():
    def view(bag, worn, main):
        data = panels(bag, worn)
        rows = data["panels"][1]["snapshot"]["slots"]
        rows[0]["slot"] = "secondary_weapon"
        rows.extend(panel("equipment", "weapon", main)["snapshot"]["slots"])
        return data

    ctx = context("wear_main", [view(100, None, 200), view(None, 100, 300)])
    with pytest.raises(ApiFault, match="Main weapon changed"):
        asyncio.run(ctx.registration.execute(ctx, dict(PAIR, worn_slot="secondary_weapon")))
    assert ctx.native_action.await_count == 1


def test_module_warehouse_reads_both_model_refs_and_only_account_gold():
    models = [dict(owner=owner, ownerRef=owner + ":owner", warehouseRef=owner + ":warehouse", capacity=1,
                   container=owner + "_vault") for owner in ("personal", "account")]
    row = {"slot": 0, "occupancy": "occupied", "itemId": 123, "count": 2}
    listed = {"characterId": 1, "warehouses": models}
    personal = {**models[0], "characterId": 1, "slots": [row]}
    account = {**models[1], "characterId": 1, "slots": [{"slot": 0, "occupancy": "empty"}], "warehouseGold": 89}
    ctx = context("warehouse", [listed, personal, account])
    ctx.target_description = {"semantic_reads": ["warehouse", "warehouse_slots"]}

    result = asyncio.run(ctx.registration.execute(ctx, {"character_id": 1}))

    assert result["effects"][0]["personal"] == {"capacity": 1, "items": [row]}
    assert result["effects"][0]["account"] == {"capacity": 1, "items": [], "gold": 89}
    assert [call.args for call in ctx.native_query.await_args_list] == [
        ("semantic.read", {"name": "warehouse", "args": {}}),
        ("semantic.read", {"name": "warehouse_slots", "args": {"ownerRef": "personal:owner",
                                                           "warehouseRef": "personal:warehouse"}}),
        ("semantic.read", {"name": "warehouse_slots", "args": {"ownerRef": "account:owner",
                                                           "warehouseRef": "account:warehouse"}}),
    ]
    ctx.native_action.assert_not_awaited()
    ctx.native_query.side_effect = [(listed, None), ({**personal, "warehouseRef": "moved"}, None)]
    with pytest.raises(ApiFault, match="Warehouse changed"):
        asyncio.run(ctx.registration.execute(ctx, {"character_id": 1}))


def test_module_wear_rejects_part_from_another_container_before_sending():
    ctx = context("wear_main", [])
    ctx.target_description = {"version_properties": {"s9a5_wear_options": {
        "partsByContainer": {"avatar": ["top"], "main": ["weapon"]}, "runeAutoReturn": False,
    }}}
    with pytest.raises(ApiFault, match="does not support this wearable part"):
        asyncio.run(ctx.registration.execute(ctx, PAIR))
    ctx.native_query.assert_not_awaited()
    ctx.native_action.assert_not_awaited()


def test_module_wear_binding_keeps_nullable_endpoints_and_requires_readback():
    api = {"major": 1, "minor": 2}
    ext = {"major": 1, "minor": 0}
    properties = {"characterId": {"type": "integer"}, "container": {"type": "string"},
                  "bagSlot": {"type": "integer"}, "wornSlot": {"type": "string"},
                  "bagItemId": {"type": ["integer", "null"]}, "wornItemId": {"type": ["integer", "null"]}}
    fields = {"implementation": "implemented", "assembly": "bound", "scenes": ["town"],
              "agentApi": ["1.2"], "contractVersion": "1.1", "result": {"type": "object"}}
    query = {**fields, "type": "query", "id": "inventory.wearable_slots",
             "params": {"type": "object", "additionalProperties": False, "required": ["container"],
                        "properties": {"container": properties["container"]}},
             "binding": {"method": "extension", "name": "dnf.query"}}
    action = {**fields, "type": "action", "id": "equipment.change_worn_item",
              "params": {"type": "object", "additionalProperties": False, "required": list(properties),
                         "properties": properties},
              "binding": {"method": "act", "kind": "dnf.equipment.change_worn_item"},
              "evidence": "dispatch_only", "requires": [{key: query[key] for key in ("type", "id", "contractVersion")}],
              "options": {"partsByContainer": {"main": ["top"]}, "waitFor": ["accepted"],
                          "limits": {"container": {"enum": ["main"]}}}}
    info = dict(driver="s9a5", build=BUILD, apiVersion=api, eventKinds=[],
                contracts={"schemaVersion": 1, "contracts": [query, action]},
                capabilities=["act.dnf.equipment.change_worn_item", "act.waitFor.accepted"],
                extensions=[{"name": name, "version": ext} for name in ("dnf.contracts", "dnf.query")],
                actionCapabilities=[{"kind": "dnf.equipment.change_worn_item", "scenes": ["town"],
                                     "evidence": "dispatch_only"}])
    config = {"expected_driver": "s9a5", "expected_build": BUILD}
    version = create_version(config, info)
    body = {"characterId": 1, "container": "main", "bagSlot": 9, "wornSlot": "top",
            "bagItemId": 100, "wornItemId": None}
    assert version.reads["wearable_inventory"].contract is query
    assert asyncio.run(version.prepare_action({"kind": "wear_inventory_item", **body}, {"scene": "town"}, None)) == {
        "kind": "dnf.equipment.change_worn_item", "contractVersion": "1.1", "args": body,
    }
    with pytest.raises(ApiFault, match="does not cover"):
        asyncio.run(version.prepare_action({"kind": "wear_inventory_item", **body, "container": "avatar"},
                                           {"scene": "town"}, None))
    query["assembly"] = "unbound"
    assert "wear_inventory_item" not in create_version(config, info).contract_actions


def test_module_dungeon_entry_rejects_unknown_cost_before_writes():
    ctx = context("enter", [], scene="dungeon_select")
    params = {"dungeon_id": 3, "difficulty_index": 0, "first_map": 12}
    with pytest.raises(ApiFault, match="accepting unverified cost"):
        asyncio.run(ctx.registration.execute(ctx, params))
    ctx.native_query.assert_not_awaited()
    ctx.native_action.assert_not_awaited()


def test_module_room_job_uses_one_action_and_rejects_receipt_from_another_run(monkeypatch):
    ctx = context("damage", [], scene="dungeon")
    origin = {**ORIGIN, "runId": 9}
    receipt = {"status": "observed", "detail": {"operation": "kill", "from": origin, "released": True,
                                               "result": {"killedUids": [4]}}}
    submit = AsyncMock(return_value=receipt)
    monkeypatch.setattr(rooms, "submit", submit)
    assert asyncio.run(rooms.job(ctx, {}, "damage_monsters", origin, kill=True, monsterUids=[4])) == {"killedUids": [4]}
    submit.assert_awaited_once()
    assert submit.await_args.args[2] == "s9a5_kill_monsters"
    args = submit.await_args.kwargs.copy()
    assert args.pop("timeoutMs") > 0
    assert args == {"expectedRunId": 9, "expectedVisitId": 1, "expectedMapIndex": 12, "monsterUids": [4]}
    receipt["detail"]["from"] = {**origin, "runId": 10}
    with pytest.raises(ApiFault, match="action remains unconfirmed"):
        asyncio.run(rooms.job(ctx, {}, "damage_monsters", origin, kill=True, monsterUids=[4]))
    assert submit.await_count == 2
    ctx.native_query.assert_not_awaited()


def test_module_quest_decision_uses_selected_dialogue_ref_and_observes_its_effect():
    visible = quests.quest_sample({"scope": {"coverage": "visible_controls"}, "complete": False,
                                  "value": {"open": True, "dialogues": [{"questId": 42, "windowRef": "dialogue:1",
                                            "canAccept": True, "canComplete": False}]}}, kind="quest_dialogue")
    ctx = context("quest_click", [visible, {"dialogues": []}])
    ctx.native_action.side_effect = None
    ctx.native_action.return_value = SimpleNamespace(receipt={"actionId": "id", "status": "dispatched",
                                                              "detail": {"questId": 42, "dispatched": True}})
    result = asyncio.run(ctx.registration.execute(ctx, {"quest_id": 42, "button": "accept"}))
    assert result["effects"][0]["server_confirmed"] is None
    ctx.native_action.assert_awaited_once()
    assert ctx.native_action.await_args.args[0] == {"kind": "s9a5_click_quest_dialogue", "questId": 42,
                                                  "windowRef": "dialogue:1"}
    assert ctx.native_query.await_count == 2


def test_quest_prefers_matching_dialogue_and_never_claims_server_confirmation():
    ctx = context("quest_click", [{"dialogues": [{"questId": 42, "accept": True, "windowRef": "dialogue:1"}]}, {"dialogues": []}],
                  dispatched={"questId": 42, "dispatched": True})
    result = asyncio.run(quests.click(ctx, {"quest_id": 42, "button": "accept"}))
    assert result["effects"][0]["server_confirmed"] is None
    assert ctx.native_action.await_args.args[0]["kind"] == "s9a5_click_quest_dialogue"
    ctx = context("quest_click", [{"dialogues": []}, {"open": True, "selectedQuestId": 41, "complete": True}])
    with pytest.raises(ApiFault):
        asyncio.run(quests.click(ctx, {"quest_id": 42, "button": "complete"}))
    ctx.native_action.assert_not_awaited()


def room(identity=ORIGIN, alive=False):
    return {"room": identity, "enemies": [{"uid": 9, "status": "alive" if alive else "dead", "hp": 8 if alive else 0}],
            "player": {"singlePlayer": True, "alive": True}, "exits": [{"direction": "right", "to": [1, 0]}]}


@pytest.mark.parametrize("failure", [None, "visit", "job", "observed", "remaining"])
def test_clear_requires_original_visit_job_terminal_and_readback(failure):
    final = {"operation": "clear", "from": ORIGIN, "released": True,
             "result": {"killedUids": [9], "aliveCount": 0}}
    if failure == "job":
        final["from"] = {**ORIGIN, "runId": 10}
    ctx = context("clear_room", [room(alive=True), room(alive=failure == "remaining")],
                  scene="dungeon", dispatched=final, status="failed" if failure == "observed" else "observed")
    params = dict(VISIT, visit_id=2) if failure == "visit" else VISIT
    if failure:
        with pytest.raises(ApiFault):
            asyncio.run(rooms.fight(ctx, params))
    else:
        assert asyncio.run(rooms.fight(ctx, params))["status"] == "succeeded"
    assert ctx.native_action.await_count == (0 if failure == "visit" else 1)


def test_direct_move_checks_independent_destination_and_story_damage_is_nonlethal():
    dest = dict(ORIGIN, mapIndex=13, visitId=2, cell=[1, 0])
    final = {"operation": "move", "from": ORIGIN, "released": True,
             "result": {"to": dest, "direction": "right", "transport": "native_room_request"}}
    ctx = context("move_room", [room(), room(dest)], scene="dungeon", dispatched=final, status="observed")
    assert asyncio.run(rooms.move(ctx, dict(VISIT, direction="right", next_map=13)))["status"] == "succeeded"
    ctx = context("damage", [dict(room(), scriptedEnemies=room(alive=True)["enemies"])], scene="dungeon")
    assert not ctx.registration.validate_parameters(dict(VISIT, scripted=True, uid=9, kill=True))
    with pytest.raises(ApiFault):
        asyncio.run(rooms.fight(ctx, dict(VISIT, scripted=True, uid=9, damage=8)))
    ctx.native_action.assert_not_awaited()


def test_creation_preparation_stops_at_the_name_check():
    ctx = context("create_archer", [{"characters": []}, {"pending": False, "confirmationOpen": False,
                                                         "windowRef": "create:1"},
                                     {"job": 16, "namePanelOpen": True}], scene="character_select",
                  dispatched={"status": "name_check_dispatched"})
    result = asyncio.run(quests.create(ctx, {"step": "prepare", "name": "Example"}))
    assert result["effects"][0]["kind"] == "name_check_dispatched"
    assert ctx.native_action.await_count == 1
    assert ctx.native_action.await_args.args[0] == {
        "kind": "s9a5_character_create", "windowRef": "create:1", "name": "Example", "job": 16}


def test_story_route_excludes_ordinary_map_and_unverified_quests():
    ctx = context("story_move", [], scene="dungeon")
    assert 3170 not in rooms.ROUTES
    with pytest.raises(ApiFault):
        asyncio.run(rooms.story_move(ctx, dict(quest_id=3168, dungeon_id=11, map_index=58597, visit_id=1)))
    ctx.native_action.assert_not_awaited()
    params = dict(dungeon_id=12, map_index=57911, visit_id=6, quest_id=3169, button="complete")
    panel = {"room": dict(dungeonId=12, mapIndex=57911, visitId=6), "stage": 10}
    ctx = context("claim_dialogue", [panel, {"dialogues": [{"questId": 3169, "complete": True, "windowRef": "dialogue:2"}]},
                                     {"dialogues": []}], scene="dungeon",
                  dispatched={"dispatched": True, "questId": 3169})
    result = asyncio.run(quests.click(ctx, params))
    assert result["effects"][0]["server_confirmed"] is None
    assert ctx.native_action.await_count == 1


def test_revival_and_settlement_use_distinct_input_guards():
    dead = dict(room(), player={"singlePlayer": True, "alive": False}, revivalWindow={"displayedSeconds": 8})
    ctx = context("revive", [dead, room()], scene="dungeon")
    assert asyncio.run(rooms.revive(ctx, VISIT))["status"] == "succeeded"
    assert ctx.native_action.await_args.args[0] == {"kind": "key", "key": "X"}
    ctx = context("settle", [{"room": ORIGIN, "stage": i} for i in (4, 4, 10)], scene="dungeon")
    ctx.describe.return_value = {"scene": "town"}
    assert asyncio.run(rooms.settle(ctx, VISIT))["status"] == "succeeded"
    assert [call.args[0] for call in ctx.native_action.await_args_list] == [
        {"kind": "key", "key": "ESC"}, {"kind": "press_binding", "bindingId": "I84", "durationMs": 130}]


@pytest.mark.parametrize("flash", [False, True])
def test_runtime_knowledge_and_bounded_planner_swap_then_zero_call_recheck(tmp_path, flash):
    async def run():
        records, actions, knowledge_ids = [], [], []

        def respond(method, params, *args, **kwargs):
            if method == "state":
                return {"snapshot": {"scene": "town", "modal": "unknown"}, "cursor": 1}
            if method == "state.read":
                return {"values": {"/scene": "town", "/modal": "unknown"}, "cursor": 1}
            if method == "panels.read":
                return panels(None, 100) if actions else panels()
            if method == "act":
                actions.append(params["action"])
                return {"actionId": params["actionId"], "status": "dispatched", "detail": {"transport": "native_inventory"}}
            raise AssertionError(method)

        def record(**kw):
            records.append(deepcopy(kw))
            return f"artifact:{len(records)}"

        async def propose(request, **kw):
            data = json.loads(request.messages[1]["content"])
            assert [item["name"] for item in data["behavior_catalog"]] == ["s9a5.wear_main"]
            step = {"behavior": "s9a5.wear_main", "version": "1.0", "parameters": PAIR}
            if flash:
                example = next(c for c in data["constraints"] if c["id"] == "execute_example")
                assert json.loads(example["text"])["steps"] == [step]
            output = {"schema_version": "planner-decision/1", "decision": "execute", "steps": [step]}
            return ModelReply(request.model_request_id, request.attempt_id, "completed", output, None, 1,
                              {"measurement": "unknown"}, {"profile_ref": "fixture", "requested_model": "fixture",
                                                          "effective_settings": {}, "version_pinned": False})

        async def expand(**kw):
            knowledge_ids.extend(kw["optional"])
            return []

        client, target = adapter([], respond)
        metadata = {"context_revision": 1, "generation": 1, "token_usage": {"estimated": 0, "budget": 1024},
                    "missing_optional_ids": []}
        session = SimpleNamespace(scope=SCOPE, owner="test", session_id="s", metadata=lambda: metadata,
                                  bundle={"knowledge_references": []}, close=AsyncMock(), expand=expand, usage=AsyncMock())
        runtime = Runtime(database=tmp_path / "runs.sqlite3", client=client, models={"fixture": SimpleNamespace(generate=propose)},
                          registry=REGISTRY, evidence=SimpleNamespace(put=record, operation=lambda *a, **kw: record(**kw)),
                          knowledge=SimpleNamespace(start=AsyncMock(return_value=session)))
        if flash:
            runtime.planner_policies["fixture"] = _planner_policy("fixture", dict(
                model="deepseek-flash", adapter="deepseek_responses", base_url="https://example.invalid"))
        await runtime.initialize()
        try:
            async def finish(handle):
                async with asyncio.timeout(4):
                    while True:
                        result = (await runtime.get_run({"run_id": handle["run_id"], "wait_timeout_ms": 100}))["run"]
                        if result["state"] in ("finished", "interrupted"):
                            return result

            base = dict(target=target.reference, timeout_ms=3000)
            read = await finish(await runtime.start_behavior(dict(base, submission_id="read",
                behavior={"name": "s9a5.inventory", "version": "1.0"},
                parameters={"character": "Example", "bag_slots": [9], "worn_slots": ["top"]})))
            assert read["action_result"]["status"] == "succeeded", records
            for key, count in (("first", 1), ("again", 0)):
                handle = await runtime.start_goal(dict(base, submission_id=key, parameters=PAIR, policy_ref="fixture",
                                                       goal_profile={"name": "s9a5.ensure_main", "version": "1.0"}))
                result = await finish(handle)
                assert result["goal_result"]["completion"] == "satisfied", result["goal_result"]
                assert result["model_call_count"] == count
            assert len(actions) == 1 and actions[0]["kind"] == "wear_inventory_item"
            assert knowledge_ids == ["dnf.s9a5.inventory", "dnf.s9a5.wear"]
        finally:
            await runtime.close()

    asyncio.run(run())
