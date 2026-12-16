"""Deterministic local operations shared by DNF verification scenarios."""

import asyncio
from dataclasses import replace
from time import monotonic

from game_automation_framework.contracts import ApiFault
from game_automation_framework.runtime.registry import Registration
from game_automation_framework.runtime.service import action_result
from . import dungeon, town


SCENE, CHARACTER, MODAL = "/scene", "/character", "/modal"
SCOPE = (SCENE, CHARACTER, MODAL)
RUN_FIELDS = (dungeon.DUNGEON, dungeon.RUN, dungeon.MAP, dungeon.READY,
              "/details/dungeon_clear_map_index")
NAME = {"type": "string", "minLength": 1, "maxLength": 128}
ID = {"type": "integer", "minimum": 1, "maximum": 2**32 - 1}
BYTE = {"type": "integer", "minimum": 0, "maximum": 255}
OWNER = {"character": NAME}
ITEM = {**OWNER, "item_id": ID, "reinforcement": BYTE, "refinement": BYTE}
ITEM_FIELDS = ("occupancy", "itemId", "instanceId", "reinforcement", "refinement")
PANELS = ("equipment", "inventory", "avatar", "skillbar")


def require(condition, message, code="EVIDENCE_GAP"):
    if not condition:
        raise ApiFault(code, message)


def behavior(name, summary, execute, fields, *, actions, optional=(), events=(), queries=(),
             extensions=(), transition=None, paths=("client_business_entry",), release=None, driver_capabilities=()):
    descriptor = {
        "name": name, "version": "1.0", "summary": summary,
        "parameters_schema": {"type": "object", "properties": fields,
                              "required": [key for key in fields if key not in optional],
                              "additionalProperties": False},
        "result_schema": {"type": "object"}, "execution_paths": list(paths),
        "required_capabilities": [{"name": key, "version": "1.1"} for key in actions],
        "completion_contract": {"contract_id": name, "version": "1.0", "required_stages": ["client_observed"],
                                "postconditions": [{"id": "readback", "description": summary}]},
        "redo_policy": "never", "model_exposable": False,
        "cancellation": {"supported": True, "stops_future_steps": True,
                         "releases_owned_inputs": release is not None, "rolls_back_effects": False},
    }
    return Registration(descriptor, execute, required_actions=actions, required_observations=("state",),
                        required_native_queries=queries, required_semantic_reads=extensions,
                        required_event_kinds=events, allow_context_transition=transition, confirm_release=release,
                        required_driver_capabilities=driver_capabilities)


async def sample(ctx, scenes, character=None, fields=(), *, before=True):
    reply, _ = await ctx.scene_state((*SCOPE, *fields))
    require(reply["context_ref"] == ctx.context_ref, "Client context changed", "STALE_CONTEXT")
    values = reply["values"]
    require(values.get(SCENE) in scenes and values.get(MODAL) is None
            and (character is None or values.get(CHARACTER) == character),
            "Unexpected scene, character or blocking dialog", "PRECONDITION_FAILED" if before else "EVIDENCE_GAP")
    require(type(reply["cursor"]) is int, "Native event cursor is unavailable")
    return reply


async def submit(ctx, state, kind, **fields):
    result = await ctx.native_action({"kind": kind, **fields}, registration=ctx.registration,
                                     sample_valid_until=state["_received_perf_counter"] + 1)
    require(result is not None, "Native action admission sample expired")
    receipt = result.receipt
    if receipt["status"] in {"rejected", "failed"}:
        raise ApiFault("PRECONDITION_FAILED" if receipt["status"] == "rejected" else "EVIDENCE_GAP",
                       f"Native action {kind} did not complete", {"receipt": receipt})
    require(receipt["status"] in {"dispatched", "observed"}, f"Unconfirmed native action {kind}")
    return receipt


async def event(ctx, kind, filters, cursor, *, timeout_ms=15_000):
    reply, _ = await ctx.wait_scene_event(kind, filters, cursor, timeout_ms=timeout_ms)
    require(reply is not None, f"Missing native evidence for {kind}")
    return reply


