"""Attach only the logical operations consumed by the DNF game package."""

from dataclasses import replace

from game_automation_framework.contracts import ApiFault
from game_automation_framework.contracts.xui_wire import GUARDED_CLICK_PREFIX, SNAPSHOT_CAPABILITY
from game_automation_framework.ports import DriverRead
from .driver_contracts import match_contract, select_contract
from .driver_events import event_bindings, event_modules


_ACTIONS = {
    "select_character": "character.select",
    "return_to_character_selection": "character.return_to_selection",
    "cast": "combat.cast_slot",
    "cast_skill": "combat.cast_skill",
    "key": "input.tap_key",
    "use_item_shortcut": "inventory.use_shortcut",
    "select_dungeon": "dungeon.select_by_id",
    "enter_selected_dungeon": "dungeon.enter_selected",
    "retry_dungeon": "settlement.retry",
    "return_to_dungeon_selection": "settlement.reselect",
    "return_to_town": "settlement.return_for_run",
    **{key: "input." + key for key in ("move", "press_key", "press_binding", "press_binding_chord", "tap_key")},
    **{key: "ui." + key for key in ("set_panel_open", "click", "set_checked", "set_text", "select_entry",
                                   "select_entry_text", "set_entry_selected", "set_value", "close_client")},
}


def _panel(reply):
    if not isinstance(reply, dict):
        raise ApiFault("EVIDENCE_GAP", "Missing inventory sample")
    value, scope = reply.get("value"), reply.get("scope")
    if (reply.get("complete") is not True or not isinstance(value, dict) or not isinstance(scope, dict)
            or not isinstance(scope.get("character"), str) or not scope["character"]
            or scope.get("scene") not in ("town", "dungeon") or type(value.get("open")) is not bool):
        raise ApiFault("EVIDENCE_GAP", "Incomplete inventory state or owner")
    ref = value.get("windowRef")
    if (value["open"] and not (isinstance(ref, str) and ref)) or (not value["open"] and ref is not None):
        raise ApiFault("EVIDENCE_GAP", "Contradictory inventory window reference")
    return {**value, "open": value["open"], "windowRef": ref, "scope": scope}


def _xui(reply):
    value = reply.get("value") if isinstance(reply, dict) else None
    if (not isinstance(value, dict) or type(reply.get("complete")) is not bool
            or value.get("complete") is not reply["complete"]):
        raise ApiFault("EVIDENCE_GAP", "Inconsistent XUI sample")
    return value


def bind_modules(version, info, events=()):
    fixture = info["driver"] in ("mock", "mock-alt")
    if "contracts" not in info:
        modules = ("ui", "character", "input", *version.contract_modules, *event_modules(events))
        if fixture:
            modules += ("fixture", "combat", "inventory", "dungeon", "settlement")
        return replace(version, contract_modules=tuple(dict.fromkeys(modules)))

    catalog = info["contracts"]
    reads = version.reads.copy()
    actions = version.contract_actions.copy()
    names = _ACTIONS.copy()
    if fixture:
        names.update(select_character="fixture.select_character", long_move="fixture.move",
                     return_to_characters="fixture.return_to_characters")
        for key in ("open_settings", "open_edit", "open_combo", "open_list", "open_modal", "navigation",
                    "clear_dungeon", "update_room_enemy", "set_vital", "manual_cast", "set_skill_slot",
                    "set_skill_binding", "set_skill_level", "set_skill_points", "equip", "equip_avatar",
                    "duplicate_weapon_template", "repair_weapon", "set_sort_lock", "set_stack_count",
                    "redistribute_stack", "relocate_bag_equipment", "consume_pet_food", "use_consumable",
                    "pickup_consumable"):
            names["mock." + key] = "fixture." + key
    for logical, key in names.items():
        entry = select_contract(catalog, info, "action", key, wait_for="accepted")
        if entry and logical not in actions:
            actions[logical] = entry

    panel = select_contract(catalog, info, "query", "ui.panel_state", {"panel": "inventory"}, "1.0")
    if panel:
        reads["inventory_state"] = DriverRead(panel, {"panel": "inventory"}, _panel)
    else:
        actions.pop("set_panel_open", None)
    xui = select_contract(catalog, info, "query", "ui.xui_snapshot", version="1.0")
    if xui and xui.get("options", {}).get("limits", {}).get("layout", {}).get("enum"):
        reads[SNAPSHOT_CAPABILITY] = DriverRead(xui, normalize=_xui,
                                                allowed_args=frozenset({"layout"}))

    def check(entry, args, scene=None):
        _, reason = match_contract(catalog, info, entry["type"], entry["id"], args, entry["contractVersion"],
                                   scene=scene, wait_for="accepted" if entry["type"] == "action" else None)
        if reason:
            raise ApiFault("UNSUPPORTED_CAPABILITY", "Contract does not cover this request",
                           {"contract": entry["id"], "reason": reason})

    async def prepare(action, snapshot, read):
        entry = actions[action["kind"]]
        args = {key: value for key, value in action.items() if key != "kind"}
        if entry["id"] == "ui.click" and str(args.get("node", "")).startswith(GUARDED_CLICK_PREFIX):
            args.update(node=args["node"][len(GUARDED_CLICK_PREFIX):], guardInventoryGeneration=True)
        if entry["id"] == "ui.set_panel_open" and action["kind"] == "set_panel_open":
            before = await read("inventory_state", {})
            scope = before["scope"]
            baseline = {"expectedOpen": before["open"], "character": scope["character"]}
            if entry["contractVersion"] == "1.1":
                baseline.update(scene=scope["scene"], sceneRef=scope.get("sceneRef"))
            if (scope["character"] != snapshot.get("character") or scope["scene"] != snapshot.get("scene")
                    or snapshot.get("modal") is not None or args.get("panel") != "inventory"
                    or any(name in args and (type(args[name]) is not type(value) or args[name] != value)
                           for name, value in baseline.items())):
                raise ApiFault("PRECONDITION_FAILED", "Inventory target changed before dispatch")
            args.update(baseline)
        if fixture and action["kind"] == "move" and args.get("durationMs", 0) > 2000:
            entry = actions.get("long_move", entry)
        check(entry, args, None if entry["id"] == "fixture.navigation" else snapshot.get("scene"))
        return {"kind": entry["binding"]["kind"], "contractVersion": entry["contractVersion"], "args": args}

    properties = version.properties.copy()
    if "set_panel_open" in actions:
        properties["panel_contract"] = actions["set_panel_open"]["contractVersion"]
    entry = actions.get("enter_selected_dungeon")
    if entry and "acceptUnverifiedCost" in entry["params"]["required"]:
        properties["dungeon_authorizations"] = ("enter_selected_dungeon",)
    event_kinds, bind_event = event_bindings(catalog, info)
    return replace(version, reads=reads, contract_actions=actions, check_query=check, prepare_action=prepare,
                   properties=properties, event_kinds=event_kinds, bind_event=bind_event)
