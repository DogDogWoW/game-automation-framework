"""Single-player room operations. Visit and native job identities never cross instances."""

from time import monotonic

from ...scenarios.business import ID, done, extension, require, submit
from ...scenarios.dungeon import confirm_release
from .common import command, press, register_behavior, sample, transitions, wait_for

VISIT = {"dungeon_id": ID, "map_index": ID, "visit_id": {"type": "integer", "minimum": 1}}
DIRECTION = {"enum": ["up", "down", "left", "right"]}

# Only observed hops. A repeated dungeon ID does not identify a story route.
ROUTES = {
    3146: (5, (76131, 76132, 76134, 76135, 76136), ("down", "right", "right", "right")),
    3147: (6, (76141, 76143, 76144, 76145, 76146), ("right", "right", "right", "right")),
    3148: (9, (76151, 76152, 76153, 76155, 76156), ("up", "right", "down", "right")),
    3149: (7, (76161, 76162, 76163, 76165, 76166), ("up", "right", "right", "down")),
    3150: (8, (76171, 76172, 76173, 76174, 76176), ("down", "right", "down", "right")),
    3151: (1000, (76181, 76182, 76183, 76185, 76186), ("up", "right", "down", "right")),
    3154: (1000, (76191, 76192, 76193, 76194, 76196), ("down", "right", "up", "right")),
    3168: (11, (57888, 57889, 57890, 57891, 57893, 57894), ("right", "up", "left", "left", "left")),
    3169: (12, (57903, 57910, 57906, 57907, 57909, 57911), ("left", "left", "up", "right", "right")),
}


async def room(ctx, p):
    data = await extension(ctx, "room")
    identity = data.get("room") or {}
    require((identity.get("dungeonId"), identity.get("mapIndex"), identity.get("visitId"))
            == (p["dungeon_id"], p["map_index"], p["visit_id"]), "Room visit changed", "STALE_CONTEXT")
    require(data.get("player", {}).get("singlePlayer") is True and isinstance(data.get("enemies"), list),
            "Single-player room not confirmed", "PRECONDITION_FAILED")
    return data


def living(rows):
    require(all(r.get("status") in ("alive", "dead") and type(r.get("uid")) is int for r in rows)
            and len({r["uid"] for r in rows}) == len(rows), "Unknown or duplicate enemy")
    return {r["uid"]: r.get("hp") for r in rows if r["status"] == "alive"}


async def current(ctx, _p):
    await sample(ctx, "dungeon")
    data = await extension(ctx, "room")
    identity = data.get("room") or {}
    require(all(type(identity.get(k)) is int and identity[k] > 0 for k in ("dungeonId", "mapIndex", "visitId")),
            "Room identity unavailable")
    return done(ctx, "room", dispatched=False, snapshot=data)


async def enter(ctx, p):
    request = {"dungeonId": p["dungeon_id"], "difficultyIndex": p["difficulty_index"]}
    state = await sample(ctx, "dungeon_select")
    menu = await extension(ctx, "dungeon_catalogue")
    require(request in menu.get("candidates", []), "Dungeon or difficulty absent", "PRECONDITION_FAILED")
    if menu.get("selected") != request:
        await submit(ctx, state, "select_dungeon", **request)
        await wait_for(ctx, lambda: extension(ctx, "dungeon_catalogue"),
                       lambda m: m.get("selected") == request, "Dungeon not selected")
    await submit(ctx, await sample(ctx, "dungeon_select"), "enter_selected_dungeon", **request)
    await wait_for(ctx, lambda: ctx.describe(allow_transition=True), lambda d: d["scene"] == "dungeon",
                   "Dungeon scene not observed", 25)
    data = await extension(ctx, "room")
    identity = data.get("room") or {}
    require(identity.get("dungeonId") == p["dungeon_id"] and identity.get("mapIndex") == p["first_map"]
            and identity.get("visitId") and data.get("player", {}).get("singlePlayer") is True,
            "First room did not match the requested dungeon")
    return done(ctx, "enter_dungeon", path="client_business_entry", room=identity)


async def job(ctx, state, name, origin, **args):
    timeout = min(18000, int((ctx.deadline - monotonic() - 1) * 1000))
    require(timeout > 0, "Insufficient time for a room operation", "DEADLINE_EXCEEDED")
    started = await command(ctx, state, name, visitId=origin["visitId"], timeoutMs=timeout, **args)
    operation = {"clear_room": "clear", "damage_monsters": "damage", "move_room": "move"}[name]
    number = started.get("operationId")
    require(type(number) is int and number > 0 and started.get("from") == origin
            and started.get("operation") == operation, "Unbound room operation", "RESULT_UNKNOWN")

    async def lookup():
        receipt = await extension(ctx, "room_operation", operationId=number)
        require(receipt.get("operationId") == number and receipt.get("from") == origin
                and receipt.get("operation") == operation, "Different room operation", "RESULT_UNKNOWN")
        return receipt

    final = await wait_for(ctx, lookup, lambda r: r.get("status") != "running",
                           "Room operation unresolved", timeout / 1000 + 1)
    require(final.get("status") == "observed" and isinstance(final.get("result"), dict),
            "Room job unconfirmed. Check settlement before any new action", "RESULT_UNKNOWN")
    return final["result"]


