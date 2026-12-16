import asyncio
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from game_automation_framework.contracts import ApiFault
from game_automation_framework.registry import build_registry
from game_automation_framework.game_packages.dnf.scenarios import business, channel, dungeon


def state(scene="town", **fields):
    return {"context_ref": "ctx", "cursor": 7, "_received_perf_counter": perf_counter(),
            "values": {"/scene": scene, "/character": "A", "/modal": None, **fields}}, "state"


def native(status="dispatched", **detail):
    return SimpleNamespace(receipt={"status": status, "detail": detail})


def context(name, *, states=(), replies=(), receipts=(), events=()):
    registration = build_registry().get("behavior", {"name": name, "version": "1.0"})
    return SimpleNamespace(
        registration=registration, context_ref="ctx", root_operation_id="op", refs=[],
        target_description={},
        deadline=perf_counter() + 30, scene_state=AsyncMock(side_effect=states),
        native_query=AsyncMock(side_effect=[(reply, "query") for reply in replies]),
        native_action=AsyncMock(side_effect=receipts),
        wait_scene_event=AsyncMock(side_effect=[(event, "event") for event in events]),
        describe=AsyncMock(),
    )


def panel(row, character="A"):
    return {"status": "loaded", "character": character, "slots": [row]}


def test_character_switch_requires_current_character():
    ctx = context("character.ensure_ready", states=[state()])
    with pytest.raises(ApiFault, match="currently loaded"):
        asyncio.run(business.select_character(ctx, {"character": "B", "expected_current_character": "C"}))
    ctx.native_action.assert_not_awaited()


def test_already_ready_uses_fresh_four_panel_readback():
    actual = {"panels": [{"panel": name, "ok": True, "snapshot": panel({})} for name in business.PANELS]}
    ctx = context("character.ensure_ready", states=[state(), state()], replies=[actual])
    result = asyncio.run(business.select_character(ctx, {"character": "A"}))
    assert result["confirmed_stages"] == ["client_observed"]
    ctx.native_action.assert_not_awaited()


def test_equipment_behavior_requires_negotiated_destination_guard():
    entry = build_registry().get("behavior", {"name": "equipment.equip", "version": "1.0"})
    target = {"actions": ["equip_inventory_item"], "observations": ["state"],
              "event_kinds": ["equipment.equipped"], "native_queries": ["panel.read"]}
    assert not entry.available(target)
    target["driver_capabilities"] = ["act.equip_inventory_item.expected_worn_slot"]
    assert entry.available(target)


@pytest.mark.parametrize("confirmed", [False, True])
def test_equip_requires_exact_source_destination_and_post_state(confirmed):
    item = {"occupancy": "occupied", "itemId": 200, "instanceId": 5, "reinforcement": 2, "refinement": 0}
    empty = {"occupancy": "empty"}
    replies = [panel({"slot": "9", **item}), panel({"slot": "weapon", **empty}),
               panel({"slot": "weapon", **item}), panel({"slot": "9", **(empty if confirmed else item)})]
    ctx = context("equipment.equip", states=[state(), state(), state()], replies=replies,
                  receipts=[native(transport="direct", slot="9", wornSlot="weapon", expectedItemId=200)],
                  events=[{"eventSeq": 8}])
    request = {"character": "A", "item_id": 200, "reinforcement": 2, "refinement": 0,
               "inventory_slot": "9", "equipment_slot": "weapon"}
    if confirmed:
        assert asyncio.run(business.equip(ctx, request))["status"] == "succeeded"
    else:
        with pytest.raises(ApiFault, match="did not reconcile"):
            asyncio.run(business.equip(ctx, request))
    assert ctx.native_action.await_args.args[0]["expectedWornSlot"] == "weapon"
    assert ctx.wait_scene_event.await_args.args[1]["after"]["instanceId"] == 5
    ctx.native_action.assert_awaited_once()


def test_abandon_does_not_confirm_an_unrelated_popup():
    fields = {dungeon.DUNGEON: 3, dungeon.RUN: 11, dungeon.MAP: 55, dungeon.READY: True,
              "/details/dungeon_clear_map_index": None}
    ctx = context("dungeon.leave", states=[state("dungeon", **fields)], receipts=[native()],
                  events=[{"kind": "scene.dungeon_abandon_confirmation_ready", "data": {"popupType": 123}}])
    with pytest.raises(ApiFault, match="Unexpected abandon confirmation"):
        asyncio.run(business.leave_dungeon(ctx, {"character": "A", "run_id": 11, "mode": "abandon"}))
    ctx.native_action.assert_awaited_once()


def test_settled_return_requires_stage_and_current_run():
    fields = {dungeon.DUNGEON: 3, dungeon.RUN: 11, dungeon.MAP: 55, dungeon.READY: True,
              "/details/dungeon_clear_map_index": 55}
    ctx = context("dungeon.leave", states=[state("dungeon", **fields), state("dungeon", **fields), state()],
                  replies=[{"runId": 11, "mapIndex": 55, "controls": {"stage": 10}}],
                  receipts=[native()], events=[{"kind": "scene.dungeon_returned", "eventSeq": 8,
                                               "data": {"clearMapIndex": 55}}])
    result = asyncio.run(business.leave_dungeon(ctx, {"character": "A", "run_id": 11, "mode": "settled"}))
    assert result["status"] == "succeeded"
    assert ctx.native_query.await_args.args[1]["args"] == {"expectedRunId": 11}
    assert ctx.native_action.await_args.args[0] == {"kind": "return_to_town", "expectedRunId": 11}


