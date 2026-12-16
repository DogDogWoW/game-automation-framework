"""Bounded coordinate navigation in one explicitly bound world context."""

import asyncio
from math import isfinite
from time import monotonic, perf_counter

from game_automation_framework.runtime.registry import Registration
from game_automation_framework.runtime.service import action_result, receipt_path
from ..state import TOWN_WALK_FIELD
from . import dungeon_position, town


NAME = "move.to"
VERSION = "1.0"
_SCENE = "/scene"
_CHARACTER = "/character"
_CINEMATIC = "/details/dungeon_cinematic_id"
_POINT = "/position"
_MOVING = "/details/actor_motion/moving"
_MODAL = "/modal"
_MAX_AGE = town.MAX_IDLE_SAMPLE_AGE_MS
_TOWN_FIELDS = {"town_id": "/details/town_id", "town_area_id": "/details/town_area_id"}
_DUNGEON_FIELDS = {"dungeon_id": "/details/dungeon_id", "run_id": "/details/dungeon_run_id",
                   "map_index": "/details/map_index"}
_COORDINATE = {"type": "number", "minimum": -(2**31), "maximum": 2**31 - 1}
_UINT = {"type": "integer", "minimum": 0, "maximum": 2**32 - 1}
_RUN_MIN_X = 48
_RUN_TAP_DISTANCE = 10
_RUN_PRELUDE_ESTIMATE_MS = 160
_RUN_PRELUDE_BUDGET_MS = 260


def _obj(properties, required):
    return {"type": "object", "additionalProperties": False,
            "properties": properties, "required": list(required)}


def _world(scene, fields):
    identifiers = {
        field: {"type": "integer", "minimum": 1, "maximum": 2**64 - 1} if field == "run_id" else _UINT
        for field in fields
    }
    return _obj({"scene": {"const": scene}, **identifiers}, ("scene", *fields))


PARAMETERS = _obj({
    "character": {"type": "string", "minLength": 1, "maxLength": 128},
    "world": {"oneOf": [_world("town", _TOWN_FIELDS), _world("dungeon", _DUNGEON_FIELDS)]},
    "x": _COORDINATE, "y": _COORDINATE,
    "tolerance_x": {"type": "number", "minimum": 1, "maximum": 128},
    "tolerance_y": {"type": "number", "minimum": 1, "maximum": 128},
    "max_moves": {"type": "integer", "minimum": 1, "maximum": 24},
    "timeout_ms": {"type": "integer", "minimum": 100, "maximum": 120000},
    "gait": {"enum": ["walk", "run"], "description": "副本长距离水平或斜向段可请求跑动，接近目标时用短步走位。"},
    "diagonal": {"type": "boolean"},
    "cast_at": {**_obj({"x": _COORDINATE, "y": _COORDINATE, "skill_id": _UINT,
                        "continue_after": {"type": "boolean"}}, ("x", "y", "skill_id")),
                "description": "副本内的必经施放点。停稳后施放；continue_after=false 时在该点结束。"},
}, ("character", "world", "x", "y"))

BEHAVIOR = {
    "name": NAME, "version": VERSION,
    "summary": "在同一城镇区域或副本房间内移动到指定坐标并独立确认停稳",
    "parameters_schema": PARAMETERS, "result_schema": {"type": "object"},
    "execution_paths": ["input", "client_business_entry"], "redo_policy": "never", "model_exposable": True,
    "required_capabilities": [{"name": "move", "version": "1.2"}],
    "completion_contract": {
        "contract_id": "move.to.settled", "version": VERSION,
        "required_stages": ["client_observed"],
        "postconditions": [
            {"id": "destination", "description": "同一角色与区域或副本房间内，新鲜停稳坐标达到目标"},
            {"id": "optional_cast", "description": "配置施放点时先确认释放与停稳，再确认原生施放；可在施放点结束"},
        ],
    },
    "cancellation": {"supported": True, "stops_future_steps": True, "releases_owned_inputs": True,
                     "rolls_back_effects": False},
}


def valid_parameters(p):
    cast = p.get("cast_at")
    world = p["world"]
    try:
        return ((cast is None or world["scene"] == "dungeon")
                and (p.get("gait") != "run" or world["scene"] == "dungeon")
                and (world["scene"] != "dungeon" or world["run_id"] > 0)
                and all(isfinite(v) for part in (p, cast or {}) for k, v in part.items()
                        if k in {"x", "y", "tolerance_x", "tolerance_y"}))
    except (TypeError, OverflowError):
        return False


