import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from time import perf_counter
from types import SimpleNamespace

import jsonschema
import pytest

from game_automation_framework.runtime.registry import Registry
from game_automation_framework.runtime.service import Execution
from game_automation_framework.game_packages.dnf.scenarios import dungeon, dungeon_combat


TWO_ROOMS = {
    "character": "QA", "dungeon_id": 3, "difficulty_index": 0,
    "rooms": [{"map_index": 101, "skill_ids": [11],
               "exit": [{"direction": "right", "duration_ms": 80}]},
              {"map_index": 102, "skill_ids": [4], "pickup": []}],
    "card_index": 0, "pickup_binding": "I05", "wait_ms": 100,
}


class Fixture:
    root_operation_id = "fixture-root"
    entry_room = 101
    target_description = {"driver": "fixture_other", "event_kinds": dungeon.EVENTS,
                          "actions": dungeon.ACTIONS, "semantic_reads": [dungeon.DUNGEON_CATALOGUE, dungeon.RESULT_CONTROLS]}

    def __init__(self, replacement=None, wrong_character=False):
        self.scene = "dungeon_select"
        self.character = "Other" if wrong_character else "QA"
        self.room = None
        self.actions = []
        self.events = []
        self.transitions = []
        self.replacement = replacement
        self.cinematic = None
        self.selection = None
        self.selected_card = None
        self.acknowledged_card = None
        self.return_stage = 10
        self.controls_reads = []

    @property
    def identity(self):
        return {"scene": self.scene, "character": self.character,
                "dungeonId": 3, "runId": 204, "mapIndex": self.room}

    def publish(self, kind, **data):
        event = {"eventSeq": len(self.events) + 1, "kind": kind, "data": {**self.identity, **data}}
        if self.replacement is not None and kind == self.replacement[0]:
            event["data"].update(self.replacement[1])
        self.events.append(event)

    async def describe(self, *, allow_transition):
        assert allow_transition
        self.transitions.append((self.scene, self.room))

    def save(self, kind, _data):
        return f"evidence:{kind}"

    async def scene_state(self, fields):
        values = {dungeon.SCENE: self.scene, dungeon.CHARACTER: self.character}
        if self.scene == "dungeon":
            values.update({dungeon.DUNGEON: 3, dungeon.RUN: 204, dungeon.MAP: self.room, dungeon.READY: True})
            values[dungeon.CINEMATIC] = self.cinematic
        return {"values": {path: values[path] for path in fields if path in values},
                "cursor": len(self.events), "_received_perf_counter": perf_counter()}, f"snapshot:{len(self.actions)}"

    async def wait_scene_event(self, kind, data, cursor, *, timeout_ms):
        assert timeout_ms in (100, 350)
        matched = next((event for event in self.events if event["kind"] == kind
                        and event["eventSeq"] > cursor and dungeon.matches(data, event["data"])), None)
        return matched, f"wait:{kind}:{cursor}"

    async def native_query(self, method, params):
        if method == "semantic.read" and params == {"name": dungeon.DUNGEON_CATALOGUE, "args": {}}:
            return {"selected": self.selection}, "catalogue"
        assert method == "semantic.read" and params == {"name": dungeon.RESULT_CONTROLS,
                                                       "args": {"expectedRunId": 204}}
        self.controls_reads.append(len(self.actions))
        stage = self.return_stage if self.selected_card is not None else 4
        return {"runId": 204, "mapIndex": self.room,
                "controls": {"stage": stage, "availableFreeCards": [0, 1] if self.selected_card is None else [],
                             "selectedFreeCard": self.selected_card, "acknowledgedFreeCard": self.acknowledged_card}}, "controls"

    async def native_action(self, body, *, registration, sample_valid_until):
        assert registration is dungeon.BEHAVIOR_REGISTRATION
        assert perf_counter() < sample_valid_until
        self.actions.append(body)
        action_id = f"action-{len(self.actions)}"
        kind = body["kind"]
        status, detail = "dispatched", {"released": True, "releaseInterrupted": False}
        if kind == "select_dungeon":
            status, detail = "observed", {"dungeonId": body["dungeonId"], "difficultyIndex": body["difficultyIndex"]}
            self.selection = detail
        elif kind == "enter_selected_dungeon":
            self.scene, self.room = "dungeon", self.entry_room
            self.publish("scene.dungeon_entered")
            self.publish("scene.room_ready")
            if self.cinematic is not None:
                self.publish("scene.cinematic_started", cinematicId=self.cinematic)
        elif kind == "cast_skill":
            status = "observed"
            detail.update(skillId=body["skillId"], runId=204)
            if self.room == 102:
                self.publish("scene.dungeon_cleared", clearMapIndex=102)
                self.publish(dungeon.ACK, stage="score_acknowledged", clearMapIndex=102)
                self.publish(dungeon.ACK, stage="card_selection_acknowledged", clearMapIndex=102)
            self.publish("skill.cast", actionId=action_id, skillId=body["skillId"])
        elif kind == "move":
            self.room = 102
            self.publish("scene.room_ready")
        elif kind == "press_binding":
            detail.update(keyPublished=True, binding={"actionId": body["bindingId"]})
            self.publish("inventory.pickup_confirmed", evidence="client_ground_pickup_ack")
        elif kind in {"press_binding_chord", "press_key"}:
            detail.update(keyPublished=True)
            if kind == "press_key":
                self.publish("scene.cinematic_ended", cinematicId=self.cinematic)
                self.cinematic = None
        elif kind == "select_clear_card":
            self.selected_card = body["cardIndex"]
            if self.acknowledged_card is None:
                self.acknowledged_card = self.selected_card
            detail.update(runId=204, clearMapIndex=102, cardIndex=body["cardIndex"])
            self.publish(dungeon.ACK, stage="card_reward_acknowledged", clearMapIndex=102)
            if dungeon.RETURN_READY in self.target_description["event_kinds"]:
                self.publish(dungeon.RETURN_READY, clearMapIndex=102)
        elif kind == "return_to_town":
            self.scene = "town"
            self.publish("scene.dungeon_returned", clearMapIndex=102)
        receipt = {"actionId": action_id, "status": status, "detail": detail}
        return SimpleNamespace(receipt=receipt, evidence_ref=action_id)


def test_transit_room_advances_cinematic_and_dispatches_chord():
    ctx = Fixture()
    ctx.cinematic = 14904
    ctx.target_description = {**ctx.target_description,
                              "event_kinds": dungeon.EVENTS | {"scene.cinematic_started", "scene.cinematic_ended"},
                              "actions": (*dungeon.ACTIONS, "press_key", "press_binding_chord")}
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0].update(skill_ids=[], cinematic={"id": 14904, "advance_key_index": 16, "max_advances": 2},
                              combat_inputs=[{"bindings": ["I04", "I05"], "duration_ms": 80}])
    report = asyncio.run(dungeon.test(ctx, params))
    assert report["verdict"] == "PASS"
    assert {"kind": "press_key", "engineKeyIndex": 16, "durationMs": 90} in ctx.actions
    assert {"kind": "press_binding_chord", "bindingIds": ["I04", "I05"], "durationMs": 80} in ctx.actions


def test_cinematic_uses_mixed_inputs_and_stops_on_matching_end():
    class MixedInputsFixture(Fixture):
        async def native_action(self, body, **kwargs):
            active = self.cinematic
            receipt = await super().native_action(body, **kwargs)
            if active is not None and body["kind"] == "press_key":
                self.events.pop()
                self.cinematic = active
            elif active is not None and body.get("bindingId") == "I05":
                self.publish("scene.cinematic_ended", cinematicId=active)
                self.cinematic = None
            return receipt

    ctx = MixedInputsFixture()
    ctx.cinematic = 14900
    ctx.target_description = {**ctx.target_description,
                              "event_kinds": dungeon.EVENTS | {"scene.cinematic_started", "scene.cinematic_ended"},
                              "actions": (*dungeon.ACTIONS, "press_key")}
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0]["cinematic"] = {"id": 14900, "inputs": [
        {"engine_key_index": 13, "duration_ms": 90}, {"binding": "I05", "duration_ms": 1200},
        {"engine_key_index": 13, "duration_ms": 90},
    ]}
    report = asyncio.run(dungeon.test(ctx, params))
    assert report["verdict"] == "PASS"
    assert ctx.actions[2:5] == [
        {"kind": "press_key", "engineKeyIndex": 13, "durationMs": 90},
        {"kind": "press_binding", "bindingId": "I05", "durationMs": 1200},
        {"kind": "cast_skill", "skillId": 11},
    ]


