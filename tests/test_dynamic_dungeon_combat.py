import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
from time import monotonic, perf_counter
from types import SimpleNamespace

import pytest

from game_automation_framework.contracts import ApiFault
from game_automation_framework.ports import ModelFault, ModelReply, PlannerPolicy
from game_automation_framework.runtime.service import Execution
from game_automation_framework.game_packages.dnf.scenarios import dungeon, dungeon_combat as combat


def enemy(name, x, y=0, *, dead=False):
    return {"enemyId": name, "position": {"x": x, "y": y}, "status": "dead" if dead else "alive",
            "settlement": "confirmed" if dead else "unknown"}


class RoomFixture:
    generate_model = Execution.generate_model
    model_policy = Execution.model_policy

    def __init__(self, decide, rows):
        self.run_visit = 13
        self.scope = {"character": "QA", "runId": 2, "dungeonId": 3, "mapIndex": 8, "visitId": self.run_visit}
        self.position = {"x": 0, "y": 0}
        self.rows = rows
        self.revision = 0
        self.cooldown = 0
        self.cinematic = None
        self.completed_cinematics = set()
        self.cinematic_actions = []
        self.events = []
        self.decisions = []
        self.model_changes = []
        self.actions = []
        self.refs = []
        self.cast_refs = []
        self.evidence = []
        self.cursor = 1
        self.query_count = 0
        self.subscription_count = 0
        self.monitor = None
        self.gap_on_subscribe = False
        self.coverage = "complete"
        self.on_action = None
        self.context_ref = "fixture-visit"
        self.deadline = monotonic() + 5
        self.p = {"skills": [{"skill_id": 3, "range_x": 44, "range_y": 10}]}
        self.wait_ms = 550
        self.room_visit = self.run_visit
        self.room = self.scope["mapIndex"]
        self.target_description = {"chord_lead_frames": True}
        self.has_pending_action = False
        self.run_id = "runtime-fixture"
        self.room_clear = asyncio.get_running_loop().create_future()
        self.ctx = self
        self.runtime = SimpleNamespace(models={"qwen": SimpleNamespace(generate=self.generate)},
                                       planner_policies={"qwen": PlannerPolicy(max_requests_per_run=10)},
                                       change=lambda _, event, **fields: self.model_changes.append((event, fields)))
        self.decide = decide

    def guard(self):
        assert monotonic() < self.deadline

    def snapshot(self):
        return {**self.scope, "coverage": self.coverage, "revision": self.revision,
                "aliveCount": sum(row["status"] == "alive" for row in self.rows), "enemies": deepcopy(self.rows)}

    def push(self, rows):
        self.rows = rows
        self.revision += 1
        self.cursor += 1
        self.monitor({"kind": combat.CHANGED, "data": self.snapshot(), "eventSeq": self.cursor}, "push-ref")

    def identity(self):
        return {key: self.scope[key] for key in ("character", "runId", "dungeonId")}

    def room_state(self):
        return {dungeon.SCENE: "dungeon", dungeon.CHARACTER: self.scope["character"],
                dungeon.DUNGEON: self.scope["dungeonId"], dungeon.RUN: self.scope["runId"],
                dungeon.MAP: self.scope["mapIndex"], dungeon.READY: True, combat.VISIT: self.room_visit}

    @property
    def values(self):
        return {**self.room_state(), dungeon.CINEMATIC: self.cinematic, combat.POSITION: self.position}

    def room_cleared(self):
        return self.room_clear.done() and bool(self.room_clear.result())

    def save(self, kind, data):
        self.evidence.append((kind, deepcopy(data)))
        return f"ref-{len(self.evidence)}"

    def span(self, *_args, **_kwargs):
        pass

    def check(self, _step, _expected, _actual, _refs, *, passed):
        assert passed

    async def scene_state(self, fields):
        return {"context_ref": self.context_ref, "values": {key: self.values[key] for key in fields},
                "cursor": self.cursor, "_received_perf_counter": perf_counter()}, "scene-ref"

    async def observe(self, fields, *, max_age_ms, freshness_fields):
        assert max_age_ms == 0 and freshness_fields == (combat.POSITION,)
        values = {key: {"availability": "known", "value": self.values[key]} for key in fields}
        if self.cinematic is None:
            values[dungeon.CINEMATIC] = {"availability": "unknown"}
        return {"fields": values}, "position-ref"

    def sample_valid_until(self, _, max_age_ms):
        return perf_counter() + max_age_ms / 1000

    async def native_query(self, method, params):
        if method == "panel.read":
            assert params["panel"] == "skillbar" and "cooldownMs" in params["fields"]
            return {"character": "QA", "status": "loaded",
                    "slots": [{"skillId": 3, "cooldownMs": self.cooldown, "hasBinding": True}]}, "skillbar-ref"
        assert method == "semantic.read" and params == {"name": combat.ENEMIES, "args": {
            "expectedRunId": 2, "expectedMapIndex": 8, "expectedVisitId": 13,
        }}
        self.query_count += 1
        return self.snapshot(), "enemy-ref"

    @asynccontextmanager
    async def monitor_scene_events(self, kinds, scope, cursor, monitor):
        assert combat.CHANGED in kinds and scope == self.scope and type(cursor) is int
        self.subscription_count += 1
        self.monitor = monitor
        if self.gap_on_subscribe and self.subscription_count == 1:
            monitor({"kind": "events.gap"}, "gap-ref")
        yield

    async def native_action(self, body, *, registration, sample_valid_until, interrupt_on):
        assert registration is combat.REGISTRATION and perf_counter() < sample_valid_until
        self.actions.append(body)
        if self.on_action:
            self.on_action(body)
        await asyncio.sleep(0)
        interrupted = interrupt_on.done() and interrupt_on.result()
        action_id = f"real-id-{len(self.actions)}"
        if interrupted:
            self.events.append(("released-original", action_id))
        return SimpleNamespace(receipt={"status": "observed", "actionId": action_id,
                                        "detail": {"released": True, "releaseInterrupted": False}},
                               evidence_ref=f"ref-{action_id}", interrupted=interrupted)

    async def event(self, _label, kind, identity, *, cursor, required, timeout_ms):
        assert kind == "skill.cast" and identity["actionId"] == f"real-id-{len(self.actions)}"
        self.refs.append("cast-ref")
        return {"kind": kind}

    async def advance_cinematic(self, label, identity, spec, cursor):
        assert identity["visitId"] == self.room_visit and type(cursor) is int
        self.cinematic_actions.append(spec["id"])
        self.completed_cinematics.add((self.room_visit, spec["id"]))
        self.cinematic = None

    async def generate(self, request, *, deadline):
        prompt = json.loads(request.messages[1]["content"])
        self.decisions.append(prompt)
        options = prompt["candidates"]
        assert options.keys() == set(request.response_schema["properties"]["choice_id"]["enum"])
        choice = self.decide(self, options)
        return ModelReply(request.model_request_id, request.attempt_id, "completed", {"choice_id": choice}, None, 0,
                          {"measurement": "reported", "output_tokens": 8},
                          {"profile_ref": "qwen", "requested_model": "fixture", "effective_settings": {},
                           "version_pinned": True})

    async def fight(self, room=None):
        await combat.CombatRoom(self, room or {}, "room", self.cursor).fight("room", combat.CombatPlanner(self, "qwen"))