def _matches(expected, actual):
    return isinstance(actual, dict) and all(
        key in actual and type(actual[key]) is type(value) and actual[key] == value
        for key, value in expected.items()
    )


def _error(offset, tolerance):
    return sum(max(0, abs(d) - t) for d, t in zip(offset, tolerance))


def _step(offset, tolerance, speeds, diagonal, running):
    axes = [i for i, (d, t) in enumerate(zip(offset, tolerance)) if abs(d) > t]
    simultaneous = diagonal and len(axes) == 2
    travel = [abs(delta) / speed for delta, speed in zip(offset, speeds[False, simultaneous])]
    run = False
    if running and 0 in axes and abs(offset[0]) >= _RUN_MIN_X:
        run_x, run_y = speeds[True, simultaneous]
        run_travel = [(abs(offset[0]) - _RUN_TAP_DISTANCE) / run_x, abs(offset[1]) / run_y]
        active_axes = axes if simultaneous else [0]
        run = (max(run_travel[i] for i in active_axes) + _RUN_PRELUDE_ESTIMATE_MS
               < max(travel[i] for i in active_axes))
        if run:
            travel = run_travel
    horizontal = "right" if offset[0] > 0 else "left"
    vertical = "down" if offset[1] > 0 else "up"
    if simultaneous:
        return f"{vertical}_{horizontal}", min(travel), run
    axis = max(axes, key=travel.__getitem__)
    return (horizontal, vertical)[axis], travel[axis], run and axis == 0