async def extension(ctx, name, **args):
    reply, _ = await ctx.native_query("semantic.read", {"name": name, "args": args})
    return reply


def done(ctx, kind, *, dispatched=True, path=None, **facts):
    stages = ("client_dispatched", "client_observed") if dispatched else ("client_observed",)
    return action_result(ctx.root_operation_id, "succeeded", stages=stages,
                         path=path if dispatched else None, effects=({"kind": kind, **facts},), refs=ctx.refs)


def character_transition(before, after):
    return (all(before.get(key) == after.get(key) for key in ("target", "driver", "build"))
            and (before.get("scene"), after.get("scene")) in {("town", "character_select"),
                                                             ("character_select", "town")})


async def character_panels(ctx, character, status):
    deadline = min(ctx.deadline, monotonic() + 3)
    while True:
        reply, _ = await ctx.native_query("panels.read", {
            "panels": [{"panel": panel, "fields": [], "slots": [slot]} for panel, slot in
                       zip(PANELS, ("weapon", "0", "worn:hat", "0"), strict=True)],
        })
        snapshots = {row["panel"]: row["snapshot"] for row in reply.get("panels", ()) if row.get("ok") is True}
        if set(snapshots) == set(PANELS) and all(
            item.get("status") == status and item.get("character") == character for item in snapshots.values()
        ):
            return
        require(monotonic() < deadline, f"Four panels did not reach {status} for {character}")
        await asyncio.sleep(.1)


async def select_character(ctx, p):
    character = p["character"]
    ready = "/details/character_roster_ready"
    start = await sample(ctx, ("town", "character_select"), fields=(ready,))
    values = start["values"]
    if values[SCENE] == "town" and values.get(CHARACTER) == character:
        await character_panels(ctx, character, "loaded")
        await sample(ctx, ("town",), character, before=False)
        return done(ctx, "character_ready", dispatched=False, character=character)
    previous = None
    if values[SCENE] == "town":
        previous = values.get(CHARACTER)
        require(isinstance(previous, str) and p.get("expected_current_character") == previous,
                "Switching requires the currently loaded character name", "PRECONDITION_FAILED")
        await submit(ctx, start, "return_to_character_selection", expectedCharacter=previous)
        await event(ctx, "scene.character_select_ready", {"previousCharacter": previous}, start["cursor"])
        await ctx.describe(allow_transition=True)
        await sample(ctx, ("character_select",), before=False)
        await character_panels(ctx, None, "not_loaded")
    ready_sample = await sample(ctx, ("character_select",), fields=(ready,))
    require(ready_sample["values"].get(ready) is True, "Character roster is not ready", "PRECONDITION_FAILED")
    roster = await extension(ctx, "character_roster")
    require(sum(row.get("name") == character for row in roster.get("characters", ())) == 1,
            "Target character is not unique in the current roster", "PRECONDITION_FAILED")
    start = await sample(ctx, ("character_select",), fields=(ready,))
    require(start["values"].get(ready) is True, "Character roster readiness changed", "PRECONDITION_FAILED")
    filters = {"character": character, "scene": "town"}
    if previous is not None:
        filters["previousCharacter"] = previous
    await submit(ctx, start, "select_character", name=character)
    await event(ctx, "scene.character_entered", filters, start["cursor"], timeout_ms=30_000)
    await ctx.describe(allow_transition=True)
    await sample(ctx, ("town",), character, before=False)
    await character_panels(ctx, character, "loaded")
    await sample(ctx, ("town",), character, before=False)
    return done(ctx, "character_ready", character=character, previous_character=previous)