def test_dungeon_uses_same_round_events_through_pickup_settlement_and_return():
    ctx = Fixture()
    report = asyncio.run(dungeon.test(ctx, TWO_ROOMS))
    assert report["verdict"] == "PASS"
    assert [action["kind"] for action in ctx.actions] == [
        "select_dungeon", "enter_selected_dungeon", "cast_skill", "move", "cast_skill",
        "press_binding", "select_clear_card", "return_to_town",
    ]
    assert all(item["outcome"] == "satisfied" and item["evidence_refs"] for item in report["assertions"])
    assert ctx.transitions == [("dungeon", 101), ("dungeon", 102), ("town", 102)]
    assert ctx.actions[-1]["expectedRunId"] == 204


def test_combat_stops_remaining_inputs_on_expected_cinematic():
    class CombatBoundaryFixture(Fixture):
        async def native_action(self, body, **kwargs):
            receipt = await super().native_action(body, **kwargs)
            if self.room == 101 and body.get("bindingId") == "I04":
                self.cinematic = 14901
                self.publish("scene.cinematic_started", cinematicId=14901)
            return receipt

    ctx = CombatBoundaryFixture()
    ctx.target_description = {**ctx.target_description,
                              "event_kinds": dungeon.EVENTS | {"scene.cinematic_started", "scene.cinematic_ended"},
                              "actions": (*dungeon.ACTIONS, "press_key")}
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0].update(combat_end_cinematic={"id": 14901, "advance_key_index": 13, "max_advances": 2},
                              combat_inputs=[{"binding": "I04", "duration_ms": 80},
                                             {"binding": "I07", "duration_ms": 80}])
    report = asyncio.run(dungeon.test(ctx, params))
    assert report["verdict"] == "PASS"
    assert [action.get("bindingId") for action in ctx.actions if action["kind"] == "press_binding"] == ["I04", "I05"]
    assert {"kind": "press_key", "engineKeyIndex": 13, "durationMs": 90} in ctx.actions


def test_dungeon_uses_return_ready_push_without_probing_the_panel_again():
    ctx = Fixture()
    ctx.target_description = {**ctx.target_description, "event_kinds": dungeon.EVENTS | {dungeon.RETURN_READY}}
    ctx.return_stage = 4
    report = asyncio.run(dungeon.test(ctx, TWO_ROOMS))
    assert report["verdict"] == "PASS"
    assert ctx.controls_reads == [6, 7]
    assert ctx.actions[-1]["kind"] == "return_to_town"


def test_dungeon_never_attributes_a_different_card_to_own_action():
    ctx = Fixture()
    ctx.acknowledged_card = 1
    report = asyncio.run(dungeon.test(ctx, TWO_ROOMS))
    assert report["verdict"] == "INCONCLUSIVE"
    assert report["assertions"][-1]["assertion_id"] == "card_confirmed"
    assert ctx.actions[-1]["kind"] == "select_clear_card"


def test_dungeon_keeps_a_mid_combat_pickup_and_accepts_a_valid_early_room_exit():
    class EarlyExitFixture(Fixture):
        async def native_action(self, body, **kwargs):
            receipt = await super().native_action(body, **kwargs)
            if self.room == 101 and body.get("bindingId") == "I04":
                self.room = 102
                self.publish("scene.room_ready")
            return receipt

    ctx = EarlyExitFixture()
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0].pop("exit")
    params["rooms"][1].pop("pickup")
    params["rooms"][0].update(allow_early_exit=True, combat_inputs=[
        {"pickup": True}, {"binding": "I04", "duration_ms": 80}, {"binding": "I09", "duration_ms": 80},
    ])
    assert dungeon.validate_route(params)
    report = asyncio.run(dungeon.test(ctx, params))
    assert report["verdict"] == "PASS"
    assert [action["bindingId"] for action in ctx.actions if "bindingId" in action] == ["I05", "I04"]
    assert any(check["assertion_id"] == "room_0.input_2.context.next_room" for check in report["assertions"])


@pytest.mark.parametrize("collected", [False, True])
def test_opportunistic_pickup_requires_a_real_ack_to_pass_but_completes_settlement(collected):
    class PickupFixture(Fixture):
        async def native_action(self, body, **kwargs):
            receipt = await super().native_action(body, **kwargs)
            if body.get("bindingId") == "I05" and (body["durationMs"] == 720 or not collected):
                self.events.pop()
            return receipt

    ctx = PickupFixture()
    params = deepcopy(TWO_ROOMS)
    params["rooms"][1].pop("pickup")
    params["rooms"][1]["combat_inputs"] = [{"pickup": "if_available", "duration_ms": 720},
                                         {"pickup": "if_available", "duration_ms": 1250}]
    jsonschema.validate(params, dungeon.PARAMETERS)
    report = asyncio.run(dungeon.test(ctx, params))
    assert [a["durationMs"] for a in ctx.actions if a.get("bindingId") == "I05"] == [720, 1250]
    assert report["verdict"] == ("PASS" if collected else "INCONCLUSIVE")
    assert ctx.selected_card == 0 and ctx.scene == "town"
    assert ctx.actions[-1] == {"kind": "return_to_town", "expectedRunId": 204}


def test_optional_skill_receipt_is_not_counted_as_a_cast():
    class SkillFixture(Fixture):
        async def native_action(self, body, **kwargs):
            receipt = await super().native_action(body, **kwargs)
            if body.get("skillId") == 11:
                self.events.pop()
                receipt.receipt["status"] = "dispatched"
            return receipt

    params = deepcopy(TWO_ROOMS)
    params["rooms"][0].update(skill_ids=[], combat_inputs=[{"skill_id": 11, "required": False}])
    jsonschema.validate(params, dungeon.PARAMETERS)
    report = asyncio.run(dungeon.test(SkillFixture(), params))
    assert report["verdict"] == "PASS"
    confirmed = [check["actual"]["data"]["skillId"] for check in report["assertions"]
                 if check["assertion_id"].endswith(".confirmed")]
    assert confirmed == [4]


def test_pickup_during_combat_can_be_recovered_from_same_run_history():
    class CombatPickupFixture(Fixture):
        async def native_action(self, body, **kwargs):
            receipt = await super().native_action(body, **kwargs)
            if body.get("bindingId") == "I04":
                self.events.pop()
                self.publish("inventory.pickup_confirmed", evidence="client_ground_pickup_ack")
            elif body.get("bindingId") == "I05":
                self.events.pop()
            return receipt

    ctx = CombatPickupFixture()
    params = deepcopy(TWO_ROOMS)
    params["rooms"][1].pop("pickup")
    params["rooms"][1]["combat_inputs"] = [{"binding": "I04", "duration_ms": 80}, {"pickup": "if_available"}]
    report = asyncio.run(dungeon.test(ctx, params))
    assert report["verdict"] == "PASS"
    assert any(check["assertion_id"] == "room_1.pickup_during_combat" for check in report["assertions"])


def test_pickup_recovery_reads_previous_room_before_following_combat():
    class ShortReplayWindowFixture(Fixture):
        async def native_action(self, body, **kwargs):
            receipt = await super().native_action(body, **kwargs)
            if body.get("bindingId") == "I05":
                self.events.pop()
            return receipt

        async def wait_scene_event(self, kind, data, cursor, **kwargs):
            matched, ref = await super().wait_scene_event(kind, data, cursor, **kwargs)
            if kind == "inventory.pickup_confirmed" and self.room == 102 and data["mapIndex"] == 101:
                assert all(action.get("skillId") != 4 for action in self.actions)
                matched = {"kind": kind, "eventSeq": cursor + 1, "data": dict(data)}
            return matched, ref

    params = deepcopy(TWO_ROOMS)
    params["rooms"][0]["combat_inputs"] = [{"pickup": "if_available"}]
    params["rooms"][1].pop("pickup")
    report = asyncio.run(dungeon.test(ShortReplayWindowFixture(), params))
    assert report["verdict"] == "PASS"
    assert any(check["assertion_id"] == "room_0.pickup_during_combat" for check in report["assertions"])


