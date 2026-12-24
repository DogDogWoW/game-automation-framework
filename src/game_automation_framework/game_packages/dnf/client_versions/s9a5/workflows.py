"""Bounded S9A5 goals, built solely from registered client actions and independent reads."""
import asyncio

from game_automation_framework.runtime.registry import Registration
from game_automation_framework.runtime.service import goal_result

from ... import domain
from ...scenarios.business import ID, NAME, semantic_read, require, submit
from ...scenarios.dungeon import confirm_release
from ...scenarios.town import MAX_IDLE_SAMPLE_AGE_MS, xy
from . import inventory, quests, rooms
from .common import press, sample, transitions, wait_for


def stage(ctx, name, **checks):
    ctx.save("business_check", {"stage": name, "assertions": checks})


def passed(ctx, **checks):
    stage(ctx, "verified", **checks)
    return goal_result(ctx.registration, "satisfied", "readback", ctx.refs)


async def town(ctx, p):
    stage(ctx, "town")
    if ctx.target_description["scene"] == "character_select":
        await quests.select(ctx, {"name": p["character"]})
    state = await sample(ctx, "town")
    matched = await quests.town_actor(ctx, p["character"])
    readback = {"scene": state["values"]["/scene"], "matched": matched}
    require(domain.in_town(**readback), "Unconfirmed town identity")
    if ctx.registration.descriptor["name"] == "s9a5.ensure_town" and getattr(ctx, "verification_available", False):
        actor = await ctx.verify_state(character=p["character"], town_check=True)
        require(actor.get("actor_confirmed") is True and not actor.get("run"), "Town checkpoint mismatch")
    ctx.save("town_readback", readback)
    return passed(ctx, actor=True)


async def wearables(ctx, p):
    group = p["container"]
    stage(ctx, "swap")
    await inventory.wear(ctx, p, group=group)
    stage(ctx, "restore", swapped=True)
    reverse = dict(p, bag_item_id=p["worn_item_id"], worn_item_id=p["bag_item_id"])
    if p["worn_slot"].startswith("rune_"):
        reverse["bag_slot"] = 0
    await inventory.wear(ctx, reverse, group=group)
    return passed(ctx, restored=True)


async def dialogue(ctx, p):
    stage(ctx, "dialogue")
    await quests.cinematic(ctx, p)
    return passed(ctx, movie=p["movie_id"])


ORDINARY = (100003221, tuple(range(100007920, 100007929)),
            ("up", "right", "up", "right", "down", "right", "right", "right"))


async def walk(ctx, direction, duration):
    result = await submit(ctx, await sample(ctx, "town"), "move", direction=direction, durationMs=duration)
    detail = result["detail"]
    if detail.get("transport") == "direct" and detail.get("released") is True and detail.get("releaseInterrupted") is True:
        # Changing area can destroy the old town actor. Require the exact intended transition.
        await wait_for(ctx, lambda: ctx.describe(allow_transition=True), lambda d: d["scene"] == "dungeon_select",
                       "Town actor changed outside the entrance", 3)
    else:
        require(confirm_release(ctx.target_description, result), "Movement release not confirmed", "RESULT_UNKNOWN")


