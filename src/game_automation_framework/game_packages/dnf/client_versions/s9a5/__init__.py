"""Client adapter for S9A5 x64."""

from game_automation_framework.contracts import ApiFault
from game_automation_framework.ports import ClientVersion, DriverRead


CLIENT_BUILD = "50.7.14.0-x64"

WINDOW_FIELDS = frozenset(
    f"/details/client_window/{field}"
    for field in ("ready", "visible", "foreground", "onScreen", "foregroundProcess", "visibleOnScreenCount")
)


def create(_config, info):
    if info.get("build") != CLIENT_BUILD:
        raise ApiFault("VERSION_MISMATCH", f"The S9A5 adapter requires {CLIENT_BUILD}")
    capabilities = set(info.get("capabilities", ()))
    fields = WINDOW_FIELDS if "state.client_window.ready" in capabilities else frozenset()
    native_scene = {"/scene", "/details/character_roster_ready"} if "state.native_scene" in capabilities else set()
    extensions = {entry["name"]: entry for entry in info.get("extensions", ()) if entry.get("name")}
    reads = {name: DriverRead("extension", native_name=f"s9a5.{name}")
             for name in ("character_roster", "action_binding", "skill_bar", "warehouse", "wearable_inventory",
                          "dungeon_catalogue", "room", "dungeon_ground_items", "dungeon_result",
                          "town_npcs", "npc_menu", "quest_dialogue")
             if f"s9a5.{name}" in extensions}
    for name, args in (("quest_book", ()), ("room_operation", ("operationId",))):
        if f"s9a5.{name}" in extensions:
            reads[name] = DriverRead("extension", f"s9a5.{name}", allowed_args=frozenset(args))
    if "s9a5.character_create" in extensions:
        reads["creation_panel"] = DriverRead("extension", "s9a5.character_create", {"step": "inspect"},
                                             allowed_args=frozenset())
    commands = {f"s9a5_{name}": f"s9a5.{name}" for name in (
        "quest_book", "click_quest_book", "click_quest_dialogue", "clear_room", "damage_monsters",
        "move_room", "open_npc_menu", "select_npc_menu_action", "character_create", "town_travel",
    ) if f"s9a5.{name}" in extensions}
    move = extensions.get("s9a5.move_room", {}).get("params", {}).get("properties", {})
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
        reads=reads, extension_actions=commands,
        properties={"s9a5": True, "direct_room": "direct" in move},
        state_fields=fields | native_scene | roster_fields | log_fields | world_fields | room_fields | combat_fields,
        sampled_fields=fields | native_scene | world_fields,
    )


def register(registry):
    from . import inventory, quests, rooms, workflows, learning

    for module in (inventory, quests, rooms, workflows):
        module.register(registry)
    learning.register(registry)
