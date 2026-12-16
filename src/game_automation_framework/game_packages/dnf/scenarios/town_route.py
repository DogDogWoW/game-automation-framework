"""Bounded town waypoint traversal with independent movement evidence."""

import asyncio
from time import perf_counter

from game_automation_framework.contracts import ApiFault
from game_automation_framework.runtime.service import receipt_path
from . import town


SCENE = "/scene"
ROLE = "/character"
MODAL = "/modal"


def requires(condition, message):
    if not condition:
        raise ApiFault("EVIDENCE_GAP", message)


class TownRoute:
    def __init__(self, ctx, character, town_id):
        self.ctx = ctx
        self.character = character
        self.town_id = town_id
        self.speed = [0.38, 0.20]

    async def state(self, scene, **expected):
        values = {SCENE: scene, MODAL: None,
                  **({ROLE: self.character} if scene != "character_select" else {}), **expected}
        sample, _ = await self.ctx.scene_state(tuple(values))
        requires(sample["context_ref"] == self.ctx.context_ref and type(sample["cursor"]) is int
                 and all(key in sample["values"] and sample["values"][key] == value for key, value in values.items()),
                 f"Unexpected state while expecting {scene}")
        return sample

    async def event(self, kind, data, cursor):
        event, _ = await self.ctx.wait_scene_event(kind, data, cursor, timeout_ms=20_000)
        requires(event is not None, f"Missing {kind}")
        return event

    async def observe_position(self, area):
        expires_at = perf_counter() + 3
        while perf_counter() < expires_at:
            observation, _ = await town.observe_town(self.ctx, max_age_ms=town.MAX_IDLE_SAMPLE_AGE_MS)
            state = town.read_state(observation)
            if state is not None:
                requires(state[1:5] == ("town", self.character, self.town_id, area) and state[-1] is None,
                         f"Unexpected scene, character, town area or modal before waypoint in area {area}")
                point = town.settled_position(state, {"character": self.character, "town_id": self.town_id,
                                                      "town_area_id": area})
                expires = self.ctx.sample_valid_until(observation, town.MAX_IDLE_SAMPLE_AGE_MS)
                if point is not None and expires is not None and expires > perf_counter():
                    return point, expires
            await asyncio.sleep(.09)
        raise ApiFault("EVIDENCE_GAP", f"Missing fresh stopped position in area {area}")

    async def confirm_crossing(self, area, crossing, cursor):
        requires(crossing is not None, "Unexpected transition while following town route")
        destination = crossing[0]
        if destination == "dungeon_select":
            await self.event("scene.changed", {"character": self.character, "scene": destination}, cursor)
            await self.ctx.describe(allow_transition=True)
            await self.state(destination)
        else:
            await self.event("scene.town_area_changed", {"character": self.character,
                             "before": {"townId": self.town_id, "areaId": area},
                             "after": {"townId": self.town_id, "areaId": destination}}, cursor)
            await self.ctx.describe(allow_transition=True)
            await self.observe_position(destination)

    async def go(self, area, x, y, *, crossing=None, tolerance=(12, 8), ceiling=450):
        trigger_bursts = 0
        crossing_cursor = None
        next_pose = None
        for _ in range(24):
            try:
                sample = await self.state("town", **{"/details/town_id": self.town_id, "/details/town_area_id": area})
                if next_pose and perf_counter() < next_pose[1]:
                    origin, expires = next_pose
                else:
                    origin, expires = await self.observe_position(area)
                next_pose = None
            except ApiFault as error:
                if crossing_cursor is None or error.code not in {"EVIDENCE_GAP", "STALE_CONTEXT"}:
                    raise
                await self.confirm_crossing(area, crossing, crossing_cursor)
                return
            offset = (x - origin[0], y - origin[1])
            axes = [axis for axis in (0, 1) if abs(offset[axis]) > tolerance[axis]]
            if not axes or trigger_bursts:
                if crossing is None:
                    return
                requires(trigger_bursts < 4, "Town trigger did not acknowledge the crossing")
                trigger_bursts += 1
                direction, duration = crossing[1], 98
            else:
                axis = max(axes, key=lambda item: abs(offset[item]) / self.speed[item])
                direction = (("left", "right") if axis == 0 else ("up", "down"))[offset[axis] > 0]
                duration = max(28, min(ceiling if len(axes) == 1 else min(ceiling, 175),
                                       round(abs(offset[axis]) / self.speed[axis] * .88)))
            result = await self.ctx.native_action({"kind": "move", "direction": direction, "durationMs": duration},
                                                  registration=town.MOVE_REGISTRATION, sample_valid_until=expires)
            requires(result is not None and town.move_released(self.ctx.target_description, result.receipt)
                     and receipt_path(result.receipt) == "input",
                     "Movement release is unresolved")
            receipt = result.receipt
            motion = receipt.get("detail", {}).get("movement_observation", {})
            if crossing is not None and direction == crossing[1]:
                crossing_cursor = sample["cursor"]
            if motion.get("status") == "scene_changed":
                await self.confirm_crossing(area, crossing, sample["cursor"])
                return
            expected = town.motion_result(self.ctx.target_description, receipt, origin,
                                          {"direction": direction, "duration_ms": duration})
            point = None
            if expected is not None and town.MOVEMENT_POSITION_EVENT in self.ctx.target_description.get("event_kinds", ()):
                pushed, elapsed, _ = await self.ctx.wait_action_event(result, town.MOVEMENT_POSITION_EVENT,
                                                                     timeout_ms=150)
                if pushed is not None:
                    point = town.pushed_final_position(pushed, elapsed, receipt,
                                                      {"character": self.character, "town_id": self.town_id,
                                                       "town_area_id": area})
                    # The destination coordinates can arrive before the area change.
                    if point != expected and crossing is not None and direction == crossing[1]:
                        await self.confirm_crossing(area, crossing, sample["cursor"])
                        return
                    requires(expected == point, "Movement receipt and pushed position differ")
                    # The sample follows release. Submission plus rounded-down hold time
                    # is a conservative lower bound on when the sample was captured.
                    held_ms = receipt["detail"]["heldMs"]
                    next_pose = (point, result.submitted_at +
                                 (max(0, held_ms - 1) + town.MAX_IDLE_SAMPLE_AGE_MS) / 1000)
                elif crossing is None:
                    raise ApiFault("EVIDENCE_GAP", "Missing independent pushed position")
            try:
                if point is None:
                    point, _ = await self.observe_position(area)
            except ApiFault as error:
                if error.code != "STALE_CONTEXT" or crossing is None:
                    raise
                # The release can complete before the town transition is logged.
                await self.confirm_crossing(area, crossing, sample["cursor"])
                return
            if expected != point and crossing is not None and direction == crossing[1]:
                await self.confirm_crossing(area, crossing, sample["cursor"])
                return
            requires(expected == point, "Movement receipt and independently settled position differ")
            axis = 0 if direction in {"left", "right"} else 1
            held = receipt["detail"]["heldMs"]
            distance = abs(point[axis] - origin[axis])
            self.speed[axis] = max(.08, min(.65, (self.speed[axis] + distance / held) / 2))
        raise ApiFault("EVIDENCE_GAP", "Town waypoint did not converge")

    async def waypoints(self, area, points):
        for x, y in points:
            await self.go(area, x, y)