async def traverse(ctx, read, route, *, story=False, accept_unverified_cost=False):
    dungeon, maps, directions = route
    stage(ctx, "entry")
    await wait_for(ctx, lambda: ctx.describe(allow_transition=True), lambda d: d["scene"] == "dungeon_select",
                   "Selection scene missing", 10)
    await wait_for(ctx, lambda: semantic_read(ctx, "dungeon_catalogue"),
                   lambda m: any(c.get("dungeonId") == dungeon for c in m.get("candidates", [])),
                   "Selection catalogue missing", 12)
    await rooms.enter(ctx, dict(dungeon_id=dungeon, difficulty_index=0, first_map=maps[0],
                                accept_unverified_cost=accept_unverified_cost))
    run_id = None
    visited, destinations = [], []
    for i, index in enumerate(maps):
        stage(ctx, f"room_{index}")
        info = (await semantic_read(ctx, "room"))["room"]
        visit = dict(dungeon_id=dungeon, map_index=index, visit_id=info["visitId"])
        await rooms.room(ctx, visit)
        proof = await wait_for(ctx, read, lambda v: v.get("run", {}).get("loaded") and v["run"]["map"] == index,
                               "Server room not confirmed", 8)
        checkpoint = proof["run"]
        if run_id is None:
            run_id = checkpoint["id"]
        require(domain.same_run(run_id, checkpoint["id"], checkpoint["dungeon"], dungeon), "Dungeon instance changed",
                "STALE_CONTEXT")
        visited.append(checkpoint["map"])
        if story and i == len(directions):
            await boss(ctx, visit, proof)
        else:
            result = (await rooms.fight(ctx, visit))["effects"][0]
            killed = set(result.get("result", {}).get("killedUids", []))
            await wait_for(ctx, read, lambda v: v.get("run", {}).get("id") == run_id and v["run"]["map"] == index
                           and killed <= set(v["run"]["killed"]), "Kill checkpoint missing", 10)
        stage(ctx, "exit", rooms=i + 1, transitions=i)
        if i < len(directions):
            move = await rooms.move(ctx, dict(visit, direction=directions[i], next_map=maps[i + 1]))
            destinations.append(move["effects"][0]["room"]["mapIndex"])
    require(domain.route_complete(maps, visited, destinations), "Incomplete dungeon route")
    stage(ctx, "settlement")

    def settled(snapshot):
        run = snapshot.get("run")
        return (run and domain.same_run(run_id, run["id"], run["dungeon"], dungeon)
                and run["map"] == maps[-1] and run["settled"] is True
                and run["cleared"] is not None and 46 in snapshot["confirmed"])

    await wait_for(ctx, read, settled, "Server settlement or C46 missing", 25)
    stage(ctx, "reward", settled=True)
    return visit


async def dungeon(ctx, p):
    rooms.require_entry_cost(p.get("accept_unverified_cost"))
    stage(ctx, "fixture")
    actor = {k: p[k] for k in ("character", "character_id")}
    before = await ctx.verify_state(**actor)
    await town(ctx, p)
    await ctx.describe(allow_transition=True)

    async def read():
        return await ctx.verify_state(**actor, since=before["offset"])

    if ctx.target_description["scene"] == "town":
        stage(ctx, "gate")
        pos = (await read())["town"]
        require((pos["town"], pos["area"]) == (162, 1) and pos["x"] >= 1200, "Unknown entrance")
        await walk(ctx, "right", 700)
    last = await traverse(ctx, read, ORDINARY, accept_unverified_cost=p.get("accept_unverified_cost", False))
    # The first stage 10 frame can still belong to the card overlay. Refresh the visit before I84.
    await rooms.ready_result(ctx, last)
    await asyncio.sleep(3.5)
    await rooms.settle(ctx, last)
    await wait_for(ctx, read, lambda v: ordinary_result(v).settled_and_returned(), "Town checkpoint missing", 8)
    await town(ctx, p)
    return passed(ctx, returned=True)


def ordinary_result(snapshot):
    confirmed = snapshot.get("confirmed", ())
    return domain.DungeonResult(settled=46 in confirmed, returned=72 in confirmed and not snapshot.get("run"))


async def boss(ctx, visit, proof):
    async def movie(number):
        stage(ctx, f"movie_{number}")

        async def playing():
            state, _ = await ctx.scene_state(("/details/cinematic",))
            return (state["values"].get("/details/cinematic") or {}).get("id") == number

        await wait_for(ctx, playing, bool, "Expected cinematic missing", 18)
        await quests.cinematic(ctx, {"movie_id": number})
        stage(ctx, "story", **{f"movie_{number}": True})

    await movie(102)
    living = rooms.living((await rooms.room(ctx, visit))["enemies"])
    targets = set(proof["boss"]).intersection(living)
    require(len(targets) == 1, "Expected one living 59522")
    await rooms.fight(ctx, dict(visit, uid=targets.pop(), kill=True))
    await movie(103)