def select(options, kind, target):
    return next(key for key, value in options.items() if value["action"] == kind and value["enemy_id"] == target)


def test_early_room_crossing_does_not_require_the_previous_visit_or_ready_flag():
    async def scene_state(_fields):
        return {"cursor": 19, "values": {
            dungeon.SCENE: "dungeon", dungeon.CHARACTER: "QA", dungeon.DUNGEON: 3, dungeon.RUN: 2,
            dungeon.MAP: 9, dungeon.READY: False, combat.VISIT: None,
        }}, "new-room"

    run = combat.DynamicRun(SimpleNamespace(scene_state=scene_state), {"character": "QA", "dungeon_id": 3}, None)
    run.run_id, run.room, run.early_room, run.room_visit = 2, 8, 9, 13
    with pytest.raises(dungeon.RoomAdvanced):
        asyncio.run(run.read("exit.staging", run.room_state()))
    assert run.assertions[-1]["assertion_id"] == "exit.staging.next_room"
    assert combat.VISIT not in run.assertions[-1]["expected"]


def test_combat_waits_for_a_fresh_pose_after_an_interrupted_input():
    async def run():
        fixture = RoomFixture(None, [enemy("east", 20)])
        read = fixture.observe
        pending = True

        async def observe(*args, **kwargs):
            nonlocal pending
            sample, ref = await read(*args, **kwargs)
            if pending:
                sample["fields"][combat.POSITION] = {"availability": "stale"}
                pending = False
            return sample, ref

        fixture.observe = observe
        room = combat.CombatRoom(fixture, {}, "room", fixture.cursor)
        assert await room.sample() is None
        assert not fixture.actions
        room.receive({"kind": combat.LOCATION, "data": fixture.scope}, "position-push")
        assert room.changed.is_set()
        assert not room.coverage_lost
        assert (await room.sample()).point == (0, 0)

    asyncio.run(run())


