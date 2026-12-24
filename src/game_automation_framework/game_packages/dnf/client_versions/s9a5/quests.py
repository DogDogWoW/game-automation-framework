"""Character and quest UI. A consumed button alone cannot prove a server reward."""

from functools import partial

from game_automation_framework.ports import DriverRead
from ... import domain
from ...driver_contracts import select_contract
from ...scenarios.business import ID, NAME, done, semantic_read, require, submit
from ...scenarios.dungeon import confirm_release
from .common import press, register_behavior, sample, transitions, wait_for
from .rooms import ROUTES, VISIT, settlement

QUEST = {"quest_id": {"type": "integer", "minimum": 1, "maximum": 65535}}
ARCHER = {"name": {"type": "string", "pattern": "^[A-Za-z0-9]{4,12}$"}}


def native_ref(row, key):
    value = row.get(key)
    require(isinstance(value, str) and bool(value), "Native window or object reference is unknown")
    return value


def quest_sample(reply, *, kind):
    require(isinstance(reply, dict), "Missing quest observation")
    value, scope = reply.get("value"), reply.get("scope")
    require(isinstance(value, dict) and isinstance(scope, dict) and type(reply.get("complete")) is bool,
            "Missing quest observation scope")
    if kind == "quest_dialogue":
        rows = value.get("dialogues")
        require(scope.get("coverage") == "visible_controls" and isinstance(rows, list)
                and value.get("open") is bool(rows) and all(isinstance(row, dict)
                    and type(row.get("canAccept")) is bool and type(row.get("canComplete")) is bool for row in rows),
                "Unknown visible dialogue controls")
        return {**value, "dialogues": [{**row, "accept": row["canAccept"], "complete": row["canComplete"]} for row in rows]}
    if kind == "creation_panel":
        require(scope.get("scene") == "character_select", "Creation sample is outside character selection")
        return value
    require(reply["complete"] is True, "Incomplete quest or town observation")
    if kind == "npc_menu":
        require(type(scope.get("npcId")) is int and scope["npcId"] == value.get("npcId"), "NPC menu owner mismatch")
    else:
        require(scope.get("scene") == "town", "Quest sample is outside town")
    if kind == "quest_book" and value.get("open") is True:
        native_ref(value, "windowRef")
        require(type(value.get("page")) is int and 0 <= value["page"] <= 5
                and isinstance(value.get("questIds"), list) and isinstance(value.get("visibleTabs"), list)
                and type(value.get("canAccept")) is bool and type(value.get("canComplete")) is bool,
                "Unknown active quest book page")
        return {**value, "activeTab": value["page"], "visibleQuestIds": value["questIds"],
                "accept": value["canAccept"], "complete": value["canComplete"]}
    return value


def quest_contracts(info):
    catalog = info.get("contracts")
    reads = {}
    for name, key, version, args in (
        ("creation_panel", "character.creation", "1.1", ()), ("quest_book", "quest.book", "1.0", ()),
        ("quest_dialogue", "quest.dialogue", "1.0", ()), ("town_npcs", "npc.town", "1.0", ()),
        ("npc_menu", "npc.menu", "1.0", ("npcId",)),
    ):
        entry = select_contract(catalog, info, "query", key, version=version)
        if entry is not None:
            reads[name] = DriverRead(entry, allowed_args=frozenset(args),
                                     normalize=partial(quest_sample, kind=name))
    actions = {}
    # Each old logical action is visible only when all operations it can invoke are bound.
    groups = (
        (("s9a5_character_create", "character.prepare_name", "1.0"),
         ("s9a5_open_confirmation", "character.open_confirmation", "1.0"),
         ("s9a5_submit_creation", "character.submit_creation", "1.1")),
        (("s9a5_quest_book", "quest.open_book", "1.1"), ("s9a5_quest_page", "quest.select_page", "1.0"),
         ("s9a5_quest_select", "quest.select", "1.0")),
        (("s9a5_open_npc_menu", "npc.open_menu", "1.1"), ("s9a5_select_npc_menu_action", "npc.select_menu_option", "1.0")),
        (("s9a5_click_quest_book", "quest.accept_from_book", "1.0"),
         ("s9a5_complete_quest_book", "quest.complete_from_book", "1.0")),
        (("s9a5_click_quest_dialogue", "quest.accept_from_dialogue", "1.0"),
         ("s9a5_complete_quest_dialogue", "quest.complete_from_dialogue", "1.0")),
        (("key", "input.tap_key", "1.0"),),
    )
    for group in groups:
        bindings = {name: select_contract(catalog, info, "action", key, version=version, wait_for="accepted")
                    for name, key, version in group}
        if all(bindings.values()):
            actions.update(bindings)
    return reads, actions


