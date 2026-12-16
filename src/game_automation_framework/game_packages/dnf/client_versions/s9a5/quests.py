"""Character and quest UI. A consumed button alone cannot prove a server reward."""

from ... import domain
from ...scenarios.business import ID, NAME, done, extension, require, submit
from ...scenarios.dungeon import confirm_release
from .common import command, press, register_behavior, sample, transitions, wait_for
from .rooms import ROUTES, VISIT

QUEST = {"quest_id": {"type": "integer", "minimum": 1, "maximum": 65535}}
ARCHER = {"name": {"type": "string", "pattern": "^[A-Za-z0-9]{4,12}$"}}


async def roster(ctx, _p):
    await sample(ctx, "character_select")
    view = await extension(ctx, "character_roster")
    require(isinstance(view.get("characters"), list), "Missing native roster")
    return done(ctx, "roster", dispatched=False, characters=view["characters"])


async def create(ctx, p):
    state = await sample(ctx, "character_select")
    name = p["name"]
    names = (await extension(ctx, "character_roster")).get("characters")
    require(isinstance(names, list) and all(row.get("name") != name for row in names),
            "Roster unavailable or name already listed", "PRECONDITION_FAILED")
    panel = await extension(ctx, "creation_panel")
    require(panel.get("pending") is False and panel.get("confirmationOpen") is False,
            "A previous creation is pending", "PRECONDITION_FAILED")
    if p["step"] == "prepare":
        result = await command(ctx, state, "character_create", step="prepare", name=name, job=16)
        require(result.get("status") == "name_check_dispatched", "Name check was not dispatched")
        await wait_for(ctx, lambda: extension(ctx, "creation_panel"),
                       lambda v: v.get("namePanelOpen") is True and v.get("job") == 16,
                       "Archer name editor unavailable")
        return done(ctx, "name_check_dispatched", path="client_business_entry")
    # No blind ENTER. The driver rechecks the editor, name notice, confirmation and exact name.
    require(panel.get("namePanelOpen") is True and panel.get("createButtonReady") is True and panel.get("job") == 16,
            "Finish the name check first", "PRECONDITION_FAILED")
    await command(ctx, state, "character_create", step="open_confirmation", name=name, job=16)
    await wait_for(ctx, lambda: extension(ctx, "creation_panel"),
                   lambda v: v.get("confirmationOpen") is True and v.get("job") == 16 and v.get("pending") is False,
                   "Archer confirmation not observed")
    sent = await command(ctx, await sample(ctx, "character_select"), "character_create",
                         step="submit", name=name, job=16, grow=0)
    require(sent.get("status") == "create_dispatched", "Creation dispatch unknown", "RESULT_UNKNOWN")
    await wait_for(ctx, lambda: extension(ctx, "character_roster"),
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
    names = (await extension(ctx, "character_roster")).get("characters", [])
    require(sum(row.get("name") == p["name"] for row in names) == 1,
            "Expected one current roster entry", "PRECONDITION_FAILED")
    await submit(ctx, state, "select_character", name=p["name"])
    scene = "dungeon" if "tutorial_map" in p else "town"
    await wait_for(ctx, lambda: ctx.describe(allow_transition=True), lambda d: d["scene"] == scene,
                   "Character did not reach the requested scene", 30)
    if scene == "dungeon":
        data = await extension(ctx, "room")
        identity = data.get("room") or {}
        require(identity.get("dungeonId") == 100003327 and identity.get("mapIndex") == p["tutorial_map"]
                and identity.get("visitId"), "Unexpected tutorial entry")
    else:
        await town_actor(ctx, p["name"])
    return done(ctx, "character_selected", path="client_business_entry", scene=scene)


async def open_book(ctx, p):
    qid = p["quest_id"]
    state = await sample(ctx, "town")
    book = await extension(ctx, "quest_book")
    if book.get("open") is False:
        await command(ctx, state, "quest_book", open=True)
        book = await wait_for(ctx, lambda: extension(ctx, "quest_book"), lambda v: v.get("open") is True,
                              "Quest book did not open")
    require(book.get("open") is True, "Quest book state is unknown")
    for tab in book.get("visibleTabs", []):
        if qid in book.get("visibleQuestIds", []):
            break
        if tab != book.get("activeTab") and type(tab) is int and 0 <= tab <= 5:
            await command(ctx, await sample(ctx, "town"), "quest_book", selectTab=tab)
            book = await wait_for(ctx, lambda: extension(ctx, "quest_book"), lambda v: v.get("activeTab") == tab,
                                  "Quest tab did not change")
    require(qid in book.get("visibleQuestIds", []), "Quest is not visible", "PRECONDITION_FAILED")
    await command(ctx, await sample(ctx, "town"), "quest_book", selectQuestId=qid)
    await wait_for(ctx, lambda: extension(ctx, "quest_book"),
                   lambda v: v.get("open") is True and v.get("selectedQuestId") == qid, "Quest selection unconfirmed")
    return done(ctx, "quest_selected", path="client_business_entry", quest_id=qid)


async def dialogues(ctx, qid):
    view = await extension(ctx, "quest_dialogue")
    require(isinstance(view.get("dialogues"), list), "Unknown dialogue state")
    return [row for row in view["dialogues"] if row.get("questId") == qid]


async def npc(ctx, p):
    state = await sample(ctx, "town")
    npc_id = p["npc_id"]
    rows = (await extension(ctx, "town_npcs")).get("npcs", [])
    require(sum(row.get("npcId") == npc_id for row in rows) == 1, "Town NPC not unique", "PRECONDITION_FAILED")
    await command(ctx, state, "open_npc_menu", npcId=npc_id)
    await wait_for(ctx, lambda: extension(ctx, "npc_menu", npcId=npc_id),
                   lambda v: v.get("npcId") == npc_id and 59 in v.get("actions", []),
                   "Quest action not offered by this NPC")
    await command(ctx, await sample(ctx, "town"), "select_npc_menu_action", npcId=npc_id, action=59)
    await wait_for(ctx, lambda: dialogues(ctx, p["quest_id"]), lambda rows: len(rows) == 1,
                   "Target quest dialogue not observed")
    return done(ctx, "quest_dialogue", path="client_business_entry", **p)


async def click(ctx, p, *, dispatch_only=False):
    in_dungeon = "visit_id" in p
    state = await sample(ctx, "dungeon" if in_dungeon else "town")
    qid, button = p["quest_id"], p["button"]
    if in_dungeon:
        dungeon, maps, _ = ROUTES[qid]
        panel = await extension(ctx, "dungeon_result", visitId=p["visit_id"])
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
        book = await extension(ctx, "quest_book")
        require(book.get("open") is True and book.get("selectedQuestId") == qid and book.get(button) is True,
                "No matching enabled quest button", "PRECONDITION_FAILED")
    result = await command(ctx, state, "click_quest_dialogue" if use_dialogue else "click_quest_book",
                           questId=qid, button=button)
    require(result.get("questId") == qid and result.get("status") == "dispatched",
            "Quest click unconfirmed", "RESULT_UNKNOWN")
    if dispatch_only and button == "accept":
        return done(ctx, "quest_accept_dispatched", path="client_business_entry", server_confirmed=None, **p)
    if use_dialogue:
        await wait_for(ctx, lambda: dialogues(ctx, qid), lambda rows: not rows or all(
            row.get(button) is False for row in rows), "Dialogue button still active")
    else:
        await wait_for(ctx, lambda: extension(ctx, "quest_book"),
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
            view = await extension(ctx, "quest_dialogue")
            require(isinstance(view.get("dialogues"), list) and all(
                row.get("accept") is False and row.get("complete") is False for row in view["dialogues"]),
                "Quest action requires a separate decision", "PRECONDITION_FAILED")
            await press(ctx, state, "key", key="ENTER")
            last = step
        return False

    await wait_for(ctx, advance, bool, "Cinematic still active", 95 if p["movie_id"] in (102, 103) else 40)
    return done(ctx, "cinematic_finished", dispatched=last is not None, path="input", **p)


def register(registry):
    register_behavior(registry, "roster", "读取本实例可选角色", roster, {}, "lifecycle", extensions=("character_roster",))
    register_behavior(registry, "create_archer", "准备名字检查或确认创建基础弓箭手", create,
                      {**ARCHER, "step": {"enum": ["prepare", "confirm"]}}, "lifecycle",
                      extensions=("character_roster", "creation_panel"), actions=("s9a5_character_create",))
    for tutorial in (False, True):
        dest = "dungeon" if tutorial else "town"
        register_behavior(registry, "enter_tutorial" if tutorial else "enter_town", "按名选角并确认教程首房或城镇背包",
                          select, {"name": NAME, **({"tutorial_map": ID} if tutorial else {})}, "lifecycle",
                          extensions=("character_roster", "room") if tutorial else ("character_roster",),
                          queries=() if tutorial else ("panel.read",), actions=("select_character",),
                          transition=transitions(("character_select", dest), ("character_select", "dungeon_loading"),
                                                 ("dungeon_loading", dest)))
    register_behavior(registry, "select_quest", "按当前可见页签查找并选中任务", open_book, QUEST, "quests",
                      extensions=("quest_book",), actions=("s9a5_quest_book",))
    register_behavior(registry, "npc_quest", "从唯一 NPC 的任务菜单打开指定对话", npc, {**QUEST, "npc_id": ID},
                      "quests", extensions=("town_npcs", "npc_menu", "quest_dialogue"),
                      actions=("s9a5_open_npc_menu", "s9a5_select_npc_menu_action"))
    register_behavior(registry, "quest_click", "点击接取或交付并确认按钮消失，不推断存档结果", click,
                      {**QUEST, "button": {"enum": ["accept", "complete"]}}, "quests",
                      extensions=("quest_book", "quest_dialogue"),
                      actions=("s9a5_click_quest_book", "s9a5_click_quest_dialogue"))
    register_behavior(registry, "claim_dialogue", "在剧情末房结算时点击匹配的完成按钮并读回界面", click,
                      {**VISIT, "quest_id": {"enum": list(ROUTES)}, "button": {"const": "complete"}}, "quests",
                      extensions=("quest_dialogue", "dungeon_result"), actions=("s9a5_click_quest_dialogue",))
    register_behavior(registry, "cinematic", "按剧情编号和对话步推进至播放结束", cinematic,
                      {"movie_id": ID}, "story", actions=("key",), extensions=("quest_dialogue",),
                      driver_capabilities=("state.cinematic",), paths=("input",), release=confirm_release)