def test_uncleared_return_accepts_absent_clear_map_in_real_receipt():
    fields = {dungeon.DUNGEON: 3, dungeon.RUN: 11, dungeon.MAP: 55, dungeon.READY: True,
              "/details/dungeon_clear_map_index": None}
    ctx = context("dungeon.leave", states=[state("dungeon", **fields), state()],
                  receipts=[native()], events=[{"kind": "scene.dungeon_exited", "eventSeq": 8, "data": {}},
                                               {"kind": "scene.dungeon_returned", "eventSeq": 9, "data": {}}])
    assert asyncio.run(business.leave_dungeon(ctx, {"character": "A", "run_id": 11,
                                                   "mode": "abandon"}))["status"] == "succeeded"
    assert "clearMapIndex" not in ctx.wait_scene_event.await_args.args[1]


def test_consumable_uses_original_cursor_for_both_independent_events():
    slot_before = {"slot": "4", "itemId": 400, "hasBinding": True, "category": "item_shortcut", "count": 1}
    ctx = context("inventory.use_shortcut", states=[state(), state(), state()],
                  replies=[panel(slot_before), panel({"slot": "4", "occupancy": "empty"})],
                  receipts=[native(keyPublished=True, released=True, releaseInterrupted=False, slot="4")],
                  events=[{"eventSeq": 9}, {"eventSeq": 8}])
    result = asyncio.run(business.use_shortcut(ctx, {"character": "A", "slot": "4", "item_id": 400}))
    assert result["effects"][0]["remaining_count"] == 0
    assert [call.args[2] for call in ctx.wait_scene_event.await_args_list] == [7, 7]




def test_channel_inspection_groups_player_labels_and_keeps_native_directory_separate():
    identity = {"serverGroupId": 1, "channelId": 11}
    view = {"windows": [{"view": {"window": "channel_selection", "open": True, "windowRef": "window"}}]}
    directory = {"current": identity, "catalogueReady": False, "channels": [],
                 "reportedDirectory": {"serverGroupId": 1, "latest": False, "expectedRows": 4,
                                       "channels": [{"channelId": 10, "region": "广东1"}, {"channelId": 26}]}}
    selected = {"status": "known", "value": True}
    area = {"role": "checkbox", "label": "军团", "labels": [{"text": "军团"}, {"text": "110级"}],
            "state": {"checked": selected}}
    right = {"child_count": 21, "children_complete": False, "state": {},
             "children": [{"label": None, "state": {"checked": selected}}]}
    row = {"serverGroupId": 1, "channelId": 10, "channelType": 81}
    unseen_tab = {"serverGroupId": 1, "channelId": 14, "tabIndex": 3}
    native_rows = {"tabIndex": 0, "rowsReady": True, "rows": [row], "selectedChannelId": 10,
                   "areaRecords": [{"label": "军团", "selected": True, "rows": [row]}],
                   "coveredTabs": [0, 1, 2, 3], "chooserChannels": [{**row, "tabIndex": 0}, unseen_tab]}
    ctx = context("channel.inspect", states=[state(**{channel.CHANNEL: identity})] * 2,
                  replies=[view, directory, native_rows, native_rows, view])
    ctx.target_description = {"semantic_reads": [channel.NATIVE_VIEW], "xui_scopes": {"channel_selection": "test.xui"}}
    ctx.observe_xui = AsyncMock(side_effect=[
        ({"snapshot_ref": "same", "coverage": {"source_complete": False},
          "document": {"matches": [{"label": "频道选择", "children": [area]}]}}, "window"),
        ({"document": {"matches": [{"children": [{"role": "tab", "label": None, "state": {}}]}]}}, "tabs"),
        ({"document": {"matches": [right]}}, "list"),
        ({"document": {"matches": [{"label": "若要移动至军团频道，需完成前置任务。"},
                                    {"label": "若要移动至其他频道，需完成另一任务。"}]}}, "notice"),
    ])
    result = asyncio.run(channel.inspect(ctx, {"character": "A"}))["effects"][0]
    assert result["selected_area"] == result["displayed_lists"][0]["title"] == "军团"
    assert result["connected"] == identity and result["directory"]["entries"] == directory["channels"]
    assert result["displayed_lists"][0]["rows"] == [{"label": None, "checked": True, "enabled": None}]
    assert result["displayed_lists"][0]["labelled_rows"] == 0
    assert result["displayed_lists"][0]["channel_entries"] == native_rows["rows"]
    assert result["displayed_lists"][0]["selected_channel_id"] == 10
    assert result["areas"][0]["channels"] == [row]
    by_id = {item["channel_id"]: item for item in result["channels"]}
    assert by_id[10]["server"] == {"publication": "previously_reported", "listening": None}
    assert by_id[10]["client"]["area_visible"] is True
    assert by_id[10]["admission"] == {"status": "blocked", "source": "client_requirement_notice",
                                     "notice": "若要移动至军团频道，需完成前置任务。"}
    assert by_id[14]["client"]["area_visible"] is None and by_id[14]["client"]["listed_in_chooser"] is True
    assert by_id[26]["client"]["area_visible"] is False and by_id[26]["admission"]["status"] == "unknown"
    assert ctx.observe_xui.await_args.kwargs["snapshot_ref"] == "same"
    assert ctx.observe_xui.await_args_list[-2].args[0]["match"] == {"role": "radio_group", "scope_label": "军团"}
    ctx.native_action.assert_not_awaited()