@pytest.mark.parametrize("crosses", [False, True])
def test_approach_revalidates_direction_and_stops_at_live_attack_range(crosses):
    async def run():
        side = -1 if crosses else 1

        def decide(fixture, options):
            if len(fixture.decisions) == 1:
                fixture.push([enemy("patrol", side * 110)])
            return select(options, "move", "patrol")

        fixture = RoomFixture(decide, [enemy("patrol", 150)])
        fixture.target_description["event_kinds"] = [combat.LOCATION]
        room = combat.CombatRoom(fixture, {}, "room", fixture.cursor)

        def act(_body):
            fixture.push([enemy("patrol", side * 180)])
            assert not room.interrupt.done()
            fixture.monitor({"kind": combat.LOCATION, "data": {
                **fixture.scope, "ready": True, "position": {"x": side * 155, "y": 0},
            }}, "position-push")
            assert room.interrupt.result() is True
            fixture.room_clear.set_result(True)

        fixture.on_action = act
        await room.fight("room", combat.CombatPlanner(fixture, "qwen"))
        assert len(fixture.decisions) == (2 if crosses else 1)
        assert [action["direction"] for action in fixture.actions] == ["left" if crosses else "right"]
        assert fixture.events == [("released-original", "real-id-1")]

    asyncio.run(run())


def test_unconfirmed_skill_preserves_release_and_uses_a_different_action():
    async def run():
        def decide(fixture, options):
            action = "cast" if not fixture.actions else "attack"
            return select(options, action, "east")

        async def unconfirmed_cast(*_args, **kwargs):
            assert kwargs["required"] is False
            fixture.refs.append("missing-cast")
            return None

        fixture = RoomFixture(decide, [enemy("east", 20)])
        fixture.event = unconfirmed_cast
        fixture.on_action = lambda _: fixture.room_clear.set_result(True) if len(fixture.actions) > 1 else None
        await fixture.fight()
        assert [action["kind"] for action in fixture.actions] == ["cast_skill", "press_binding_chord"]
        assert not fixture.cast_refs
        assert any(kind == "combat_cast_unconfirmed" for kind, _ in fixture.evidence)

    asyncio.run(run())


def test_qwen_uses_new_pushes_to_move_cast_and_face_the_remaining_enemy():
    async def run():
        def decide(fixture, options):
            step = len(fixture.decisions)
            kind, name = [("move", "east"), ("cast", "east"), ("move", "west"), ("attack", "west")][step - 1]
            return select(options, kind, name)

        fixture = RoomFixture(decide, [enemy("east", 80), enemy("west", -80)])

        def act(body):
            if body["kind"] == "move":
                fixture.position["x"] = 46 if body["direction"] == "right" else -48
                fixture.push(fixture.rows)
            elif body["kind"] == "cast_skill":
                fixture.cooldown = 300
                fixture.push([enemy("east", 80, dead=True), enemy("west", -80)])
            else:
                fixture.push([enemy("east", 80, dead=True), enemy("west", -80, dead=True)])
                fixture.room_clear.set_result(True)

        fixture.on_action = act
        await fixture.fight()
        assert [decision["alive_count"] for decision in fixture.decisions] == [2, 2, 1, 1]
        assert fixture.decisions[2]["dead_enemies"] == {"east": "confirmed"}
        assert [action["kind"] for action in fixture.actions] == ["move", "cast_skill", "move", "press_binding_chord"]
        assert fixture.actions[-1]["bindingIds"] == ["I03", "I05"]
        assert ("released-original", "real-id-2") in fixture.events
        assert ("released-original", "real-id-4") in fixture.events
        assert fixture.query_count == 1
        assert [fields["model_call_count"] for _, fields in fixture.model_changes] == [1, 2, 3, 4]

    asyncio.run(run())