@pytest.mark.parametrize(("kind", "change", "assertion", "last_action"), [
    ("skill.cast", {"actionId": "other"}, "room_0.cast_0.confirmed", "cast_skill"),
    ("scene.dungeon_cleared", {"runId": 205}, "room_1.clear", "cast_skill"),
    ("inventory.pickup_confirmed", {"mapIndex": 101}, "room_1.pickup_confirmed", "press_binding"),
    ("scene.dungeon_returned", {"runId": 205}, "returned", "return_to_town"),
])
def test_dungeon_stops_on_wrong_event_identity(kind, change, assertion, last_action):
    ctx = Fixture((kind, change))
    report = asyncio.run(dungeon.test(ctx, TWO_ROOMS))
    assert report["verdict"] == "INCONCLUSIVE"
    assert report["assertions"][-1]["assertion_id"] == assertion
    assert ctx.actions[-1]["kind"] == last_action


def test_dungeon_rejects_wrong_character_before_dispatch():
    ctx = Fixture(wrong_character=True)
    report = asyncio.run(dungeon.test(ctx, TWO_ROOMS))
    assert report["verdict"] == "ERROR"
    assert ctx.actions == []


def test_dungeon_checks_clear_observation_before_entering():
    ctx = Fixture()
    ctx.target_description = {**ctx.target_description, "event_kinds": dungeon.EVENTS - {"scene.dungeon_cleared"}}
    report = asyncio.run(dungeon.test(ctx, TWO_ROOMS))
    assert report["verdict"] == "INCONCLUSIVE"
    assert report["assertions"][-1]["actual"] == ["scene.dungeon_cleared"]
    assert ctx.actions == []


def test_goal_requires_evidence_from_this_execution():
    registry = Registry()
    dungeon.register(registry)
    spec = registry.get("goal", dungeon.REF)
    assert asyncio.run(spec.check_goal(Fixture(), TWO_ROOMS, []))["completion"] == "unknown"
    assert asyncio.run(spec.execute(Fixture(), TWO_ROOMS))["completion"] == "satisfied"


def test_context_transition_cannot_switch_character_or_dungeon_run():
    def context(scene, character="QA", run=204):
        return {"target": {"client_instance_id": "client"},
                "context_identity": {"scene": scene, "character": character, "dungeon_run_id": run}}

    assert dungeon.allow_transition(context("dungeon_select"), context("dungeon"))
    assert dungeon.allow_transition(context("dungeon"), context("dungeon"))
    assert dungeon.allow_transition(context("dungeon"), context("town"))
    assert not dungeon.allow_transition(context("dungeon"), context("dungeon", run=205))
    assert not dungeon.allow_transition(context("dungeon"), context("town", character="Other"))


class WaypointFixture(Fixture):
    entry_room = 102
    sample_valid_until = staticmethod(Execution.sample_valid_until)
    target_description = {**Fixture.target_description, "sampling_freshness": True}

    def __init__(self, positions, *, interrupted=False, wrong_map=False):
        super().__init__()
        self.positions = positions
        self.interrupted = interrupted
        self.wrong_map = wrong_map

    async def observe(self, fields, *, max_age_ms, freshness_fields):
        assert max_age_ms == 0 and freshness_fields == dungeon.POSE_FIELDS
        sample, _ = await self.scene_state(fields)
        index = sum(action["kind"] == "move" for action in self.actions)
        position = self.positions[min(index, len(self.positions) - 1)]
        values = {path: {"availability": "known", "value": value}
                  for path, value in sample["values"].items()}
        values[dungeon.CINEMATIC] = {"availability": "unknown"}
        values[dungeon.POSE_FIELDS[0]] = (
            {"availability": "stale"} if position is None else
            {"availability": "known", "value": dict(zip(("x", "y"), position))}
        )
        values[dungeon.POSE_FIELDS[1]] = {"availability": "known", "value": False}
        return {"fields": values, "_received_perf_counter": perf_counter(),
                "_freshness_capture_age_upper_bound_ms": None if position is None else 2}, f"pose:{index}"

    async def native_action(self, body, *, registration, sample_valid_until):
        if body["kind"] != "move":
            return await super().native_action(body, registration=registration, sample_valid_until=sample_valid_until)
        assert registration is dungeon.BEHAVIOR_REGISTRATION and perf_counter() < sample_valid_until
        self.actions.append(body)
        if self.wrong_map:
            self.room = 103
        return SimpleNamespace(
            receipt={"status": "dispatched", "detail": {"released": True, "releaseInterrupted": self.interrupted}},
            evidence_ref=f"move:{len(self.actions)}",
        )


def waypoint_case(ctx, target=(790, 245)):
    params = deepcopy(TWO_ROOMS)
    params["rooms"] = [{"map_index": 102, "skill_ids": [], "pickup": [],
                        "combat_inputs": [{"waypoint": {"x": target[0], "y": target[1]}}, {"skill_id": 4}]}]
    jsonschema.validate(params, dungeon.PARAMETERS)
    return asyncio.run(dungeon.test(ctx, params))


def test_waypoint_recovers_run35_reverse_displacement_without_weakening_clear_evidence():
    ctx = WaypointFixture([(558, 245), (506, 245), (574, 245), (792, 245)])
    report = waypoint_case(ctx)
    assert report["verdict"] == "PASS"
    assert [(item["direction"], item["durationMs"]) for item in ctx.actions if item["kind"] == "move"] == [
        ("right", 1547), ("right", 1893), ("right", 1440),
    ]
    for suffix in ("waypoint_reached", "clear", "pickup_confirmed", "card_confirmed", "returned"):
        assert any(a["assertion_id"].endswith(suffix) for a in report["assertions"])


@pytest.mark.parametrize(("positions", "interrupted", "wrong_map", "moves"), [
    ([None], False, False, 0),
    ([(558, 245), None], False, False, 1),
    ([(558, 245)], True, False, 1),
    ([(558, 245)], False, True, 1),
    ([(558, 245)], False, False, 2),
])
def test_waypoint_stops_with_no_fresh_progress_or_same_room(positions, interrupted, wrong_map, moves):
    ctx = WaypointFixture(positions, interrupted=interrupted, wrong_map=wrong_map)
    ctx.scene, ctx.room = "dungeon", 102
    run = dungeon.DungeonRun(ctx, TWO_ROOMS)
    run.run_id, run.room = 204, 102
    with pytest.raises(dungeon.Unconfirmed):
        asyncio.run(run.waypoint("fixture", {"x": 790, "y": 245}))
    assert len(ctx.actions) == moves


def test_waypoint_already_at_target_sends_no_movement():
    ctx = WaypointFixture([(792, 245)])
    assert waypoint_case(ctx)["verdict"] == "PASS"
    assert not any(action["kind"] == "move" for action in ctx.actions)


def test_waypoint_uses_independent_position_after_native_stop(monkeypatch):
    class NativeStopFixture(WaypointFixture):
        async def observe(self, fields, *, max_age_ms, freshness_fields):
            observation, ref = await super().observe(fields, max_age_ms=max_age_ms,
                                                     freshness_fields=dungeon.POSE_FIELDS)
            if self.actions:
                assert freshness_fields == (dungeon.POSE_FIELDS[0],)
                observation["fields"][dungeon.POSE_FIELDS[1]]["value"] = True
            return observation, ref

        async def native_action(self, body, **kwargs):
            receipt = await super().native_action(body, **kwargs)
            receipt.receipt["detail"]["movement_observation"] = {
                "stableAfterRelease": True, "after": {"x": 792.4, "y": 245.2},
            }
            return receipt

    async def unexpected_wait(_duration):
        pytest.fail("A matching fresh position should not wait for the legacy motion window")

    monkeypatch.setattr(dungeon.asyncio, "sleep", unexpected_wait)
    ctx = NativeStopFixture([(558, 245), (792, 245)])
    ctx.scene, ctx.room = "dungeon", 102
    run = dungeon.DungeonRun(ctx, TWO_ROOMS)
    run.run_id, run.room = 204, 102
    asyncio.run(run.waypoint("fixture", {"x": 790, "y": 245}))
    assert [action["kind"] for action in ctx.actions] == ["move"]
    assert len(run.assertions[-2]["evidence_refs"]) == 3