async def fight(ctx, p):
    state = await sample(ctx, "dungeon")
    before = await room(ctx, p)
    require(before["player"].get("alive") is True, "Player is not alive", "PRECONDITION_FAILED")
    scripted = p.get("scripted", False)
    group = "scriptedEnemies" if scripted else "enemies"
    require(isinstance(before.get(group), list), "Enemy list unavailable")
    alive = living(before[group])
    uid = p.get("uid")
    targets = set(alive) if uid is None else {uid}
    require(targets <= alive.keys(), "Selected enemy is absent", "PRECONDITION_FAILED")
    if not targets:
        return done(ctx, "room_empty", dispatched=False, room=before["room"])
    args = {}
    if uid is not None:
        args["monsterUids"] = [uid]
        if "damage" in p:
            args["damage"] = p["damage"]
            if scripted:
                require(type(alive[uid]) is int and p["damage"] < alive[uid], "Story target requires nonlethal damage",
                        "PRECONDITION_FAILED")
                args["includeScripted"] = True
        else:
            args["kill"] = True
    result = await job(ctx, state, "damage_monsters" if uid is not None else "clear_room", before["room"], **args)
    after = await room(ctx, p)
    require(isinstance(after.get(group), list), "Missing enemy readback")
    remaining = living(after[group])
    if "damage" in p:
        hits = [h for h in result.get("hits", []) if h.get("uid") == uid]
        require(len(hits) == 1 and type(hits[0].get("hpAfter")) is int and type(hits[0].get("hpBefore")) is int
                and hits[0]["hpAfter"] < hits[0]["hpBefore"] and (not scripted or hits[0]["hpAfter"] > 0)
                and ((uid in remaining and type(remaining[uid]) is int and remaining[uid] <= hits[0]["hpAfter"])
                     or (uid not in remaining and (scripted or uid in result.get("killedUids", [])))),
                "Requested HP change unconfirmed")
    else:
        require(set(result.get("killedUids", [])) == targets and not targets.intersection(remaining)
                and (uid is not None or not remaining and result.get("aliveCount") == 0),
                "Death receipts and room readback disagree")
    return done(ctx, "room_combat", path="client_business_entry", room=after["room"], result=result)


async def move(ctx, p):
    state = await sample(ctx, "dungeon")
    before = await room(ctx, p)
    exits = [gate for gate in before.get("exits", []) if gate.get("direction") == p["direction"]]
    require(before["player"].get("alive") is True and not living(before["enemies"])
            and len(exits) == 1 and isinstance(exits[0].get("to"), list),
            "No unique exit from a cleared room", "PRECONDITION_FAILED")
    result = await job(ctx, state, "move_room", before["room"], direction=p["direction"], direct=True)
    dest = result.get("to") or {}
    require(result.get("transport") == "native_room_request" and result.get("direction") == p["direction"]
            and dest.get("cell") == exits[0]["to"]
            and dest.get("mapIndex") == p["next_map"] and dest.get("dungeonId") == p["dungeon_id"]
            and type(dest.get("visitId")) is int and dest["visitId"] > p["visit_id"], "Unexpected destination")
    await ctx.describe(allow_transition=True)
    after = await room(ctx, {**p, "map_index": p["next_map"], "visit_id": dest["visitId"]})
    require(after["room"] == dest, "New visit disagrees with native movement")
    return done(ctx, "move_room", path="client_business_entry", room=dest)


async def story_move(ctx, p):
    dungeon, maps, directions = ROUTES[p["quest_id"]]
    require(p["dungeon_id"] == dungeon and p["map_index"] in maps[:-1],
            "No verified story exit for this visit", "PRECONDITION_FAILED")
    i = maps.index(p["map_index"])
    return await move(ctx, dict(p, direction=directions[i], next_map=maps[i + 1]))


async def revive(ctx, p):
    state = await sample(ctx, "dungeon")
    data = await room(ctx, p)
    require(data["player"].get("alive") is False and (data.get("revivalWindow") or {}).get("displayedSeconds") in (7, 8),
            "Expected the verified revival prompt", "PRECONDITION_FAILED")
    await press(ctx, state, "key", key="X")
    await wait_for(ctx, lambda: room(ctx, p), lambda d: d["player"].get("alive") is True, "Revival not observed")
    return done(ctx, "revive", path="input", room=data["room"])


