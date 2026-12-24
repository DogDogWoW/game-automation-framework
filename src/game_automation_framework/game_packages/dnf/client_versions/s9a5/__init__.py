"""Client adapter for S9A5 x64."""

from game_automation_framework.contracts import ApiFault
from game_automation_framework.ports import ClientVersion, DriverRead

from ...driver_contracts import select_contract
from ..roster import roster_read

CLIENT_BUILD = "50.7.14.0-x64"

WINDOW_FIELDS = frozenset(
    f"/details/client_window/{field}"
    for field in ("ready", "visible", "foreground", "onScreen", "foregroundProcess", "visibleOnScreenCount")
)


def _binding(sample):
    if not isinstance(sample, dict):
        raise ApiFault("EVIDENCE_GAP", "Missing action binding sample")
    value, scope = sample.get("value"), sample.get("scope")
    if (sample.get("complete") is not True or not isinstance(value, dict) or not isinstance(scope, dict)
            or not scope.get("bindingId") or scope["bindingId"] != value.get("bindingId")
            or "binding" not in value):
        raise ApiFault("EVIDENCE_GAP", "Unconfirmed action binding")
    return value


def _skill_bar(sample):
    value = sample.get("value") if isinstance(sample, dict) else None
    if not isinstance(value, dict):
        raise ApiFault("EVIDENCE_GAP", "Unknown active skill bar")
    slots = value.get("slots")
    if (type(sample.get("complete")) is not bool or type(value.get("page")) is not int
            or not isinstance(slots, list) or len(slots) != 14
            or any(item is not None and type(item) is not int for item in slots)):
        raise ApiFault("EVIDENCE_GAP", "Unknown active skill bar")
    # Missing skill levels do not invalidate the fourteen observed shortcut IDs.
    return {"page": value["page"], "slots": [{"slot": i, "skill_id": item} for i, item in enumerate(slots)]}


def create(_config, info):
    if info.get("build") != CLIENT_BUILD:
        raise ApiFault("VERSION_MISMATCH", f"The S9A5 adapter requires {CLIENT_BUILD}")
    capabilities = set(info.get("capabilities", ()))
    fields = WINDOW_FIELDS if "state.client_window.ready" in capabilities else frozenset()
    native_scene = {"/scene", "/details/character_roster_ready"} if "state.native_scene" in capabilities else set()
    reads = {}
    roster = roster_read(info, "1.1")
    if roster is not None:
        reads["character_roster"] = roster
    for name, key, args, normalize in (("action_binding", "input.action_binding", ("bindingId",), _binding),
                                       ("skill_bar", "skill.shortcuts", (), _skill_bar)):
        row = select_contract(info.get("contracts"), info, "query", key, version="1.0")
        if row:
            reads[name] = DriverRead(row, allowed_args=frozenset(args),
                                     normalize=normalize)
    from .inventory import inventory_contract_reads
    from .quests import quest_contracts
    from .rooms import room_contracts

    reads.update(inventory_contract_reads(info))
    room_reads, room_actions = room_contracts(info)
    reads.update(room_reads)
    quest_reads, quest_actions = quest_contracts(info)
    reads.update(quest_reads)
    wear = select_contract(info.get("contracts"), info, "action", "equipment.change_worn_item",
                           version="1.1", scene="town", wait_for="accepted")
    properties = {"s9a5": True, "direct_room": "s9a5_move_room" in room_actions}
    actions = {**room_actions, **quest_actions}
    if wear is not None:
        options = wear.get("options", {})
        properties["s9a5_wear_options"] = {key: options.get(key) for key in ("partsByContainer", "runeAutoReturn")}
        actions["wear_inventory_item"] = wear
    roster_fields = {"/details/character_roster_ready"} if "character_roster" in reads else set()
    log_fields = {
        f"/details/{name}"
        for name in ("dungeon_entry", "cinematic", "logged_popups", "last_skill", "last_monster_death")
        if f"state.{name}" in capabilities
    }
    world_fields = {"/position", "/position/x", "/position/y"} if "state.position" in capabilities else set()
    room_fields = {"/details/map_index"} if "state.map_index" in capabilities else set()
    combat_fields = {"/details/combat_action_state"} if "state.combat_action_state" in capabilities else set()
    return ClientVersion(
        reads=reads,
        properties=properties,
        contract_modules=("warehouse", "inventory", "equipment", "dungeon", "settlement", "quest", "npc",
                          "skill", "loot"),
        contract_actions=actions,
        state_fields=fields | native_scene | roster_fields | log_fields | world_fields | room_fields | combat_fields,
        sampled_fields=fields | native_scene | world_fields,
    )


def register(registry):
    from . import inventory, quests, rooms, workflows, learning

    for module in (inventory, quests, rooms, workflows):
        module.register(registry)
    learning.register(registry)