def test_waypoint_consumes_negotiated_dungeon_position_push_without_forcing_another_sample():
    class PushFixture(WaypointFixture):
        target_description = {**WaypointFixture.target_description, "dungeon_position_after_stop": True}

        async def observe(self, fields, *, max_age_ms, freshness_fields):
            assert not self.actions
            return await super().observe(fields, max_age_ms=max_age_ms, freshness_fields=freshness_fields)

        async def native_action(self, body, **kwargs):
            action = await super().native_action(body, **kwargs)
            action.accepted_cursor = 41
            action.submitted_at = perf_counter() - .12
            action.receipt.update(actionId="push-move", status="observed")
            action.receipt["detail"].update(heldMs=100, movement_observation={
                "stopSource": dungeon.NATIVE_DUNGEON_STOP, "stableAfterRelease": True,
                "after": {"x": 792.2, "y": 245}, "dungeonNativeStop": {"confirmationTickMs": 5000},
            })
            return action

        async def wait_action_event(self, action, kind, *, timeout_ms):
            assert kind == dungeon.DUNGEON_POSITION_AFTER_STOP and timeout_ms == 100
            return {"kind": kind, "eventSeq": 42, "data": {
                **self.identity, "actionId": action.receipt["actionId"], "source": dungeon.NATIVE_DUNGEON_STOP,
                "settled": True, "stopTickMs": 5000, "sampleTickMs": 5003,
                "position": {"x": 792.2, "y": 245},
            }}, 120, "evidence:independent-native-pose"

    ctx = PushFixture([(750, 245)])
    ctx.scene, ctx.room = "dungeon", 102
    run = dungeon.DungeonRun(ctx, TWO_ROOMS)
    run.run_id, run.room = 204, 102
    asyncio.run(run.waypoint("fixture", {"x": 790, "y": 245}))
    assert [action["kind"] for action in ctx.actions] == ["move"]
    assert "evidence:independent-native-pose" in run.assertions[-1]["evidence_refs"]


def test_waypoint_can_outlast_initial_skill_displacement_without_sending_an_input(monkeypatch):
    class DisplacementFixture(WaypointFixture):
        samples = 0

        async def observe(self, fields, *, max_age_ms, freshness_fields):
            self.samples += 1
            observation, ref = await super().observe(fields, max_age_ms=max_age_ms,
                                                     freshness_fields=freshness_fields)
            observation["fields"][dungeon.POSE_FIELDS[1]]["value"] = self.samples < 4
            return observation, ref

    async def controlled_wait(duration):
        assert not ctx.actions and duration == .4

    monkeypatch.setattr(dungeon.asyncio, "sleep", controlled_wait)
    ctx = DisplacementFixture([(792, 245)])
    ctx.scene, ctx.room = "dungeon", 102
    run = dungeon.DungeonRun(ctx, TWO_ROOMS)
    run.run_id, run.room = 204, 102
    asyncio.run(run.waypoint("fixture", {"x": 790, "y": 245}))
    assert ctx.samples == 4 and not ctx.actions
    assert [check["assertion_id"] for check in run.assertions if ".recheck_" in check["assertion_id"]] == [
        "fixture.waypoint_0.recheck_1", "fixture.waypoint_0.recheck_2", "fixture.waypoint_0.recheck_3",
    ]


def test_waypoint_retries_a_temporarily_stale_pose_in_the_same_room():
    class StalePoseFixture(WaypointFixture):
        samples = 0

        async def observe(self, fields, *, max_age_ms, freshness_fields):
            self.samples += 1
            self.positions = [None if self.samples == 1 else (792, 245)]
            return await super().observe(fields, max_age_ms=max_age_ms, freshness_fields=freshness_fields)

    ctx = StalePoseFixture([None])
    ctx.scene, ctx.room = "dungeon", 102
    run = dungeon.DungeonRun(ctx, TWO_ROOMS)
    run.run_id, run.room = 204, 102
    asyncio.run(run.waypoint("fixture", {"x": 790, "y": 245}))
    assert ctx.samples == 2 and not ctx.actions


def test_waypoint_rejects_driver_without_sample_age_before_entry():
    ctx = WaypointFixture([(792, 245)])
    ctx.target_description = Fixture.target_description
    report = waypoint_case(ctx)
    assert report["verdict"] == "INCONCLUSIVE"
    assert report["assertions"][-1]["assertion_id"] == "waypoint_sampling"
    assert ctx.actions == []


def test_combat_waypoint_can_explicitly_use_fresh_in_motion_position():
    class ActiveCombatFixture(WaypointFixture):
        async def observe(self, fields, *, max_age_ms, freshness_fields):
            assert freshness_fields == (dungeon.POSE_FIELDS[0],)
            observation, ref = await super().observe(fields, max_age_ms=max_age_ms,
                                                     freshness_fields=dungeon.POSE_FIELDS)
            observation["fields"][dungeon.POSE_FIELDS[1]]["value"] = True
            return observation, ref

    ctx = ActiveCombatFixture([(700, 245), (791, 245)])
    ctx.scene, ctx.room = "dungeon", 102
    run = dungeon.DungeonRun(ctx, TWO_ROOMS)
    run.run_id, run.room = 204, 102
    asyncio.run(run.waypoint("combat", {"x": 790, "y": 245, "allow_in_motion": True}))
    assert [action["kind"] for action in ctx.actions] == ["move"]
    assert run.assertions[-2]["expected"]["position_required"] == "fresh"


def test_waypoint_refuses_to_move_during_cinematic():
    ctx = WaypointFixture([(558, 245)])
    ctx.scene, ctx.room, ctx.cinematic = "dungeon", 102, 14903
    run = dungeon.DungeonRun(ctx, TWO_ROOMS)
    run.run_id, run.room = 204, 102
    with pytest.raises(dungeon.Unconfirmed):
        asyncio.run(run.waypoint("fixture", {"x": 790, "y": 245}))
    assert ctx.actions == []


@pytest.mark.parametrize(("gap", "failed_room"), [(False, False), (True, False), (False, True)])
def test_room_pickup_subscription_keeps_early_ack_and_closes_scoped_subscription(gap, failed_room):
    class SubscribedFixture(Fixture):
        collect_scene_events = Execution.collect_scene_events

        def __init__(self):
            super().__init__()
            self.target = {"client_instance_id": "fixture", "environment_id": "test"}
            self.deadline = perf_counter() + 5
            self.runtime = SimpleNamespace(client=self)
            self.opened = {}
            self.closed = []
            self.saved_events = []
            self.pickup_waits = []

        def guard(self):
            pass

        def save(self, kind, data):
            self.saved_events.append((kind, data))
            return f"sub-evidence:{len(self.saved_events)}"

        async def subscribe(self, target, *, kinds, data, cursor, deadline):
            assert target == self.target and kinds == (dungeon.PICKUP_ACK,)
            assert "dungeonId" not in data  # Real ACKs do not project this field.
            subscription = str(data["mapIndex"])
            self.opened[subscription] = (data, cursor)
            return subscription

        async def drain_events(self, target, subscription):
            data, cursor = self.opened[subscription]
            if gap:
                return [{"kind": "events.gap", "data": {"reason": "native_event_cursor_expired"}}]
            events = [{**event, "subscriptionId": subscription} for event in self.events
                      if event["kind"] == dungeon.PICKUP_ACK and event["eventSeq"] > cursor
                      and dungeon.matches(data, event["data"])]
            wrong = {"kind": dungeon.PICKUP_ACK, "eventSeq": cursor + 1, "subscriptionId": subscription,
                     "data": {**data, "runId": 205}}
            return [wrong, *events, *events]

        async def unsubscribe(self, target, subscription, *, deadline):
            self.closed.append(subscription)

        async def native_action(self, body, **kwargs):
            result = await super().native_action(body, **kwargs)
            if failed_room and body["kind"] == "move":
                result.receipt["detail"]["releaseInterrupted"] = True
            return result

        async def wait_scene_event(self, kind, data, cursor, **kwargs):
            if kind == dungeon.PICKUP_ACK:
                self.pickup_waits.append((data["mapIndex"], cursor))
            return await super().wait_scene_event(kind, data, cursor, **kwargs)

    ctx = SubscribedFixture()
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0]["combat_inputs"] = [{"pickup": "if_available"}, {"pickup": "if_available"}]
    params["rooms"][1].pop("pickup")
    report = asyncio.run(dungeon.test(ctx, params))
    if failed_room:
        assert report["verdict"] == "INCONCLUSIVE" and ctx.closed == ["101"]
        assert len([kind for kind, _ in ctx.saved_events if kind == "scene_event"]) == 2
        assert all(a["kind"] not in {"select_clear_card", "return_to_town"} for a in ctx.actions)
        return
    assert report["verdict"] == "PASS"
    assert ctx.closed == ["101", "102"]
    assert [a.get("bindingId") for a in ctx.actions].count("I05") == 2
    assert [a["kind"] for a in ctx.actions].count("select_clear_card") == 1
    assert [a["kind"] for a in ctx.actions].count("return_to_town") == 1
    if gap:
        assert ctx.pickup_waits[0] == (101, ctx.opened["101"][1])
        assert any(kind == "scene_subscription_gap" for kind, _ in ctx.saved_events)
    else:
        assert not ctx.pickup_waits
        archived = [event for kind, event in ctx.saved_events if kind == "scene_event"]
        assert len(archived) == 2
        assert all(event["requested_data"]["mapIndex"] == 101 for event in archived)