async def accept(ctx, read, quest_id):
    stage(ctx, "accept")
    if not await quests.dialogues(ctx, quest_id):
        await quests.open_book(ctx, {"quest_id": quest_id})
    rows = await quests.dialogues(ctx, quest_id)
    if (len(rows) == 1 and rows[0].get("mode") == 1 and rows[0].get("accept") is False
            and rows[0].get("complete") is False):
        await asyncio.sleep(1.2)
        if rows == await quests.dialogues(ctx, quest_id):
            await press(ctx, await sample(ctx, "town"), "key", key="ESC")
    if rows:
        await wait_for(ctx, lambda: quests.dialogues(ctx, quest_id), lambda v: len(v) == 1 and v[0]["accept"],
                       "Accept button unavailable", 8)
    # C31 is a client dispatch assertion. Check the isolated server separately before entering the story.
    start = (await read())["offset"]
    await quests.click(ctx, {"quest_id": quest_id, "button": "accept"}, dispatch_only=True)
    await wait_for(ctx, lambda: read(start), lambda v: 31 in v["sent"], "No client C31", 6)
    return start


async def accept_goal(ctx, p):
    before = await ctx.verify_state(**p)
    await town(ctx, p)
    if before["quest"][0]:
        return passed(ctx, already_satisfied=True)

    async def read(since=None):
        return await ctx.verify_state(**p, since=since)

    start = await accept(ctx, read, p["quest_id"])
    await wait_for(ctx, lambda: read(start),
                   lambda v: v["quest"] == [1, 0, 0] and 31 in v["confirmed"] and 31 in v["sent"],
                   "Quest acceptance not persisted", 9)
    return passed(ctx, accept_sent=True, accepted=True)


async def dismiss(ctx):
    for _ in range(5):
        if not (await semantic_read(ctx, "quest_book"))["open"] and not (await semantic_read(ctx, "quest_dialogue"))["dialogues"]:
            return
        await press(ctx, await sample(ctx, "town"), "key", key="ESC")
        await asyncio.sleep(.23)
    require(False, "Quest panel still open")


def gate_available(target):
    return (target.get("native_movement") is True and "state.position" in target.get("driver_capabilities", ())
            and target.get("sampling_freshness") is True)


async def walk_to_gate(ctx, read):
    # This adapter reports no moving flag. Require two consistent native positions after
    # each released input and keep the same actor until the final crossing.
    identity = None

    async def pose():
        nonlocal identity
        fields = ("/scene", "/modal", "/position", "/details/actor_ref",
                  "/details/control_epoch", "/details/input_release_unconfirmed")
        state, _ = await ctx.scene_state(fields)
        v = state["values"]
        actor = v.get("/details/actor_ref"), v.get("/details/control_epoch")
        require(state["context_ref"] == ctx.context_ref and v.get("/scene") == "town"
                and v.get("/modal") in (None, "unknown") and v.get("/details/input_release_unconfirmed") is False
                and actor[0] and actor[1] is not None and identity in (None, actor),
                "West Coast actor or input state changed", "STALE_CONTEXT")
        identity = actor
        point = xy(v.get("/position"))
        require(point is not None, "Town position missing")
        await asyncio.sleep(.08)
        check, _ = await ctx.observe(fields, max_age_ms=0, freshness_fields=("/position",))
        values = {key: field["value"] for key, field in check["fields"].items() if field["availability"] == "known"}
        require(ctx.sample_is_fresh(check, MAX_IDLE_SAMPLE_AGE_MS)
                and all(key in values and values[key] == v.get(key) for key in fields),
                "Town actor is moving or unavailable")
        return state, point

    speeds = [.15, .12]
    previous = None
    for count in range(13):
        here = (await read())["town"]
        require((here["town"], here["area"]) == (40, 7), "Unknown West Coast entrance")
        state, point = await pose()
        delta = (1010 - point[0], 214 - point[1])
        if previous:
            axis, prior, held = previous
            require(abs(delta[axis]) < abs(prior[axis]) and abs(delta[1-axis]) <= abs(prior[1-axis]) + 8,
                    "West Coast movement made no progress", "RESULT_UNKNOWN")
            speeds[axis] = max(.05, abs(prior[axis] - delta[axis]) / held)
        if max(map(abs, delta)) <= 8:
            stage(ctx, "gate_arrival", walking_steps=count, position=point)
            return
        require(count < 12, "West Coast waypoint not confirmed")
        # Align with the gate before moving horizontally towards the transition.
        axis = 1 if abs(delta[1]) > 8 else 0
        direction = (("left", "right"), ("up", "down"))[axis][delta[axis] > 0]
        duration = max(1, min(800, round(abs(delta[axis]) / speeds[axis])))
        receipt = await submit(ctx, state, "move", direction=direction, durationMs=duration)
        detail = receipt["detail"]
        held = detail.get("heldMs")
        require(confirm_release(ctx.target_description, receipt) and detail.get("transport") == "direct"
                and detail.get("dispatched") is True and detail.get("appliedFrames", 0) > 0
                and type(held) is int and held > 0, "Movement release not confirmed", "RESULT_UNKNOWN")
        previous = axis, delta, held


