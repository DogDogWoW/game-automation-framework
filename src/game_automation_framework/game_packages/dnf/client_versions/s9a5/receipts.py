"""Independent client and service evidence for automatic S9A5 corrections."""


def receipt_policy(goal, rule):
    if goal in ("s9a5.ensure_town", "s9a5.ensure_main"):
        return ("verification_read",)
    if ("verification_read" in rule.evidence
            and goal in ("s9a5.run_dungeon", "s9a5.progress_mainline", "s9a5.accept_quest")):
        return ("town_readback",)
    return ()


def independent(goal, rule, records):
    policy = receipt_policy(goal, rule)
    if not policy or not records.get("verification_read") or not all(records.get(k) for k in policy):
        return False
    if goal == "s9a5.ensure_town":
        last = records["verification_read"][-1]
        return (last.get("actor_confirmed") is True and not last.get("run")
                and bool(records.get("town_readback")) and rule.verify(records))
    if goal == "s9a5.ensure_main":
        from .learning import independent_pair
        try:
            return independent_pair(records)
        except (KeyError, TypeError, IndexError, ValueError):
            return False
    town = records["town_readback"][-1]
    return (town.get("scene") == "town" and town.get("matched") is True
            and any(check.get("stage") == "verified" and check.get("assertions", {}).get("actor") is True
                    for check in records["business_check"]))