def test_waypoint_accepts_late_native_ready_for_the_planned_next_room():
    class DelayedRoomFixture(WaypointFixture):
        async def wait_scene_event(self, kind, data, cursor, *, timeout_ms):
            assert kind == "scene.room_ready" and cursor == 10 and timeout_ms == 100
            assert data == {"scene": "dungeon", "character": "QA", "dungeonId": 3, "runId": 204, "mapIndex": 103}
            return {"kind": kind, "data": data, "eventSeq": 12}, "evidence:late-room-ready"

    ctx = DelayedRoomFixture([(500, 245)])
    ctx.scene, ctx.room = "dungeon", 102
    run = dungeon.DungeonRun(ctx, TWO_ROOMS)
    run.run_id, run.room, run.early_room, run.cursor = 204, 102, 103, 10
    with pytest.raises(dungeon.RoomAdvanced):
        asyncio.run(run.waypoint("door", {"x": 790, "y": 245}))
    assert len(ctx.actions) == 2
    assert run.cursor < 12 and run.assertions[-1]["evidence_refs"] == ["evidence:late-room-ready"]


def test_active_combat_waypoint_tries_one_depth_detour_after_knockback():
    class KnockbackFixture(WaypointFixture):
        async def observe(self, fields, *, max_age_ms, freshness_fields):
            assert freshness_fields == (dungeon.POSE_FIELDS[0],)
            return await super().observe(fields, max_age_ms=max_age_ms, freshness_fields=dungeon.POSE_FIELDS)

    ctx = KnockbackFixture([(558, 245), (329, 245), (329, 276), (770, 276), (770, 245)])
    ctx.scene, ctx.room = "dungeon", 102
    run = dungeon.DungeonRun(ctx, TWO_ROOMS)
    run.run_id, run.room = 204, 102
    asyncio.run(run.waypoint("boss", {"x": 790, "y": 245, "allow_in_motion": True, "tolerance_x": 58,
                                     "tolerance_y": 20, "max_moves": 9}))
    assert [action["direction"] for action in ctx.actions] == ["right", "down", "right", "up"]
    assert run.assertions[-1]["actual"] == (770, 245)


class GroundPickupFixture(WaypointFixture):
    target_description = {**WaypointFixture.target_description, "semantic_reads": [
        *WaypointFixture.target_description["semantic_reads"], dungeon.GROUND_ITEMS,
    ]}

    def __init__(self, snapshots, *, positions=((0, 0), (30, 0)), ack=True, modal=None):
        super().__init__(positions)
        self.snapshots = iter(snapshots)
        self.ground_reads = 0
        self.ground_evidence = []
        self.pickup_waits = []
        self.ack = ack
        self.modal = modal

    async def scene_state(self, fields):
        sample, ref = await super().scene_state(fields)
        if "/modal" in fields:
            sample["values"]["/modal"] = self.modal
        return sample, ref

    def save(self, kind, data):
        if kind == "ground_pickup":
            self.ground_evidence.append(data)
        return super().save(kind, data)

    async def native_query(self, method, params):
        if params["name"] != dungeon.GROUND_ITEMS:
            return await super().native_query(method, params)
        assert method == "semantic.read" and params["args"] == {"expectedRunId": 204, "expectedMapIndex": 102}
        self.ground_reads += 1
        data = next(self.snapshots)
        return {"runId": 204, "mapIndex": 102, "character": "QA", "captureAgeUpperBoundMs": 2,
                "coverage": "complete", "source": "client_dungeon_ground_objects", **data}, "ground-items"

    async def native_action(self, body, **kwargs):
        result = await super().native_action(body, **kwargs)
        if body["kind"] == "press_binding" and not self.ack:
            self.events.pop()
        return result

    @asynccontextmanager
    async def collect_scene_events(self, kind, data, cursor):
        received = []
        yield received
        received.extend(event for event in self.events if event["kind"] == kind
                        and event["eventSeq"] > cursor and dungeon.matches(data, event["data"]))

    async def wait_scene_event(self, kind, data, cursor, **kwargs):
        if kind == dungeon.PICKUP_ACK:
            self.pickup_waits.append(len(self.actions))
        return await super().wait_scene_event(kind, data, cursor, **kwargs)


def ground_item(key, x=30, y=0, *, candidate=True):
    return {"groundKey": key, "position": {"x": x, "y": y},
            "itemId": 1, "count": 1, "candidate": candidate}


def ground_snapshot(*items, selected=None):
    return {"items": list(items), "pickupSelection": {
        "status": "selected" if selected is not None else "none", "groundKey": selected,
    }}


@pytest.mark.parametrize("remains", [False, True])
def test_dynamic_boss_collects_distant_loot_and_rechecks_remaining_ground(remains):
    class BossGroundFixture(GroundPickupFixture):
        async def scene_state(self, fields):
            sample, ref = await super().scene_state(fields)
            if dungeon_combat.VISIT in fields:
                sample["values"][dungeon_combat.VISIT] = 9
            return sample, ref

    item = ground_item(4, x=146)
    pickup = {"items": [item]}
    snapshots = [pickup, pickup, *([pickup, pickup] if remains else [ground_snapshot()])]
    ctx = BossGroundFixture(snapshots,
                            positions=[(0, 0), (146, 0), (146, 0)])
    ctx.scene, ctx.room = "dungeon", 102
    run = dungeon_combat.DynamicRun(ctx, TWO_ROOMS, None)
    run.run_id, run.room, run.room_visit = 204, 102, 9

    async def collect():
        await run.collect_room_ground("boss", {"ground_pickup": {"max_distance": 120}}, final=True)

    if remains:
        with pytest.raises(dungeon.Unconfirmed):
            asyncio.run(collect())
    else:
        asyncio.run(collect())
    assert [action["kind"] for action in ctx.actions] == ["move", "press_binding"]
    assert ctx.actions[0]["direction"] == "right"
    assert run.assertions[-1]["outcome"] == ("unknown" if remains else "satisfied")


def test_ground_approach_uses_the_independent_push_after_native_stop():
    class GroundStopFixture(GroundPickupFixture):
        target_description = {**GroundPickupFixture.target_description, "dungeon_position_after_stop": True}

        async def observe(self, *args, **kwargs):
            assert all(action["kind"] != "move" for action in self.actions)
            return await super().observe(*args, **kwargs)

        async def native_action(self, body, **kwargs):
            action = await super().native_action(body, **kwargs)
            if body["kind"] == "move":
                action.accepted_cursor = 41
                action.submitted_at = perf_counter() - .12
                action.receipt.update(actionId="ground-move", status="observed")
                action.receipt["detail"].update(heldMs=100, movement_observation={
                    "stopSource": dungeon.NATIVE_DUNGEON_STOP, "stableAfterRelease": True,
                    "after": {"x": 30, "y": 0}, "dungeonNativeStop": {"confirmationTickMs": 8},
                })
            return action

        async def wait_action_event(self, action, kind, *, timeout_ms):
            assert kind == dungeon.DUNGEON_POSITION_AFTER_STOP and timeout_ms == 100
            return {"kind": kind, "eventSeq": 42, "data": {
                **self.identity, "actionId": action.receipt["actionId"], "source": dungeon.NATIVE_DUNGEON_STOP,
                "settled": True, "stopTickMs": 8, "sampleTickMs": 11, "position": {"x": 30, "y": 0},
            }}, 24, "evidence:ground-native-pose"

    item = ground_item(4)
    ctx = GroundStopFixture([{"items": [item]}] * 2)
    assert ground_case(ctx)["verdict"] == "PASS"
    assert [action["kind"] for action in ctx.actions].count("press_binding") == 1
    assert "evidence:ground-native-pose" in ctx.ground_evidence[-1]["evidence_refs"]


