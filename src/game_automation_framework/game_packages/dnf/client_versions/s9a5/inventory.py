"""Town inventory. Only a measured pair of endpoints may authorize a swap."""

from dataclasses import replace
from functools import partial

from game_automation_framework.ports import DriverRead
from game_automation_framework.runtime.service import goal_result
from ... import domain
from ...driver_contracts import select_contract
from ...scenarios.business import ID, NAME, done, semantic_read, require, submit
from .common import register_behavior, sample, wait_for

PARTS = {
    "main": "weapon title top shoulder pants shoes waist amulet wrist ring support magic_stone secondary_weapon earring",
    "avatar": "hat hair face top pants shoes chest waist skin aurora weapon aura_skin",
    "pet": "pet pet_artifact_red pet_artifact_blue pet_artifact_green",
    "talisman": "talisman_1 talisman_2 talisman_3 rune_1 rune_2 rune_3 rune_4 rune_5 rune_6 rune_7 rune_8 rune_9",
    "jade": "jade red_1 red_2 red_3 blue_1 blue_2 blue_3 green_1 green_2",
}
ITEM = {"anyOf": [{"type": "integer", "minimum": 3, "maximum": 2**32 - 2}, {"type": "null"}]}
MAIN = dict(queries=("panels.read",), driver_capabilities=("panels.read.sameFrame",))
SPECIAL = dict(required_reads=("wearable_inventory",))


def contract_inventory_value(reply, *, scope_keys, complete=True):
    require(isinstance(reply, dict), "Missing inventory observation")
    value, scope = reply.get("value"), reply.get("scope")
    require(isinstance(value, dict) and isinstance(scope, dict) and type(reply.get("complete")) is bool
            and (reply["complete"] or not complete), "Incomplete inventory observation")
    require(all(key in scope and key in value and type(scope[key]) is type(value[key]) and scope[key] == value[key]
                for key in scope_keys),
            "Inventory observation has an inconsistent scope", "STALE_CONTEXT")
    return value


def inventory_contract_reads(info):
    catalog = info.get("contracts")
    reads = {}
    for name, key, version, args, scope, complete in (
        ("warehouse", "warehouse.list", "1.0", (), ("characterId",), False),
        ("warehouse_slots", "warehouse.slots", "1.0", ("ownerRef", "warehouseRef"),
         ("ownerRef", "warehouseRef"), True),
        ("wearable_inventory", "inventory.wearable_slots", "1.1", ("container",),
         ("characterId", "container"), True),
    ):
        entry = select_contract(catalog, info, "query", key, version=version, scene="town")
        if entry is not None:
            reads[name] = DriverRead(entry, allowed_args=frozenset(args),
                                     normalize=partial(contract_inventory_value, scope_keys=scope, complete=complete))
    if not {"warehouse", "warehouse_slots"} <= reads.keys():
        reads.pop("warehouse", None)
        reads.pop("warehouse_slots", None)
    return reads


def one(rows, key, value):
    matches = [row for row in rows if row.get(key) == value]
    require(len(matches) == 1, f"Missing or duplicate {key} {value}")
    return matches[0]


def item(row, container=None):
    value = row.get("itemId")
    occupancy = row.get("occupancy")
    if "occupied" in row:
        require(row["occupied"] is (value is not None), "Inconsistent socket occupancy")
        occupancy = "occupied" if row["occupied"] else "empty"
    slot = domain.Slot(container or row.get("container", "wearable"), row.get("slot", row.get("part", row.get("category"))),
                       occupancy, value, row.get("instanceId"), row.get("count"))
    require("itemId" in row and slot.readable, "Unknown item or slot occupancy")
    return slot.template


def slots(panel, name, character):
    require(panel.get("panel") == name and domain.owns_panel(panel.get("status"), panel.get("character"), character)
            and isinstance(panel.get("slots"), list),
            "Panel is not loaded for this character")
    return panel["slots"]