async def slot(ctx, character, panel, key, fields):
    reply, _ = await ctx.native_query("panel.read", {"panel": panel, "slots": [key], "fields": list(fields)})
    value = reply.get("snapshot", reply)
    require(value.get("status") == "loaded" and value.get("character") == character,
            f"{panel} is unavailable for the target character")
    rows = value.get("slots", ())
    require(len(rows) == 1 and rows[0].get("slot") == key, f"Could not read the exact {panel} slot")
    return rows[0]


def equipment_identity(p):
    return {"itemId": p["item_id"], "reinforcement": p["reinforcement"], "refinement": p["refinement"]}


def item_args(p):
    return {"expectedItemId": p["item_id"], "expectedReinforcement": p["reinforcement"],
            "expectedRefinement": p["refinement"]}


def matching_item(row, identity):
    return row.get("occupancy") == "occupied" and dungeon.matches(identity, row)


async def equip(ctx, p):
    character, bag, worn = p["character"], p["inventory_slot"], p["equipment_slot"]
    identity = equipment_identity(p)
    await sample(ctx, ("town",), character)
    source = await slot(ctx, character, "inventory", bag, ITEM_FIELDS)
    require(matching_item(source, identity), "Source item differs from the request", "PRECONDITION_FAILED")
    prior = await slot(ctx, character, "equipment", worn, ITEM_FIELDS)
    if source.get("instanceId") is not None:
        identity["instanceId"] = source["instanceId"]
    require(not matching_item(prior, identity), "The before and after equipment cannot be distinguished",
            "PRECONDITION_FAILED")
    start = await sample(ctx, ("town",), character)
    receipt = await submit(ctx, start, "equip_inventory_item", slot=bag, expectedWornSlot=worn, **item_args(p))
    require(dungeon.matches({"transport": "direct", "slot": bag, "wornSlot": worn, "expectedItemId": p["item_id"]},
                            receipt.get("detail", {})), "Equip receipt reports a different destination")
    await event(ctx, "equipment.equipped", {"character": character, "slot": worn, "after": identity}, start["cursor"])
    after = await slot(ctx, character, "equipment", worn, ITEM_FIELDS)
    source_after = await slot(ctx, character, "inventory", bag, ITEM_FIELDS)
    require(matching_item(after, identity) and not matching_item(source_after, identity),
            "Equipped item and source slot did not reconcile")
    await sample(ctx, ("town",), character, before=False)
    return done(ctx, "equipment_equipped", item=identity, inventory_slot=bag, equipment_slot=worn)


async def unequip(ctx, p):
    character = p["character"]
    identity = equipment_identity(p)
    await sample(ctx, ("town",), character)
    prior = await slot(ctx, character, "equipment", "weapon", ITEM_FIELDS)
    require(matching_item(prior, identity), "The equipped weapon differs from the request", "PRECONDITION_FAILED")
    if prior.get("instanceId") is not None:
        identity["instanceId"] = prior["instanceId"]
    start = await sample(ctx, ("town",), character)
    receipt = await submit(ctx, start, "unequip_weapon", **item_args(p))
    detail = receipt.get("detail", {})
    require(dungeon.matches({"transport": "direct", "wornSlot": "weapon", "expectedItemId": p["item_id"]}, detail)
            and isinstance(detail.get("slot"), str), "Unequip receipt did not identify the destination")
    await event(ctx, "equipment.unequipped", {"character": character, "slot": "weapon", "before": identity},
                start["cursor"])
    after = await slot(ctx, character, "equipment", "weapon", ITEM_FIELDS)
    returned = await slot(ctx, character, "inventory", detail["slot"], ITEM_FIELDS)
    require(after.get("occupancy") == "empty" and matching_item(returned, identity),
            "Empty weapon slot and returned item did not reconcile")
    await sample(ctx, ("town",), character, before=False)
    return done(ctx, "weapon_unequipped", item=identity, inventory_slot=detail["slot"])


