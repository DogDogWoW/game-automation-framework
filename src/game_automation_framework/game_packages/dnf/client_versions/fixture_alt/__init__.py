"""Semantic mapping for the alternate named-pipe fixture."""

from game_automation_framework.contracts import ApiFault
from game_automation_framework.ports import ClientVersion
from ..roster import roster_read

LAYOUT = "fixture-alt/inventory/storage.xui"


def create(_config, info):
    if info.get("build") != "fixture-alt-v1":
        raise ApiFault("VERSION_MISMATCH", "The alternate fixture adapter requires fixture-alt-v1")
    roster = roster_read(info, "1.0", partial=True)
    return ClientVersion(
        reads={"character_roster": roster} if roster is not None else {},
        xui_scopes={"inventory": LAYOUT},
        properties={"inventory_presentation": {"window": "Storage", "pet_tab": "Companions"}},
        ui_sampling="native_read",
        ui_sampled_during_read=lambda *_: True,
    )