async def main_panels(ctx, character, bag, parts):
    reply, _ = await ctx.native_query("panels.read", {"sameFrame": True, "panels": [
        {"panel": "inventory", "slots": bag, "fields": ["occupancy", "itemId", "count", "category"]},
        {"panel": "equipment", "slots": parts, "fields": ["occupancy", "itemId", "equipped"]},
    ]})
    require(reply.get("sameFrame") is True, "Expected a same-frame inventory and equipment read")
    result = {}
    for name, keys in (("inventory", bag), ("equipment", parts)):
        panel = one(reply.get("panels", []), "panel", name)
        require(panel.get("ok") is True, "Panel read failed")
        rows = slots(panel["snapshot"], name, character)
        for key in keys:
            item(one(rows, "slot", key), name)
        result[name] = rows
    return result


async def read_main(ctx, p):
    await sample(ctx, "town")
    panels = await main_panels(ctx, p["character"], list(map(str, p["bag_slots"])), p["worn_slots"])
    return done(ctx, "inventory", dispatched=False, **panels)


async def warehouse_contents(ctx, view, character_id):
    models = view.get("warehouses")
    require(isinstance(models, list) and all(isinstance(model, dict) for model in models),
            "Warehouse model list is unknown")
    stores = {"characterId": character_id}
    for owner in ("personal", "account"):
        model = one(models, "owner", owner)
        refs = {key: model.get(key) for key in ("ownerRef", "warehouseRef")}
        capacity = model.get("capacity")
        require(model.get("container") == owner + "_vault" and type(capacity) is int and capacity >= 0
                and all(isinstance(ref, str) and ref for ref in refs.values()), "Invalid warehouse identity")
        value = await semantic_read(ctx, "warehouse_slots", **refs)
        require(value.get("characterId") == character_id and all(value.get(key) == ref for key, ref in refs.items())
                and value.get("owner") == owner and value.get("container") == model["container"]
                and type(value.get("capacity")) is int and value["capacity"] == capacity,
                "Warehouse changed during readback", "STALE_CONTEXT")
        rows = value.get("slots")
        require(isinstance(rows, list) and len(rows) == capacity and all(isinstance(row, dict)
                and type(row.get("slot")) is int and row.get("occupancy") in {"occupied", "empty"}
                and (row["occupancy"] == "occupied" or row.get("itemId") is None and row.get("count") is None)
                for row in rows) and {row["slot"] for row in rows} == set(range(capacity)),
                "Incomplete warehouse slot coverage")
        store = {"capacity": capacity, "items": [row for row in rows if row["occupancy"] == "occupied"]}
        if owner == "account":
            store["gold"] = value.get("warehouseGold")
        stores[owner] = store
    return stores


async def warehouse(ctx, p):
    await sample(ctx, "town")
    view = await semantic_read(ctx, "warehouse")
    require(type(view.get("characterId")) is int and view["characterId"] == p["character_id"],
            "Wrong warehouse owner", "STALE_CONTEXT")
    view = await warehouse_contents(ctx, view, p["character_id"])
    for name in ("personal", "account"):
        store = view.get(name) or {}
        size, rows = store.get("capacity"), store.get("items")
        require(type(size) is int and size >= 0 and isinstance(rows, list)
                and all(type(row.get("slot")) is int and 0 <= row["slot"] < size
                        and type(row.get("itemId")) is int and row["itemId"] > 0
                        and type(row.get("count")) is int and row["count"] > 0 for row in rows)
                and len({row["slot"] for row in rows}) == len(rows), "Incomplete vault snapshot")
    gold = view["account"].get("gold")
    require(type(gold) is int and gold >= 0, "Account vault gold is unknown")
    return done(ctx, "warehouse", dispatched=False, **view)


async def special(ctx, group, owner):
    view = await semantic_read(ctx, "wearable_inventory", container=group)
    require(view.get("characterId") == owner and view.get("container") == group,
            "Unexpected wearable inventory owner or category", "STALE_CONTEXT")
    data = view.get("inventory") or {}
    keys = ("talismans", "runes", "sockets", "worn") if group == "talisman" else ("slots", "worn")
    require(all(isinstance(data.get(k), list) for k in keys), "Incomplete wearable inventory")
    return data


async def read_special(ctx, p):
    await sample(ctx, "town")
    data = await special(ctx, p["container"], p["character_id"])
    return done(ctx, "wearable_inventory", dispatched=False, container=p["container"], inventory=data)