def test_ground_approach_collects_a_pickup_during_movement_without_attacking():
    class AutomaticPickupFixture(GroundPickupFixture):
        async def native_action(self, body, **kwargs):
            action = await super().native_action(body, **kwargs)
            if body["kind"] == "move":
                self.publish(dungeon.PICKUP_ACK, evidence="client_ground_pickup_ack")
            return action

    ctx = AutomaticPickupFixture([{"items": [ground_item(4)]}, ground_snapshot()])
    assert ground_case(ctx)["verdict"] == "PASS"
    assert not any(action["kind"] == "press_binding" for action in ctx.actions)
    assert ctx.ground_evidence[-1]["status"] == "room_pickup_during_approach"


def ground_case(ctx, *, combat_pickups=0):
    params = deepcopy(TWO_ROOMS)
    room = {"map_index": 102, "skill_ids": [4]}
    if combat_pickups:
        room["combat_inputs"] = [{"pickup": "if_available", "duration_ms": 1300}] * combat_pickups
    else:
        room["ground_pickup"] = {"max_distance": 90}
    params["rooms"] = [room]
    assert dungeon.validate_route(params)
    jsonschema.validate(params, dungeon.PARAMETERS)
    return asyncio.run(dungeon.test(ctx, params))


def test_optional_combat_pickup_uses_one_short_press_for_same_ground_key_without_ack():
    snapshot = {"items": [ground_item(4, x=6)]}
    ctx = GroundPickupFixture([snapshot] * 3, positions=[(0, 0)], ack=False)
    assert ground_case(ctx, combat_pickups=2)["verdict"] == "INCONCLUSIVE"
    assert [action["durationMs"] for action in ctx.actions if action["kind"] == "press_binding"] == [40]
    assert ctx.ground_reads == 3
    assert [item["status"] for item in ctx.ground_evidence] == ["coordinate_input_released", "no_candidate"]


def test_optional_combat_pickup_skips_empty_ground_without_pressing():
    ctx = GroundPickupFixture([ground_snapshot()], positions=[(0, 0)])
    assert ground_case(ctx, combat_pickups=1)["verdict"] == "INCONCLUSIVE"
    assert not any(action["kind"] == "press_binding" for action in ctx.actions)


@pytest.mark.parametrize("ack", [False, True])
def test_ground_pickup_ties_by_entity_and_collects_room_ack_without_serial_wait(ack):
    first = ground_snapshot(ground_item(5), ground_item(4), ground_item(1, x=4, candidate=False))
    second = ground_snapshot(ground_item(4), selected=4)
    ctx = GroundPickupFixture([first, second], ack=ack)
    result = ground_case(ctx)
    assert [action["kind"] for action in ctx.actions] == [
        "select_dungeon", "enter_selected_dungeon", "cast_skill", "move", "press_binding",
        "select_clear_card", "return_to_town",
    ]
    assert result["verdict"] == ("PASS" if ack else "INCONCLUSIVE")
    assert ctx.ground_evidence[-1]["ground_key"] == 4
    assert ctx.ground_evidence[-1]["status"] == "input_released"
    assert ctx.pickup_waits == ([] if ack else [5])
    assert ctx.ground_reads == 2


@pytest.mark.parametrize(("snapshots", "modal", "expected", "moves"), [
    ([ground_snapshot()], None, "empty", 0),
    ([{"items": []}], None, "empty", 0),
    ([{**ground_snapshot(), "coverage": "partial"}], None, "unknown", 0),
    ([{"items": [], "captureAgeUpperBoundMs": 600}], None, "unknown", 0),
    ([{"items": [ground_item(4)]}], "popup", "unknown", 0),
    ([{"items": [ground_item(4)], "pickupSelection": {"status": "selected", "groundKey": True}}],
      None, "selection_unknown", 0),
    ([ground_snapshot(ground_item(4)), {"items": [ground_item(4)], "coverage": "partial"}],
      None, "coordinate_unconfirmed", 1),
    ([ground_snapshot(ground_item(4)), ground_snapshot(ground_item(4))], None, "selection_unconfirmed", 1),
    ([ground_snapshot(ground_item(4)), ground_snapshot(ground_item(4), selected=5)], None, "selection_unconfirmed", 1),
    ([ground_snapshot(ground_item(4)), ground_snapshot(ground_item(5), selected=5)], None, "candidate_unconfirmed", 1),
    ([ground_snapshot(ground_item(4)), ground_snapshot(ground_item(4, x=36), selected=4)], None, "candidate_unconfirmed", 1),
])
def test_ground_pickup_skips_unproven_approach_and_preserves_settlement(snapshots, modal, expected, moves):
    ctx = GroundPickupFixture(snapshots, modal=modal)
    result = ground_case(ctx)
    assert result["verdict"] == "INCONCLUSIVE"
    assert ctx.ground_evidence[-1]["status"] == expected
    kinds = [action["kind"] for action in ctx.actions]
    assert "press_binding" not in kinds
    assert kinds.count("move") == moves
    assert kinds[-2:] == ["select_clear_card", "return_to_town"]


def test_ground_pickup_prefers_native_selection_over_a_nearer_discovery_candidate():
    nearer = ground_item(3, x=4)
    selected = ground_item(7, x=10)
    ctx = GroundPickupFixture([ground_snapshot(nearer, selected, selected=7)] * 2)
    assert ground_case(ctx)["verdict"] == "PASS"
    assert ctx.ground_evidence[-1]["ground_key"] == 7
    assert not any(action["kind"] == "move" for action in ctx.actions)


@pytest.mark.parametrize(("diagonal", "positions", "directions"), [
    (False, [(0, 0), (0, 30), (30, 30)], ["down", "right"]),
    (True, [(0, 0), (30, 25)], ["down_right"]),
])
def test_ground_pickup_uses_bounded_approach_and_rechecks_selection(diagonal, positions, directions):
    item = ground_item(4, x=30, y=30)
    snapshots = [ground_snapshot(item)] * len(directions) + [ground_snapshot(item, selected=4)]
    ctx = GroundPickupFixture(snapshots, positions=positions)
    ctx.target_description = {**ctx.target_description, "diagonal_movement": diagonal}
    assert ground_case(ctx)["verdict"] == "PASS"
    assert [action["direction"] for action in ctx.actions if action["kind"] == "move"] == directions
    assert sum(action["kind"] == "press_binding" for action in ctx.actions) == 1
    assert ctx.ground_reads == len(directions) + 1


@pytest.mark.parametrize(("selector", "ack"), [(None, True), ("unknown", True), ("unknown", False)])
def test_coordinate_pickup_uses_one_short_x_and_only_room_ack_counts(selector, ack):
    snapshot = {"items": [ground_item(4)]}
    if selector is not None:
        snapshot["pickupSelection"] = {"status": selector, "groundKey": None}
    ctx = GroundPickupFixture([snapshot, snapshot], ack=ack)
    assert ground_case(ctx)["verdict"] == ("PASS" if ack else "INCONCLUSIVE")
    assert [action for action in ctx.actions if action["kind"] == "press_binding"] == [
        {"kind": "press_binding", "bindingId": "I05", "durationMs": 40},
    ]
    assert ctx.ground_reads == 2
    assert ctx.ground_evidence[-1]["status"] == "coordinate_input_released"


