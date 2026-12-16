"""DNF scenes and negotiated version adapters."""

from .client_versions import create_version, register_version_scenarios

GAME_ID = "dnf"
CONDITIONAL_INPUTS = frozenset({
    "confirm_abandon_dungeon", "retry_dungeon", "return_to_dungeon_selection", "return_to_town",
})


def register(registry, drivers):
    from ...xui import plugin
    from .scenarios import business, channel, dungeon, move_to, town, travel, ui, xui_profiles

    plugin.register(registry, xui_profiles.PROFILES, defaults={
        "inventory_navigation": xui_profiles.INVENTORY_PROFILE, "native_controls": xui_profiles.LIST_PROFILE,
    })
    for scenario in (town, move_to, dungeon, ui, business, travel, channel):
        scenario.register(registry)
    register_version_scenarios(registry, drivers)