async def pair(ctx, p, group):
    bag, part = p["bag_slot"], p["worn_slot"]
    if group == "main":
        parts = [part, "weapon"] if part == "secondary_weapon" else [part]
        view = await main_panels(ctx, p["character"], [str(bag)], parts)
        source = one(view["inventory"], "slot", str(bag))
        target = one(view["equipment"], "slot", part)
        if part == "secondary_weapon":
            return item(source), item(target), item(one(view["equipment"], "slot", "weapon"))
    elif group == "avatar":
        keys = [f"bag:{bag}", f"worn:{part}"]
        panel, _ = await ctx.native_query("panel.read", {"panel": "avatar", "slots": keys,
                                                         "fields": ["itemId", "occupancy"]})
        source, target = (one(slots(panel, "avatar", p["character"]), "slot", k) for k in keys)
    else:
        view = await special(ctx, group, p["character_id"])
        if group == "talisman":
            # Talisman bags are sparse. Removing a rune returns it to an engine-selected stack.
            rune = part.startswith("rune_")
            rows = view["runes" if rune else "talismans"]
            require(all(type(r.get("slot")) is int and type(r.get("itemId")) is int and r["itemId"] > 0
                        for r in rows) and len({r["slot"] for r in rows}) == len(rows), "Invalid sparse inventory")
            source_id = next((r["itemId"] for r in rows if r["slot"] == bag), None)
            worn_id = item(one(view["sockets" if rune else "worn"], "part", part))
            if not rune:
                return source_id, worn_id, None
            require(all(type(r.get("count")) is int and r["count"] > 0 for r in rows), "Unknown rune quantity")
            count = sum(r["count"] for r in rows if r["itemId"] == (p["bag_item_id"] or p["worn_item_id"]))
            return source_id, worn_id, count
        source = one(view["slots"], "slot", bag)
        target = one(view["worn"], "category" if group == "pet" else "part", part)
    return item(source), item(target), None


def valid_source(group, p):
    bag, part = p["bag_slot"], p["worn_slot"]
    left, right = p["bag_item_id"], p["worn_item_id"]
    if left == right:
        return False
    if part.startswith("rune_"):
        return (bag == 0 and left is None) or (80 <= bag < 320 and right is None)
    if group == "pet":
        return (bag < 160) == (part == "pet")
    if group == "jade":
        return (bag < 100) == (part == "jade")
    return group != "talisman" or bag < 80


async def wear(ctx, p, *, group):
    state = await sample(ctx, "town")
    options = ctx.target_description.get("version_properties", {}).get("s9a5_wear_options")
    if options is not None:
        parts = options.get("partsByContainer")
        allowed = parts.get(group) if isinstance(parts, dict) else None
        rune_return = p["worn_slot"].startswith("rune_") and p["bag_item_id"] is None
        require(isinstance(allowed, list) and p["worn_slot"] in allowed
                and (not rune_return or options.get("runeAutoReturn") is True),
                "The current Driver does not support this wearable part or return mode", "UNSUPPORTED_CAPABILITY")
    before = await pair(ctx, p, group)
    require(before[:2] == (p["bag_item_id"], p["worn_item_id"]), "Stale inventory pair", "PRECONDITION_FAILED")
    async def stored():
        return await ctx.verify_state(character=p["character"], character_id=p["character_id"],
                                      pair_slots=(p["bag_slot"], PARTS["main"].split().index(p["worn_slot"])))

    persisted = None
    if group == "main" and getattr(ctx, "verification_available", False):
        persisted = (await stored())["pair"]
        require([x[2] if x else None for x in persisted] == list(before[:2]),
                "Server inventory differs before swap", "STALE_CONTEXT")
    await submit(ctx, state, "wear_inventory_item", characterId=p["character_id"], container=group,
                 bagSlot=p["bag_slot"], wornSlot=p["worn_slot"], bagItemId=before[0], wornItemId=before[1])

    def changed(after):
        if p["worn_slot"].startswith("rune_"):
            return after[1] == before[0] and after[2] == before[2] + (1 if before[0] is None else -1)
        if p["worn_slot"] == "secondary_weapon":
            require(before[2] == after[2], "Main weapon changed during offhand swap")
        return domain.swapped(before, after)

    after = await wait_for(ctx, lambda: pair(ctx, p, group), changed, "Wear action not confirmed by both endpoints")
    await sample(ctx, "town")
    if persisted is not None:
        await wait_for(ctx, stored, lambda r: r["pair"] == persisted[::-1],
                       "Changed client pair missing from server storage", 5)
    if hasattr(ctx, "save"):
        ctx.save("pair_readback", dict(group=group, before=before, after=after,
                                       rune=p["worn_slot"].startswith("rune_")))
    return done(ctx, "wear_inventory_item", path="client_business_entry", container=group, before=before, after=after)