@pytest.mark.parametrize(("first", "second", "status"), [
    ({"items": [ground_item(4, x=5), ground_item(5, x=6)]}, None, "coordinate_unconfirmed"),
    ({"items": [ground_item(4, x=5)], "coverage": "partial"}, None, "coordinate_unconfirmed"),
    ({"items": [ground_item(4, x=5)]},
     {"items": [ground_item(4, x=5), ground_item(5, x=6)]}, "coordinate_unconfirmed"),
    ({"items": [ground_item(4, x=5)]},
     {"items": [ground_item(4, x=5), {"groundKey": 5, "position": None, "candidate": None}]},
     "coordinate_unconfirmed"),
    ({"items": [ground_item(4, x=5)]}, ground_snapshot(ground_item(4, x=5)), "selection_unconfirmed"),
    ({"items": [ground_item(4, x=5)]},
     ground_snapshot(ground_item(4, x=5), selected=5), "selection_unconfirmed"),
    ({"items": [ground_item(4, x=5)]}, {"items": [ground_item(4, x=7)]}, "candidate_unconfirmed"),
    ({"items": [ground_item(4, x=5)]}, {"items": [ground_item(4, x=6)]}, "coordinate_unconfirmed"),
])
def test_coordinate_pickup_refuses_ambiguity_partial_evidence_and_known_other_selection(first, second, status):
    snapshots = [first] if second is None else [first, second]
    ctx = GroundPickupFixture(snapshots, positions=[(0, 0)])
    assert ground_case(ctx)["verdict"] == "INCONCLUSIVE"
    assert ctx.ground_evidence[-1]["status"] == status
    assert not any(action["kind"] in {"move", "press_binding"} for action in ctx.actions)


def test_coordinate_pickup_refuses_to_press_after_an_unplanned_room_change():
    ctx = GroundPickupFixture([{"items": [ground_item(4)]}])
    ctx.wrong_map = True
    assert ground_case(ctx)["verdict"] == "INCONCLUSIVE"
    assert not any(action["kind"] == "press_binding" for action in ctx.actions)
    assert ctx.ground_reads == 1


@pytest.mark.parametrize(("last_point", "status"), [((29, 29), "coordinate_input_released"),
                                                    ((12, 22), "approach_unconfirmed")])
def test_coordinate_pickup_uses_at_most_two_corrections(last_point, status):
    snapshot = {"items": [ground_item(4, x=30, y=30)]}
    ctx = GroundPickupFixture([snapshot] * 3, positions=[(0, 0), (0, 22), last_point])
    report = ground_case(ctx)
    assert report["verdict"] == ("PASS" if status == "coordinate_input_released" else "INCONCLUSIVE")
    assert sum(action["kind"] == "move" for action in ctx.actions) == 2
    assert sum(action["kind"] == "press_binding" for action in ctx.actions) == (status == "coordinate_input_released")
    assert ctx.ground_evidence[-1]["status"] == status


class RoomClearFixture(Fixture):
    def __init__(self, *, when="before", released=True, scope=None, cinematic=None):
        super().__init__()
        self.target_description = {**self.target_description, "event_kinds": dungeon.EVENTS | {dungeon.ROOM_CLEAR},
                                   "actions": (*dungeon.ACTIONS, "press_key", "press_binding_chord")}
        if cinematic is not None:
            self.target_description["event_kinds"] |= {"scene.cinematic_started", "scene.cinematic_ended"}
        self.when = when
        self.released = released
        self.changed_scope = scope or {}
        self.interrupt_cinematic = cinematic
        self.cleared = asyncio.Event()
        self.interruptible = []
        self.staged = []

    def publish_clear(self):
        self.publish(dungeon.ROOM_CLEAR, evidence="client_native_room_clear", **self.changed_scope)
        self.cleared.set()

    async def wait_scene_event(self, kind, data, cursor, **kwargs):
        if kind != dungeon.ROOM_CLEAR:
            return await super().wait_scene_event(kind, data, cursor, **kwargs)
        if self.room == 101:
            await self.cleared.wait()
            # Bypass the fake's filter to verify the scenario applies it too.
            event = next(item for item in self.events if item["kind"] == kind)
            return event, "room-clear-push"
        await asyncio.Future()

    async def native_action(self, body, *, interrupt_on=None, **kwargs):
        if interrupt_on is not None:
            self.interruptible.append((self.room, body["kind"], body.get("bindingId"), body.get("bindingIds")))
            if self.room == 101 and self.when == "held" and body.get("bindingId") == "I05":
                self.actions.append(body)
                self.publish_clear()
                if self.interrupt_cinematic is not None:
                    self.cinematic = self.interrupt_cinematic
                    self.publish("scene.cinematic_started", cinematicId=self.cinematic)
                assert await interrupt_on
                return SimpleNamespace(interrupted=True, evidence_ref="stopped-original",
                    receipt={"actionId": "held-x", "status": "failed",
                             "detail": {"released": self.released, "releaseInterrupted": not self.released}})
            if self.room == 101 and self.when == "queued" and body.get("bindingId") == "I05":
                self.publish_clear()
                assert await interrupt_on
                return SimpleNamespace(interrupted=True, evidence_ref="suppressed-original",
                    receipt={"actionId": "queued-x", "status": "rejected", "detail": {"notExecuted": True}})
        result = await super().native_action(body, **kwargs)
        if interrupt_on is not None and self.room == 101 and self.when == "cast" and body["kind"] == "cast_skill":
            self.publish_clear()
            assert await interrupt_on
            result.interrupted = True
        if body["kind"] == "enter_selected_dungeon" and self.when == "before":
            self.publish_clear()
            if self.changed_scope.get("mapIndex") == 101:
                self.events[-1]["eventSeq"] = next(item["eventSeq"] for item in self.events
                                                  if item["kind"] == "scene.room_ready")
        return result


def test_room_clear_replay_skips_attacks_and_keeps_last_exit_staging_waypoint(monkeypatch):
    async def waypoint(self, label, spec):
        self.ctx.staged.append((self.room, spec["x"]))

    monkeypatch.setattr(dungeon.DungeonRun, "waypoint", waypoint)
    ctx = RoomClearFixture()
    ctx.target_description["sampling_freshness"] = True
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0]["combat_inputs"] = [
        {"waypoint": {"x": 900, "y": 225}}, {"binding": "I05", "duration_ms": 80},
        {"waypoint": {"x": 1110, "y": 227}},
    ]
    report = asyncio.run(dungeon.test(ctx, params))
    assert report["verdict"] == "PASS"
    assert ctx.staged == [(101, 1110)]
    assert [body["skillId"] for body in ctx.actions if body["kind"] == "cast_skill"] == [4]
    assert any(a["assertion_id"] == "room_0.room_cleared" for a in report["assertions"])


@pytest.mark.parametrize("released", [False, True])
def test_room_clear_interrupts_held_attack_but_requires_original_release(released):
    ctx = RoomClearFixture(when="held", released=released)
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0]["combat_inputs"] = [{"binding": "I05", "duration_ms": 1000}, {"skill_id": 13}]
    report = asyncio.run(dungeon.test(ctx, params))
    assert report["verdict"] == ("PASS" if released else "INCONCLUSIVE")
    moves = [body for body in ctx.actions if body["kind"] == "move"]
    assert len(moves) == (1 if released else 0)
    assert [body["skillId"] for body in ctx.actions if body["kind"] == "cast_skill"] == ([11, 4] if released else [11])
    interrupted = next(a for a in report["assertions"] if a["assertion_id"].endswith(".interrupted"))
    assert interrupted["outcome"] == ("satisfied" if released else "unknown")


def test_room_clear_preserves_required_pickup_and_end_cinematic():
    ctx = RoomClearFixture(when="held", cinematic=14903)
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0].update(combat_end_cinematic={"id": 14903, "advance_key_index": 13, "max_advances": 1},
                             combat_inputs=[{"binding": "I05", "duration_ms": 1000}, {"pickup": True}])
    report = asyncio.run(dungeon.test(ctx, params))
    assert report["verdict"] == "PASS"
    assert [body["kind"] for body in ctx.actions][3:7] == ["press_binding", "press_key", "press_binding", "move"]
    assert ctx.interruptible.count((101, "press_binding", "I05", None)) == 1
    assert any(check["assertion_id"] == "room_0.deferred_pickup_0.pickup_confirmed"
               for check in report["assertions"])


