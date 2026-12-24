"""Normalize the two roster observations used by the DNF version adapters."""

from game_automation_framework.contracts import ApiFault
from game_automation_framework.ports import DriverRead

from ..driver_contracts import select_contract


def _roster_value(reply, version, partial):
    scope = reply.get("scope") if isinstance(reply, dict) else None
    if not isinstance(scope, dict) or scope.get("scene") != "character_select":
        raise ApiFault("EVIDENCE_GAP", "Roster sample is outside the character selection scene")
    complete = reply.get("complete")
    value = reply.get("value")
    if type(complete) is not bool or (not complete and not partial) or not isinstance(value, dict):
        raise ApiFault("EVIDENCE_GAP", "Roster sample is incomplete")

    if version == "1.1":
        if scope.get("occupiedSlotsOnly") is not True:
            raise ApiFault("EVIDENCE_GAP", "Roster sample has no occupied-slot scope")
        rows = value.get("characters")
        keys, ceiling = ("slot",), 65535
    else:
        if type(value.get("page")) is not int or value["page"] != 0:
            raise ApiFault("EVIDENCE_GAP", "Roster sample is outside the supported page")
        rows = value.get("entries")
        keys, ceiling = ("index", "key"), 2147483647

    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"]
        or any(type(row.get(key)) is not int or not 0 <= row[key] <= ceiling for key in keys)
        or ("page" in row and (type(row["page"]) is not int or row["page"] != value.get("page")))
        for row in rows
    ):
        raise ApiFault("EVIDENCE_GAP", "Roster sample has invalid entries")
    if any(len({row[key] for row in rows}) != len(rows) for key in keys):
        raise ApiFault("EVIDENCE_GAP", "Roster sample has repeated positions or selection keys")
    # A fixture only knows the previous selection. Keep that limitation visible.
    return {**reply, "characters": rows} if partial else value


def roster_read(info, version, *, partial=False):
    entry = select_contract(info.get("contracts"), info, "query", "character.roster", args={},
                            version=version, scene="character_select")
    if entry is None:
        return None
    pages = entry.get("options", {}).get("pages")
    if version == "1.0" and pages is not None and not (
        isinstance(pages, list) and any(type(page) is int and page == 0 for page in pages)
    ):
        return None
    return DriverRead(entry, normalize=lambda reply: _roster_value(reply, version, partial))