async def fast_gate(ctx, read):
    require(gate_available(ctx.target_description), "Missing West Coast movement capability")
    stage(ctx, "fast_gate")
    await dismiss(ctx)
    await walk_to_gate(ctx, read)

    # Let the native entrance trigger the transition. Never poll town coordinates after crossing.
    await walk(ctx, "right", 1200)


async def claim(ctx, visit, read, allow_followup):
    stage(ctx, "claim")
    await rooms.ready_result(ctx, visit)
    last = None
    dismissed = False

    async def offered():
        nonlocal last, dismissed
        rows = await quests.dialogues(ctx, 3169)
        require(len(rows) <= 1, "Ambiguous claim")
        if rows and rows[0].get("complete") is True:
            return True
        count = (await read())["dialogue_count"]
        if (rows and rows[0].get("accept") is False and rows[0].get("complete") is False
                and rows[0].get("mode") == 1 and count != last):
            await asyncio.sleep(1.2)
            if rows != await quests.dialogues(ctx, 3169):
                return False
            await press(ctx, await sample(ctx, "dungeon"), "key", key="ENTER")
            last = count
            await asyncio.sleep(1.3)
        elif rows and count == last and not dismissed and rows[0].get("accept") is False:
            await press(ctx, await sample(ctx, "dungeon"), "key", key="ESC")
            dismissed = True
        return False

    await wait_for(ctx, offered, bool, "3169 reward button missing", 28)
    await quests.click(ctx, dict(visit, quest_id=3169, button="complete"))
    await wait_for(ctx, read, lambda v: v["quest"] == [1, 1, 1] and 34 in v["confirmed"],
                   "C34 or persisted claim missing", 9)
    return await finish_story(ctx, visit, read, allow_followup)


