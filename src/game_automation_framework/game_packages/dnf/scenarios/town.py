import asyncio
from math import isfinite

from game_automation_framework.runtime.registry import Registration
from game_automation_framework.runtime.service import action_result, goal_result
from ..state import TOWN_WALK_FIELD


NAME = "town.short_move"
VERSION = "1.0"
REF = {"name": NAME, "version": VERSION}
VERIFY_REF = {"name": "town.verify_settled", "version": VERSION}
MAX_IDLE_SAMPLE_AGE_MS = 500
MOVEMENT_POSITION_EVENT = "actor.movement_position"
POSE_FIELDS = ("/position", "/details/actor_motion/moving")
VECTORS = {"left": (-1, 0), "right": (1, 0), "up": (0, -1), "down": (0, 1)}
FIELDS = ("/position", "/scene", "/character", "/details/town_id", "/details/town_area_id",
          "/details/actor_motion/moving", "/modal")

RECTANGLE = {"type": "object", "additionalProperties": False,
             "required": ["min_x", "max_x", "min_y", "max_y"],
             "properties": {key: {"type": "number"} for key in ("min_x", "max_x", "min_y", "max_y")}}
PARAMETERS = {
    "type": "object", "additionalProperties": False,
    "required": ["direction", "duration_ms", "start", "goal", "character", "town_id", "town_area_id"],
    "properties": {
        "direction": {"enum": list(VECTORS)},
        "duration_ms": {"type": "integer", "minimum": 1, "maximum": 2000},
        "start": {**RECTANGLE, "description": "允许开始短移的起点矩形，边界包含在内，以 /position 的 x、y 为准。"},
        "goal": {**RECTANGLE, "description": "目标矩形，边界包含在内。x 与 y 必须同时落在对应轴的范围内。"},
        "character": {"type": "string", "minLength": 1, "maxLength": 128},
        "town_id": {"type": "integer", "minimum": 0}, "town_area_id": {"type": "integer", "minimum": 0},
    },
}
COMPLETION = {
    "contract_id": "town.short_move.released_and_settled", "version": VERSION,
    "required_stages": ["client_dispatched", "client_observed"],
    "postconditions": [
        {"id": "movement", "description": "关联原动作确认释放、释放后停稳及请求方向位移"},
        {"id": "destination", "description": "在同一角色、城镇与区域读回停稳坐标，并位于目标范围"},
    ],
}
VALIDATION_SCOPE = {
    "scope_version": "validation-scope/1", "operation_role": "stimulus",
    "entrypoint_ref": "driver.action.move", "required_execution_path": "input",
    "covered_steps": ["movement_input", "release", "stability", "destination"],
    "bypassed_steps": ["area_transition", "server_position_persistence"],
    "required_evidence": ["initial_observation", "correlated_move_receipt", "terminal_observation"],
}
COMMON = {**REF, "summary": "在城镇起点短移到目标矩形，并用关联原生回执确认按键释放后停稳",
          "parameters_schema": PARAMETERS}
BEHAVIOR = {
    **COMMON, "result_schema": {"type": "object"}, "execution_paths": ["input"],
    "required_capabilities": [{"name": "move", "version": "1.1"}],
    "completion_contract": COMPLETION, "redo_policy": "never",
    "cancellation": {"supported": True, "stops_future_steps": True, "releases_owned_inputs": True,
                     "rolls_back_effects": False},
    "model_exposable": True,
}
TEST = {**COMMON, "validation_scope": VALIDATION_SCOPE}
GOAL_COMPLETION = {
    "contract_id": "town.short_move.destination_settled", "version": VERSION,
    "required_stages": [],
    "postconditions": [{
        "id": "destination_settled",
        "description": "在当前角色及区域的目标范围内停稳，由新鲜观测或关联短移释放后样本证实",
    }],
}
VERIFY = {
    **BEHAVIOR, **VERIFY_REF, "summary": "仅当现场位置已在目标矩形内且采样年龄可证时，原地核实停稳",
    "required_capabilities": [], "completion_contract": GOAL_COMPLETION,
    "cancellation": {"supported": True, "stops_future_steps": True, "releases_owned_inputs": False,
                     "rolls_back_effects": False},
    "redo_policy": "idempotent",
}
GOAL = {**COMMON, "completion_contract": GOAL_COMPLETION,
        "completion_contract_ref": {"name": GOAL_COMPLETION["contract_id"], "version": VERSION}}


def valid_parameters(p):
    try:
        return all(p[key]["min_x"] <= p[key]["max_x"] and p[key]["min_y"] <= p[key]["max_y"]
                   and all(isfinite(value) for value in p[key].values()) for key in ("start", "goal"))
    except OverflowError:
        return False


