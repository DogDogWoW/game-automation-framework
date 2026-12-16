import asyncio
from time import monotonic, perf_counter
from types import SimpleNamespace

import jsonschema
import pytest

from game_automation_framework.runtime.service import Execution
from game_automation_framework.game_packages.dnf.scenarios import dungeon_position, move_to, town


TOWN = {"scene": "town", "town_id": 1, "town_area_id": 7}
DUNGEON = {"scene": "dungeon", "dungeon_id": 3, "run_id": 61, "map_index": 76123}


class PoseFixture:
    root_operation_id = "coordinate-test"
    sample_valid_until = staticmethod(Execution.sample_valid_until)

    def __init__(self, world, points, *, diagonal=False, running=False, push=False, stale=False,
                 crossed=False, released=True, cast_ack=True, mismatched_push=False, transport="client_input",
                 actual_gait="run", motion_interrupted=False):
        self.world = world
        self.target_description = {"driver": "fixture_other", "actions": ["move", "stop_move", "cast_skill"],
                                   "diagonal_movement": diagonal, "running_movement": running,
                                   "dungeon_position_after_stop": push, "sampling_freshness": True,
                                   "event_kinds": ["skill.cast"] +
                                   ([dungeon_position.DUNGEON_POSITION_AFTER_STOP] if push else [])}
        self.points = points
        self.stale, self.crossed, self.released = stale, crossed, released
        self.cast_ack, self.mismatched_push = cast_ack, mismatched_push
        self.transport = transport
        self.actual_gait = actual_gait
        self.motion_interrupted = motion_interrupted
        self.deadline = monotonic() + 10
        self.actions, self.evidence, self.reads = [], [], 0
        self.event_cursor = 10

    @property
    def moves(self):
        return sum(action["kind"] == "move" for action in self.actions)

    @property
    def point(self):
        return dict(zip(("x", "y"), self.points[min(self.moves, len(self.points) - 1)]))

    def save(self, kind, data):
        self.evidence.append((kind, data))
        return f"ev:{len(self.evidence)}"

    def values(self):
        return {"/scene": self.world["scene"], "/character": "Fixture Adventurer", "/modal": None,
                "/details/dungeon_cinematic_id": None, "/details/dungeon_room_ready": True,
                "/details/town_id": self.world.get("town_id"), "/details/town_area_id": self.world.get("town_area_id"),
                "/details/dungeon_id": self.world.get("dungeon_id"), "/details/dungeon_run_id": self.world.get("run_id"),
                "/details/map_index": 76124 if self.crossed and self.moves else self.world.get("map_index"),
                "/position": self.point, "/details/actor_motion/moving": False, town.TOWN_WALK_FIELD: False}

    async def scene_state(self, fields):
        values = self.values()
        return {"values": {path: values[path] for path in fields}, "_received_perf_counter": perf_counter(),
                "cursor": self.event_cursor}, self.save("state", {})

    async def observe(self, fields, *, max_age_ms, freshness_fields):
        assert max_age_ms == 0 and freshness_fields[0] == "/position"
        self.reads += 1
        values = self.values()
        return {"fields": {path: {"availability": "known", "value": values[path]} for path in fields},
                "_freshness_capture_age_upper_bound_ms": None if self.stale else 3,
                "_received_perf_counter": perf_counter()}, self.save("pose", {})

    async def native_action(self, body, *, registration, sample_valid_until):
        assert registration is move_to.MOVE_REGISTRATION and perf_counter() < sample_valid_until
        self.actions.append(body)
        self.event_cursor += 1
        action_id = str(len(self.actions))
        detail = {"released": self.released, "releaseInterrupted": False, "heldMs": body.get("durationMs", 90),
                  "transport": self.transport if body["kind"] == "move" else "client_input"}
        if body["kind"] == "move":
            if body.get("gait") == "run":
                detail["actualGait"] = self.actual_gait
                detail["motionInterrupted"] = detail["releaseInterrupted"] = self.motion_interrupted
            detail["movement_observation"] = {
                "after": self.point, "status": "observed", "stableAfterRelease": True,
                "stopSource": dungeon_position.NATIVE_DUNGEON_STOP, "dungeonNativeStop": {"confirmationTickMs": 42},
            }
        else:
            detail.update({"skillId": body["skillId"], "runId": self.world.get("run_id")})
        return SimpleNamespace(receipt={"actionId": action_id, "status": "observed", "detail": detail},
                               accepted_cursor=self.event_cursor, submitted_at=perf_counter() - detail["heldMs"] / 1000,
                               evidence_ref=self.save("operation", body))

    async def wait_action_event(self, action, kind, *, timeout_ms):
        assert timeout_ms == 100
        event = {"kind": kind, "eventSeq": action.accepted_cursor + 1, "data": {
            "actionId": "wrong" if self.mismatched_push else action.receipt["actionId"],
            "character": "Fixture Adventurer", "scene": "dungeon", "dungeonId": 3, "runId": 61, "mapIndex": 76123,
            "source": dungeon_position.NATIVE_DUNGEON_STOP, "position": self.point,
            "stopTickMs": 42, "sampleTickMs": 46, "settled": True,
        }}
        return event, 100, self.save("push", event)

    async def wait_scene_event(self, kind, scope, cursor, *, timeout_ms):
        assert kind == "skill.cast" and timeout_ms == 1000
        return ({"kind": kind, "eventSeq": cursor + 1, "data": scope} if self.cast_ack else None,
                self.save("cast_event", scope))


def execute(ctx, **arguments):
    p = {"character": "Fixture Adventurer", "world": ctx.world, "x": 60, "y": 0, **arguments}
    jsonschema.validate(p, move_to.PARAMETERS)
    assert move_to.valid_parameters(p)
    return asyncio.run(move_to.navigate(ctx, p))