async def auto_return(ctx, p):
    await sample(ctx, "dungeon")
    data = await room(ctx, p)
    require(data["player"].get("alive") is False and type(
        (data.get("revivalWindow") or {}).get("displayedSeconds")) is int, "Death countdown missing")
    await wait_for(ctx, lambda: ctx.describe(allow_transition=True), lambda d: d["scene"] == "town",
                   "No town transition during death countdown", 16)
    return done(ctx, "observed_town_after_death", dispatched=False, room=data["room"])


async def ready_result(ctx, p):
    dismissed = False

    async def ready():
        nonlocal dismissed
        state = await sample(ctx, "dungeon")
        panel = await extension(ctx, "dungeon_result", visitId=p["visit_id"])
        identity = panel.get("room") or {}
        require(identity.get("mapIndex") == p["map_index"] and identity.get("dungeonId") == p["dungeon_id"]
                and identity.get("visitId") == p["visit_id"], "Settlement belongs to another visit", "STALE_CONTEXT")
        require(type(panel.get("stage")) is int, "Unknown settlement stage")
        if panel["stage"] == 4 and not dismissed:
            await press(ctx, state, "key", key="ESC")
            dismissed = True
        return state if panel["stage"] >= 10 else None

    return await wait_for(ctx, ready, bool, "Result panel is not ready for town return", 30)


async def settle(ctx, p):
    state = await ready_result(ctx, p)
    await press(ctx, state, "press_binding", bindingId="I84", durationMs=130)
    await wait_for(ctx, lambda: ctx.describe(allow_transition=True), lambda r: r["scene"] == "town",
                   "Town return not observed", 15)
    return done(ctx, "settlement_return", path="input", scene="town")


def register(registry):
    register_behavior(registry, "room", "读取单人房间、敌人、出口和复活窗口", current, {}, "rooms", extensions=("room",))
    register_behavior(registry, "enter", "按选图候选进入指定难度并核对首房", enter,
                      {"dungeon_id": ID, "difficulty_index": {"type": "integer", "minimum": 0, "maximum": 5},
                       "first_map": ID}, "rooms", actions=("select_dungeon", "enter_selected_dungeon"),
                      extensions=("dungeon_catalogue", "room"),
                      transition=transitions(("dungeon_select", "dungeon_loading"), ("dungeon_select", "dungeon"),
                                             ("dungeon_loading", "dungeon")))
    job_reads = ("room", "room_operation")
    register_behavior(registry, "clear_room", "清理隔离单人测试房间并核对原有存活名单", fight, VISIT, "rooms",
                      actions=("s9a5_clear_room",), extensions=job_reads)
    register_behavior(registry, "damage", "对单个当前 UID 扣血或击杀，剧情对象只允许非致死扣血", fight,
                      {**VISIT, "uid": ID, "damage": ID, "kill": {"const": True}, "scripted": {"type": "boolean"}},
                      "rooms", actions=("s9a5_damage_monsters",), extensions=job_reads,
                      optional=("damage", "kill", "scripted"),
                      validate=lambda p: ("damage" in p) != ("kill" in p) and not (p.get("scripted") and p.get("kill")))
    register_behavior(registry, "move_room", "核对清房和出口后直切至指定地图", move,
                      {**VISIT, "direction": DIRECTION, "next_map": ID}, "rooms", actions=("s9a5_move_room",),
                      direct=True, extensions=job_reads, transition=transitions(("dungeon", "dungeon")))
    register_behavior(registry, "story_move", "按已验收主线路线核对并推进一房", story_move,
                      {**VISIT, "quest_id": {"enum": list(ROUTES)}}, "story", actions=("s9a5_move_room",),
                      direct=True, extensions=job_reads, transition=transitions(("dungeon", "dungeon")))
    register_behavior(registry, "revive", "在已核对的倒计时内复活并读回同房存活", revive, VISIT, "recovery",
                      actions=("key",), extensions=("room",), paths=("input",), release=confirm_release)
    to_town = transitions(("dungeon", "town"), ("dungeon", "dungeon_loading"), ("dungeon_loading", "town"))
    register_behavior(registry, "death_return", "观察死亡倒计时后回城，全程不输入", auto_return, VISIT, "recovery",
                      extensions=("room",), transition=to_town)
    register_behavior(registry, "settle", "核对结算阶段后返回城镇", settle, VISIT, "recovery",
                      actions=("key", "press_binding"), extensions=("dungeon_result",), paths=("input",),
                      release=confirm_release, transition=to_town)