def xy(position):
    if not isinstance(position, dict):
        return None
    x, y = position.get("x"), position.get("y")
    if not all(type(value) in (int, float) and isfinite(value) for value in (x, y)):
        return None
    return x, y


def contains(rect, point):
    return rect["min_x"] <= point[0] <= rect["max_x"] and rect["min_y"] <= point[1] <= rect["max_y"]


async def observe_town(ctx, *, max_age_ms, include_motion_details=False):
    if ctx.target_description.get("town_walk"):
        fields = (*FIELDS[:-2], TOWN_WALK_FIELD, FIELDS[-1])
        if include_motion_details:
            fields = (*fields, "/details/actor_motion")
        return await ctx.observe(fields, max_age_ms=max_age_ms, freshness_fields=("/position", TOWN_WALK_FIELD))
    return await ctx.observe(FIELDS, max_age_ms=max_age_ms, freshness_fields=POSE_FIELDS)


def read_state(observation):
    fields = observation["fields"]
    paths = (*FIELDS[:-2], TOWN_WALK_FIELD, FIELDS[-1]) if TOWN_WALK_FIELD in fields else FIELDS
    if any(fields.get(field, {}).get("availability") != "known" for field in paths):
        return None
    position, *context = (fields[path]["value"] for path in paths)
    point = xy(position)
    return (point, *context) if point is not None else None


def settled_position(state, p):
    if state is None:
        return None
    point, scene, character, town, area, moving, modal = state
    if ((scene, character, town, area) == ("town", p["character"], p["town_id"], p["town_area_id"])
            and moving is False and modal is None):
        return point
    return None


def assertion(assertion_id, expected, actual, refs, *, outcome, reason):
    return {"assertion_id": assertion_id, "expected": expected, "actual": actual, "required": True,
            "outcome": outcome, "source": "client", "reason": reason, "evidence_refs": list(refs)}


def synchronous_move_receipts(target):
    return target.get("version_properties", {}).get("synchronous_move_receipts") is True


def move_released(target, receipt):
    detail = receipt.get("detail", {})
    if detail.get("released") is not True or receipt["status"] not in {"observed", "failed", "dispatched"}:
        return False
    if synchronous_move_receipts(target):
        # This receipt format publishes released after finishing the input.
        return detail.get("releaseInterrupted") is not True
    return detail.get("releaseInterrupted") is False


def motion_result(target, receipt, origin, p):
    detail = receipt.get("detail", {})
    if receipt["status"] != "observed" or not move_released(target, receipt):
        return None
    if synchronous_move_receipts(target):
        # Synchronous receipts correlate movement with the original from/to.
        before, after = xy(detail.get("from")), xy(detail.get("to"))
        if (detail.get("direction"), detail.get("durationMs")) != (p["direction"], p["duration_ms"]):
            return None
    else:
        motion = detail.get("movement_observation", {})
        before, after = xy(motion.get("before")), xy(motion.get("after"))
        if (type(detail.get("heldMs")) is not int or detail["heldMs"] <= 0
                or motion.get("status") != "observed" or motion.get("stableAfterRelease") is not True):
            return None
        if target.get("town_walk"):
            source = motion.get("stopSource")
            if source == "client_motion_update":
                update = motion.get("nativeMotion")
                stopped = update.get("stopped") if isinstance(update, dict) else None
                if (not isinstance(stopped, dict) or stopped.get("velocity") != [0, 0]
                        or stopped.get("axisResult") != [0, 0]
                        or stopped.get("axisParameter") != [0, 0]):
                    return None
            elif source != "client_walk_direction" or motion.get("townWalkDirection") != [4, 4]:
                return None
    if before != origin or after is None:
        return None
    direction = VECTORS[p["direction"]]
    return after if sum((new - old) * vector for new, old, vector in zip(after, origin, direction)) > 0 else None


def pushed_final_position(event, elapsed_ms, receipt, p):
    if not isinstance(event, dict) or not isinstance(data := event.get("data"), dict):
        return None
    detail = receipt["detail"]
    motion = detail["movement_observation"].get("nativeMotion")
    stopped = motion.get("stopped") if isinstance(motion, dict) else None
    if (not isinstance(stopped, dict) or data.get("source") != "client_motion_update"
            or data.get("actionId") != receipt["actionId"]):
        return None
    stop_tick, sample_tick = stopped.get("tickMs"), data.get("sampleTickMs")
    if (not all(type(tick) is int and 0 <= tick < 2**32 for tick in (stop_tick, sample_tick))
            or data.get("stopTickMs") != stop_tick or not 0 < (sample_tick - stop_tick) % 2**32 < 2**31):
        return None
    held_ms = detail.get("heldMs")
    # The hold starts after submission and sampling starts after release. Rounded
    # down hold time can be subtracted from the local submit-to-delivery bound.
    if (type(held_ms) is not int or not 0 <= held_ms <= elapsed_ms
            or elapsed_ms - max(0, held_ms - 1) > MAX_IDLE_SAMPLE_AGE_MS):
        return None
    identity = (data.get("scene"), data.get("character"), data.get("townId"), data.get("townAreaId"))
    if (identity != ("town", p["character"], p["town_id"], p["town_area_id"])
            or data.get("modalOpen") is not False or data.get("settled") is not True
            or data.get("townWalkActive") is not False):
        return None
    return xy(data.get("position"))


