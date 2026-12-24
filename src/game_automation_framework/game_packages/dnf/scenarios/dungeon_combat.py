"""Model-directed combat using live, visit-scoped enemy and skill evidence."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass
from time import monotonic, perf_counter
from uuid import uuid4

from game_automation_framework.contracts import ApiFault, dump_json, validate, validate_model_reply, validate_model_request
from game_automation_framework.ports import ModelFault, ModelRequest, PlannerPolicy
from game_automation_framework.runtime.planner import record_model_fault
from game_automation_framework.runtime.registry import Registration
from game_automation_framework.runtime.service import goal_result
from . import dungeon
from .town import xy


ENEMIES = "dungeon_room_enemies"
CHANGED = "scene.room_enemies_changed"
LOCATION = "scene.dungeon_location_changed"
VISIT = "/details/dungeon_room_visit_id"
POSITION = "/position"
MAX_MOVE_MS = 280
MIN_MOVE_MS = 45
MAX_ATTACK_MS = 180
DEFAULT_ATTACK = {"range_x": 45, "range_y": 12}
ATTACK_BINDINGS = {"left": "I03", "right": "I04"}
COORDINATE_TOLERANCE = (12, 8)
FALLBACK_THRESHOLD = 2
SKILL_SLOTS = [str(index) for index in (*range(6), *range(7, 13))]

SKILL = dungeon.object_schema({"skill_id": {**dungeon.UINT32, "minimum": 1},
                               "range_x": {"type": "integer", "minimum": 1, "maximum": 1200},
                               "range_y": {"type": "integer", "minimum": 1, "maximum": 600}},
                              ("skill_id", "range_x", "range_y"))
ROOM = dungeon.object_schema({key: schema for key, schema in dungeon.ROOM["properties"].items()
                              if key in {"map_index", "cinematic", "combat_end_cinematic", "ground_pickup",
                                         "pickup", "exit", "allow_early_exit"}} | {"exit_waypoint": dungeon.WAYPOINT,
                                         "combat_cinematics": dungeon.array_schema(dungeon.CINEMATIC_STEP, 8, 1)},
                             ("map_index",))
PARAMETERS = dungeon.object_schema({**dungeon.PARAMETERS["properties"],
                                    "rooms": dungeon.array_schema(ROOM, 12, 1),
                                    "skills": dungeon.array_schema(SKILL, 12, 1),
                                    "basic_attack": dungeon.object_schema({
                                        "range_x": {"type": "integer", "minimum": 12, "maximum": 200},
                                        "range_y": {"type": "integer", "minimum": 8, "maximum": 100},
                                    }, ("range_x", "range_y")),
                                    "max_room_steps": {"type": "integer", "minimum": 1, "maximum": 96}},
                                   dungeon.PARAMETERS["required"])
REF = {"name": "dungeon.dynamic_run", "version": "1.0"}
COMPLETION = {**dungeon.COMPLETION, "contract_id": "dungeon.dynamic_run.settled_and_returned",
              "postconditions": [*dungeon.COMPLETION["postconditions"][:1],
                                 {"id": "combat", "description": "各指定访房收到本轮真实清场事件"},
                                 *dungeon.COMPLETION["postconditions"][2:]]}
GOAL = {**REF, "summary": "按实时怪物位置与技能栏状态动态战斗，正常拾取、翻牌并回城",
        "parameters_schema": PARAMETERS, "completion_contract": COMPLETION,
        "completion_contract_ref": {"name": COMPLETION["contract_id"], "version": COMPLETION["version"]}}
_TARGET = {"type": "string", "minLength": 1, "maxLength": 128}
DECISION = {"oneOf": [
    dungeon.object_schema({"enemy_id": _TARGET, "action": {"const": "move"},
                           "direction": dungeon.MOVE["properties"]["direction"],
                           "duration_ms": {"type": "integer", "minimum": MIN_MOVE_MS, "maximum": MAX_MOVE_MS}},
                          ("enemy_id", "action", "direction", "duration_ms")),
    dungeon.object_schema({"enemy_id": _TARGET, "action": {"const": "cast"}, "skill_id": dungeon.UINT32},
                          ("enemy_id", "action", "skill_id")),
    dungeon.object_schema({"enemy_id": _TARGET, "action": {"const": "attack"},
                           "direction": {"enum": list(ATTACK_BINDINGS)},
                           "duration_ms": {"type": "integer", "minimum": MIN_MOVE_MS, "maximum": MAX_ATTACK_MS}},
                          ("enemy_id", "action", "direction", "duration_ms")),
]}
PROMPT = (
    "你指挥一个地下城房间的一次普通输入。只输出符合 schema 的 JSON。只能选择当前活敌，"
    "按照当前目标的距离、朝向和冷却，从候选列表挑选一个 choice_id，并只返回这个字段。"
    "优先使用可用的近距技能，没有可用技能就近距普攻或短距离接近。"
)


def validate_route(p):
    rooms = p["rooms"]
    skills = p.get("skills", ())
    cinematics = [room_cinematics(room, including_initial=True) for room in rooms]
    return (len({skill["skill_id"] for skill in skills}) == len(skills)
            and all(len({spec["id"] for spec in specs}) == len(specs) for specs in cinematics)
            and any("pickup" in room or "ground_pickup" in room for room in rooms)
            and all(room.get("exit") and room["map_index"] != next_room["map_index"]
                    for room, next_room in zip(rooms, rooms[1:]))
            and not (rooms[-1].get("exit") or "exit_waypoint" in rooms[-1] or rooms[-1].get("allow_early_exit")))


def room_cinematics(room, *, including_initial=False):
    reserved = ("cinematic", "combat_end_cinematic") if including_initial else ("combat_end_cinematic",)
    return [*room.get("combat_cinematics", ()), *(room[key] for key in reserved if key in room)]


def room_snapshot(data, scope):
    if not dungeon.matches(scope, data):
        return None
    revision, count, rows = (data.get(key) for key in ("revision", "aliveCount", "enemies"))
    if (type(revision) is not int or revision < 0 or type(count) is not int or count < 0
            or data.get("coverage") != "complete" or not isinstance(rows, list) or len(rows) > 128):
        return None
    enemies = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        enemy_id, status, settlement = (row.get(key) for key in ("enemyId", "status", "settlement"))
        if (not isinstance(enemy_id, str) or not enemy_id.strip() or len(enemy_id) > 128 or enemy_id in enemies
                or status not in ("alive", "dead") or settlement not in ("unknown", "confirmed")
                or (status == "alive" and settlement != "unknown")):
            return None
        point = xy(row.get("position"))
        if status == "alive" and point is None:
            return None
        enemies[enemy_id] = (status, point, settlement)
    if count != sum(enemy[0] == "alive" for enemy in enemies.values()):
        return None
    return revision, enemies


@dataclass(frozen=True)
class CombatSample:
    revision: int
    enemies: dict
    point: tuple
    cooldowns: dict
    valid_until: float
    cursor: int

    @property
    def alive(self):
        return {key: point for key, (status, point, _) in self.enemies.items() if status == "alive"}


def close_enough(old, new):
    return all(abs(a - b) <= limit for a, b, limit in zip(old, new, COORDINATE_TOLERANCE))


def approach_directions(point, target, attack):
    dx, dy = (b - a for a, b in zip(point, target))
    if abs(dx) <= attack["range_x"] and abs(dy) <= attack["range_y"]:
        return []
    moves = []
    if abs(dx) > min(COORDINATE_TOLERANCE):
        moves.append("right" if dx > 0 else "left")
    if abs(dy) > min(COORDINATE_TOLERANCE):
        moves.append("down" if dy > 0 else "up")
    return moves


def choices(sample, skills, attack):
    px, py = sample.point
    result = {}
    for enemy, (x, y) in sample.alive.items():
        dx, dy = x - px, y - py
        in_range = [skill["skill_id"] for skill in skills
                    if abs(dx) <= skill["range_x"] and abs(dy) <= skill["range_y"]]
        ready = [skill for skill in in_range if sample.cooldowns.get(skill) == 0]
        basic = abs(dx) <= attack["range_x"] and abs(dy) <= attack["range_y"]
        result[enemy] = {"position": {"x": x, "y": y},
                         "directions": approach_directions(sample.point, (x, y), attack), "skill_ids": ready,
                         "attack_directions": ["right" if dx >= 0 else "left"] if basic else []}
    return result


def allowed(proposal, options):
    target = options.get(proposal["enemy_id"], {})
    if proposal["action"] == "cast":
        return proposal["skill_id"] in target.get("skill_ids", ())
    key = "attack_directions" if proposal["action"] == "attack" else "directions"
    return proposal["direction"] in target.get(key, ())


def deterministic(sample, options):
    px, py = sample.point
    alive = sample.alive
    ordered = sorted(alive, key=lambda key: (abs(alive[key][0] - px) + abs(alive[key][1] - py), key))
    for key in ordered:
        if options[key]["skill_ids"]:
            return {"enemy_id": key, "action": "cast", "skill_id": min(options[key]["skill_ids"])}
    for key in ordered:
        directions = options[key]["attack_directions"]
        if directions:
            return {"enemy_id": key, "action": "attack", "direction": directions[0], "duration_ms": 100}
    for key in ordered:
        x, y = alive[key]
        dx, dy = x - px, y - py
        directions = sorted(options[key]["directions"],
                            key=lambda direction: -abs(dx if direction in ("left", "right") else dy))
        if directions:
            return {"enemy_id": key, "action": "move", "direction": directions[0], "duration_ms": 100}
    return None


def model_choices(sample, options):
    px, py = sample.point
    alive = sample.alive
    candidates = {}

    def add(candidate):
        candidates[f"c{len(candidates) + 1}"] = candidate

    for enemy, option in sorted(options.items()):
        x, y = alive[enemy]
        for skill in option["skill_ids"]:
            add({"enemy_id": enemy, "action": "cast", "skill_id": skill})
        for direction in option["attack_directions"]:
            add({"enemy_id": enemy, "action": "attack", "direction": direction, "duration_ms": 100})
        for direction in option["directions"]:
            distance = abs(x - px) if direction in ATTACK_BINDINGS else abs(y - py)
            duration = max(MIN_MOVE_MS, min(MAX_MOVE_MS, round(distance / .15)))
            add({"enemy_id": enemy, "action": "move", "direction": direction, "duration_ms": duration})
    return candidates


class CombatPlanner:
    def __init__(self, ctx, profile):
        self.ctx, self.profile = ctx, profile
        self.policy = ctx.model_policy(profile) or PlannerPolicy()
        self.attempts = 0
        self.failures = []
        self.remaining_seconds = self.policy.total_deadline_ms / 1000
        self.cost = self.policy.attempt_cost_upper_bound_microusd or 0
        if self.policy.max_cost_microusd is not None and not self.cost:
            raise ApiFault("PRECONDITION_FAILED", "Model cost budget has no configured attempt upper bound")

    async def propose(self, sample, scope, options, clear_task, room_deadline):
        ctx = self.ctx
        if len(self.failures) >= FALLBACK_THRESHOLD:
            proposal = deterministic(sample, options)
            ctx.save("combat_fallback", {"scope": scope, "revision": sample.revision, "proposal": proposal,
                                         "failure_refs": list(self.failures)})
            return proposal
        started = monotonic()
        deadline = min(ctx.deadline, room_deadline, started + self.remaining_seconds)
        remaining_ms = int((deadline - started) * 1000)
        if self.attempts >= self.policy.attempt_limit or remaining_ms <= 0:
            raise ApiFault("PRECONDITION_FAILED", "Dungeon combat model budget exhausted")
        dead = {key: settlement for key, (status, _, settlement) in sample.enemies.items() if status == "dead"}
        candidates = model_choices(sample, options)
        schema = dungeon.object_schema({"choice_id": {"enum": list(candidates)}}, ("choice_id",))
        content = dump_json({"scope": scope, "revision": sample.revision, "position": sample.point,
                             "alive_count": len(options), "alive_enemies": options, "dead_enemies": dead,
                             "cooldowns_ms": sample.cooldowns, "candidates": candidates})
        input_estimate = sum(len(part.encode("utf-8")) for part in (PROMPT, content, dump_json(schema)))
        if (self.policy.context_tokens is not None
                and input_estimate + self.policy.max_output_tokens + 256 > self.policy.context_tokens):
            raise ApiFault("PRECONDITION_FAILED", "Model context cannot fit current dungeon evidence")
        request = ModelRequest(uuid4().hex, uuid4().hex, self.profile,
                               ({"role": "system", "content": PROMPT}, {"role": "user", "content": content}),
                               schema, {"total_deadline_ms": remaining_ms,
                                          "max_output_tokens": self.policy.max_output_tokens},
                               audit_sink=lambda data: ctx.save("model_transport", data))
        validate_model_request(request.as_dict())
        self.attempts += 1
        attempt_ref = ctx.save("combat_planning_request", {"model_request": request.as_dict(),
                               "attempt_limit": self.policy.attempt_limit,
                               "remaining_attempts": self.policy.attempt_limit - self.attempts,
                               "remaining_ms": remaining_ms, "input_token_upper_estimate": input_estimate,
                               "total_reserved_cost_microusd": self.attempts * self.cost})
        task = asyncio.create_task(ctx.generate_model(self.profile, request, deadline=deadline, count=self.attempts))
        try:
            done, _ = await asyncio.wait((task, clear_task), timeout=max(0, deadline - monotonic()),
                                         return_when=asyncio.FIRST_COMPLETED)
            if clear_task in done and clear_task.result():
                ctx.save("combat_plan_discarded", {"attempt_ref": attempt_ref, "reason": "room_cleared"})
                return None
            if task not in done:
                # A watcher that ended without evidence cannot make the model reply authoritative.
                async with asyncio.timeout_at(deadline):
                    await task
            reply = task.result()
            serialized = reply.as_dict()
            validate_model_reply(serialized)
            if (reply.model_request_id, reply.attempt_id, reply.metadata["profile_ref"]) != (
                    request.model_request_id, request.attempt_id, self.profile):
                raise ValueError("Model reply does not match combat attempt")
            ctx.span("model_attempt", started, status=reply.status, attempt_id=request.attempt_id)
            ref = ctx.save("model_attempt", {"attempt_ref": attempt_ref, "reply": serialized})
            if reply.status != "completed":
                self.failures.append(ref)
                return None
            validate(schema, reply.output)
            proposal = candidates[reply.output["choice_id"]]
            validate(DECISION, proposal)
            if not allowed(proposal, options):
                raise ValueError("Model selected an unavailable combat candidate")
            self.failures.clear()
            return proposal
        except (ModelFault, TimeoutError, ApiFault, ValueError, TypeError, AttributeError, KeyError) as error:
            self.failures.append(record_model_fault(ctx, attempt_ref, request.attempt_id, started, "failed",
                                 getattr(error, "code", "DEADLINE_EXCEEDED" if isinstance(error, TimeoutError)
                                         else "INTERNAL_ERROR"), getattr(error, "reason", type(error).__name__)))
            return None
        except asyncio.CancelledError:
            record_model_fault(ctx, attempt_ref, request.attempt_id, started, "cancelled",
                               "SOURCE_UNAVAILABLE", "MODEL_REQUEST_CANCELLED")
            raise
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.remaining_seconds -= monotonic() - started


class CombatRoom:
    def __init__(self, run, room, label, before_ready):
        self.run, self.ctx = run, run.ctx
        self.scope = {**run.identity(), "mapIndex": run.room, "visitId": run.room_visit}
        self.label, self.before_ready = label, before_ready
        self.cinematics = {spec["id"]: spec for spec in room_cinematics(room)}
        self.skills = run.p.get("skills", ())
        self.basic_attack = run.p.get("basic_attack", DEFAULT_ATTACK)
        self.latest = None
        self.latest_at = None
        self.coverage_lost = False
        self.coverage_epoch = 0
        self.stream_lost = False
        self.cinematic_sequence = None
        self.changed = asyncio.Event()
        self.interrupt = None
        self.target_enemy = None
        self.input_sample = None
        self.input_direction = None
        self.input_position = None
        self.settled = set()
        self.unconfirmed_skills = set()

    def confirm_deaths(self, snapshot, ref):
        revision, enemies = snapshot
        deaths = sorted(key for key, (status, _, settlement) in enemies.items()
                        if status == "dead" and settlement == "confirmed" and key not in self.settled)
        if deaths:
            self.settled.update(deaths)
            self.run.refs.append(self.ctx.save("combat_enemy_deaths", {"scope": self.scope, "revision": revision,
                                                                       "enemy_ids": deaths, "evidence_ref": ref}))

    def receive(self, event, ref):
        self.changed.set()
        self.run.refs.append(ref)
        kind = event["kind"]
        if kind == "events.gap":
            self.stream_lost = True
            self.invalidate_coverage()
            return
        data = event.get("data")
        if not dungeon.matches(self.scope, data):
            return
        if kind == "scene.cinematic_started":
            self.cinematic_sequence = event.get("eventSeq")
            self.stop_input()
            return
        if kind == LOCATION:
            if self.input_direction is not None and data.get("ready") is True:
                position = xy(data.get("position"))
                if position is not None:
                    self.input_position = position
                    self.check_input(self.latest[1])
            return
        snapshot = room_snapshot(data, self.scope)
        if snapshot is None:
            self.invalidate_coverage()
        elif self.latest is None or snapshot[0] >= self.latest[0]:
            if self.latest is not None and snapshot[0] == self.latest[0] and snapshot != self.latest:
                self.invalidate_coverage()
                return
            if self.latest != snapshot:
                self.latest_at = perf_counter()
            self.latest = snapshot
            self.confirm_deaths(snapshot, ref)
            self.check_input(snapshot[1])

    def check_input(self, enemies):
        if self.input_sample is None:
            return
        alive = {key: point for key, (status, point, _) in enemies.items() if status == "alive"}
        previous = self.input_sample.alive
        if alive.keys() != previous.keys() or self.target_enemy not in alive:
            self.stop_input()
            return
        point = alive[self.target_enemy]
        if self.input_direction is not None:
            if self.input_direction not in approach_directions(self.input_position, point, self.basic_attack):
                self.stop_input()
        elif not close_enough(previous[self.target_enemy], point):
            self.stop_input()

    def invalidate_coverage(self):
        self.coverage_lost = True
        self.coverage_epoch += 1
        self.stop_input()

    def stop_input(self):
        if self.interrupt is not None and not self.interrupt.done():
            self.interrupt.set_result(True)

    def clear_received(self, task):
        self.changed.set()
        if not task.cancelled() and task.exception() is None and task.result() is not None:
            self.stop_input()

    async def sample(self):
        run, ctx = self.run, self.ctx
        expected = {**run.room_state(), VISIT: self.scope["visitId"]}
        state, ref = await ctx.scene_state((*expected, dungeon.CINEMATIC))
        run.refs.append(ref)
        run.sample, run.cursor = state, state.get("cursor")
        if (type(run.cursor) is not int or state.get("context_ref") != ctx.context_ref
                or not dungeon.matches(expected, state.get("values"))):
            raise ApiFault("STALE_CONTEXT", "Dungeon combat room visit cannot be confirmed")
        if dungeon.CINEMATIC not in state["values"]:
            raise ApiFault("EVIDENCE_GAP", "The current dungeon cinematic state is unavailable")
        cinematic = state["values"][dungeon.CINEMATIC]
        if cinematic is not None:
            spec = self.cinematics.get(cinematic)
            if spec is None or (run.room_visit, cinematic) in run.completed_cinematics:
                raise ApiFault("EVIDENCE_GAP", "Current dungeon visit entered an unplanned or repeated cinematic")
            await run.advance_cinematic(f"{self.label}.combat_{cinematic}", self.scope, spec, self.before_ready)
            self.changed.set()
            return None
        position, pose_ref = await ctx.observe((*expected, dungeon.CINEMATIC, POSITION),
                                                max_age_ms=0, freshness_fields=(POSITION,))
        run.refs.append(pose_ref)
        values = {path: field["value"] for path, field in position["fields"].items()
                  if field.get("availability") == "known"}
        if values.get(dungeon.CINEMATIC) is not None:
            return None
        known_context = {field: expected[field] for field in expected.keys() & values.keys()}
        if (position.get("context_ref", ctx.context_ref) != ctx.context_ref
                or not dungeon.matches(known_context, values)):
            raise ApiFault("STALE_CONTEXT", "Player observation belongs to another dungeon visit")
        point = xy(values.get(POSITION))
        expires = ctx.sample_valid_until(position, dungeon.MAX_IDLE_SAMPLE_AGE_MS)
        if point is None or expires is None or not expected.keys() <= values.keys():
            # A stopped or interrupted input can leave one old pose. Wait for
            # another sample within the room deadline before authorizing any input.
            return None
        cooldowns = {}
        if self.skills:
            bar, bar_ref = await ctx.native_query("panel.read", {"panel": "skillbar", "slots": SKILL_SLOTS,
                                                                "fields": ["skillId", "cooldownMs", "hasBinding"]})
            run.refs.append(bar_ref)
            configured = {skill["skill_id"] for skill in self.skills}
            ambiguous = set()
            if bar.get("character") == self.scope["character"] and bar.get("status") == "loaded":
                for slot in bar.get("slots", ()):
                    skill, cooldown = slot.get("skillId"), slot.get("cooldownMs")
                    if type(skill) is not int or skill not in configured or skill in self.unconfirmed_skills:
                        continue
                    # A later slot cannot authorize an ambiguous cast_skill selection.
                    if (skill in cooldowns or type(cooldown) is not int or cooldown < 0
                            or slot.get("hasBinding") is not True):
                        ambiguous.add(skill)
                    else:
                        cooldowns[skill] = cooldown
            for skill in ambiguous:
                cooldowns.pop(skill, None)
        snapshot = await self.enemy_snapshot()
        if snapshot is None or (self.cinematic_sequence is not None and self.cinematic_sequence > run.cursor):
            return None
        return CombatSample(*snapshot, point, cooldowns, min(expires, self.latest_at + dungeon.START_AGE_SECONDS),
                            run.cursor)

    async def enemy_snapshot(self):
        if (not self.coverage_lost and not self.stream_lost and self.latest_at is not None
                and perf_counter() < self.latest_at + dungeon.START_AGE_SECONDS):
            return self.latest
        epoch = self.coverage_epoch
        reply, room_ref = await self.ctx.native_query("semantic.read", {"name": ENEMIES, "args": {
            "expectedRunId": self.scope["runId"], "expectedMapIndex": self.scope["mapIndex"],
            "expectedVisitId": self.scope["visitId"],
        }})
        self.run.refs.append(room_ref)
        snapshot = room_snapshot(reply, self.scope)
        if snapshot is None:
            raise ApiFault("EVIDENCE_GAP", "Complete enemy coverage for the current dungeon visit is unavailable")
        if self.coverage_epoch != epoch:
            return None
        if self.latest is not None and snapshot[0] <= self.latest[0]:
            if snapshot[0] < self.latest[0]:
                # The newer owner-thread observation was already delivered on the scoped stream.
                return None if self.coverage_lost or self.latest_at is None else self.latest
            if snapshot != self.latest:
                raise ApiFault("EVIDENCE_GAP", "Conflicting enemy observations share the same room revision")
        self.latest = snapshot
        self.latest_at = perf_counter()
        self.coverage_lost = False
        self.confirm_deaths(snapshot, room_ref)
        return snapshot

    async def wait_change(self, until):
        if self.run.room_cleared():
            return
        remaining = min(.2, until - monotonic())
        if remaining <= 0:
            raise ApiFault("EVIDENCE_GAP", "No verified dungeon combat action or room clear became available")
        try:
            await asyncio.wait_for(self.changed.wait(), remaining)
        except TimeoutError:
            pass
        finally:
            self.changed.clear()

    async def dispatch(self, label, proposal, reviewed, current):
        ctx, run = self.ctx, self.run
        enemy = proposal["enemy_id"]
        old, latest = reviewed.alive, current.alive
        move = proposal["action"] == "move"
        if (latest.keys() != old.keys() or enemy not in latest
                or (not move and not close_enough(old[enemy], latest[enemy]))
                or not close_enough(reviewed.point, current.point)
                or not allowed(proposal, choices(current, self.skills, self.basic_attack))
                or perf_counter() >= current.valid_until):
            ctx.save("combat_plan_discarded", {"scope": self.scope, "old_revision": reviewed.revision,
                                               "revision": current.revision, "reason": "combat_facts_changed",
                                               "proposal": proposal})
            return
        if run.room_cleared():
            return
        if self.coverage_lost or self.stream_lost or run.room_clear.done():
            raise ApiFault("EVIDENCE_GAP", "Required dungeon combat events are unavailable")
        self.target_enemy = enemy
        self.input_sample = current
        self.input_direction = proposal["direction"] if move else None
        self.input_position = current.point
        signal = self.interrupt = asyncio.get_running_loop().create_future()
        try:
            cast = proposal["action"] == "cast"
            if cast:
                body = {"kind": "cast_skill", "skillId": proposal["skill_id"]}
            elif proposal["action"] == "attack":
                body = {"kind": "press_binding_chord", "bindingIds": [ATTACK_BINDINGS[proposal["direction"]], "I05"],
                        "durationMs": proposal["duration_ms"]}
                if ctx.target_description.get("chord_lead_frames"):
                    body["leadFrames"] = 1
            else:
                axis = 0 if self.input_direction in ATTACK_BINDINGS else 1
                remaining = abs(latest[enemy][axis] - current.point[axis])
                duration = max(MIN_MOVE_MS, min(proposal["duration_ms"], round(remaining / .15)))
                body = {"kind": "move", "direction": self.input_direction, "durationMs": duration}
            run.refs.append(ctx.save("combat_plan_validated", {"scope": self.scope,
                                                                "planned_revision": reviewed.revision,
                                                                "validated_revision": current.revision,
                                                                "proposal": proposal, "action": body}))
            action = await ctx.native_action(body, registration=REGISTRATION, sample_valid_until=current.valid_until,
                                             interrupt_on=signal)
        finally:
            self.target_enemy = self.interrupt = self.input_sample = None
            self.input_direction = self.input_position = None
            if not signal.done():
                signal.cancel()
        if action is None:
            return
        run.refs.append(action.evidence_ref)
        receipt = action.receipt
        not_sent = receipt["status"] == "rejected" and receipt.get("detail", {}).get("notExecuted") is True
        if not_sent and not ctx.has_pending_action:
            return
        if self.latest[0] == current.revision:
            # After a real key, require a successor push or refresh the unchanged baseline before reusing it.
            self.latest_at = None
        run.check(f"{label}.input_released", True, receipt, [action.evidence_ref],
                  passed=not ctx.has_pending_action and dungeon.confirm_release(ctx.target_description, receipt))
        if receipt["status"] == "failed" and not action.interrupted:
            raise ApiFault("RESULT_UNKNOWN", "Ordinary combat input failed after dispatch")
        if cast:
            identity = {**run.identity(), "mapIndex": run.room,
                        "skillId": proposal["skill_id"], "actionId": receipt["actionId"]}
            event = await run.event(f"{label}.cast", "skill.cast", identity,
                                    cursor=current.cursor, required=False, timeout_ms=350)
            if event is not None:
                run.cast_refs.append(run.refs[-1])
            elif not action.interrupted:
                self.unconfirmed_skills.add(proposal["skill_id"])
                run.refs.append(ctx.save("combat_cast_unconfirmed", {
                    "identity": identity, "released_input_ref": action.evidence_ref,
                    "scope": self.scope,
                }))

    async def fight(self, label, planner):
        run, ctx = self.run, self.ctx
        if type(run.room_visit) is not int or run.room_visit <= 0 or run.room_clear is None:
            raise ApiFault("EVIDENCE_GAP", "Dungeon combat requires a native room visit and clear stream")
        run.room_clear.add_done_callback(self.clear_received)
        until = min(ctx.deadline, monotonic() + run.wait_ms / 1000)
        try:
            kinds = (CHANGED, "scene.cinematic_started") if self.cinematics else (CHANGED,)
            if LOCATION in ctx.target_description.get("event_kinds", ()):
                kinds = (*kinds, LOCATION)
            async with AsyncExitStack() as monitor:
                await monitor.enter_async_context(ctx.monitor_scene_events(kinds, self.scope, run.cursor, self.receive))
                restarted = False
                step = 0
                max_steps = run.p.get("max_room_steps", 48)
                while monotonic() < until:
                    ctx.guard()
                    if run.room_cleared():
                        return
                    reviewed = await self.sample()
                    if run.room_cleared():
                        return
                    if self.stream_lost and reviewed is not None:
                        if restarted:
                            raise ApiFault("EVIDENCE_GAP", "Dungeon combat stream could not be restored")
                        await monitor.aclose()
                        self.stream_lost = False
                        await monitor.enter_async_context(
                            ctx.monitor_scene_events(kinds, self.scope, reviewed.cursor, self.receive))
                        restarted = True
                        continue
                    if reviewed is None:
                        await self.wait_change(until)
                        continue
                    options = choices(reviewed, self.skills, self.basic_attack)
                    if not any(any(candidate[key] for key in ("directions", "attack_directions", "skill_ids"))
                               for candidate in options.values()):
                        await self.wait_change(until)
                        continue
                    if step >= max_steps:
                        break
                    step += 1
                    proposal = await planner.propose(reviewed, self.scope, options, run.room_clear, until)
                    if run.room_cleared():
                        return
                    if proposal is None or monotonic() >= until:
                        continue
                    current = await self.sample()
                    if current is not None and not self.stream_lost:
                        await self.dispatch(f"{label}.dynamic_{step}", proposal, reviewed, current)
            if not run.room_cleared():
                raise ApiFault("EVIDENCE_GAP", "No native clear was confirmed within the dungeon combat budget")
        finally:
            run.room_clear.remove_done_callback(self.clear_received)


class DynamicRun(dungeon.DungeonRun):
    def __init__(self, ctx, parameters, planner):
        super().__init__(ctx, parameters)
        self.planner = planner
        self.cleared_visits = set()
        self.completed_cinematics = set()

    def room_state(self):
        return {**super().room_state(), VISIT: self.room_visit}

    def cinematics(self):
        return [spec for room in self.p["rooms"] for spec in room_cinematics(room, including_initial=True)]

    async def advance_cinematic(self, label, identity, spec, cursor):
        key = self.room_visit, spec["id"]
        if key not in self.completed_cinematics:
            await self.cinematic(label, {**identity, "visitId": self.room_visit}, spec, cursor)
            self.completed_cinematics.add(key)

    async def combat_end_cinematic(self, label, identity, spec, cursor):
        await self.advance_cinematic(f"{label}.combat_end", identity, spec, cursor)

    async def combat(self, label, identity, room, before_ready, *, final=False):
        await CombatRoom(self, room, label, before_ready).fight(label, self.planner)
        self.cleared_visits.add((self.room, self.room_visit))

    async def exit_room(self, label, room):
        if "exit_waypoint" in room:
            await self.waypoint(f"{label}.exit.staging", room["exit_waypoint"])
        await super().exit_room(label, room)

    async def collect_room_ground(self, label, room, *, final):
        if not final or "ground_pickup" not in room:
            return await super().collect_room_ground(label, room, final=final)
        # Remaining loot can prevent the client from accepting the normal return.
        # Verify the cleared room independently and pursue only scoped ground objects.
        evidence_start = len(self.refs)
        observation = await self.ground_observation()
        snapshot = observation[0] if observation is not None else None
        for index in range(16):
            if observation is None or observation[0]["coverage"] != "complete" or not observation[0]["items"]:
                break
            before = len(self.ground_attempts)
            pickup_start = len(self.pickup_refs)
            cursor = self.cursor
            step = f"{label}.settlement_pickup_{index}"
            await self.ground_pickup(step, {"max_distance": None}, initial_observation=observation)
            if len(self.ground_attempts) == before:
                break
            if len(self.pickup_refs) == pickup_start:
                await self.recover_pickup(step, cursor)
            remaining = await self.ground_items()
            snapshot = remaining[0] if remaining is not None else None
            if snapshot is None or snapshot["coverage"] != "complete" or not snapshot["items"]:
                break
            observation = await self.ground_observation()
            if observation is None:
                # A sampled moving flag can outlive the native stop sample. A
                # separate fresh stance is only needed for another candidate.
                await asyncio.sleep(.4)
                observation = await self.ground_observation()
            if observation is not None:
                snapshot = observation[0]
        self.check(f"{label}.settlement_ground_empty", {"coverage": "complete", "items": []}, snapshot,
                   self.refs[evidence_start:], passed=dungeon.matches({"coverage": "complete", "items": []}, snapshot))

    def check_combat_completed(self):
        expected = len(self.p["rooms"])
        self.check("combat_confirmed", expected, len(self.cleared_visits), self.refs,
                   passed=len(self.cleared_visits) == expected)
        if self.p.get("skills"):
            self.check("skill_execution_confirmed", True, bool(self.cast_refs), self.cast_refs or self.refs[-1:],
                       passed=bool(self.cast_refs))


async def check_goal(ctx, p, outcomes):
    return goal_result(REGISTRATION, "unknown", "current_run_required")


async def require_policy(ctx, parameters):
    raise ApiFault("PRECONDITION_FAILED", "Dynamic dungeon combat requires a registered model policy")


async def run_policy(ctx, request):
    profile = request.get("policy_ref")
    if profile in (None, "rules") or not ctx.has_model_policy(profile):
        return await require_policy(ctx, request["parameters"])
    run = DynamicRun(ctx, request["parameters"], CombatPlanner(ctx, profile))
    try:
        await run.run()
    except dungeon.Unconfirmed as error:
        if run.assertions:
            failed = run.assertions[-1]
            run.refs.append(ctx.save("dynamic_dungeon_unconfirmed", failed))
        completion = "not_satisfied" if error.args[0] == "not_satisfied" else "unknown"
        return goal_result(REGISTRATION, completion, "dynamic_dungeon_evidence_incomplete", run.refs)
    return goal_result(REGISTRATION, "satisfied", "dynamic_dungeon_settled_and_returned", run.refs)


REGISTRATION = Registration(
    GOAL, require_policy, check_goal=check_goal, execute_policy=run_policy,
    required_actions=(*dungeon.ACTIONS, "stop_action", "press_binding_chord"), required_observations=("state",),
    required_native_queries=("panel.read",), required_semantic_reads=(ENEMIES, dungeon.DUNGEON_CATALOGUE,
                                                                   dungeon.RESULT_CONTROLS),
    required_event_kinds=(*sorted(dungeon.EVENTS), dungeon.ROOM_CLEAR, CHANGED),
    required_observation_fields=(POSITION, VISIT), requires_sampling_freshness=True,
    validate_parameters=validate_route, confirm_release=dungeon.confirm_release,
    allow_context_transition=dungeon.allow_transition,
)
