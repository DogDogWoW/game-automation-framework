"""Fixed route through a standard dungeon and its normal settlement."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from math import ceil, dist
from time import monotonic, perf_counter

from game_automation_framework.contracts import ApiFault
from game_automation_framework.runtime.registry import Registration
from game_automation_framework.runtime.service import action_result, goal_result
from . import chord_lead_confirmed
from .dungeon_position import DUNGEON_POSITION_AFTER_STOP, NATIVE_DUNGEON_STOP, position_after_stop
from .town import MAX_IDLE_SAMPLE_AGE_MS, POSE_FIELDS, xy


NAME = "dungeon.normal_run"
VERSION = "1.0"
REF = {"name": NAME, "version": VERSION}
SCENE = "/scene"
CHARACTER = "/character"
DUNGEON = "/details/dungeon_id"
RUN = "/details/dungeon_run_id"
MAP = "/details/map_index"
READY = "/details/dungeon_room_ready"
CINEMATIC = "/details/dungeon_cinematic_id"
FIELDS = (SCENE, CHARACTER, DUNGEON, RUN, MAP, READY)
ACK = "scene.dungeon_settlement_changed"
RETURN_READY = "scene.dungeon_return_ready"
PICKUP_ACK = "inventory.pickup_confirmed"
ROOM_CLEAR = "scene.room_cleared"
GROUND_ADDED = "inventory.ground_item_added"
GROUND_UPDATED = "inventory.ground_item_updated"
GROUND_ITEMS = "dungeon_ground_items"
GROUND_REACH = (16, 10)
GROUND_COORDINATE_REACH = (8, 6)
GROUND_PICKUP_TAP_MS = 40
COMBAT_PICKUP_DISTANCE = 48
RESULT_CONTROLS = "dungeon_result_controls"
DUNGEON_CATALOGUE = "dungeon_catalogue"
EVENTS = {"scene.dungeon_entered", "scene.room_ready", "skill.cast",
          "scene.dungeon_cleared", PICKUP_ACK, ACK, "scene.dungeon_returned"}
PATH = "client_business_entry"
START_AGE_SECONDS = 0.5
STATIONARY_RETRIES = 3
UINT32 = {"type": "integer", "minimum": 0, "maximum": 2**32 - 1}
BINDING = {"type": "string", "pattern": "^I[0-9]{2,3}$"}
DURATION = {"type": "integer", "minimum": 1, "maximum": 2000}
ACCEPT_COST = "accept_unverified_cost"
ACCEPT_PENALTY = "accept_penalty"


def action_authorization(ctx, parameters, action):
    required = ctx.target_description.get("version_properties", {}).get("dungeon_authorizations", ())
    if action not in required:
        return {}
    parameter, field = ((ACCEPT_PENALTY, "acceptPenalty")
                        if action in ("abandon_dungeon", "confirm_abandon_dungeon")
                        else (ACCEPT_COST, "acceptUnverifiedCost"))
    if parameters.get(parameter) is not True:
        raise ApiFault("PRECONDITION_FAILED", f"{action} requires explicit {parameter}")
    return {field: True}


def object_schema(properties, required):
    return {"type": "object", "additionalProperties": False,
            "properties": properties, "required": list(required)}


def array_schema(items, maximum, minimum=0):
    return {"type": "array", "items": items, "minItems": minimum, "maxItems": maximum}


MOVE = object_schema({"direction": {"enum": ["left", "right", "up", "down"]},
                      "duration_ms": DURATION},
                     ("direction", "duration_ms"))
BINDING_PRESS = object_schema({"binding": BINDING, "duration_ms": DURATION}, ("binding", "duration_ms"))
CHORD = object_schema({"bindings": {**array_schema(BINDING, 2, 2), "uniqueItems": True},
                       "duration_ms": DURATION, "lead_frames": {"type": "integer", "minimum": 1, "maximum": 8}},
                      ("bindings", "duration_ms"))
KEY_PRESS = object_schema({"engine_key_index": UINT32, "duration_ms": DURATION},
                          ("engine_key_index", "duration_ms"))
CINEMATIC_STEP = {"oneOf": [
    object_schema({"id": UINT32, "advance_key_index": UINT32,
                   "max_advances": {"type": "integer", "minimum": 1, "maximum": 32}},
                  ("id", "advance_key_index", "max_advances")),
    object_schema({"id": UINT32, "inputs": array_schema({"oneOf": [KEY_PRESS, BINDING_PRESS]}, 32, 1)},
                  ("id", "inputs")),
]}
PLANNED_CAST = object_schema({"skill_id": UINT32, "required": {"type": "boolean"}}, ("skill_id",))
PLANNED_CINEMATIC = object_schema({"cinematic": CINEMATIC_STEP}, ("cinematic",))
WAYPOINT = object_schema({"x": {"type": "integer", "minimum": -2**31, "maximum": 2**31 - 1},
                          "y": {"type": "integer", "minimum": -2**31, "maximum": 2**31 - 1},
                          "tolerance_x": {"type": "integer", "minimum": 1, "maximum": 128},
                          "tolerance_y": {"type": "integer", "minimum": 1, "maximum": 128},
                          "allow_in_motion": {"type": "boolean"},
                          "max_moves": {"type": "integer", "minimum": 1, "maximum": 9}}, ("x", "y"))
PLANNED_WAYPOINT = object_schema({"waypoint": WAYPOINT}, ("waypoint",))
GROUND_PICKUP = object_schema({"max_distance": {"type": "integer", "minimum": 1, "maximum": 120}},
                              ("max_distance",))
PLANNED_PICKUP = object_schema({"pickup": {"enum": [True, "if_available"]}, "duration_ms": DURATION}, ("pickup",))
ROOM = object_schema({"map_index": UINT32, "skill_ids": array_schema(UINT32, 8),
                      "cinematic": CINEMATIC_STEP,
                      "combat_end_cinematic": CINEMATIC_STEP,
                      "approach": array_schema(MOVE, 8),
                      "combat_inputs": array_schema({"oneOf": [MOVE, BINDING_PRESS, CHORD,
                                                                 PLANNED_CAST, PLANNED_CINEMATIC,
                                                                 PLANNED_PICKUP, PLANNED_WAYPOINT]}, 96),
                      "ground_pickup": GROUND_PICKUP,
                      "pickup": {**array_schema(MOVE, 8), "description": "包含此字段的房间必须确认拾取，可传空数组表示原地拾取。"},
                      "allow_early_exit": {"type": "boolean", "description": "允许普通输入后提前进入相邻的已规划房间。"},
                      "exit": array_schema(MOVE, 8)}, ("map_index", "skill_ids"))
PARAMETERS = object_schema({
    "character": {"type": "string", "minLength": 1, "maxLength": 128}, "dungeon_id": UINT32,
    "difficulty_index": {"type": "integer", "minimum": 0, "maximum": 4},
    "rooms": array_schema(ROOM, 12, 1), "card_index": {"type": "integer", "minimum": 0, "maximum": 255},
    "wait_ms": {"type": "integer", "minimum": 100, "maximum": 120_000},
    "pickup_binding": BINDING, "pickup_duration_ms": DURATION, ACCEPT_COST: {"type": "boolean"},
}, ("character", "dungeon_id", "difficulty_index", "rooms", "card_index", "pickup_binding"))
COMPLETION = {
    "contract_id": "dungeon.normal_run.settled_and_returned", "version": VERSION,
    "required_stages": ["client_dispatched", "client_observed"],
    "postconditions": [{"id": key, "description": value} for key, value in (
        ("entry", "指定角色和副本进入新轮次，首个规划房间已就绪"),
        ("combat", "每个预定房间的施放均可确认，同轮末房击杀触发普通通关"),
        ("pickup", "本轮当前房间收到地面拾取成功回执"),
        ("settlement", "本轮正常通关，确认评分、选牌和奖励回执"),
        ("return", "触发正常结算回城，核对本轮退出后角色真实回到城镇"),
    )],
}
COMMON = {**REF, "summary": "从普通选图按已校准路线通关、拾取、翻免费牌并回城",
          "parameters_schema": PARAMETERS}
ACTIONS = ("select_dungeon", "enter_selected_dungeon", "cast_skill", "move", "stop_move",
           "press_binding", "select_clear_card", "return_to_town")
BEHAVIOR = {
    **COMMON, "result_schema": {"type": "object"}, "execution_paths": [PATH, "input"],
    "required_capabilities": [{"name": action, "version": "1.2"} for action in ACTIONS],
    "completion_contract": COMPLETION, "redo_policy": "never",
    "cancellation": {"supported": True, "stops_future_steps": True, "releases_owned_inputs": False,
                     "rolls_back_effects": False},
    "model_exposable": True,
}
TEST = {**COMMON, "validation_scope": {
    "scope_version": "validation-scope/1", "operation_role": "stimulus",
    "entrypoint_ref": "driver.action.enter_selected_dungeon", "required_execution_path": PATH,
    "covered_steps": ["dungeon_selection", "room_ready", "cast", "boss_clear", "pickup", "settlement", "return"],
    "bypassed_steps": ["town_to_selection", "individual_non_boss_kills", "server_persistence"],
    "required_evidence": ["initial_observation", "native_action_receipts", "native_change_events", "terminal_observation"],
}}
GOAL = {**COMMON, "completion_contract": COMPLETION,
        "completion_contract_ref": {"name": COMPLETION["contract_id"], "version": VERSION}}


def validate_route(p):
    rooms = p["rooms"]
    return (any("pickup" in room or "ground_pickup" in room
                or any("pickup" in step for step in room.get("combat_inputs", ()))
                for room in rooms)
            and any(room["skill_ids"] or any("skill_id" in item for item in room.get("combat_inputs", ()))
                    for room in rooms)
            and all((room.get("exit") or room.get("allow_early_exit")) and room["map_index"] != next_room["map_index"]
                    for room, next_room in zip(rooms, rooms[1:]))
            and not (rooms[-1].get("exit") or rooms[-1].get("allow_early_exit")))


def confirm_release(target, receipt):
    detail = receipt.get("detail", {})
    return (detail.get("released") is True and detail.get("releaseInterrupted") is False
            and receipt.get("status") in {"dispatched", "observed", "failed"})


def allow_transition(before, after):
    prev, next_ = before.get("context_identity", {}), after.get("context_identity", {})
    if (before["target"] != after["target"] or not prev.get("character")
            or prev["character"] != next_.get("character")):
        return False
    scenes = prev.get("scene"), next_.get("scene")
    if scenes == ("dungeon", "dungeon"):
        run_id = prev.get("dungeon_run_id")
        return type(run_id) is int and run_id == next_.get("dungeon_run_id")
    return scenes in {("dungeon_select", "dungeon"), ("dungeon", "town")}


def matches(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(key in actual and matches(value, actual[key])
                                                for key, value in expected.items())
    return type(expected) is type(actual) and expected == actual


class Unconfirmed(Exception):
    """A bounded scenario step did not obtain its required evidence."""


class RoomAdvanced(Exception):
    """The current input led to the next room before the planned exit."""


class CombatAdvanced(Exception):
    """The configured cinematic has interrupted the remaining combat inputs."""


class GroundVisit:
    def __init__(self, scope, cursor, kinds):
        self.scope, self.cursor, self.kinds = scope, cursor, kinds
        self.items = {}
        self.latest = cursor
        self.gaps = 0
        self.snapshot_gap = -1
        self.checked = set()

    def accept(self, event):
        if event.get("kind") == "events.gap":
            self.gaps += 1
            return True
        data, seq = event.get("data"), event.get("eventSeq")
        if (event.get("kind") not in self.kinds or type(seq) is not int or seq <= self.cursor
                or not matches(self.scope, data)):
            return False
        key, point = data.get("groundKey"), xy(data.get("position"))
        if type(key) is not int or key <= 0 or not isinstance(data.get("evidence"), str) or not data["evidence"]:
            return False
        prior = self.items.get(key)
        if prior is not None and seq <= prior[1]:
            return False
        self.items[key] = (point, seq)
        self.latest = max(self.latest, seq)
        return True

    def snapshot(self, snapshot, through):
        sampled = {}
        for row in snapshot["items"]:
            key = row.get("groundKey") if isinstance(row, dict) else None
            if type(key) is int and key > 0 and row.get("candidate") is not False:
                point = xy(row.get("position"))
                previous = self.items.get(key)
                sampled[key] = previous if previous is not None and previous[0] == point else (point, through)
        if snapshot["coverage"] == "complete":
            sampled.update({key: item for key, item in self.items.items() if item[1] > through})
            self.items = sampled
        else:
            for key, item in sampled.items():
                if key not in self.items or self.items[key][1] <= through:
                    self.items[key] = item


class DungeonRun:
    push_route = False
    require_pickup = True
    required_actions = ACTIONS
    required_events = EVENTS

    def __init__(self, ctx, parameters):
        self.ctx = ctx
        self.p = parameters
        self.assertions = []
        self.refs = []
        self.cursor = None
        self.sample = None
        self.run_id = None
        self.room = None
        self.room_visit = None
        self.early_room = None
        self.combat_end_id = None
        self.room_clear = None
        self.clear_cursor = None
        self.cast_refs = []
        self.pickup_refs = []
        self.pickup_sequences = set()
        self.ground_attempts = set()
        self.ground_visit = None
        self.post_clear_ground_attempted = False
        self.wait_ms = parameters.get("wait_ms", 30_000)

    def check(self, step, expected, actual, refs, *, passed, failure="unknown"):
        outcome = "satisfied" if passed else failure
        self.assertions.append({"assertion_id": step, "expected": expected, "actual": actual,
                                "required": True, "outcome": outcome, "source": "client",
                                "reason": f"{step}.{outcome}", "evidence_refs": list(refs)})
        if not passed:
            raise Unconfirmed(outcome)

    def identity(self):
        return {"character": self.p["character"], "runId": self.run_id,
                "dungeonId": self.p["dungeon_id"]}

    async def read(self, step, expected, *, transition=False, failure="unknown"):
        if transition:
            await self.ctx.describe(allow_transition=True)
        fields = tuple(expected)
        if self.combat_end_id is not None and CINEMATIC not in expected:
            fields = (*fields, CINEMATIC)
        sample, ref = await self.ctx.scene_state(fields)
        self.refs.append(ref)
        actual = sample["values"]
        if self.early_room is not None and expected.get(MAP) == self.room:
            next_room = self.room_identity(self.early_room)
            if matches(next_room, actual):
                self.check(f"{step}.next_room", next_room, actual, [ref], passed=True)
                raise RoomAdvanced
        self.stop_at_combat_boundary(actual)
        readable = expected.keys() <= actual.keys() and type(sample.get("cursor")) is int
        self.check(step, expected, actual, [ref], failure=failure if readable else "unknown",
                   passed=readable and matches(expected, actual))
        self.sample = sample
        self.cursor = sample["cursor"]

    async def event(self, step, kind, data, *, cursor=None, predicate=None, required=True, timeout_ms=None):
        cursor = self.cursor if cursor is None else cursor
        expected = {"kind": kind, "data": data, "after": cursor}
        event, ref = await self.ctx.wait_scene_event(kind, data, cursor,
                                                    timeout_ms=self.wait_ms if timeout_ms is None else timeout_ms)
        self.refs.append(ref)
        if event is None and not required:
            return None
        passed = (isinstance(event, dict) and event.get("kind") == kind
                  and type(event.get("eventSeq")) is int and event["eventSeq"] > cursor
                  and matches(data, event.get("data"))
                  and (predicate is None or predicate(event["data"])))
        self.check(step, expected, event, [ref], passed=passed)
        self.cursor = event["eventSeq"]
        return event["data"]

    async def action(self, step, kind, *, statuses=("dispatched", "observed"), detail=None,
                     sample_valid_until=None, interrupt_attack=False, **fields):
        deadline = self.sample["_received_perf_counter"] + START_AGE_SECONDS
        if sample_valid_until is not None:
            deadline = min(deadline, sample_valid_until)
        options = {}
        if interrupt_attack and self.room_clear is not None:
            if self.room_cleared():
                return None
            options["interrupt_on"] = self.room_clear
        action = await self.ctx.native_action(
            {"kind": kind, **fields}, registration=BEHAVIOR_REGISTRATION, sample_valid_until=deadline, **options,
        )
        receipt = action.receipt if action is not None else {}
        refs = [action.evidence_ref] if action is not None else self.refs[-1:]
        self.refs.extend(refs if action is not None else [])
        if action is not None and getattr(action, "interrupted", False):
            not_executed = (receipt.get("status") == "rejected"
                            and receipt.get("detail", {}).get("notExecuted") is True)
            released = not_executed or confirm_release(self.ctx.target_description, receipt)
            self.check(f"{step}.interrupted", {"room_cleared": True, "input_resolved": True},
                       receipt, refs, passed=interrupt_attack and self.room_cleared() and released)
            return action
        expected = {"kind": kind, "status": list(statuses), "detail": detail or {}}
        released = kind not in {"move", "cast_skill", "press_binding", "press_binding_chord", "press_key"} or confirm_release(
            self.ctx.target_description, receipt)
        self.check(step, expected, receipt, refs,
                   passed=receipt.get("status") in statuses and released
                   and matches(detail or {}, receipt.get("detail", {})),
                   failure="not_satisfied" if receipt.get("status") == "rejected" else "unknown")
        return action

    def room_identity(self, map_index):
        return {SCENE: "dungeon", CHARACTER: self.p["character"], DUNGEON: self.p["dungeon_id"],
                RUN: self.run_id, MAP: map_index}

    def room_state(self):
        return {**self.room_identity(self.room), READY: True}

    def stop_at_combat_boundary(self, state):
        if self.combat_end_id is not None and matches({**self.room_state(), CINEMATIC: self.combat_end_id}, state):
            raise CombatAdvanced

    async def move_route(self, step, moves, *, crosses_room=False):
        for index, move in enumerate(moves):
            statuses = ("observed", "dispatched") if crosses_room and index == len(moves) - 1 else ("observed",)
            await self.move(f"{step}.{index}.move", move, statuses=statuses)

    async def move(self, step, move, *, statuses=("observed",)):
        await self.read(f"{step}.context", self.room_state())
        await self.action(step, "move", direction=move["direction"], durationMs=move["duration_ms"], statuses=statuses)

    async def motion_stop(self, action):
        movement = action.receipt["detail"].get("movement_observation", {})
        stable_after = xy(movement.get("after")) if movement.get("stableAfterRelease") is True else None
        pushed = None
        if (stable_after is not None and movement.get("stopSource") == NATIVE_DUNGEON_STOP
                and self.ctx.target_description.get("dungeon_position_after_stop")):
            event, _, ref = await self.ctx.wait_action_event(action, DUNGEON_POSITION_AFTER_STOP, timeout_ms=100)
            self.refs.append(ref)
            scope = {**self.identity(), "mapIndex": self.room, "scene": "dungeon"}
            position = position_after_stop(action, event, scope)
            if position is not None:
                pushed = (*position, action.evidence_ref, ref)
        return stable_after, pushed

    async def waypoint_position(self, step, stable_after, pushed, *, allow_in_motion):
        context = self.room_state()
        await self.read(f"{step}.context", {**context, CINEMATIC: None})
        if pushed is not None:
            point, expires, receipt_ref, event_ref = pushed
            if perf_counter() < expires:
                refs = [receipt_ref, event_ref, self.refs[-1]]
                self.check(f"{step}.position", NATIVE_DUNGEON_STOP, {"position": point}, refs, passed=True)
                return point, expires, refs
        refs = self.refs[-2:] if stable_after is not None else self.refs[-1:]
        expected = {**context, CINEMATIC: None, "position_required": "fresh" if allow_in_motion else "stationary"}
        for attempt in range(STATIONARY_RETRIES + 1):
            freshness = POSE_FIELDS[:1] if allow_in_motion or stable_after is not None else POSE_FIELDS
            observation, ref = await self.ctx.observe(
                (*context, CINEMATIC, *POSE_FIELDS), max_age_ms=0, freshness_fields=freshness,
            )
            self.refs.append(ref)
            refs.append(ref)
            values = {path: field["value"] for path, field in observation["fields"].items()
                      if field.get("availability") == "known"}
            self.stop_at_combat_boundary(values)
            point = xy(values.get(POSE_FIELDS[0]))
            expires = self.ctx.sample_valid_until(observation, MAX_IDLE_SAMPLE_AGE_MS)
            same_room = matches(context, values) and values.get(CINEMATIC) is None
            corroborated = (point is not None and stable_after is not None
                           and all(abs(a - b) <= 1 for a, b in zip(point, stable_after)))
            valid = (same_room and point is not None and expires is not None and perf_counter() < expires
                     and (allow_in_motion or corroborated or (stable_after is None and values.get(POSE_FIELDS[1]) is False)))
            if valid or not same_room:
                break
            if attempt < STATIONARY_RETRIES:
                # The stationary field uses a 400 ms local pose window.
                # Missing position can be retried on the next fresh owner-thread read.
                stable_after = None
                if point is not None and not allow_in_motion:
                    await asyncio.sleep(.4)
                # A successfully refreshed pose cannot extend the earlier room sample.
                await self.read(f"{step}.recheck_{attempt + 1}", {**context, CINEMATIC: None})
                refs.append(self.refs[-1])
        self.check(f"{step}.position", expected, values, refs, passed=valid)
        return point, expires, refs

    async def waypoint(self, label, spec):
        target = (spec["x"], spec["y"])
        tolerance = (spec.get("tolerance_x", 22), spec.get("tolerance_y", 13))
        allow_in_motion = spec.get("allow_in_motion", False)
        budget = spec.get("max_moves", 6)
        previous_error = None
        stalled = 0
        lateral_detour = False
        stable_after = None
        pushed = None
        scope = {**self.identity(), "mapIndex": self.room, "scene": "dungeon"}
        before_waypoint = self.cursor
        for index in range(budget + 1):
            step = f"{label}.waypoint_{index}"
            point, expires, refs = await self.waypoint_position(step, stable_after, pushed, allow_in_motion=allow_in_motion)
            dx, dy = target[0] - point[0], target[1] - point[1]
            error = max(0, abs(dx) - tolerance[0]) + max(0, abs(dy) - tolerance[1])
            if error == 0:
                self.check(f"{label}.waypoint_reached", {"point": target, "tolerance": tolerance},
                           point, refs, passed=True)
                return
            stalled = stalled + 1 if previous_error is not None and error >= previous_error else 0
            detour = (allow_in_motion and not lateral_detour and stalled > 0
                      and abs(dx) > tolerance[0] and abs(dy) <= tolerance[1])
            budget_available = index < budget and stalled < 2
            if not budget_available and self.early_room is not None and type(before_waypoint) is int:
                expected_room = {**scope, "mapIndex": self.early_room}
                entered, ref = await self.ctx.wait_scene_event("scene.room_ready", expected_room, before_waypoint,
                                                               timeout_ms=min(self.wait_ms, 1500))
                self.refs.append(ref)
                refs = [*refs, ref]
                if (entered is not None and entered.get("kind") == "scene.room_ready"
                        and type(entered.get("eventSeq")) is int and entered["eventSeq"] > before_waypoint
                        and matches(expected_room, entered.get("data"))):
                    self.check(f"{step}.next_room", expected_room, entered, [ref], passed=True)
                    self.cursor = min(self.cursor, entered["eventSeq"] - 1)
                    raise RoomAdvanced
            self.check(f"{step}.movement_budget", {"max_moves": budget, "target": target}, point,
                       refs, passed=budget_available)
            previous_error = error
            if detour:
                # If an active opponent repeatedly knocks back the direct approach,
                # make one depth adjustment before trying the same target again.
                direction, duration = ("down" if dy >= 0 else "up"), 260
                lateral_detour = True
                previous_error, stalled = None, 0
            elif abs(dy) > tolerance[1] and (not lateral_detour or abs(dx) <= tolerance[0]):
                direction, duration = ("down" if dy > 0 else "up"), round(abs(dy) / .12)
            else:
                direction, duration = ("right" if dx > 0 else "left"), round(abs(dx) / .15)
            action = await self.action(f"{step}.move", "move", direction=direction,
                                       durationMs=max(60, min(2000, duration)), sample_valid_until=expires)
            stable_after, pushed = await self.motion_stop(action)

    def cinematics(self):
        cinematics = [item["cinematic"] for room in self.p["rooms"]
                      for item in (room, *room.get("combat_inputs", ())) if "cinematic" in item]
        cinematics.extend(room["combat_end_cinematic"] for room in self.p["rooms"] if "combat_end_cinematic" in room)
        return cinematics

    async def run(self):
        character = self.p["character"]
        dungeon = self.p["dungeon_id"]
        difficulty = self.p["difficulty_index"]
        authorization = action_authorization(self.ctx, self.p, "enter_selected_dungeon")
        events, actions = set(self.required_events), set(self.required_actions)
        cinematics = self.cinematics()
        if cinematics:
            events.update(("scene.cinematic_started", "scene.cinematic_ended"))
        if any("advance_key_index" in spec or any("engine_key_index" in key for key in spec.get("inputs", ()))
               for spec in cinematics):
            actions.add("press_key")
        if any("bindings" in item for room in self.p["rooms"] for item in room.get("combat_inputs", ())):
            actions.add("press_binding_chord")
        missing_events = sorted(events - set(self.ctx.target_description.get("event_kinds", ())))
        registration = replace(BEHAVIOR_REGISTRATION, required_actions=tuple(actions))
        missing_actions = [gap["name"] for gap in registration.missing(self.ctx.target_description)
                           if gap["kind"] == "action"]
        available_reads = set(self.ctx.target_description.get("semantic_reads", ()))
        missing_reads = sorted({DUNGEON_CATALOGUE, RESULT_CONTROLS} - available_reads)
        if missing_actions:
            ref = self.ctx.save("dungeon_capabilities", {"missing_actions": missing_actions})
            self.refs.append(ref)
            self.check("actions", [], missing_actions, [ref], passed=False)
        if missing_events:
            ref = self.ctx.save("dungeon_capabilities", {"missing_event_kinds": missing_events})
            self.refs.append(ref)
            self.check("capabilities", [], missing_events, [ref], passed=False)
        if missing_reads:
            ref = self.ctx.save("dungeon_capabilities", {"missing_reads": missing_reads})
            self.refs.append(ref)
            self.check("native_controls", [], missing_reads, [ref], passed=False)
        needs_chord_lead = any(key.get("lead_frames") for room in self.p["rooms"]
                              for key in room.get("combat_inputs", ()))
        if needs_chord_lead and not self.ctx.target_description.get("chord_lead_frames"):
            ref = self.ctx.save("dungeon_capabilities", {"missing_actions": ["act.press_binding_chord.lead_frames"]})
            self.refs.append(ref)
            self.check("chord_lead_frames", True, False, [ref], passed=False)
        needs_fresh_pose = any("waypoint" in key for room in self.p["rooms"] for key in room.get("combat_inputs", ()))
        if needs_fresh_pose and not self.ctx.target_description.get("sampling_freshness"):
            ref = self.ctx.save("dungeon_capabilities", {"missing_evidence": "native waypoint sample age"})
            self.refs.append(ref)
            self.check("waypoint_sampling", True, False, [ref], passed=False)
        start = {SCENE: "dungeon_select", CHARACTER: character}
        selection = {"dungeonId": dungeon, "difficultyIndex": difficulty}
        await self.read("start", start, failure="not_satisfied")
        await self.action("select", "select_dungeon", statuses=("observed",), detail=selection, **selection)
        catalogue, ref = await self.ctx.native_query("semantic.read", {"name": DUNGEON_CATALOGUE, "args": {}})
        self.refs.append(ref)
        self.check("selected", {"selected": selection}, catalogue, [ref],
                   passed=matches({"selected": selection}, catalogue))
        await self.read("entry_context", start)
        await self.action("enter", "enter_selected_dungeon", **selection, **authorization)
        entered = await self.event("entered", "scene.dungeon_entered", {"character": character, "dungeonId": dungeon},
                                   predicate=lambda data: type(data.get("runId")) is int and data["runId"] > 0)
        self.run_id = entered["runId"]
        rooms = self.p["rooms"]
        for index, room in enumerate(rooms):
            self.early_room = rooms[index + 1]["map_index"] if room.get("allow_early_exit") else None
            expected_pickups = ("pickup" in room and "ground_pickup" not in room) + sum(
                step.get("pickup") is True for step in room.get("combat_inputs", ())
            )
            pickup_start = len(self.pickup_refs)
            room_cursor = self.cursor
            collect = getattr(self.ctx, "collect_scene_events", None)
            data = self.pickup_identity(room["map_index"])
            received = []
            subscription = collect(PICKUP_ACK, data, room_cursor) if collect and self.require_pickup else nullcontext(received)
            try:
                async with subscription as received:
                    try:
                        await self.fight(index, room)
                    except RoomAdvanced:
                        if expected_pickups:
                            recorded = self.pickup_refs[pickup_start:]
                            self.check(f"room_{index}.pickup_before_exit", expected_pickups, len(recorded),
                                       recorded or self.refs[-1:], passed=len(recorded) == expected_pickups)
            finally:
                missing_room_events = self.archive_room_pickups(received, data, room_cursor)
            if self.require_pickup and (not self.pickup_refs or (missing_room_events and len(self.pickup_refs) == pickup_start)):
                await self.recover_pickup(f"room_{index}.pickup_during_combat", room_cursor)
        self.check_combat_completed()
        await self.settle()
        if self.require_pickup:
            self.check("pickup_confirmed", True, bool(self.pickup_refs), self.pickup_refs or self.refs[-1:],
                       passed=bool(self.pickup_refs))

    def check_combat_completed(self):
        self.check("combat_confirmed", True, bool(self.cast_refs), self.cast_refs or self.refs[-1:],
                   passed=bool(self.cast_refs))

    async def fight(self, index, room):
        label = f"room_{index}"
        self.room = room["map_index"]
        identity = {**self.identity(), "mapIndex": self.room}
        before_ready = self.cursor
        ready = await self.event(f"{label}.ready", "scene.room_ready", identity)
        await self.ctx.describe(allow_transition=True)
        self.ground_attempts.clear()
        self.post_clear_ground_attempted = False
        cursor = self.cursor
        kinds = self.ctx.target_description.get("event_kinds", ())
        visit = ready.get("visitId")
        self.room_visit = visit
        scoped = {**identity, "visitId": visit} if type(visit) is int and visit > 0 else identity
        ground_kinds = tuple(kind for kind in (GROUND_ADDED, GROUND_UPDATED) if kind in kinds)
        planned_pickup = "ground_pickup" in room or any(
            step.get("pickup") == "if_available" for step in room.get("combat_inputs", ())
        )
        if ground_kinds and planned_pickup and self.has_ground_items():
            self.ground_visit = GroundVisit(scoped, cursor, ground_kinds)
        if ROOM_CLEAR in kinds:
            self.room_clear = asyncio.create_task(self.watch_room_clear(label, scoped, cursor))
        try:
            async with self.monitor_ground():
                if self.room_clear is not None:
                    # A replayed clear can already be available before the first input.
                    await asyncio.sleep(0)
                await self.fight_ready(index, room, label, identity, before_ready)
        finally:
            if self.room_clear is not None:
                if not self.room_clear.done():
                    self.room_clear.cancel()
                await asyncio.gather(self.room_clear, return_exceptions=True)
                self.room_clear = None
            self.ground_visit = None

    @asynccontextmanager
    async def monitor_ground(self):
        visit = self.ground_visit
        if visit is None:
            yield
            return

        def receive(event, ref):
            if visit.accept(event):
                self.refs.append(ref)

        monitor = getattr(self.ctx, "monitor_scene_events", None)
        if monitor is not None:
            async with monitor(visit.kinds, visit.scope, visit.cursor, receive):
                await self.refresh_ground_baseline()
                yield
            return

        # Legacy fixture ports expose a cursor-based native wait rather than a
        # living subscription. Keep the same replay floor and filters.
        async def replay():
            cursor = visit.cursor
            while True:
                event, ref = await self.ctx.wait_scene_event(visit.kinds, visit.scope, cursor, timeout_ms=self.wait_ms)
                seq = event.get("eventSeq") if isinstance(event, dict) else None
                if type(seq) is not int or seq <= cursor:
                    return
                receive(event, ref)
                cursor = seq

        listener = asyncio.create_task(replay())
        try:
            await self.refresh_ground_baseline()
            yield
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

    async def refresh_ground_baseline(self):
        visit = self.ground_visit
        if visit is None or visit.snapshot_gap == visit.gaps:
            return
        visit.snapshot_gap = visit.gaps
        try:
            await self.ground_items()
        except ApiFault as error:
            self.refs.append(self.ctx.save("ground_pickup_fault", error.as_error()))

    async def watch_room_clear(self, label, identity, cursor):
        deadline = getattr(self.ctx, "deadline", None)
        timeout = self.wait_ms if deadline is None else min(300_000, max(1, ceil((deadline - monotonic()) * 1000)))
        try:
            event, ref = await self.ctx.wait_scene_event(ROOM_CLEAR, identity, cursor, timeout_ms=timeout)
        except (ApiFault, OSError, TimeoutError):
            return None
        self.refs.append(ref)
        if (not isinstance(event, dict) or event.get("kind") != ROOM_CLEAR
                or type(event.get("eventSeq")) is not int or event["eventSeq"] <= cursor
                or not matches(identity, event.get("data"))):
            return None
        evidence = event["data"].get("evidence")
        if not isinstance(evidence, str) or not evidence:
            return None
        self.check(f"{label}.room_cleared", {"kind": ROOM_CLEAR, "data": identity, "after": cursor},
                   event, [ref], passed=True)
        return event

    def room_cleared(self):
        task = self.room_clear
        return task is not None and task.done() and not task.cancelled() and task.result() is not None

    async def fight_ready(self, index, room, label, identity, before_ready):
        if "cinematic" in room:
            await self.cinematic(label, identity, room["cinematic"], before_ready)
        cast_cursor = self.cursor
        pickup_start = len(self.pickup_refs)
        boundary = room.get("combat_end_cinematic")
        self.combat_end_id = boundary["id"] if boundary is not None else None
        final = index == len(self.p["rooms"]) - 1
        deferred_pickups = ()
        try:
            await self.combat(label, identity, room, before_ready, final=final)
        except CombatAdvanced:
            required = [step for step in room.get("combat_inputs", ()) if step.get("pickup") is True]
            recorded = self.pickup_refs[pickup_start:]
            if self.room_cleared():
                deferred_pickups = required[len(recorded):]
            elif required:
                self.check(f"{label}.pickup_before_cinematic", len(required), len(recorded),
                           recorded or self.refs[-1:], passed=len(recorded) == len(required))
        finally:
            self.combat_end_id = None
        if boundary is not None:
            await self.combat_end_cinematic(label, identity, boundary, before_ready)
        for pickup_index, step in enumerate(deferred_pickups):
            await self.pickup(f"{label}.deferred_pickup_{pickup_index}", duration_ms=step.get("duration_ms"))
        if final:
            await self.event(f"{label}.clear", "scene.dungeon_cleared", {**identity, "clearMapIndex": self.room},
                             cursor=cast_cursor)
            self.clear_cursor = self.cursor
        await self.collect_room_ground(label, room, final=final)
        if "ground_pickup" not in room and "pickup" in room:
            await self.move_route(f"{label}.pickup", room["pickup"])
            await self.pickup(label)
        if not final:
            await self.exit_room(label, room)

    async def exit_room(self, label, room):
        await self.move_route(f"{label}.exit", room.get("exit", ()), crosses_room=True)

    async def combat_end_cinematic(self, label, identity, spec, cursor):
        await self.cinematic(f"{label}.combat_end", identity, spec, cursor)

    async def collect_room_ground(self, label, room, *, final):
        if "ground_pickup" in room:
            await self.ground_pickup(f"{label}.ground_pickup", room["ground_pickup"])
        else:
            await self.post_clear_ground(label, room)

    async def post_clear_ground(self, label, room):
        if (self.ground_visit is None or not self.room_cleared() or self.post_clear_ground_attempted
                or "ground_pickup" in room or not any(step.get("pickup") == "if_available"
                                                     for step in room.get("combat_inputs", ()))):
            return
        self.post_clear_ground_attempted = await self.ground_pickup(
            f"{label}.post_clear_pickup", {"max_distance": COMBAT_PICKUP_DISTANCE}
        )

    @staticmethod
    def required_after_room_clear(step):
        return ("direction" in step or "cinematic" in step or step.get("pickup") is True
                or ("binding" in step and step["binding"] != "I05")
                or ("bindings" in step and "I05" not in step["bindings"]))

    async def combat(self, label, identity, room, before_ready, *, final=False):
        await self.move_route(f"{label}.approach", room.get("approach", ()))
        for cast_index, skill in enumerate(room["skill_ids"]):
            await self.cast(f"{label}.cast_{cast_index}", identity, skill)
        inputs = room.get("combat_inputs", ())
        # Recorded approaches can end with a door staging waypoint followed
        # by an explicit exit move. Preserve that anchor after clearing.
        staging = bool(not final and room.get("exit") and inputs and "waypoint" in inputs[-1])
        for input_index, key in enumerate(inputs):
            step = f"{label}.input_{input_index}"
            if self.room_cleared():
                required = self.required_after_room_clear(key)
                if "waypoint" in key:
                    required = not staging or input_index == len(inputs) - 1 or any(
                        self.required_after_room_clear(remaining) for remaining in inputs[input_index + 1:]
                    )
                if not required:
                    continue
            if "direction" in key:
                await self.move(step, key)
            elif "waypoint" in key:
                if staging and input_index == len(inputs) - 1 and self.combat_end_id is None:
                    await self.post_clear_ground(label, room)
                await self.waypoint(step, key["waypoint"])
            elif "cinematic" in key:
                await self.cinematic(step, identity, key["cinematic"], before_ready)
            elif "skill_id" in key:
                await self.cast(step, identity, key["skill_id"], required=key.get("required", True))
            elif "pickup" in key:
                required = key["pickup"] is True
                duration_ms = key.get("duration_ms")
                if not required and self.has_ground_items():
                    await self.ground_pickup(step, {"max_distance": COMBAT_PICKUP_DISTANCE}, duration_ms=duration_ms)
                else:
                    await self.pickup(step, required=required, duration_ms=duration_ms)
            elif "bindings" in key:
                await self.read(f"{step}.context", self.room_state())
                lead_frames = key.get("lead_frames")
                lead = {"leadFrames": lead_frames} if lead_frames else {}
                action = await self.action(step, "press_binding_chord", detail={"keyPublished": True},
                                           bindingIds=key["bindings"], durationMs=key["duration_ms"],
                                           interrupt_attack="I05" in key["bindings"], **lead)
                if lead_frames and action is not None and not getattr(action, "interrupted", False):
                    detail = action.receipt["detail"]
                    self.check(f"{step}.lead", lead_frames, detail.get("leadFrames"), self.refs[-1:],
                               passed=chord_lead_confirmed(detail, lead_frames))
            else:
                await self.press(step, key["binding"], key["duration_ms"], interrupt_attack=key["binding"] == "I05")

    async def cast(self, step, identity, skill, *, required=True):
        if self.room_cleared():
            return
        await self.read(f"{step}.context", self.room_state())
        statuses = ("observed", "dispatched") if self.early_room is not None or not required else ("observed",)
        action = await self.action(step, "cast_skill", statuses=statuses,
                                   detail={"skillId": skill, "runId": self.run_id}, skillId=skill,
                                   interrupt_attack=True)
        if action is None:
            return
        receipt = action.receipt
        skill_event = {**identity, "skillId": skill, "actionId": receipt["actionId"]}
        if getattr(action, "interrupted", False):
            # A cast may itself have cleared the room before its input released.
            # Keep any independently confirmed cast, but never infer one from the clear.
            if receipt["status"] != "rejected":
                event = await self.event(f"{step}.confirmed", "skill.cast", skill_event,
                                         required=False, timeout_ms=min(350, self.wait_ms))
                if event is not None:
                    self.cast_refs.append(self.refs[-1])
            return
        if receipt["status"] != "observed":
            await self.read(f"{step}.post_input", self.room_state())
            if not required:
                return
            self.check(f"{step}.confirmed", "observed", receipt["status"], self.refs[-1:], passed=False)
        await self.event(f"{step}.confirmed", "skill.cast", skill_event)
        self.cast_refs.append(self.refs[-1])

    async def cinematic(self, label, identity, spec, cursor):
        data = {**identity, "cinematicId": spec["id"]}
        await self.event(f"{label}.cinematic_started", "scene.cinematic_started", data, cursor=cursor)
        started = self.cursor
        if not self.push_route:
            return await self.advance_movie(label, spec, data, started)
        # Subscribe once, before advancing the movie. A fast end stays queued during an input.
        done = asyncio.get_running_loop().create_future()
        gap = []

        def receive(event, ref):
            if event["kind"] == "events.gap":
                gap.append(ref)
            if not done.done():
                done.set_result((event, ref))

        async with self.ctx.monitor_scene_events(("scene.cinematic_ended",), data, started, receive):
            await self.advance_movie(label, spec, data, started, done)
            if not done.done():
                await asyncio.wait((done,), timeout=self.wait_ms / 1000)
        ended, ref = done.result() if done.done() else (None, None)
        expected = {"kind": "scene.cinematic_ended", "data": data}
        self.check(f"{label}.cinematic_ended", expected, ended, gap or ([ref] if ref else []),
                   passed=not gap and matches(expected, ended) and ended["eventSeq"] > started)
        self.cursor = ended["eventSeq"]

    async def advance_movie(self, label, spec, data, started, done=None):
        inputs = spec.get("inputs")
        if inputs is None:
            inputs = [{"engine_key_index": spec["advance_key_index"], "duration_ms": 90}] * spec["max_advances"]
        expected = {**self.room_state(), CINEMATIC: spec["id"]}
        for index, key in enumerate(inputs):
            if done is not None and done.done():
                return
            sample, ref = await self.ctx.scene_state((*self.room_state(), CINEMATIC))
            if done is not None and done.done():
                return
            self.refs.append(ref)
            state = sample["values"]
            if matches({**self.room_state(), CINEMATIC: None}, state):
                break
            step = f"{label}.cinematic_input_{index}"
            self.check(f"{step}.context", expected, state, [ref], passed=matches(expected, state))
            self.sample = sample
            if "binding" in key:
                await self.action(step, "press_binding",
                                  detail={"keyPublished": True, "binding": {"actionId": key["binding"]}},
                                  bindingId=key["binding"], durationMs=key["duration_ms"])
            else:
                await self.action(step, "press_key", detail={"keyPublished": True},
                                  engineKeyIndex=key["engine_key_index"], durationMs=key["duration_ms"])
            if done is not None:
                # Pace authorized key presses locally, with no repeated Driver wait requests.
                await asyncio.wait((done,), timeout=.35)
                continue
            ended, ref = await self.ctx.wait_scene_event("scene.cinematic_ended", data, started, timeout_ms=350)
            self.refs.append(ref)
            if ended is not None:
                self.check(f"{label}.cinematic_ended", data, ended, [ref], passed=True)
                self.cursor = ended["eventSeq"]
                return
        if done is None:
            await self.event(f"{label}.cinematic_ended", "scene.cinematic_ended", data, cursor=started)

    async def press(self, step, binding, duration_ms, *, interrupt_attack=False):
        await self.read(f"{step}.context", self.room_state())
        await self.action(step, "press_binding",
                          detail={"keyPublished": True, "binding": {"actionId": binding}},
                          bindingId=binding, durationMs=duration_ms, interrupt_attack=interrupt_attack)

    def pickup_identity(self, room=None):
        return {"character": self.p["character"], "runId": self.run_id,
                "mapIndex": self.room if room is None else room,
                "scene": "dungeon", "evidence": "client_ground_pickup_ack"}

    def archive_room_pickups(self, received, scope, cursor):
        gap = False
        for event in received:
            if event.get("kind") == "events.gap":
                gap = True
                self.refs.append(event["evidence_ref"])
                continue
            seq = event.get("eventSeq")
            if (event.get("kind") != PICKUP_ACK or type(seq) is not int or seq <= cursor
                    or seq in self.pickup_sequences or not matches(scope, event.get("data"))):
                continue
            ref = self.ctx.save("scene_event", {"target": self.ctx.target_description.get("target"),
                                "requested_kind": PICKUP_ACK, "requested_data": scope,
                                "after_cursor": cursor, "event": event, "failure": None,
                                "source": "native_subscription"})
            self.pickup_sequences.add(seq)
            self.pickup_refs.append(ref)
            self.refs.append(ref)
        return gap

    async def pickup(self, label, *, required=True, duration_ms=None):
        duration = self.p.get("pickup_duration_ms", 80) if duration_ms is None else duration_ms
        await self.press(f"{label}.pickup_action", self.p["pickup_binding"], duration)
        if required:
            await self.event(f"{label}.pickup_confirmed", PICKUP_ACK, self.pickup_identity())
            seq = self.cursor
            self.check(f"{label}.pickup_unique", "new event sequence", seq, self.refs[-1:],
                       passed=seq not in self.pickup_sequences)
            self.pickup_sequences.add(seq)
            self.pickup_refs.append(self.refs[-1])

    async def ground_pose(self, *, stable_after=None, pushed=None):
        context = self.room_state()
        expected = {**context, CINEMATIC: None, "/modal": None}
        state, ref = await self.ctx.scene_state(tuple(expected))
        self.refs.append(ref)
        values = state["values"]
        if self.early_room is not None:
            next_room = self.room_identity(self.early_room)
            if matches(next_room, values):
                raise RoomAdvanced
        if not matches(expected, values) or type(state.get("cursor")) is not int:
            return None
        valid_until = state["_received_perf_counter"] + START_AGE_SECONDS
        if pushed is not None and perf_counter() < pushed[1]:
            self.sample, self.cursor = state, state["cursor"]
            return pushed[0], min(pushed[1], valid_until)
        try:
            observation, ref = await self.ctx.observe(
                (*expected, *POSE_FIELDS), max_age_ms=0,
                freshness_fields=POSE_FIELDS[:1] if stable_after is not None else POSE_FIELDS,
            )
        except ApiFault:
            return None
        self.refs.append(ref)
        values = {path: field["value"] for path, field in observation["fields"].items()
                  if field.get("availability") == "known"}
        point = xy(values.get(POSE_FIELDS[0]))
        expires = self.ctx.sample_valid_until(observation, MAX_IDLE_SAMPLE_AGE_MS)
        stationary = values.get(POSE_FIELDS[1]) is False or (
            point is not None and stable_after is not None
            and all(abs(a - b) <= 1 for a, b in zip(point, stable_after)))
        if (point is None or not stationary or expires is None
                or not matches({**context, "/modal": None}, values) or values.get(CINEMATIC) is not None):
            return None
        self.sample, self.cursor = state, state["cursor"]
        return point, min(expires, valid_until)

    async def ground_items(self):
        started = perf_counter()
        visit = self.ground_visit
        through = visit.latest if visit is not None else None
        result, ref = await self.ctx.native_query("semantic.read", {"name": GROUND_ITEMS, "args": {
            "expectedRunId": self.run_id, "expectedMapIndex": self.room,
        }})
        self.refs.append(ref)
        scope = {"character": self.p["character"], "runId": self.run_id, "mapIndex": self.room,
                 "source": "client_dungeon_ground_objects"}
        if visit is not None and "visitId" in visit.scope and isinstance(result, dict) and "visitId" in result:
            scope["visitId"] = visit.scope["visitId"]
        age = result.get("captureAgeUpperBoundMs") if matches(scope, result) else None
        if (type(age) is not int or not 0 <= age <= MAX_IDLE_SAMPLE_AGE_MS
                or result.get("coverage") not in ("complete", "partial") or not isinstance(result.get("items"), list)):
            return None
        expires = started + (MAX_IDLE_SAMPLE_AGE_MS - age) / 1000
        if perf_counter() >= expires:
            return None
        if visit is not None:
            visit.snapshot(result, through)
        return result, expires

    async def ground_observation(self, *, max_distance=None, stable_after=None, pushed=None):
        fresh = set()
        try:
            pose = await self.ground_pose(stable_after=stable_after, pushed=pushed)
            if pose is not None and max_distance is not None and self.ground_visit is not None:
                visit = self.ground_visit
                point = pose[0]
                candidates = {(key, seq) for key, (position, seq) in visit.items.items()
                              if position is not None and dist(point, position) <= max_distance
                              and (self.room, key) not in self.ground_attempts}
                fresh = candidates - visit.checked
                if not fresh:
                    return None
                visit.checked.update(fresh)
            snapshot = await self.ground_items() if pose is not None else None
        except ApiFault as error:
            self.refs.append(self.ctx.save("ground_pickup_fault", error.as_error()))
            return None
        if snapshot is None or pose is None:
            return None
        result, snapshot_expiry = snapshot
        point, pose_expiry = pose
        expiry = min(snapshot_expiry, pose_expiry)
        if perf_counter() >= expiry:
            return None
        return (result, point, expiry, fresh) if max_distance is not None else (result, point, expiry)

    @staticmethod
    def ground_selection(snapshot):
        if "pickupSelection" not in snapshot:
            return "unknown", None
        selection = snapshot["pickupSelection"]
        if isinstance(selection, dict):
            key = selection.get("groundKey")
            if selection.get("status") == "selected" and type(key) is int and key > 0:
                return "selected", key
            for status in ("none", "unknown"):
                if matches({"status": status, "groundKey": None}, selection):
                    return status, None
        return "invalid", None

    @staticmethod
    def unique_ground_candidate(snapshot, key, point):
        if snapshot["coverage"] != "complete":
            return False
        nearby = []
        for row in snapshot["items"]:
            if not isinstance(row, dict):
                return False
            if row.get("candidate") is False:
                continue
            position = xy(row.get("position"))
            if position is None:
                return False
            if any(abs(a - b) > limit for a, b, limit in zip(point, position, GROUND_COORDINATE_REACH)):
                continue
            other = row.get("groundKey")
            if row.get("candidate") is not True or type(other) is not int or other <= 0:
                return False
            nearby.append(other)
        return nearby == [key]

    def has_ground_items(self):
        return GROUND_ITEMS in self.ctx.target_description.get("semantic_reads", ())

    async def ground_pickup(self, label, spec, *, duration_ms=None, initial_observation=None):
        first_ref = len(self.refs)
        max_distance = spec["max_distance"]

        def record(status, ground_key=None):
            ref = self.ctx.save("ground_pickup", {"step": label, "status": status, "ground_key": ground_key,
                                "scope": self.pickup_identity(), "ack_scope": "room",
                                "visit_id": self.ground_visit.scope.get("visitId") if self.ground_visit else None,
                                "evidence_refs": self.refs[first_ref:]})
            self.refs.append(ref)

        if not self.has_ground_items():
            record("unsupported")
            return
        if max_distance is not None and self.ground_visit is not None:
            await self.refresh_ground_baseline()
            if not any(position is not None and (key, seq) not in self.ground_visit.checked
                       and (self.room, key) not in self.ground_attempts
                       for key, (position, seq) in self.ground_visit.items.items()):
                return False
        first = initial_observation or await self.ground_observation(max_distance=max_distance)
        if first is None:
            record("unknown")
            return False
        result, point, expiry, *checked = first
        checked_now = checked[0] if checked else set()
        selection, selected_key = self.ground_selection(result)
        candidates = []
        unknown = result["coverage"] != "complete"
        for item in result["items"]:
            candidate = item.get("candidate") if isinstance(item, dict) else None
            if candidate is False:
                continue
            key = item.get("groundKey") if isinstance(item, dict) else None
            position = xy(item.get("position")) if isinstance(item, dict) else None
            if candidate is not True or type(key) is not int or key <= 0 or position is None:
                unknown = True
                continue
            distance = dist(point, position)
            cached = self.ground_visit.items.get(key) if self.ground_visit is not None else None
            already_checked = (max_distance is not None and cached is not None
                               and (key, cached[1]) in self.ground_visit.checked - checked_now)
            if ((max_distance is None or distance <= max_distance) and (self.room, key) not in self.ground_attempts
                    and not already_checked):
                candidates.append((key != selected_key, distance, key, position))
        if not candidates:
            record("unknown" if unknown or selection == "invalid" else
                   ("empty" if not result["items"] else "no_candidate"))
            return True
        _, _, key, original_position = min(candidates)
        if max_distance is not None and self.ground_visit is not None:
            self.ground_visit.checked.difference_update(entry for entry in checked_now if entry[0] != key)
        initial = result
        position = original_position
        moves = 0
        rechecked = False
        coordinate_fallback = False
        approach_cursor = self.cursor
        while True:
            selection, selected_key = self.ground_selection(result)
            reach = GROUND_COORDINATE_REACH if selection == "unknown" else GROUND_REACH
            if selection == "invalid":
                record("selection_unknown", key)
                return True
            if selection == "unknown" and (
                not self.unique_ground_candidate(initial, key, original_position)
                or not self.unique_ground_candidate(result, key, position)
            ):
                record("coordinate_unconfirmed", key)
                return True
            dx, dy = (target - origin for target, origin in zip(position, point))
            outside_x, outside_y = abs(dx) > reach[0], abs(dy) > reach[1]
            outside = outside_x or outside_y
            if not outside and rechecked:
                if selection == "unknown":
                    if position != original_position or not self.unique_ground_candidate(result, key, point):
                        record("coordinate_unconfirmed", key)
                        return True
                    coordinate_fallback = True
                elif selected_key != key:
                    record("selection_unconfirmed", key)
                    return True
                break
            prior_distance = dist(point, position)
            stable_after = pushed = None
            if outside:
                if moves == (4 if max_distance is None else 2):
                    record("approach_unconfirmed", key)
                    return True
                horizontal = "right" if dx > 0 else "left"
                vertical = "down" if dy > 0 else "up"
                travel_x, travel_y = abs(dx) / .15, abs(dy) / .12
                if outside_x and outside_y and self.ctx.target_description.get("diagonal_movement"):
                    direction, duration = f"{vertical}_{horizontal}", min(travel_x, travel_y)
                elif outside_x and (not outside_y or travel_x >= travel_y):
                    direction, duration = horizontal, travel_x
                else:
                    direction, duration = vertical, travel_y
                action = await self.action(f"{label}.approach_{moves}", "move", direction=direction,
                                           durationMs=max(60, min(1000, round(duration))), sample_valid_until=expiry)
                stable_after, pushed = await self.motion_stop(action)
                moves += 1
            second = await self.ground_observation(stable_after=stable_after, pushed=pushed)
            if second is None:
                record("unknown", key)
                return True
            result, point, expiry = second
            rechecked = True
            matching = [item for item in result["items"]
                        if isinstance(item, dict) and matches({"groundKey": key}, item)]
            if moves and not matching and result["coverage"] == "complete":
                pickup_start = len(self.pickup_refs)
                await self.recover_pickup(f"{label}.during_approach", approach_cursor)
                if len(self.pickup_refs) > pickup_start:
                    self.ground_attempts.add((self.room, key))
                    record("room_pickup_during_approach", key)
                    return True
            position = xy(matching[0].get("position")) if len(matching) == 1 and matching[0].get("candidate") is True else None
            if position is None or any(abs(a - b) > 1 for a, b in zip(original_position, position)):
                record("candidate_unconfirmed", key)
                return True
            if outside and dist(point, position) >= prior_distance:
                record("approach_unconfirmed", key)
                return True
        binding = self.p["pickup_binding"]
        if coordinate_fallback and binding != "I05":
            record("coordinate_unconfirmed", key)
            return True
        duration = self.p.get("pickup_duration_ms", 80) if duration_ms is None else duration_ms
        self.ground_attempts.add((self.room, key))
        await self.action(f"{label}.press", "press_binding",
                          detail={"keyPublished": True, "binding": {"actionId": binding}},
                          bindingId=binding, durationMs=min(duration, GROUND_PICKUP_TAP_MS), sample_valid_until=expiry)
        record("coordinate_input_released" if coordinate_fallback else "input_released", key)
        return True

    async def recover_pickup(self, label, cursor):
        next_cursor = self.cursor
        event = await self.event(label, PICKUP_ACK, self.pickup_identity(),
                                 cursor=cursor, required=False, timeout_ms=min(350, self.wait_ms))
        seq = self.cursor
        self.cursor = max(next_cursor, seq)
        if event is not None and seq not in self.pickup_sequences:
            self.pickup_sequences.add(seq)
            self.pickup_refs.append(self.refs[-1])

    async def card_controls(self):
        result, ref = await self.ctx.native_query("semantic.read", {"name": RESULT_CONTROLS,
                                                  "args": {"expectedRunId": self.run_id}})
        self.refs.append(ref)
        identity = {"runId": self.run_id, "mapIndex": self.room}
        self.check("card_controls_context", identity, result, [ref], passed=matches(identity, result))
        return result.get("controls", {}), ref

    async def return_ready(self, identity, card_cursor):
        native_push = RETURN_READY in self.ctx.target_description.get("event_kinds", ())
        if native_push:
            data = {**identity, "scene": "dungeon", "mapIndex": self.room}
            if await self.event("return_ready", RETURN_READY, data, cursor=card_cursor, required=False) is not None:
                return True
        # Some adapters expose the stage only as a query. ACK71 can precede
        # the stage that actually accepts the return input. A missed push allows
        # one read of the current panel after the bounded event wait.
        deadline = monotonic() + (0 if native_push else self.wait_ms / 1000)
        while True:
            controls, ref = await self.card_controls()
            if controls.get("stage") == 10 or monotonic() >= deadline:
                self.check("return_ready", {"stage": 10}, controls, [ref],
                           passed=controls.get("stage") == 10)
                return True
            await asyncio.sleep(min(.25, max(0, deadline - monotonic())))

    async def submit_return(self):
        await self.read("return_context", self.room_state())
        await self.action("return", "return_to_town", expectedRunId=self.run_id)

    async def settle(self):
        identity = {**self.identity(), "clearMapIndex": self.room}
        card_cursor = await self.select_reward(identity)
        # A disappearing panel can suppress input, never the event or terminal readback.
        if await self.return_ready(identity, card_cursor):
            await self.submit_return()
        await self.event("returned", "scene.dungeon_returned", {**identity, "scene": "town"})
        await self.read("terminal", {SCENE: "town", CHARACTER: self.p["character"]}, transition=True)

    async def select_reward(self, identity):
        await self.event("score_acknowledged", ACK, {**identity, "stage": "score_acknowledged"},
                         cursor=self.clear_cursor)
        await self.event("card_selection_acknowledged", ACK, {**identity, "stage": "card_selection_acknowledged"})
        card = self.p["card_index"]
        controls, ref = await self.card_controls()
        self.check("card_available", {"stage": 4, "available_card": card}, controls, [ref],
                   passed=controls.get("stage") == 4 and card in controls.get("availableFreeCards", ()))
        await self.read("card_context", self.room_state())
        card_cursor = self.cursor
        await self.action("select_card", "select_clear_card", detail={"runId": self.run_id,
                          "clearMapIndex": self.room, "cardIndex": card}, expectedRunId=self.run_id, cardIndex=card)
        await self.event("card_reward_acknowledged", ACK, {**identity, "stage": "card_reward_acknowledged"},
                         cursor=card_cursor)
        controls, ref = await self.card_controls()
        selection = {"selectedFreeCard": card, "acknowledgedFreeCard": card}
        self.check("card_confirmed", selection, controls, [ref], passed=matches(selection, controls))
        return card_cursor


async def execute(ctx, p, *, run_factory=DungeonRun):
    run = run_factory(ctx, p)
    try:
        await run.run()
    except Unconfirmed as error:
        failed_at_start = run.assertions[-1]["assertion_id"] == "start"
        status = ("rejected" if failed_at_start else "failed") if error.args[0] == "not_satisfied" else "unknown"
    else:
        status = "succeeded"
    stages = COMPLETION["required_stages"] if status == "succeeded" else ()
    return action_result(ctx.root_operation_id, status, stages=stages, path=PATH, refs=run.refs), run.assertions


async def behavior(ctx, p):
    result, _ = await execute(ctx, p)
    return result


async def test(ctx, p):
    result, assertions = await execute(ctx, p)
    verdict = {"succeeded": "PASS", "rejected": "ERROR", "failed": "FAIL", "unknown": "INCONCLUSIVE"}
    return {"verdict": verdict[result["status"]], "assertions": assertions, "evidence_refs": result["evidence_refs"]}


async def check_goal(ctx, p, outcomes):
    if not outcomes:
        return goal_result(GOAL_REGISTRATION, "unknown", "current_run_required")
    last = outcomes[-1]
    completion = {"succeeded": "satisfied", "failed": "not_satisfied", "rejected": "not_satisfied"}
    return goal_result(GOAL_REGISTRATION, completion.get(last["status"], "unknown"),
                       "normal_run_evidence_checked", last["evidence_refs"])


async def goal(ctx, p):
    return await check_goal(ctx, p, [await behavior(ctx, p)])


REQUIRED = {"required_actions": ACTIONS, "required_observations": ("state",),
            "confirm_release": confirm_release, "allow_context_transition": allow_transition,
            "validate_parameters": validate_route}
BEHAVIOR_REGISTRATION = Registration(
    BEHAVIOR, behavior, **REQUIRED,
    model_preconditions=("角色须位于指定普通副本的 dungeon_select，使用调用方提供的校准房间路线。"
                         "整个流程至少有一个房间提供已确认的普通拾取机会。",),
)
GOAL_REGISTRATION = Registration(GOAL, goal, **REQUIRED, allowed_behaviors=((NAME, VERSION),),
                                 check_goal=check_goal, model_fields=FIELDS,
                                 allow_parameters=lambda goal_parameters, step_parameters: goal_parameters == step_parameters,
                                 model_fallback_after=2)


def register(registry):
    from .dungeon_combat import REGISTRATION as DYNAMIC_GOAL

    registry.add("behavior", BEHAVIOR_REGISTRATION)
    registry.add("test", Registration(TEST, test, **REQUIRED))
    registry.add("goal", GOAL_REGISTRATION)
    registry.add("goal", DYNAMIC_GOAL)