class Navigation:
    def __init__(self, ctx, p, *, registration):
        self.ctx, self.p, self.registration = ctx, p, registration
        self.refs = []
        self.dispatched = False
        self.transports = []
        self.scene = p["world"]["scene"]
        scope = _TOWN_FIELDS if self.scene == "town" else _DUNGEON_FIELDS
        self.expected = {_SCENE: self.scene, _CHARACTER: p["character"], _MODAL: None,
                         **{path: p["world"][key] for key, path in scope.items()}}
        if self.scene == "dungeon":
            self.expected.update({_CINEMATIC: None, "/details/dungeon_room_ready": True})
        self.deadline = min(ctx.deadline, monotonic() + p.get("timeout_ms", 20000) / 1000)

    def result(self, status, reason, point=None):
        ref = self.ctx.save("coordinate_move", {"status": status, "reason": reason,
                            "expected_context": self.expected, "position": point,
                            "transports": self.transports})
        self.refs.append(ref)
        stages = (["client_dispatched"] if self.dispatched else []) + (
            ["client_observed"] if status == "succeeded" else [])
        paths = {item["execution_path"] for item in self.transports}
        return action_result(self.ctx.root_operation_id, status, stages=stages,
                             path=next(iter(paths)) if len(paths) == 1 else None, refs=self.refs)

    async def pose(self, pushed=None):
        state, ref = await self.ctx.scene_state(tuple(self.expected))
        self.refs.append(ref)
        if not _matches(self.expected, state.get("values")) or type(state.get("cursor")) is not int:
            return None
        scene_expiry = state["_received_perf_counter"] + _MAX_AGE / 1000
        if pushed is not None and perf_counter() < min(scene_expiry, pushed[1]):
            return pushed[0], min(scene_expiry, pushed[1]), state["cursor"]

        motion_field = (TOWN_WALK_FIELD if self.scene == "town" and self.ctx.target_description.get("town_walk")
                        else _MOVING)
        for attempt in range(3):
            fields = (*self.expected, _POINT, motion_field)
            observation, ref = await self.ctx.observe(fields, max_age_ms=0, freshness_fields=(_POINT, motion_field))
            self.refs.append(ref)
            values = {key: field["value"] for key, field in observation["fields"].items()
                      if field.get("availability") == "known"}
            # The generic observation maps an inactive cinematic's null to unknown.
            expected = {key: value for key, value in self.expected.items() if key != _CINEMATIC}
            if not _matches(expected, values) or values.get(_CINEMATIC) is not None:
                return None
            point = town.xy(values.get(_POINT))
            expires = self.ctx.sample_valid_until(observation, _MAX_AGE)
            if (point is not None and expires is not None and perf_counter() < min(expires, scene_expiry)
                    and values.get(motion_field) is False):
                return point, min(expires, scene_expiry), state["cursor"]
            if attempt < 2:
                await asyncio.sleep(.4)
                state, ref = await self.ctx.scene_state(tuple(self.expected))
                self.refs.append(ref)
                if not _matches(self.expected, state.get("values")) or type(state.get("cursor")) is not int:
                    return None
                scene_expiry = state["_received_perf_counter"] + _MAX_AGE / 1000
        return None

    def _skill_scope(self):
        world = self.p["world"]
        return {"character": self.p["character"], "dungeonId": world["dungeon_id"],
                "runId": world["run_id"], "mapIndex": world["map_index"]}

    async def pushed_pose(self, action):
        target = self.ctx.target_description
        kinds = target.get("event_kinds", ())
        if self.scene == "dungeon" and target.get("dungeon_position_after_stop"):
            kind = dungeon_position.DUNGEON_POSITION_AFTER_STOP
        elif self.scene == "town":
            kind = town.MOVEMENT_POSITION_EVENT
        else:
            return None
        if kind not in kinds or type(action.accepted_cursor) is not int:
            return None
        event, elapsed, ref = await self.ctx.wait_action_event(action, kind, timeout_ms=100)
        self.refs.append(ref)
        if self.scene == "dungeon":
            return dungeon_position.position_after_stop(action, event, {**self._skill_scope(), "scene": "dungeon"})
        if not isinstance(event, dict) or event.get("kind") != kind:
            return None
        seq = event.get("eventSeq")
        if type(seq) is not int or seq <= action.accepted_cursor:
            return None
        receipt = action.receipt
        detail = receipt.get("detail", {})
        motion = detail.get("movement_observation")
        if not isinstance(motion, dict) or motion.get("stableAfterRelease") is not True:
            return None
        point = town.pushed_final_position(event, elapsed, receipt, {**self.p["world"], "character": self.p["character"]})
        prior = town.xy(motion.get("after"))
        held = detail.get("heldMs")
        if (point is None or prior is None or any(abs(a - b) > 1 for a, b in zip(point, prior)) or type(held) is not int or held <= 0):
            return None
        expires = action.submitted_at + (held - 1 + _MAX_AGE) / 1000
        return (point, expires) if perf_counter() < expires else None

    async def submit(self, body, expiry):
        action = await self.ctx.native_action(body, registration=self.registration, sample_valid_until=expiry)
        if action is not None:
            self.refs.append(action.evidence_ref)
            if action.receipt.get("status") in {"observed", "dispatched"}:
                self.dispatched = True
                target = self.ctx.target_description
                path = receipt_path(action.receipt)
                self.transports.append({"kind": body["kind"], "transport": action.receipt.get("detail", {}).get("transport"),
                                        "execution_path": path, "evidence_ref": action.evidence_ref})
        return action

    async def cast(self, skill_id, expiry, cursor):
        action = await self.submit({"kind": "cast_skill", "skillId": skill_id}, expiry)
        if action is None or action.receipt.get("status") != "observed":
            return False
        receipt = action.receipt
        detail = receipt.get("detail", {})
        scope = {**self._skill_scope(), "skillId": skill_id, "actionId": receipt["actionId"]}
        if (not release_confirmed(self.ctx.target_description, receipt)
                or not _matches({"runId": scope["runId"], "skillId": skill_id}, detail)):
            return False
        event, ref = await self.ctx.wait_scene_event("skill.cast", scope, cursor, timeout_ms=1000)
        self.refs.append(ref)
        return (isinstance(event, dict) and event.get("kind") == "skill.cast"
                and type(event.get("eventSeq")) is int and event["eventSeq"] > cursor
                and _matches(scope, event.get("data")))

    async def run(self):
        p, target = self.p, self.ctx.target_description
        diagonal = p.get("diagonal", target.get("diagonal_movement", False))
        gait, cast = p.get("gait", "walk"), p.get("cast_at")
        if ((diagonal and not target.get("diagonal_movement"))
                or (gait == "run" and not target.get("running_movement"))
                or (cast and ("cast_skill" not in target["actions"] or "skill.cast" not in target.get("event_kinds", ())))):
            return self.result("rejected", "capability_unavailable")
        goal = (p["x"], p["y"])
        tolerance = (p.get("tolerance_x", 12), p.get("tolerance_y", 8))
        speeds = {(False, False): [.15, .12], (False, True): [.15, .12],
                  (True, False): [.303, .12], (True, True): [.252, .12]}
        remaining = p.get("max_moves", 12)
        pose = await self.pose()
        previous_error = None
        while pose is not None:
            point, expiry, cursor = pose
            aim = (cast["x"], cast["y"]) if cast else goal
            offset = tuple(new - old for old, new in zip(point, aim))
            error = _error(offset, tolerance)
            if error == 0:
                if not cast:
                    return self.result("succeeded", "destination_settled", point)
                if not await self.cast(cast["skill_id"], expiry, cursor):
                    return self.result("unknown", "cast_unconfirmed", point)
                pose = await self.pose()
                if not cast.get("continue_after", True):
                    if pose is not None and _error(tuple(a - b for a, b in zip(aim, pose[0])), tolerance) == 0:
                        return self.result("succeeded", "cast_point_settled", pose[0])
                    return self.result("unknown", "cast_point_displaced", pose[0] if pose else None)
                cast, previous_error = None, None
                continue
            if remaining == 0 or (previous_error is not None and error >= previous_error):
                return self.result("failed", "move_budget_exhausted" if remaining == 0 else "no_progress", point)
            direction, estimate, running = _step(offset, tolerance, speeds, diagonal, gait == "run")
            budget_ms = int((self.deadline - monotonic()) * 1000) - 1
            if running:
                budget_ms -= _RUN_PRELUDE_BUDGET_MS
                if budget_ms < 50:
                    return self.result("unknown", "deadline_exceeded", point)
            if budget_ms <= 0:
                return self.result("unknown", "deadline_exceeded", point)
            duration = max(1, min(2000, budget_ms, round(estimate)))
            body = {"kind": "move", "direction": direction, "durationMs": duration}
            if running:
                body["gait"] = "run"
            action = await self.submit(body, expiry)
            if action is None:
                return self.result("unknown", "release_unconfirmed", point)
            detail = action.receipt.get("detail", {})
            if detail.get("movement_observation", {}).get("status") == "scene_changed":
                return self.result("unknown", "context_changed", point)
            if detail.get("released") is True and detail.get("motionInterrupted") is True:
                return self.result("unknown", "movement_interrupted", point)
            if not release_confirmed(target, action.receipt):
                return self.result("unknown", "release_unconfirmed", point)
            if action.receipt["status"] not in {"observed", "dispatched"}:
                return self.result("unknown", "move_unconfirmed", point)
            if running and detail.get("actualGait") != "run":
                return self.result("unknown", "run_unconfirmed", point)
            pushed = await self.pushed_pose(action) if action.receipt["status"] == "observed" else None
            pose = await self.pose(pushed)
            if pose is not None:
                held = action.receipt.get("detail", {}).get("heldMs")
                if type(held) is int and held > 0:
                    velocity = speeds[running, "_" in direction]
                    for axis, tokens in enumerate((("left", "right"), ("up", "down"))):
                        if any(token in direction for token in tokens):
                            change = abs(pose[0][axis] - point[axis])
                            if running and axis == 0:
                                change -= _RUN_TAP_DISTANCE
                            if change > 0:
                                velocity[axis] = max(.05, min(1.2, (velocity[axis] + change / held) / 2))
            remaining -= 1
            previous_error = error
        return self.result("unknown", "fresh_same_context_pose_unavailable")


def release_confirmed(target, receipt):
    return town.move_released(target, receipt)


async def navigate(ctx, p, *, registration=None):
    nav = Navigation(ctx, p, registration=registration or MOVE_REGISTRATION)
    try:
        async with asyncio.timeout_at(nav.deadline):
            return await nav.run()
    except TimeoutError:
        return nav.result("unknown", "deadline_exceeded")


MOVE_REGISTRATION = Registration(
    BEHAVIOR, navigate, required_actions=("move", "stop_move"), required_observations=("state",),
    requires_sampling_freshness=True, validate_parameters=valid_parameters, confirm_release=release_confirmed,
    model_preconditions=("只在显式绑定的城镇区域或副本房间内求解坐标，不经由门或传送。",
                         "配置施放点时先停稳，原生施放证实后才继续。"),
)


def register(registry):
    registry.add("behavior", MOVE_REGISTRATION)