async def check_main(ctx, p, _outcomes):
    await sample(ctx, "town")
    current = await pair(ctx, p, "main")
    ready = domain.swapped((p["bag_item_id"], p["worn_item_id"]), current)
    require(ready or current[:2] == (p["bag_item_id"], p["worn_item_id"]), "Inventory changed", "STALE_CONTEXT")
    return goal_result(ctx.registration, "satisfied" if ready else "not_satisfied",
                       "pair_confirmed" if ready else "swap_required", ctx.refs)


async def ensure_main(ctx, p):
    outcome = await check_main(ctx, p, [])
    if outcome["completion"] != "satisfied":
        await wear(ctx, p, group="main")
        outcome = await check_main(ctx, p, [])
    return outcome


def register(registry):
    register_behavior(registry, "inventory", "同帧读取指定背包格和装备栏", read_main, {
        "character": NAME,
        "bag_slots": {"type": "array", "minItems": 1, "maxItems": 32, "uniqueItems": True,
                      "items": {"type": "integer", "minimum": 3, "maximum": 374, "not": {"enum": [361, 362]}}},
        "worn_slots": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"enum": PARTS["main"].split()}},
    }, "inventory", **MAIN)
    register_behavior(registry, "warehouse", "读取个人金库、账号金库与金币", warehouse,
                      {"character_id": ID}, "inventory", required_reads=("warehouse", "warehouse_slots"))
    register_behavior(registry, "wearables", "读取宠物、护石符文或玉石背包", read_special,
                      {"character_id": ID, "container": {"enum": ["pet", "talisman", "jade"]}}, "wear", **SPECIAL)
    for group, limits in {"main": (9, 64), "avatar": (0, 119), "pet": (0, 215),
                          "talisman": (0, 319), "jade": (0, 199)}.items():
        fields = {"character_id": ID, "worn_slot": {"enum": PARTS[group].split()},
                  "bag_slot": {"type": "integer", "minimum": limits[0], "maximum": limits[1]},
                  "bag_item_id": ITEM, "worn_item_id": ITEM}
        if group in ("main", "avatar"):
            fields["character"] = NAME
        options = {"main": MAIN, "avatar": {"queries": ("panel.read",)}}.get(group, SPECIAL)
        name = "s9a5.wear_" + group
        entry = register_behavior(registry, "wear_" + group, f"穿脱并核对 {group} 背包与目标栏位",
                                  partial(wear, group=group), fields, "wear",
                                  actions=("wear_inventory_item",), validate=partial(valid_source, group),
                                  model=group == "main", **options)
        if group == "main":
            goal = "s9a5.ensure_main"
            contract = {**entry.descriptor["completion_contract"], "contract_id": goal}
            registry.add("goal", replace(entry, execute=ensure_main, check_goal=check_main, model_fields=("/scene",),
                model_fallback_after=2,
                allowed_behaviors=((name, "1.0"),), allow_parameters=lambda original, step: original == step,
                model_preconditions=("只能在城镇按目标中给定的完整参数执行一次穿脱。",),
                descriptor={"name": goal, "version": "1.0", "summary": "使指定普通装备的背包与穿戴状态互换并读回",
                            "parameters_schema": entry.descriptor["parameters_schema"], "completion_contract": contract,
                            "completion_contract_ref": {"name": goal, "version": "1.0"}}))