async def enter_dungeon(ctx, p):
    character = p["character"]
    selection = {"dungeonId": p["dungeon_id"], "difficultyIndex": p["difficulty_index"]}
    start = await sample(ctx, ("dungeon_select",), character)
    catalogue = await extension(ctx, dungeon.DUNGEON_CATALOGUE)
    if catalogue.get("selected") != selection:
        require(any(dungeon.matches(selection, row) for row in catalogue.get("candidates", ())),
                "Requested dungeon and difficulty are unavailable", "PRECONDITION_FAILED")
        start = await sample(ctx, ("dungeon_select",), character)
        receipt = await submit(ctx, start, "select_dungeon", **selection)
        require(dungeon.matches(selection, receipt.get("detail", {})), "Dungeon selection receipt differs")
        catalogue = await extension(ctx, dungeon.DUNGEON_CATALOGUE)
    require(catalogue.get("selected") == selection, "Dungeon selection did not read back")
    start = await sample(ctx, ("dungeon_select",), character)
    await submit(ctx, start, "enter_selected_dungeon", **selection)
    owner = {"character": character, "dungeonId": p["dungeon_id"]}
    entered = await event(ctx, "scene.dungeon_entered", owner, start["cursor"])
    run, room = entered["data"].get("runId"), entered["data"].get("mapIndex")
    require(type(run) is int and run > 0 and type(room) is int, "Entry run and first room are unknown")
    await event(ctx, "scene.room_ready", {**owner, "runId": run, "mapIndex": room}, entered["eventSeq"])
    await ctx.describe(allow_transition=True)
    after = await sample(ctx, ("dungeon",), character, RUN_FIELDS, before=False)
    require(dungeon.matches({dungeon.DUNGEON: p["dungeon_id"], dungeon.RUN: run, dungeon.MAP: room,
                             dungeon.READY: True}, after["values"]), "First room did not independently read back")
    return done(ctx, "dungeon_ready", run_id=run, dungeon_id=p["dungeon_id"], map_index=room)


async def leave_dungeon(ctx, p):
    character, run = p["character"], p["run_id"]
    start = await sample(ctx, ("dungeon",), character, RUN_FIELDS)
    state = start["values"]
    require(state.get(dungeon.RUN) == run and state.get(dungeon.READY) is True
            and type(state.get(dungeon.DUNGEON)) is int and type(state.get(dungeon.MAP)) is int,
            "The requested run is not the current loaded room", "PRECONDITION_FAILED")
    filters = {"character": character, "runId": run, "dungeonId": state[dungeon.DUNGEON],
               "mapIndex": state[dungeon.MAP]}
    cursor = start["cursor"]
    clear = state.get("/details/dungeon_clear_map_index")
    if p["mode"] == "abandon":
        require("/details/dungeon_clear_map_index" in state and clear is None,
                "An uncleared run is required", "PRECONDITION_FAILED")
        await submit(ctx, start, "abandon_dungeon", expectedRunId=run)
        exit_event = await event(ctx, ("scene.dungeon_abandon_confirmation_ready", "scene.dungeon_exited"),
                                 filters, cursor)
        if exit_event["kind"] == "scene.dungeon_abandon_confirmation_ready":
            require(exit_event["data"].get("popupType") == 1625, "Unexpected abandon confirmation")
            confirm = await sample(ctx, ("dungeon",), character, RUN_FIELDS)
            require(dungeon.matches({field: state[field] for field in RUN_FIELDS}, confirm["values"]),
                    "Run changed at abandon confirmation")
            await submit(ctx, confirm, "confirm_abandon_dungeon", expectedRunId=run)
            exit_event = await event(ctx, "scene.dungeon_exited", filters, confirm["cursor"])
        require(exit_event["data"].get("clearMapIndex") is None, "Abandon exited after the run was cleared")
        cursor = exit_event["eventSeq"]
    else:
        controls = await extension(ctx, dungeon.RESULT_CONTROLS, expectedRunId=run)
        require(clear == state[dungeon.MAP]
                and dungeon.matches({"runId": run, "mapIndex": clear, "controls": {"stage": 10}}, controls),
                "Settled dungeon must be ready to return", "PRECONDITION_FAILED")
        start = await sample(ctx, ("dungeon",), character, RUN_FIELDS)
        require(start["values"].get(dungeon.RUN) == run, "Run changed before return", "STALE_CONTEXT")
        await submit(ctx, start, "return_to_town", expectedRunId=run)
        cursor = start["cursor"]
    returned = await event(ctx, "scene.dungeon_returned", {**filters, "scene": "town"}, cursor)
    require(returned["data"].get("clearMapIndex") == clear, "Returned run has a different clear state")
    await ctx.describe(allow_transition=True)
    after = await sample(ctx, ("town",), character, (dungeon.RUN,), before=False)
    require(after["values"].get(dungeon.RUN) is None, "Dungeon run is still active after return")
    return done(ctx, "dungeon_returned", run_id=run, mode=p["mode"])


