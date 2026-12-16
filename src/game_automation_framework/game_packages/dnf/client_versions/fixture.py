"""Compatibility mapping for the original driver-mock fixture."""

from game_automation_framework.contracts import ApiFault
from game_automation_framework.ports import ClientVersion, DriverRead

LAYOUT = "ui/inventory/iteminventorywindow_2021.xui"


def _inventory_state(roots):
    if isinstance(roots, list):
        if not roots:
            return {"open": False, "windowRef": None}
        if len(roots) == 1 and isinstance(roots[0], dict):
            ref = roots[0].get("id")
            if isinstance(ref, str) and ref:
                return {"open": True, "windowRef": ref}
    return {"open": None, "windowRef": None}


def _legacy_move(detail):
    if isinstance(detail.get("from"), dict) and isinstance(detail.get("to"), dict):
        return "fixture"
    return None


def create(_config, info):
    if info.get("build") != "fixture-v1":
        raise ApiFault("VERSION_MISMATCH", "The original fixture adapter requires fixture-v1")
    return ClientVersion(
        reads={
            "inventory_state": DriverRead("ui.find", params={
                "role": "window", "name": "背包", "visible": True,
            }, normalize=_inventory_state),
            "dungeon_map": DriverRead("extension", "mock.dungeon_map"),
            "dungeon_room_enemies": DriverRead("extension", "mock.dungeon_room_enemies"),
        },
        xui_scopes={"inventory": LAYOUT},
        properties={"inventory_presentation": {"window": "背包", "pet_tab": "宠物"},
                    "synchronous_move_receipts": True},
        ui_sampling="native_read",
        ui_sampled_during_read=lambda *_: True,
        legacy_move_transport=_legacy_move,
    )