@pytest.mark.parametrize("change", ("enemy", "cooldown", "position"))
def test_drops_model_decision_when_selected_enemy_dies_moves_or_skill_cools_down(change):
    async def run(change):
        def decide(fixture, options):
            if len(fixture.decisions) == 1:
                old = select(options, "cast", "east")
                if change == "enemy":
                    fixture.push([enemy("east", 20, dead=True), enemy("west", -26)])
                elif change == "position":
                    fixture.push([enemy("east", 40), enemy("west", -26)])
                else:
                    fixture.cooldown = 1000
                return old
            return select(options, "attack", "west" if change == "enemy" else "east")

        fixture = RoomFixture(decide, [enemy("east", 20), enemy("west", -26)])
        fixture.on_action = lambda _: fixture.room_clear.set_result(True)
        await fixture.fight()
        assert len(fixture.actions) == 1
        assert fixture.actions[0]["bindingIds"] == (["I03", "I05"] if change == "enemy" else ["I04", "I05"])
        assert any(kind == "combat_plan_discarded" and info["reason"] == "combat_facts_changed"
                   for kind, info in fixture.evidence)

    asyncio.run(run(change))


def test_rebinds_gap_and_falls_back_after_two_failed_model_attempts():
    async def run():
        def unavailable(_fixture, _options):
            raise ModelFault("SOURCE_UNAVAILABLE", "PROVIDER_FAILED")

        fixture = RoomFixture(unavailable, [enemy("east", 20)])
        fixture.cooldown = 100
        fixture.gap_on_subscribe = True
        fixture.on_action = lambda _: fixture.room_clear.set_result(True)
        await fixture.fight()
        assert fixture.subscription_count == 2
        assert len(fixture.decisions) == 2
        assert fixture.actions[0]["kind"] == "press_binding_chord"
        assert any(kind == "combat_fallback" and len(info["failure_refs"]) == 2 for kind, info in fixture.evidence)

    asyncio.run(run())


def test_model_attempt_budget_prevents_unearned_fallback_and_extra_input():
    async def run():
        fixture = RoomFixture(lambda *_: "unknown-choice", [enemy("east", 20)])
        fixture.runtime.planner_policies["qwen"] = PlannerPolicy(max_requests_per_run=1)
        with pytest.raises(ApiFault, match="model budget exhausted"):
            await fixture.fight()
        assert len(fixture.decisions) == 1
        assert not fixture.actions
        assert all(kind != "combat_fallback" for kind, _ in fixture.evidence)

    asyncio.run(run())


def test_no_model_when_already_cleared_and_no_death_claim_after_disappearance():
    async def run():
        fixture = RoomFixture(lambda *_: pytest.fail("unexpected model request"), [])
        fixture.room_clear.set_result(True)
        await fixture.fight()
        assert not fixture.actions

        fixture = RoomFixture(lambda _, options: select(options, "attack", "east"), [enemy("east", 20)])
        fixture.wait_ms = 20
        fixture.on_action = lambda _: fixture.push([])
        with pytest.raises(ApiFault, match="clear"):
            await fixture.fight()
        assert len(fixture.actions) == 1
        assert len(fixture.decisions) == 1
        assert all(kind != "combat_enemy_deaths" for kind, _ in fixture.evidence)

    asyncio.run(run())


def test_incomplete_enemy_coverage_blocks_model_and_input():
    async def run():
        fixture = RoomFixture(lambda *_: pytest.fail("unexpected model request"), [enemy("east", 20)])
        fixture.coverage = "partial"
        with pytest.raises(ApiFault, match="Complete enemy coverage"):
            await fixture.fight()
        assert not fixture.actions

    asyncio.run(run())


def test_consumes_declared_combat_cinematic_and_reobserves_before_input():
    async def run():
        fixture = RoomFixture(lambda _, options: select(options, "attack", "east"), [enemy("east", 20)])
        fixture.cinematic = 14902
        fixture.on_action = lambda _: fixture.room_clear.set_result(True)
        await fixture.fight({"combat_cinematics": [{"id": 14902, "advance_key_index": 9, "max_advances": 1}]})
        assert fixture.cinematic_actions == [14902]
        assert len(fixture.actions) == 1 and len(fixture.decisions) == 1

    asyncio.run(run())
