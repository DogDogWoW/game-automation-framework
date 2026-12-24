"""Select the current instance's contracts for the events its modules declare."""

from game_automation_framework.contracts import ApiFault
from .driver_contracts import match_contract, select_contract


_CONTRACT_EVENTS = frozenset({
    "ui.popup_reported", "ui.panel_opened", "ui.panel_closed", "ui.panel_tab_changed",
    "scene.changed", "scene.channel_connected", "scene.character_select_ready", "scene.character_entered",
    "town.position_sampled",
})


def event_modules(kinds):
    modules = {"scene.channel_connected": "channel", "town.position_sampled": "town"}
    return tuple(dict.fromkeys(modules[kind] for kind in kinds if kind in modules))


def event_bindings(catalog, info):
    ids = tuple(dict.fromkeys(row["id"] for row in catalog["contracts"]
                              if isinstance(row, dict) and row.get("type") == "event"
                              and isinstance(row.get("id"), str) and row["id"] in _CONTRACT_EVENTS))
    declared = set(ids)
    kinds = [kind for kind in info.get("eventKinds", ()) if kind not in declared]
    kinds.extend(kind for kind in ids if select_contract(catalog, info, "event", kind))

    def bind(kind, data):
        if kind not in declared:
            return None
        entry, reason = match_contract(catalog, info, "event", kind, {} if data is None else data)
        if reason:
            raise ApiFault("UNSUPPORTED_CAPABILITY", "Event contract does not cover this filter",
                           {"event_kind": kind, "reason": reason})
        return entry

    return tuple(kinds), bind