async def read_terminal_position(ctx, before, destination, p):
    refs = []
    for attempt in range(3):
        after, ref = await observe_town(ctx, max_age_ms=0, include_motion_details=True)
        refs.append(ref)
        position = after["fields"].get("/position", {})
        native_walk = TOWN_WALK_FIELD in after["fields"]
        moving = after["fields"].get(TOWN_WALK_FIELD if native_walk else POSE_FIELDS[-1], {})
        if (attempt == 2 or position.get("availability") != "known" or xy(position.get("value")) != destination
                or moving.get("availability") not in {"stale", "unknown"}):
            break
        if not native_walk:
            await asyncio.sleep(0.04)
    after_sample = after["snapshot_ref"] or after["version"]
    fresh = (ctx.sample_is_fresh(after, MAX_IDLE_SAMPLE_AGE_MS) and after_sample is not None
             and after_sample != (before["snapshot_ref"] or before["version"]))
    return (settled_position(read_state(after), p) if fresh else None), refs


async def move(ctx, p, initial=None):
    before, before_ref = initial or await observe_town(ctx, max_age_ms=MAX_IDLE_SAMPLE_AGE_MS)
    state = read_state(before)
    origin = settled_position(state, p)
    valid_until = ctx.sample_valid_until(before, MAX_IDLE_SAMPLE_AGE_MS)
    if state is None or not ctx.sample_is_fresh(before, MAX_IDLE_SAMPLE_AGE_MS):
        setup, reason = "unknown", "Start or context not confirmed"
    elif origin is None or not contains(p["start"], origin) or contains(p["goal"], origin):
        setup, reason = "not_satisfied", "Confirmed start does not satisfy the required position or context"
    else:
        setup, reason = "satisfied", "Registered start independently read"
    assertions = [assertion("initial_position", p["start"], origin, [before_ref], outcome=setup, reason=reason)]
    if setup != "satisfied":
        return action_result(ctx.root_operation_id, "rejected", path="input", refs=[before_ref]), assertions
    native_result = await ctx.native_action(
        {"kind": "move", "direction": p["direction"], "durationMs": p["duration_ms"]},
        registration=MOVE_REGISTRATION, sample_valid_until=valid_until,
    )
    if native_result is None:
        assertions[0] = assertion("initial_position", p["start"], origin, [before_ref], outcome="unknown",
                                  reason="Start sample expired before dispatch")
        return action_result(ctx.root_operation_id, "rejected", path="input", refs=[before_ref]), assertions
    receipt, receipt_ref = native_result.receipt, native_result.evidence_ref
    refs = [before_ref, receipt_ref]
    detail = receipt.get("detail", {})
    destination = motion_result(ctx.target_description, receipt, origin, p)
    confirmed = destination is not None
    was_rejected = receipt["status"] == "rejected"
    if was_rejected:
        move_outcome, reason = "not_satisfied", "The correlated native action explicitly rejected the move"
    elif confirmed:
        move_outcome, reason = "satisfied", "Correlated native move sampling"
    else:
        move_outcome, reason = "unknown", "Required movement evidence absent"
    assertions.append(assertion("correlated_move", "Released, stable and moved in requested direction",
                                detail, [receipt_ref], outcome=move_outcome, reason=reason))
    if not confirmed:
        return action_result(ctx.root_operation_id, "rejected" if was_rejected else "unknown",
                             path="input", refs=refs), assertions
    if MOVEMENT_POSITION_EVENT in ctx.target_description.get("event_kinds", ()):
        event, elapsed_ms, event_ref = await ctx.wait_action_event(native_result, MOVEMENT_POSITION_EVENT,
                                                                  timeout_ms=150)
        final = pushed_final_position(event, elapsed_ms, receipt, p)
        final_refs = [event_ref]
    else:
        final, final_refs = await read_terminal_position(ctx, before, destination, p)
    refs.extend(final_refs)
    if final != destination:
        outcome, status, reason = "unknown", "unknown", "Terminal state does not corroborate receipt"
    elif not contains(p["goal"], final):
        outcome, status, reason = "not_satisfied", "failed", "Confirmed terminal position is outside target"
    else:
        outcome, status, reason = "satisfied", "succeeded", "Post-release position is confirmed in target"
    assertions.append(assertion("final_position", p["goal"], final, [receipt_ref, *final_refs],
                                outcome=outcome, reason=reason))
    return action_result(ctx.root_operation_id, status, stages=COMPLETION["required_stages"], path="input",
                         effects=[{"kind": "movement", "before": origin, "after": destination, "released": True}],
                         refs=refs), assertions