async def use_shortcut(ctx, p):
    character, key, item_id = p["character"], p["slot"], p["item_id"]
    fields = ("occupancy", "itemId", "count", "hasBinding", "category")
    await sample(ctx, ("town", "dungeon"), character)
    before = await slot(ctx, character, "inventory", key, fields)
    count = before.get("count")
    require(before.get("itemId") == item_id and before.get("category") == "item_shortcut"
            and before.get("hasBinding") is True and type(count) is int and count > 0,
            "Shortcut binding, item or count differs", "PRECONDITION_FAILED")
    fatigue = "/details/fatigue"
    start = await sample(ctx, ("town", "dungeon"), character, (fatigue,))
    baseline = start["values"].get(fatigue)
    expected_gain = p.get("fatigue_gain")
    if expected_gain is not None:
        require("state.fatigue_changed" in ctx.target_description.get("event_kinds", ()),
                "The target does not provide fatigue change evidence", "UNSUPPORTED_CAPABILITY")
        require(isinstance(baseline, dict) and type(baseline.get("remaining")) is int,
                "Fatigue baseline is unavailable", "PRECONDITION_FAILED")
    receipt = await submit(ctx, start, "use_item_shortcut", slot=key, expectedItemId=item_id)
    require(dungeon.matches({"keyPublished": True, "released": True, "releaseInterrupted": False, "slot": key},
                            receipt.get("detail", {})), "The expected shortcut was not pressed and released")
    scene = start["values"][SCENE]
    await event(ctx, "inventory.use_confirmed", {"character": character, "scene": scene}, start["cursor"])
    depleted = {"itemId": item_id, "count": count - 1} if count > 1 else {"occupancy": "empty"}
    await event(ctx, "inventory.slot_changed", {"character": character, "slot": key,
                "before": {"itemId": item_id, "count": count}, "after": depleted}, start["cursor"])
    after = await slot(ctx, character, "inventory", key, fields)
    require(dungeon.matches(depleted, after), "Shortcut count did not read back")
    if expected_gain is not None:
        await event(ctx, "state.fatigue_changed", {"character": character, "scene": scene,
                    "after": {"remaining": baseline["remaining"] + expected_gain}}, start["cursor"])
    final = await sample(ctx, (scene,), character, (fatigue,), before=False)
    if expected_gain is not None:
        require(dungeon.matches({"remaining": baseline["remaining"] + expected_gain},
                                final["values"].get(fatigue) or {}), "Fatigue increase did not read back")
    return done(ctx, "shortcut_used", slot=key, item_id=item_id, remaining_count=count - 1,
                fatigue_gain=expected_gain,
                path={"client_input": "input", "window_message": "input", "mock": "fixture"}.get(
                    receipt["detail"].get("transport")))