async def creation_action(ctx, state, step, name, panel):
    kind = {"prepare": "s9a5_character_create", "open_confirmation": "s9a5_open_confirmation",
            "submit": "s9a5_submit_creation"}[step]
    args = {"grow": 0} if step == "submit" else {}
    result = await submit(ctx, state, kind, windowRef=native_ref(panel, "windowRef"), name=name, job=16, **args)
    return result["detail"]


async def roster(ctx, _p):
    await sample(ctx, "character_select")
    view = await semantic_read(ctx, "character_roster")
    require(isinstance(view.get("characters"), list), "Missing native roster")
    return done(ctx, "roster", dispatched=False, characters=view["characters"])


async def create(ctx, p):
    state = await sample(ctx, "character_select")
    name = p["name"]
    names = (await semantic_read(ctx, "character_roster")).get("characters")
    require(isinstance(names, list) and all(row.get("name") != name for row in names),
            "Roster unavailable or name already listed", "PRECONDITION_FAILED")
    panel = await semantic_read(ctx, "creation_panel")
    require(panel.get("pending") is False and panel.get("confirmationOpen") is False,
            "A previous creation is pending", "PRECONDITION_FAILED")
    if p["step"] == "prepare":
        result = await creation_action(ctx, state, "prepare", name, panel)
        require(result.get("status") == "name_check_dispatched", "Name check was not dispatched")
        await wait_for(ctx, lambda: semantic_read(ctx, "creation_panel"),
                       lambda v: v.get("namePanelOpen") is True and v.get("job") == 16,
                       "Archer name editor unavailable")
        return done(ctx, "name_check_dispatched", path="client_business_entry")
    # No blind ENTER. The driver rechecks the editor, name notice, confirmation and exact name.
    require(panel.get("namePanelOpen") is True and panel.get("createButtonReady") is True and panel.get("job") == 16,
            "Finish the name check first", "PRECONDITION_FAILED")
    await creation_action(ctx, state, "open_confirmation", name, panel)
    confirmation = await wait_for(ctx, lambda: semantic_read(ctx, "creation_panel"),
                                  lambda v: v.get("confirmationOpen") is True and v.get("job") == 16
                                  and v.get("pending") is False, "Archer confirmation not observed")
    sent = await creation_action(ctx, await sample(ctx, "character_select"), "submit", name, confirmation)
    require(sent.get("status") == "create_dispatched", "Creation dispatch unknown", "RESULT_UNKNOWN")
    await wait_for(ctx, lambda: semantic_read(ctx, "character_roster"),
                   lambda v: sum(row.get("name") == name for row in v.get("characters", [])) == 1,
                   "Created character not observed in roster", 15)
    return done(ctx, "roster_added", path="client_business_entry", name=name)


async def town_actor(ctx, name):
    async def read():
        panel, _ = await ctx.native_query("panel.read", {"panel": "inventory", "slots": ["9"], "fields": ["occupancy"]})
        require(panel.get("character") in (None, name), "Town actor changed", "STALE_CONTEXT")
        return domain.owns_panel(panel.get("status"), panel.get("character"), name)

    return await wait_for(ctx, read, bool, "Town actor is unconfirmed", 10)


async def select(ctx, p):
    state = await sample(ctx, "character_select")
    names = (await semantic_read(ctx, "character_roster")).get("characters", [])
    require(sum(row.get("name") == p["name"] for row in names) == 1,
            "Expected one current roster entry", "PRECONDITION_FAILED")
    await submit(ctx, state, "select_character", name=p["name"])
    scene = "dungeon" if "tutorial_map" in p else "town"
    await wait_for(ctx, lambda: ctx.describe(allow_transition=True), lambda d: d["scene"] == scene,
                   "Character did not reach the requested scene", 30)
    if scene == "dungeon":
        data = await semantic_read(ctx, "room")
        identity = data.get("room") or {}
        require(identity.get("dungeonId") == 100003327 and identity.get("mapIndex") == p["tutorial_map"]
                and identity.get("visitId"), "Unexpected tutorial entry")
    else:
        await town_actor(ctx, p["name"])
    return done(ctx, "character_selected", path="client_business_entry", scene=scene)