async def behavior(ctx, p):
    result, _ = await move(ctx, p)
    return result


async def test(ctx, p):
    result, assertions = await move(ctx, p)
    if assertions[0]["outcome"] == "not_satisfied":
        verdict = "ERROR"
    elif any(item["outcome"] == "not_satisfied" for item in assertions[1:]):
        verdict = "FAIL"
    elif any(item["outcome"] == "unknown" for item in assertions):
        verdict = "INCONCLUSIVE"
    else:
        verdict = "PASS"
    return {"verdict": verdict, "assertions": assertions, "evidence_refs": result["evidence_refs"]}


async def verify_settled(ctx, p, initial=None):
    observation, ref = initial or await observe_town(ctx, max_age_ms=MAX_IDLE_SAMPLE_AGE_MS)
    point = settled_position(read_state(observation), p)
    if point is None or not ctx.sample_is_fresh(observation, MAX_IDLE_SAMPLE_AGE_MS):
        status = "unknown"
    else:
        status = "succeeded" if contains(p["goal"], point) else "failed"
    return action_result(ctx.root_operation_id, status, refs=[ref])


async def check_goal(ctx, p, outcomes):
    last = outcomes[-1] if outcomes else await verify_settled(ctx, p)
    completion = {"succeeded": "satisfied", "failed": "not_satisfied"}.get(last["status"], "unknown")
    return goal_result(GOAL_REGISTRATION, completion, "destination_completion_checked", last["evidence_refs"])


async def goal(ctx, p):
    initial = await observe_town(ctx, max_age_ms=MAX_IDLE_SAMPLE_AGE_MS)
    position = settled_position(read_state(initial[0]), p)
    if position is not None and contains(p["goal"], position):
        result = await verify_settled(ctx, p, initial)
    elif MOVE_REGISTRATION.available(ctx.target_description):
        result, _ = await move(ctx, p, initial)
    else:
        return goal_result(GOAL_REGISTRATION, "unknown", "missing_capability", [initial[1]])
    return await check_goal(ctx, p, [result])


def allow_parameters(goal_parameters, step_parameters):
    return (all(value == step_parameters[key] for key, value in goal_parameters.items() if key != "duration_ms")
            and step_parameters["duration_ms"] <= goal_parameters["duration_ms"])


OBSERVATION = {"required_observations": ("state",), "validate_parameters": valid_parameters,
               "requires_sampling_freshness": True, "required_observation_fields": FIELDS}
REQUIRED = {**OBSERVATION, "required_actions": ("move", "stop_move"), "confirm_release": move_released}
GOAL_REGISTRATION = Registration(
    GOAL, goal, **OBSERVATION, confirm_release=move_released, allowed_behaviors=((NAME, VERSION), (VERIFY_REF["name"], VERSION)),
    check_goal=check_goal, model_fields=FIELDS, allow_parameters=allow_parameters, model_replan=True,
    model_fallback_after=2,
)


MOVE_REGISTRATION = Registration(
    BEHAVIOR, behavior, **REQUIRED,
    model_preconditions=(
        "读取 /position 的 x、y。短移要求两个坐标均在 start 的对应轴范围内，同时当前位置在 goal 外，角色已停稳。",
        "短移起点与释放后的独立终点采样年龄均须在 500 ms 内，并与原生回执相符。",
    ),
)


def register(registry):
    registry.add("behavior", MOVE_REGISTRATION)
    registry.add("behavior", Registration(
        VERIFY, verify_settled, **OBSERVATION, read_only=True,
        model_preconditions=(
            "原地核实要求 /position 的 x 和 y 均在 goal 对应轴范围内，且 /details/actor_motion/moving 为 false。",
            f"坐标和移动状态的采集年龄上界均不得超过 {MAX_IDLE_SAMPLE_AGE_MS} ms；null 无法证明新鲜度。",
        ),
    ))
    registry.add("test", Registration(TEST, test, **REQUIRED))
    registry.add("goal", GOAL_REGISTRATION)
