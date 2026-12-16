"""DNF state fields and execution-context identity."""

TOWN_WALK_FIELD = "/details/actor_motion/town_walk_active"
_VISIT_FIELD = "/details/dungeon_room_visit_id"
_CONTEXT_PATHS = ("/details/town_id", "/details/town_area_id", "/details/dungeon_run_id",
                  "/details/map_index", _VISIT_FIELD)
_FIELDS = {"scene.town_id": "/details/town_id", "scene.town_area_id": "/details/town_area_id"}
_DUNGEON_FIELDS = {"/details/dungeon_id", "/details/dungeon_room_ready", "/details/dungeon_settlement"}
_TOWN_WALK = "state.actor_motion.town_walk"


def driver_state_profile(info, version):
    capabilities = set(info.get("capabilities", ()))
    town_walk = _TOWN_WALK in capabilities and _TOWN_WALK in info.get("session_capabilities", capabilities)
    fields = set(version.state_fields) | {"/details/dungeon_run_id", "/details/map_index"}
    if town_walk:
        fields.add(TOWN_WALK_FIELD)
    if "state.dungeon_settlement" in capabilities:
        fields.update(_DUNGEON_FIELDS)
    if "scene.room_enemies_changed" in info.get("eventKinds", ()):
        fields.add(_VISIT_FIELD)

    def describe(snapshot):
        return {"town_walk": town_walk,
                "dungeon_position_after_stop": "actor.dungeon_position_after_stop" in capabilities,
                "diagonal_movement": ("act.move.diagonal" in capabilities
                                      or (snapshot.get("scene") == "town" and "act.move.native" in capabilities))}

    inventory = version.xui_scopes.get("inventory")
    return {"field_aliases": _FIELDS, "state_fields": frozenset(fields), "context_paths": _CONTEXT_PATHS,
            "sampled_fields": version.sampled_fields | {TOWN_WALK_FIELD}, "describe": describe,
            "xui_capture_domains": {inventory: "inventory_navigation"} if inventory else {},
            "xui_private_fields": {"inventory": {"_projection_data": version.properties.get(
                "inventory_presentation")}} if inventory else {}}