async def open_book(ctx, p):
    qid = p["quest_id"]
    state = await sample(ctx, "town")
    book = await semantic_read(ctx, "quest_book")
    if book.get("open") is False:
        await submit(ctx, state, "s9a5_quest_book")
        book = await wait_for(ctx, lambda: semantic_read(ctx, "quest_book"), lambda v: v.get("open") is True,
                              "Quest book did not open")
    require(book.get("open") is True, "Quest book state is unknown")
    for tab in book.get("visibleTabs", []):
        if qid in book.get("visibleQuestIds", []):
            break
        if tab != book.get("activeTab") and type(tab) is int and 0 <= tab <= 5:
            state = await sample(ctx, "town")
            await submit(ctx, state, "s9a5_quest_page", page=book["page"], targetPage=tab,
                         windowRef=native_ref(book, "windowRef"))
            book = await wait_for(ctx, lambda: semantic_read(ctx, "quest_book"), lambda v: v.get("activeTab") == tab,
                                  "Quest tab did not change")
    require(qid in book.get("visibleQuestIds", []), "Quest is not visible", "PRECONDITION_FAILED")
    state = await sample(ctx, "town")
    await submit(ctx, state, "s9a5_quest_select", page=book["page"], questId=qid,
                 windowRef=native_ref(book, "windowRef"))
    await wait_for(ctx, lambda: semantic_read(ctx, "quest_book"),
                   lambda v: v.get("open") is True and v.get("selectedQuestId") == qid, "Quest selection unconfirmed")
    return done(ctx, "quest_selected", path="client_business_entry", quest_id=qid)


async def dialogues(ctx, qid):
    view = await semantic_read(ctx, "quest_dialogue")
    require(isinstance(view.get("dialogues"), list), "Unknown dialogue state")
    return [row for row in view["dialogues"] if row.get("questId") == qid]


async def npc(ctx, p):
    state = await sample(ctx, "town")
    npc_id = p["npc_id"]
    rows = (await semantic_read(ctx, "town_npcs")).get("npcs", [])
    matches = [row for row in rows if row.get("npcId") == npc_id]
    require(len(matches) == 1, "Town NPC not unique", "PRECONDITION_FAILED")
    await submit(ctx, state, "s9a5_open_npc_menu", npcId=npc_id, npcRef=native_ref(matches[0], "npcRef"))
    menu = await wait_for(ctx, lambda: semantic_read(ctx, "npc_menu", npcId=npc_id),
                          lambda v: v.get("npcId") == npc_id and 59 in v.get("actions", []),
                          "Quest action not offered by this NPC")
    state = await sample(ctx, "town")
    await submit(ctx, state, "s9a5_select_npc_menu_action", npcId=npc_id, optionId=59,
                 menuRef=native_ref(menu, "menuRef"))
    await wait_for(ctx, lambda: dialogues(ctx, p["quest_id"]), lambda rows: len(rows) == 1,
                   "Target quest dialogue not observed")
    return done(ctx, "quest_dialogue", path="client_business_entry", **p)


async def quest_decision(ctx, state, source, quest_id, button, control):
    logical = ("click_quest_" if button == "accept" else "complete_quest_") + source
    reply = await submit(ctx, state, "s9a5_" + logical, questId=quest_id,
                         windowRef=native_ref(control, "windowRef"))
    result = reply.get("detail") or {}
    dispatched = reply["status"] == "dispatched" and result.get("dispatched") is True
    require(result.get("questId") == quest_id and dispatched, "Quest click unconfirmed", "RESULT_UNKNOWN")


async def click(ctx, p, *, dispatch_only=False):
    in_dungeon = "visit_id" in p
    state = await sample(ctx, "dungeon" if in_dungeon else "town")
    qid, button = p["quest_id"], p["button"]
    if in_dungeon:
        dungeon, maps, _ = ROUTES[qid]
        panel = await settlement(ctx, p)
        origin = panel.get("room") or {}
        require(origin.get("mapIndex") == p["map_index"] == maps[-1]
                and origin.get("dungeonId") == p["dungeon_id"] == dungeon
                and origin.get("visitId") == p["visit_id"]
                and type(panel.get("stage")) is int and panel["stage"] >= 10,
                "Not at the expected story settlement", "PRECONDITION_FAILED")
    rows = await dialogues(ctx, qid)
    require(len(rows) <= 1, "Ambiguous quest dialogue", "PRECONDITION_FAILED")
    use_dialogue = bool(rows and rows[0].get(button) is True)
    require(not in_dungeon or use_dialogue, "No matching settlement dialogue", "PRECONDITION_FAILED")
    if not use_dialogue:
        book = await semantic_read(ctx, "quest_book")
        require(book.get("open") is True and book.get("selectedQuestId") == qid and book.get(button) is True,
                "No matching enabled quest button", "PRECONDITION_FAILED")
    await quest_decision(ctx, state, "dialogue" if use_dialogue else "book", qid, button,
                         rows[0] if use_dialogue else book)
    if dispatch_only and button == "accept":
        return done(ctx, "quest_accept_dispatched", path="client_business_entry", server_confirmed=None, **p)
    if use_dialogue:
        await wait_for(ctx, lambda: dialogues(ctx, qid), lambda rows: not rows or all(
            row.get(button) is False for row in rows), "Dialogue button still active")
    else:
        await wait_for(ctx, lambda: semantic_read(ctx, "quest_book"),
                       lambda v: v.get("open") is False or v.get(button) is False, "Book button still active")
    return done(ctx, "quest_button_consumed", path="client_business_entry", server_confirmed=None, **p)


