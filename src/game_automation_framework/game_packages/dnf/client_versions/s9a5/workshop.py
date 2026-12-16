"""Offline verification of S9A5 workshop snapshots. Does not dispatch any client actions."""

import argparse
import json
from pathlib import Path


def check(read):
    def verify(ok, stage):
        if not ok:
            raise ValueError(f"Unconfirmed S9A5 workshop stage: {stage}")

    def indexed(snapshot):
        rows = {r["id"]: r for r in snapshot["items"]}
        verify(len(rows) == len(snapshot["items"]), "duplicate asset")
        return rows

    snapshots = [read(step + "-after") for step in ("growth", "upgrade", "fusion", "separation")]
    before = read("growth-before")
    old, grown, upgraded, fused, split = map(indexed, [before, *snapshots])
    verify([s["revision"] for s in snapshots] == list(range(before["revision"] + 1, before["revision"] + 5)),
           "revision sequence")
    verify(read("fusion-before") == snapshots[1], "upgrade to fusion continuity")

    def xp(row):
        return row.get("metadata", {}).get("growth_exp", 0)

    candidates = [key for key in old.keys() & grown.keys() if xp(grown[key]) > xp(old[key])]
    verify(len(candidates) == 1, "growth instance")
    key = candidates[0]
    fragments = sum(row["quantity"] for row in old.values() if row["template"] == 10354296)
    fragments -= sum(row["quantity"] for row in grown.values() if row["template"] == 10354296)
    verify(fragments == 150 and before["gold"] - snapshots[0]["gold"] == 750 and
           old[key]["template"] == grown[key]["template"] == 100051198, "growth cost or template")
    amount = xp(grown[key])
    verify(amount - xp(old[key]) == 85500 and snapshots[0]["gold"] - snapshots[1]["gold"] == 200000,
           "growth experience or upgrade cost")
    stone = fused[key]["metadata"]["fusion"]
    verify(stone["template"] == 100051173 and upgraded.get(stone["id"]) == stone and stone["id"] not in fused
           and split.get(stone["id"]) == stone and split[key] == upgraded[key], "fusion asset return")
    slot = None
    for name, rows in (("upgrade", upgraded), ("fusion", fused), ("separation", split)):
        client = read(name + "-client")
        slot = client["clientSlot"] if slot is None else slot
        verify(rows[key]["template"] == client["template"] == 100051204 and client["clientSlot"] == slot
               and rows[key]["metadata"]["fixed_growth"] == grown[key]["metadata"]["fixed_growth"]
               and xp(rows[key]) == client["xp"] == amount, name)
        verify(bool(client["flags"] & 4) == (name == "fusion")
               and client["fusionTemplate"] == (stone["template"] if name == "fusion" else 0), name + " flags")
    return {"scope": "offline_sample", "growth_exp": amount, "fragments": fragments, "fusion_returned": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    folder = parser.parse_args().directory
    print(json.dumps(check(lambda key: json.loads((folder / f"native-{key}.json").read_text(encoding="utf-8-sig")))))
