"""Mock layout and world queries."""

from game_automation_framework.contracts import ApiFault
from game_automation_framework.ports import ClientVersion, DriverRead
from ..driver_contracts import select_contract

from .roster import roster_read

LAYOUT = "ui/inventory/iteminventorywindow_2021.xui"


def create(_config, info):
    if info.get("build") != "fixture-v1":
        raise ApiFault("VERSION_MISMATCH", "The original fixture adapter requires fixture-v1")
    roster = roster_read(info, "1.0", partial=True)
    world = {}
    for logical, key, args in (("dungeon_map", "dungeon.map", ("expectedRunId",)),
                               ("dungeon_room_enemies", "combat.room_enemies",
                                ("expectedRunId", "expectedMapIndex", "expectedVisitId"))):
        row = select_contract(info.get("contracts"), info, "query", key, version="1.0")
        if row:
            world[logical] = DriverRead(row, normalize=_world_value,
                                        allowed_args=frozenset(args))
    return ClientVersion(
        reads={
            **world,
            **({"character_roster": roster} if roster is not None else {}),
        },
        xui_scopes={"inventory": LAYOUT},
        properties={"inventory_presentation": {"window": "背包", "pet_tab": "宠物"},
                    "synchronous_move_receipts": True},
        ui_sampling="native_read",
        ui_sampled_during_read=lambda *_: True,
    )


def _world_value(reply):
    scope = reply.get("scope") if isinstance(reply, dict) else None
    if (not isinstance(scope, dict) or scope.get("scene") != "dungeon"
            or reply.get("complete") is not True or not isinstance(reply.get("value"), dict)):
        raise ApiFault("EVIDENCE_GAP", "Incomplete dungeon query")
    return reply["value"]