async def cinematic(ctx, p):
    last = None

    async def advance():
        nonlocal last
        state, _ = await ctx.scene_state(("/scene", "/modal", "/details/cinematic"))
        movie = state["values"].get("/details/cinematic") or {}
        require(state["context_ref"] == ctx.context_ref and state["values"].get("/scene") == "dungeon"
                and state["values"].get("/modal") in (None, "unknown") and movie.get("id") == p["movie_id"],
                "Unexpected cinematic context", "STALE_CONTEXT")
        if movie.get("active") is False and movie.get("dialogueOpen") is False:
            return True
        step = movie.get("dialogueStep")
        if movie.get("dialogueOpen") is True and type(step) is int and step != last:
            view = await semantic_read(ctx, "quest_dialogue")
            require(isinstance(view.get("dialogues"), list) and all(
                row.get("accept") is False and row.get("complete") is False for row in view["dialogues"]),
                "Quest action requires a separate decision", "PRECONDITION_FAILED")
            await press(ctx, state, "key", key="ENTER")
            last = step
        return False

    await wait_for(ctx, advance, bool, "Cinematic still active", 95 if p["movie_id"] in (102, 103) else 40)
    return done(ctx, "cinematic_finished", dispatched=last is not None, path="input", **p)


def register(registry):
    register_behavior(registry, "roster", "读取本实例可选角色", roster, {}, "lifecycle", required_reads=("character_roster",))
    register_behavior(registry, "create_archer", "准备名字检查或确认创建基础弓箭手", create,
                      {**ARCHER, "step": {"enum": ["prepare", "confirm"]}}, "lifecycle",
                      required_reads=("character_roster", "creation_panel"), actions=("s9a5_character_create",))
    for tutorial in (False, True):
        dest = "dungeon" if tutorial else "town"
        register_behavior(registry, "enter_tutorial" if tutorial else "enter_town", "按名选角并确认教程首房或城镇背包",
                          select, {"name": NAME, **({"tutorial_map": ID} if tutorial else {})}, "lifecycle",
                          required_reads=("character_roster", "room") if tutorial else ("character_roster",),
                          queries=() if tutorial else ("panel.read",), actions=("select_character",),
                          transition=transitions(("character_select", dest), ("character_select", "dungeon_loading"),
                                                 ("dungeon_loading", dest)))
    register_behavior(registry, "select_quest", "按当前可见页签查找并选中任务", open_book, QUEST, "quests",
                      required_reads=("quest_book",), actions=("s9a5_quest_book",))
    register_behavior(registry, "npc_quest", "从唯一 NPC 的任务菜单打开指定对话", npc, {**QUEST, "npc_id": ID},
                      "quests", required_reads=("town_npcs", "npc_menu", "quest_dialogue"),
                      actions=("s9a5_open_npc_menu", "s9a5_select_npc_menu_action"))
    register_behavior(registry, "quest_click", "点击接取或交付并确认按钮消失，不推断存档结果", click,
                      {**QUEST, "button": {"enum": ["accept", "complete"]}}, "quests",
                      required_reads=("quest_book", "quest_dialogue"),
                      actions=("s9a5_click_quest_book", "s9a5_click_quest_dialogue"))
    register_behavior(registry, "claim_dialogue", "在剧情末房结算时点击匹配的完成按钮并读回界面", click,
                      {**VISIT, "quest_id": {"enum": list(ROUTES)}, "button": {"const": "complete"}}, "quests",
                      required_reads=("quest_dialogue", "dungeon_result"), actions=("s9a5_click_quest_dialogue",))
    register_behavior(registry, "cinematic", "按剧情编号和对话步推进至播放结束", cinematic,
                      {"movie_id": ID}, "story", actions=("key",), required_reads=("quest_dialogue",),
                      driver_capabilities=("state.cinematic",), paths=("input",), release=confirm_release)