@pytest.mark.parametrize("scope", [{"runId": 205}, {"mapIndex": 101}])
def test_unrelated_or_stale_room_clear_neither_stops_chords_nor_counts_as_evidence(scope):
    ctx = RoomClearFixture(scope=scope)
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0]["combat_inputs"] = [
        {"bindings": ["I04", "I05"], "duration_ms": 80},
        {"bindings": ["I04", "I03"], "duration_ms": 80},
    ]
    report = asyncio.run(dungeon.test(ctx, params))
    assert report["verdict"] == "PASS"
    first_room = [entry for entry in ctx.interruptible if entry[0] == 101]
    assert first_room == [(101, "cast_skill", None, None),
                          (101, "press_binding_chord", None, ["I04", "I05"])]
    assert not any(check["assertion_id"].endswith(".room_cleared") for check in report["assertions"])


def test_room_clear_is_recorded_in_a_room_without_attacks():
    ctx = RoomClearFixture()
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0]["skill_ids"] = []
    params["rooms"][0]["combat_inputs"] = [{"pickup": True}, {"binding": "I09", "duration_ms": 80}]
    report = asyncio.run(dungeon.test(ctx, params))
    assert report["verdict"] == "PASS"
    assert (101, "press_binding", "I05", None) not in ctx.interruptible
    assert (101, "press_binding", "I09", None) not in ctx.interruptible
    assert any(action.get("bindingId") == "I09" for action in ctx.actions)
    assert any(check["assertion_id"] == "room_0.room_cleared" for check in report["assertions"])


def test_room_clear_resumes_route_after_proven_queued_attack_suppression():
    ctx = RoomClearFixture(when="queued")
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0]["combat_inputs"] = [{"binding": "I05", "duration_ms": 1000}]
    report = asyncio.run(dungeon.test(ctx, params))
    assert report["verdict"] == "PASS"
    assert [body["kind"] for body in ctx.actions][3] == "move"
    assert any(check["assertion_id"] == "room_0.input_0.interrupted"
               and check["outcome"] == "satisfied" for check in report["assertions"])


def test_interrupted_cast_only_counts_with_its_independent_original_cast_event():
    ctx = RoomClearFixture(when="cast")
    report = asyncio.run(dungeon.test(ctx, TWO_ROOMS))
    assert report["verdict"] == "PASS"
    assert any(check["assertion_id"] == "room_0.cast_0.confirmed"
               and check["actual"]["data"]["skillId"] == 11 for check in report["assertions"])


class GroundPushFixture(GroundPickupFixture):
    def __init__(self, snapshots, *, dropped=(), clear=False, push_room=102):
        super().__init__(snapshots, positions=[(0, 0)])
        self.push_room = push_room
        self.entry_room = push_room
        self.target_description = {**self.target_description, "event_kinds": dungeon.EVENTS
                                   | {dungeon.GROUND_ADDED, dungeon.GROUND_UPDATED}
                                   | ({dungeon.ROOM_CLEAR} if clear else set())}
        self.dropped, self.clear = dropped, clear
        self.receive = None
        self.subscription_scopes = []
        self.clear_scopes = []
        self.clear_arrived = asyncio.Event()
        self.subscriber_closed = False

    def publish(self, kind, **data):
        if kind == "scene.room_ready":
            data["visitId"] = self.room + 1000
        return super().publish(kind, **data)

    @asynccontextmanager
    async def monitor_scene_events(self, kinds, data, cursor, receive):
        assert kinds == (dungeon.GROUND_ADDED, dungeon.GROUND_UPDATED)
        assert data == {"character": "QA", "dungeonId": 3, "runId": 204,
                        "mapIndex": self.room, "visitId": self.room + 1000}
        assert cursor == next(event["eventSeq"] for event in self.events if event["kind"] == "scene.room_ready")
        self.subscription_scopes.append(data)
        self.receive = receive
        try:
            yield
        finally:
            self.receive = None
            self.subscriber_closed = True

    async def native_query(self, method, params):
        if params["name"] != dungeon.GROUND_ITEMS:
            return await super().native_query(method, params)
        assert params["args"] == {"expectedRunId": 204, "expectedMapIndex": self.push_room}
        self.ground_reads += 1
        return {"runId": 204, "mapIndex": self.push_room, "character": "QA", "captureAgeUpperBoundMs": 2,
                "visitId": self.push_room + 1000, "coverage": "complete",
                "source": "client_dungeon_ground_objects", **next(self.snapshots)}, "ground-items"

    async def native_action(self, body, *, interrupt_on=None, **kwargs):
        if self.push_room == 101 and body["kind"] == "move" and body.get("durationMs") == 80:
            return await Fixture.native_action(self, body, **kwargs)
        receipt = await super().native_action(body, **kwargs)
        if body["kind"] == "cast_skill" and self.room == self.push_room:
            for kind, data in self.dropped:
                self.publish(kind, evidence="client_ground_added", **{"visitId": self.room + 1000, **data})
                assert self.receive is not None
                self.receive(self.events[-1], f"push:{kind}:{self.events[-1]['eventSeq']}")
            if self.clear:
                self.publish(dungeon.ROOM_CLEAR, evidence="client_room_cleared", visitId=self.room + 1000)
                self.clear_arrived.set()
            await asyncio.sleep(0)
        return receipt

    async def wait_scene_event(self, kind, data, cursor, **kwargs):
        if kind == dungeon.ROOM_CLEAR:
            self.clear_scopes.append(data)
            if data["mapIndex"] == self.push_room:
                await self.clear_arrived.wait()
        return await super().wait_scene_event(kind, data, cursor, **kwargs)


def test_negotiated_empty_ground_no_repeated_snapshot_across_optional_windows():
    ctx = GroundPushFixture([ground_snapshot()])
    assert ground_case(ctx, combat_pickups=3)["verdict"] == "INCONCLUSIVE"
    assert ctx.ground_reads == 1 and ctx.subscriber_closed
    assert not any(body["kind"] == "press_binding" for body in ctx.actions)


def test_ground_update_changes_cached_location_and_previous_visit_is_rejected():
    item = ground_item(4, x=6)
    snapshots = [ground_snapshot(), ground_snapshot(item, selected=4), ground_snapshot(item, selected=4)]
    ctx = GroundPushFixture(snapshots, dropped=[
        (dungeon.GROUND_ADDED, ground_item(9, x=5) | {"visitId": 999}),
        (dungeon.GROUND_ADDED, ground_item(4, x=120)),
        (dungeon.GROUND_UPDATED, item),
    ])
    result = ground_case(ctx, combat_pickups=3)
    assert result["verdict"] == "PASS"
    assert ctx.ground_reads == 3 and ctx.subscriber_closed
    assert sum(body["kind"] == "press_binding" for body in ctx.actions) == 1
    assert ctx.ground_evidence[-1]["ground_key"] == 4
    assert sum(ref.startswith("push:") for ref in result["evidence_refs"]) == 2


def test_known_ground_event_gap_reloads_once_without_turning_push_into_pickup_ack():
    ctx = GroundPushFixture([ground_snapshot(), ground_snapshot()], dropped=[("events.gap", {})])
    result = ground_case(ctx, combat_pickups=3)
    assert result["verdict"] == "INCONCLUSIVE"
    assert ctx.ground_reads == 2
    assert not any(body["kind"] == "press_binding" for body in ctx.actions)


def test_drop_buffered_before_clear_gets_one_pickup_before_door_waypoint(monkeypatch):
    item = ground_item(4, x=6)
    ctx = GroundPushFixture([ground_snapshot(), ground_snapshot(item, selected=4), ground_snapshot(item, selected=4)],
                            dropped=[(dungeon.GROUND_ADDED, item)], clear=True, push_room=101)
    order = []

    async def waypoint(self, label, spec):
        order.extend(body["kind"] for body in self.ctx.actions)
        order.append("waypoint")

    monkeypatch.setattr(dungeon.DungeonRun, "waypoint", waypoint)
    params = deepcopy(TWO_ROOMS)
    params["rooms"][0]["combat_inputs"] = [
        {"pickup": "if_available"}, {"binding": "I05", "duration_ms": 950},
        {"waypoint": {"x": 1110, "y": 227}},
    ]
    params["rooms"][1].pop("pickup")
    result = asyncio.run(dungeon.test(ctx, params))
    assert result["verdict"] == "PASS"
    assert ctx.clear_scopes[0]["visitId"] == 1101
    assert ctx.ground_evidence[-1]["step"] == "room_0.post_clear_pickup"
    assert order[-2:] == ["press_binding", "waypoint"]
    assert ctx.actions[4]["kind"] == "move"
    assert sum(body["kind"] == "press_binding" for body in ctx.actions) == 1