async def test_shortcut(ctx, p):
    try:
        result = await use_shortcut(ctx, p)
        require(result["execution_path"] == "input", "This test requires the native client input path")
    except ApiFault as fault:
        ref = ctx.save("shortcut_coverage", fault.as_error())
        verdict = "INCONCLUSIVE"
        check = town.assertion("consumable", "acknowledged_and_observed", None, [ref],
                               outcome="unknown", reason=fault.message)
    else:
        ref = ctx.save("shortcut_coverage", result["effects"][0])
        verdict = "PASS"
        check = town.assertion("consumable", "acknowledged_and_observed", "acknowledged_and_observed", [ref],
                               outcome="satisfied", reason="Native receipt, inventory and requested effect confirmed")
    return {"verdict": verdict, "assertions": [check], "evidence_refs": ctx.refs}


def register(registry):
    shortcut = behavior("inventory.use_shortcut", "使用指定物品快捷格并核对扣量与可选疲劳恢复", use_shortcut,
                        {**OWNER, "slot": {"enum": list("345678")}, "item_id": ID, "fatigue_gain": ID},
                        optional=("fatigue_gain",), actions=("use_item_shortcut",), queries=("panel.read",),
                        events=("inventory.use_confirmed", "inventory.slot_changed"),
                        paths=("input",), release=dungeon.confirm_release)
    entries = (
        behavior("character.ensure_ready", "使指定角色进入城镇并读回同一角色四面板", select_character,
                 {**OWNER, "expected_current_character": NAME}, optional=("expected_current_character",),
                 actions=("select_character", "return_to_character_selection"),
                 events=("scene.character_select_ready", "scene.character_entered"), queries=("panels.read",),
                 extensions=("character_roster",), transition=character_transition),
        behavior("equipment.equip", "穿戴指定背包装备并核对目标和来源槽位", equip,
                 {**ITEM, "inventory_slot": {"type": "string", "pattern": "^(0|[1-9][0-9]{0,3})$"},
                  "equipment_slot": NAME}, actions=("equip_inventory_item",),
                 events=("equipment.equipped",), queries=("panel.read",),
                 driver_capabilities=("act.equip_inventory_item.expected_worn_slot",)),
        behavior("equipment.unequip_weapon", "卸下指定武器并确认回到背包", unequip, ITEM,
                 actions=("unequip_weapon",), events=("equipment.unequipped",), queries=("panel.read",)),
        behavior("dungeon.enter", "选择指定普通副本和难度并核对首房就绪", enter_dungeon,
                 {**OWNER, "dungeon_id": ID, "difficulty_index": BYTE},
                 actions=("select_dungeon", "enter_selected_dungeon"),
                 extensions=(dungeon.DUNGEON_CATALOGUE,), events=("scene.dungeon_entered", "scene.room_ready"),
                 transition=dungeon.allow_transition),
        behavior("dungeon.leave", "主动离开指定副本轮次或在结算后返回城镇", leave_dungeon,
                 {**OWNER, "run_id": {"type": "integer", "minimum": 1, "maximum": 2**64 - 1},
                  "mode": {"enum": ["abandon", "settled"]}},
                 actions=("abandon_dungeon", "confirm_abandon_dungeon", "return_to_town"),
                 extensions=(dungeon.RESULT_CONTROLS,),
                 events=("scene.dungeon_abandon_confirmation_ready", "scene.dungeon_exited",
                         "scene.dungeon_returned"), transition=dungeon.allow_transition,
                 paths=("client_business_entry", "input"), release=dungeon.confirm_release),
        shortcut,
    )
    for entry in entries:
        registry.add("behavior", entry)
    registry.add("test", replace(shortcut, execute=test_shortcut, descriptor={
        **{key: shortcut.descriptor[key] for key in ("name", "version", "summary", "parameters_schema")},
        "validation_scope": {"scope_version": "validation-scope/1", "operation_role": "stimulus",
                             "entrypoint_ref": "driver.action.use_item_shortcut", "required_execution_path": "input",
                             "covered_steps": ["shortcut_binding", "use_acknowledgment", "stack_change", "readback"],
                             "bypassed_steps": ["item_purchase", "shortcut_assignment", "persistence"],
                             "required_evidence": ["native_use_confirmation", "inventory_delta", "independent_readback"]},
    }))