async def mainline(ctx, p):
    stage(ctx, "fixture")
    p = dict(p)
    allow_followup = p.pop("accept_3170", False)
    accepted_cost = p.pop("accept_unverified_cost", False)
    before = await ctx.verify_state(**p)
    if before["quest"] == [1, 1, 1] and not before.get("run"):
        return passed(ctx, claimed=True, already_satisfied=True)

    async def read(since=None, controls=False):
        if since is None:
            since = before["offset"]
        return await ctx.verify_state(**p, since=since, controls=controls)

    run = before.get("run") or {}
    if (before["quest"] in ([1, 1, 0], [1, 1, 1]) and run.get("settled") and run.get("cleared")
            and (run["dungeon"], run["map"]) == (12, 57911) and ctx.target_description["scene"] == "dungeon"):
        current = (await semantic_read(ctx, "room"))["room"]
        visit = dict(dungeon_id=12, map_index=57911, visit_id=current["visitId"])
        await rooms.room(ctx, visit)
        if before["quest"][2]:
            return await finish_story(ctx, visit, read, allow_followup)
        return await claim(ctx, visit, read, allow_followup)
    require(before["quest"] in ([0, 0, 0], [1, 0, 0]) and not run, "Inspect existing story checkpoint",
            "PRECONDITION_FAILED")
    rooms.require_entry_cost(accepted_cost)
    if ctx.target_description["scene"] == "dungeon_select":
        require(before["quest"] == [1, 0, 0] and before["town"]["area"] == 7 and before["town"]["town"] == 40,
                "Unexpected quest or entrance")
    else:
        await town(ctx, p)
        if before["quest"] == [0, 0, 0]:
            start = await accept(ctx, read, p["quest_id"])
            stage(ctx, "accept_persistence", accept_sent=True)
            await wait_for(ctx, lambda: read(start), lambda v: v["quest"] == [1, 0, 0] and 31 in v["confirmed"],
                           "C31 sent, server acceptance missing", 9)
            stage(ctx, "accepted", accepted=True)
        await fast_gate(ctx, read)
    last = await traverse(ctx, read, rooms.ROUTES[3169], story=True, accept_unverified_cost=accepted_cost)
    return await claim(ctx, last, read, allow_followup)


async def finish_story(ctx, visit, read, allow_followup):
    stage(ctx, "post_claim", claimed=True, completed=True)
    seen = set()
    for _ in range(23):
        await rooms.ready_result(ctx, visit)
        proof = await read(controls=True)
        checkpoint = proof.get("run") or {}
        require(proof["quest"] == [1, 1, 1] and checkpoint.get("map") == 57911
                and checkpoint["dungeon"] == 12 and checkpoint["settled"] and checkpoint["cleared"]
                and proof["next_quest"] in ([0, 0, 0], [1, 0, 0]), "Story checkpoint changed")
        controls = proof["controls"]
        rows = (await semantic_read(ctx, "quest_dialogue"))["dialogues"]
        if controls["return_town"] or controls["next_task"] or controls["challenge_again"]:
            if controls["return_town"] and controls["next_task"] and not rows and proof["next_accepted"]:
                return passed(ctx, return_town=True, next_task=True, next_accepted=True)
            await asyncio.sleep(.32)
            continue
        if not rows:
            await asyncio.sleep(.32)
            continue
        require(len(rows) == 1 and rows[0].get("complete") is False, "Unexpected reward dialogue")
        row = rows[0]
        key = None
        if row.get("accept") is True and row.get("questId") == 3170:
            require(allow_followup, "3170 acceptance needs explicit authorization", "PRECONDITION_FAILED")
            require(not proof["next_accepted"], "3170 already accepted, do not repeat", "RESULT_UNKNOWN")
            stage(ctx, "followup_offer")
            start = proof["offset"]
            await quests.quest_decision(ctx, await sample(ctx, "dungeon"), "dialogue", 3170, "accept", row)
            await wait_for(ctx, lambda: read(start), lambda v: 31 in v["sent"] and v["next_accepted"]
                           and 31 in v["confirmed"], "Verify 3170 save before continuing", 9)
            await wait_for(ctx, lambda: quests.dialogues(ctx, 3170), lambda v: not any(r["accept"] for r in v),
                           "Follow-up button still visible")
            stage(ctx, "post_claim", next_accepted=True)
            continue
        elif row.get("accept") is False and controls["space"]:
            key = "ENTER"
            if (key, False, proof["dialogue_count"]) in seen:
                key = "ESC"
        identity = key, row.get("accept"), proof["dialogue_count"]
        if key and identity not in seen:
            state = await sample(ctx, "dungeon")
            require((await semantic_read(ctx, "quest_dialogue"))["dialogues"] == rows, "Dialogue changed")
            await press(ctx, state, "key", key=key)
            seen.add(identity)
        await asyncio.sleep(.42)
    require(False, "Story exit requires return to town and start next task controls")