def test_cardinal_town_move_and_no_input_when_already_settled():
    ctx = PoseFixture(TOWN, [(0, 0), (60, 0)])
    assert execute(ctx)["status"] == "succeeded"
    assert ctx.actions == [{"kind": "move", "direction": "right", "durationMs": 400}]
    settled = PoseFixture(TOWN, [(60, 0)])
    assert execute(settled)["confirmed_stages"] == ["client_observed"]
    assert settled.actions == []


@pytest.mark.parametrize("mismatched_push", [False, True])
def test_diagonal_run_uses_negotiated_dungeon_push_then_bounded_fallback(mismatched_push):
    ctx = PoseFixture(DUNGEON, [(0, 0), (100, -40)], diagonal=True, running=True, push=True,
                      mismatched_push=mismatched_push)
    assert execute(ctx, x=100, y=-40, diagonal=True, gait="run")["status"] == "succeeded"
    assert ctx.actions == [{"kind": "move", "direction": "up_right", "durationMs": 333, "gait": "run"}]
    assert ctx.reads == (2 if mismatched_push else 1)


def test_running_route_walks_when_only_vertical_axis_remains():
    ctx = PoseFixture(DUNGEON, [(60, 0), (60, 42)], diagonal=True, running=True)
    assert execute(ctx, y=42, gait="run")["status"] == "succeeded"
    assert [action["direction"] for action in ctx.actions] == ["down"]
    assert "gait" not in ctx.actions[0]


def test_running_route_keeps_short_horizontal_correction_in_walk():
    ctx = PoseFixture(DUNGEON, [(35, 0), (60, 0)], running=True)
    assert execute(ctx, gait="run")["status"] == "succeeded"
    assert ctx.actions == [{"kind": "move", "direction": "right", "durationMs": 167}]


def test_diagonal_route_walks_when_running_cannot_shorten_vertical_travel():
    ctx = PoseFixture(DUNGEON, [(0, 0), (60, -46)], diagonal=True, running=True)
    assert execute(ctx, y=-46, diagonal=True, gait="run")["status"] == "succeeded"
    assert ctx.actions == [{"kind": "move", "direction": "up_right", "durationMs": 383}]


def test_running_route_stops_if_actual_run_was_not_confirmed():
    ctx = PoseFixture(DUNGEON, [(0, 0), (40, 0), (80, 0)], running=True, actual_gait=None)
    assert execute(ctx, x=80, gait="run")["status"] == "unknown"
    assert len(ctx.actions) == 1
    assert ctx.evidence[-1][1]["reason"] == "run_unconfirmed"


def test_running_route_stops_after_driver_interrupts_and_releases():
    ctx = PoseFixture(DUNGEON, [(0, 0), (40, 0)], running=True, motion_interrupted=True)
    assert execute(ctx, x=80, gait="run")["status"] == "unknown"
    assert len(ctx.actions) == 1
    assert ctx.evidence[-1][1]["reason"] == "movement_interrupted"


@pytest.mark.parametrize(("args", "case", "status", "count"), [
    ({"diagonal": True}, {}, "rejected", 0),
    ({"gait": "run"}, {}, "rejected", 0),
    ({}, {"stale": True}, "unknown", 0),
    ({}, {"crossed": True}, "unknown", 1),
    ({}, {"released": False}, "unknown", 1),
    ({}, {}, "failed", 1),
])
def test_navigation_never_redrives_unknown_scope_or_unconfirmed_release(args, case, status, count):
    ctx = PoseFixture(DUNGEON, [(0, 0)], **case)
    assert execute(ctx, **args)["status"] == status
    assert len(ctx.actions) == count


@pytest.mark.parametrize(("continue_after", "ack", "sequence", "status"), [
    (True, True, ["move", "cast_skill", "move"], "succeeded"),
    (False, True, ["move", "cast_skill"], "succeeded"),
    (True, False, ["move", "cast_skill"], "unknown"),
])
def test_cast_is_serialized_at_a_proven_stopped_path_point(continue_after, ack, sequence, status):
    ctx = PoseFixture(DUNGEON, [(0, 0), (30, 0), (60, 0)], cast_ack=ack)
    assert execute(ctx, cast_at={"x": 30, "y": 0, "skill_id": 3, "continue_after": continue_after})["status"] == status
    assert [action["kind"] for action in ctx.actions] == sequence


def test_move_bound_by_budget_and_two_seconds_per_native_segment():
    ctx = PoseFixture(TOWN, [(0, 0), (300, 0)])
    assert execute(ctx, x=1500, max_moves=1)["status"] == "failed"
    assert ctx.actions[0]["durationMs"] == 2000


@pytest.mark.parametrize(("transport", "path"), [
    ("direct", "client_business_entry"), ("client_input", "input"), ("mapped-by-future-adapter", None),
])
def test_move_preserves_original_transport_and_does_not_guess_unknown_path(transport, path):
    ctx = PoseFixture(TOWN, [(0, 0), (60, 0)], transport=transport)
    assert execute(ctx)["execution_path"] == path
    summary = ctx.evidence[-1][1]["transports"]
    assert [(entry["kind"], entry["transport"]) for entry in summary] == [("move", transport)]
    assert len(ctx.actions) == 1


def test_navigation_deadline_stops_before_retrying_stale_pose():
    ctx = PoseFixture(TOWN, [(0, 0)], stale=True)
    assert execute(ctx, timeout_ms=100)["status"] == "unknown"
    assert ctx.actions == [] and ctx.reads == 1
