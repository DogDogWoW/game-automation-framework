import asyncio
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from jsonschema import Draft202012Validator

from game_automation_framework.contracts import ApiFault
from game_automation_framework.game_packages.dnf.client_versions.s9a5 import quests, workflows
from game_automation_framework.game_packages.dnf.client_versions.s9a5.verification import settlement_controls
from game_automation_framework.registry import build_registry


def test_only_accepted_route_parameters():
    goals = build_registry(["s9a5"]).entries["goal"]
    for name in ("ensure_main", "ensure_town", "verify_wearables", "progress_dialogue", "progress_mainline", "run_dungeon"):
        entry = goals["s9a5." + name, "1.0"]
        Draft202012Validator.check_schema(entry.descriptor["parameters_schema"])
        if name != "ensure_main":
            assert not entry.allowed_behaviors
    schema = goals["s9a5.progress_mainline", "1.0"].descriptor["parameters_schema"]
    valid = Draft202012Validator(schema).is_valid
    assert valid(dict(character="Example", character_id=1, quest_id=3169))
    assert not valid(dict(character="Example", character_id=1, quest_id=3170))
    assert "direct_room" in goals["s9a5.run_dungeon", "1.0"].required_version_properties


def test_wait_for_town_panel_without_reselecting_and_reject_wrong_actor():
    ctx = SimpleNamespace(deadline=perf_counter()+3, native_query=AsyncMock(side_effect=[
        ({"character": None}, None), ({"character": "Hero", "status": "loaded"}, None),
        ({"character": "Other", "status": "loaded"}, None)]))
    asyncio.run(quests.town_actor(ctx, "Hero"))
    with pytest.raises(ApiFault, match="actor changed"):
        asyncio.run(quests.town_actor(ctx, "Hero"))


def test_interrupted_movement_needs_released_direct_transport_and_gate(monkeypatch):
    ctx = SimpleNamespace(target_description={}, describe=AsyncMock(return_value={"scene": "dungeon_select"}),
                          deadline=perf_counter()+3)
    detail = dict(transport="direct", released=True, releaseInterrupted=True)
    monkeypatch.setattr(workflows, "submit", AsyncMock(return_value=dict(status="dispatched", detail=detail)))
    monkeypatch.setattr(workflows, "sample", AsyncMock())
    asyncio.run(workflows.walk(ctx, "right", 700))
    ctx.describe.assert_awaited_once()
    detail["released"] = False
    with pytest.raises(ApiFault):
        asyncio.run(workflows.walk(ctx, "right", 700))


def test_claimed_story_is_read_only_and_unknown_checkpoint_stops():
    entry = build_registry(["s9a5"]).entries["goal"]["s9a5.progress_mainline", "1.0"]
    ctx = SimpleNamespace(registration=entry, save=Mock(), refs=[], verify_state=AsyncMock(side_effect=[
        {"quest": [1, 1, 1]}, {"quest": [1, 1, 0]}, {"quest": [1, 0, 0], "run": {"id": 12}}]))
    assert asyncio.run(workflows.mainline(ctx, {}))["completion"] == "satisfied"
    for _ in range(2):
        with pytest.raises(ApiFault, match="checkpoint"):
            asyncio.run(workflows.mainline(ctx, {}))


def test_unconfirmed_wear_never_restores_blindly(monkeypatch):
    wear = AsyncMock(side_effect=ApiFault("RESULT_UNKNOWN", "missing"))
    monkeypatch.setattr(workflows.inventory, "wear", wear)
    with pytest.raises(ApiFault):
        asyncio.run(workflows.wearables(SimpleNamespace(save=Mock()), {"container": "pet"}))
    wear.assert_awaited_once()


def test_story_exit_never_uses_shortcuts_even_with_stale_dialogue(monkeypatch):
    entry = build_registry(["s9a5"]).entries["goal"]["s9a5.progress_mainline", "1.0"]
    ctx = SimpleNamespace(registration=entry, save=Mock(), refs=[])
    monkeypatch.setattr(workflows.rooms, "ready_result", AsyncMock())
    monkeypatch.setattr(workflows.asyncio, "sleep", AsyncMock())
    press = AsyncMock()
    monkeypatch.setattr(workflows, "press", press)
    monkeypatch.setattr(workflows, "command", press)
    offer = {"dialogues": [{"questId": 3170, "accept": True, "complete": False}]}
    empty = {"dialogues": []}
    monkeypatch.setattr(workflows, "extension", AsyncMock(side_effect=[offer, empty, empty, offer]))
    proof = dict(quest=[1, 1, 1], next_quest=[1, 0, 0], next_accepted=True,
                 run=dict(map=57911, dungeon=12, settled=True, cleared=True))
    partial = settlement_controls(["是否继续？", "开始下个任务（空格）"])
    ordinary = settlement_controls(["再次挑战", "返回城镇"])
    story = settlement_controls(["是否继续？", "开始下个任务（空格）", "返回 城镇 (F12)"])
    assert not partial["space"] and not story["space"] and not story["challenge_again"]
    read = AsyncMock(side_effect=[dict(proof, controls=c) for c in (partial, ordinary, story)])
    assert asyncio.run(workflows.finish_story(ctx, {}, read, False))["completion"] == "satisfied"
    assert read.await_count == 3
    blocked = dict(proof, next_accepted=False, next_quest=[0, 0, 0], controls=settlement_controls(["空格"]))
    with pytest.raises(ApiFault, match="explicit authorization"):
        asyncio.run(workflows.finish_story(ctx, {}, AsyncMock(return_value=blocked), False))
    press.assert_not_awaited()


def test_persisted_pair_requires_instance_preservation():
    import sqlite3
    from game_automation_framework.game_packages.dnf.client_versions.s9a5 import learning, verification
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE character_items(character_id,container,slot,origin_character,id,template,quantity)")
        db.execute("INSERT INTO character_items VALUES (1,0,0,1,101,200,1),(2,1,2,2,123,900,1)")
        first = verification.persisted_pair(db, 1, 9, 2)
        assert first == [[1, 101, 200, 1], None]
        assert verification.persisted_pair(db, 1, 18, 2) == [None, None]
        for slot in (8, 65):
            with pytest.raises(ApiFault):
                verification.persisted_pair(db, 1, slot, 2)
        db.execute("UPDATE character_items SET container=1,slot=2 WHERE character_id=1")
        last = verification.persisted_pair(db, 1, 9, 2)
    params = dict(bag_slot=9, worn_slot="top", bag_item_id=200, worn_item_id=None)
    records = dict(manifest=[dict(request=dict(parameters=params))],
                   pair_readback=[dict(group="main", rune=False, before=[200,None,None], after=[None,200,None])],
                   verification_read=[dict(pair=p, slots=[9,2]) for p in (first,last)])
    assert learning.independent_pair(records)
    last[1][1] += 1
    assert not learning.independent_pair(records)


def test_acceptance_needs_before_after_and_single_submission():
    from game_automation_framework.game_packages.dnf.client_versions.s9a5.learning import accepted
    last = dict(quest=[1,0,0], sent=[31], confirmed=[31])
    records = dict(verification_read=[dict(quest=[0,0,0]), last])
    assert accepted(records)
    for key,value in (("quest",[0,0,0]), ("confirmed",[]), ("sent",[31,31])):
        old = last[key]
        last[key] = value
        assert not accepted(records)
        last[key] = old