async def check(ctx, _p, outcomes):
    # Fixed compositions need their complete execution trace, never an inferred model result.
    return goal_result(ctx.registration, "not_satisfied", "requires_workflow", ctx.refs)


def schema(fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def register(registry):
    behaviors = registry.entries["behavior"]

    def add(key, summary, fn, params, dependencies, *, actions=(), validate=None, extra=(), target=None):
        name = "s9a5." + key
        entries = [behaviors["s9a5." + n, "1.0"] for n in dependencies.split()]

        def union(attr, others=()):
            return tuple(dict.fromkeys([*others, *(v for e in entries for v in getattr(e, attr))]))

        allows = [e.allow_context_transition for e in entries if e.allow_context_transition]
        if extra:
            allows.append(transitions(*extra))
        contract = {"contract_id": name, "version": "1.0", "required_stages": ["client_observed"],
                    "postconditions": [{"id": "readback", "description": summary}]}
        registry.add("goal", Registration(
            {"name": name, "version": "1.0", "summary": summary, "parameters_schema": params,
             "completion_contract": contract, "completion_contract_ref": {"name": name, "version": "1.0"}},
            fn, check_goal=check, validate_parameters=validate, target_predicate=target,
            required_actions=union("required_actions", actions),
            required_observations=union("required_observations"), required_native_queries=union("required_native_queries"),
            required_semantic_reads=union("required_semantic_reads"),
            required_version_properties=union("required_version_properties"),
            required_driver_capabilities=union("required_driver_capabilities"), optional_knowledge=union("optional_knowledge"),
            confirm_release=confirm_release if any(e.confirm_release for e in entries) else None,
            allow_context_transition=lambda a, b: any(allow(a, b) for allow in allows)))

    add("ensure_town", "按名选角并复核城镇身份", town, schema({"character": NAME}), "enter_town")
    groups = ["pet", "jade", "talisman", "avatar"]
    variants = [schema({**behaviors["s9a5.wear_" + g, "1.0"].descriptor["parameters_schema"]["properties"],
                        "container": {"const": g}}) for g in groups]
    add("verify_wearables", "穿脱特殊装备，逐次核对并恢复原状态", wearables, {"oneOf": variants},
        " ".join("wear_" + g for g in groups), validate=lambda p: inventory.valid_source(p["container"], p)
        and (not p["worn_slot"].startswith("rune_") or p["bag_item_id"] is not None))
    add("progress_dialogue", "按剧情和按钮状态推进对话", dialogue, schema({"movie_id": ID}), "cinematic")
    route = "enter_town enter clear_room move_room settle"
    actor = {"character": NAME, "character_id": ID}
    add("accept_quest", "从任务书接取，核对客户端请求、回执与角色进度", accept_goal, schema({**actor, **quests.QUEST}),
        "enter_town select_quest quest_click", actions=("key",))
    crossing = (("town", "dungeon_select"),)
    ordinary = schema({**actor, "dungeon_id": {"const": ORDINARY[0]}, "difficulty_index": {"const": 0}})
    ordinary["properties"]["accept_unverified_cost"] = {"const": True}
    add("run_dungeon", "单人九房、八次直切、结算返城", dungeon, ordinary,
        route, actions=("move",), extra=crossing)
    story = schema({**actor, "quest_id": {"const": 3169}})
    story["properties"]["accept_3170"] = {"type": "boolean"}
    story["properties"]["accept_unverified_cost"] = {"const": True}
    add("progress_mainline", "人偶玄关 3169 领取后推进至结算控件，须显式指定才能接取 3170", mainline,
        story,
        route + " damage cinematic story_move select_quest quest_click claim_dialogue",
        actions=("move", "s9a5_kill_monsters"), target=gate_available, extra=crossing)
