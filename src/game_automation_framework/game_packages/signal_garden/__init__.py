"""Signal Garden rules, actions and completion checks."""

from ...contracts import ApiFault, object_schema
from ...ports import ClientVersion
from ...runtime.registry import Registration
from ...runtime.service import action_result, goal_result, receipt_path

GAME_ID = "signal_garden"
SET_LAMP = "signal_garden.set_lamp"
COMPLETE = "signal_garden.complete"
VERSION = "1.0"
LAMPS = ("amber", "blue", "green")
LAMPS_FIELD = "/details/lamps"
COMPLETE_FIELD = "/details/complete"
OBSERVATION_FIELDS = ("/scene", LAMPS_FIELD, COMPLETE_FIELD)


def create_version(_config, _info):
    fields = frozenset(OBSERVATION_FIELDS)
    return ClientVersion(state_fields=fields, sampled_fields=fields)


async def read_garden(ctx):
    sample, ref = await ctx.scene_state(OBSERVATION_FIELDS)
    values = sample["values"]
    lamps = values.get(LAMPS_FIELD)
    if sample["context_ref"] != ctx.context_ref or values.get("/scene") != "garden":
        raise ApiFault("STALE_CONTEXT", "Signal Garden scene changed")
    if (not isinstance(lamps, dict) or any(type(lamps.get(lamp)) is not bool for lamp in LAMPS)
            or values.get(COMPLETE_FIELD) is not all(lamps[lamp] for lamp in LAMPS)):
        raise ApiFault("EVIDENCE_GAP", "Signal Garden state is incomplete or inconsistent")
    return sample, lamps, ref


async def set_lamp(ctx, parameters):
    lamp, lit = parameters["lamp"], parameters["lit"]
    start, lamps, ref = await read_garden(ctx)
    if lamps[lamp] is lit:
        return action_result(ctx.root_operation_id, "succeeded", stages=("client_observed",),
                             effects=({"lamp": lamp, "lit": lit},), refs=(ref,))

    native = await ctx.native_action({"kind": SET_LAMP, "lamp": lamp, "lit": lit}, registration=SET_LAMP_ENTRY,
                                     sample_valid_until=start["_received_perf_counter"] + 1)
    if native is None:
        raise ApiFault("EVIDENCE_GAP", "Signal Garden pre-action sample expired")
    receipt = native.receipt
    path = receipt_path(receipt)
    if receipt["status"] in {"failed", "rejected"}:
        return action_result(ctx.root_operation_id, receipt["status"], path=path, refs=(native.evidence_ref,))

    _, observed, after_ref = await read_garden(ctx)
    refs = (native.evidence_ref, after_ref)
    if observed[lamp] is not lit:
        return action_result(ctx.root_operation_id, "unknown", stages=("client_dispatched",), path=path, refs=refs)
    return action_result(ctx.root_operation_id, "succeeded", stages=("client_dispatched", "client_observed"),
                         path=path, effects=({"lamp": lamp, "lit": lit},), refs=refs)


async def check_goal(ctx, _parameters, _outcomes):
    sample, _, ref = await read_garden(ctx)
    if sample["values"][COMPLETE_FIELD]:
        return goal_result(COMPLETE_ENTRY, "satisfied", "all_lamps_lit", [ref])
    return goal_result(COMPLETE_ENTRY, "not_satisfied", "lamps_unlit", [ref])


async def complete_garden(ctx, parameters):
    _, lamps, _ = await read_garden(ctx)
    for lamp in LAMPS:
        if not lamps[lamp]:
            action = await set_lamp(ctx, {"lamp": lamp, "lit": True})
            if action["status"] != "succeeded":
                break
    return await check_goal(ctx, parameters, [])


SET_LAMP_ENTRY = Registration(
    {"name": SET_LAMP, "version": VERSION, "summary": "设置指定信号灯并独立确认灯的状态",
     "parameters_schema": object_schema({"lamp": {"enum": list(LAMPS)}, "lit": {"type": "boolean"}}, "lamp", "lit"),
     "result_schema": {"type": "object"}, "execution_paths": ["client_business_entry"],
     "required_capabilities": [{"name": SET_LAMP, "version": "1.1"}],
     "completion_contract": {"contract_id": SET_LAMP, "version": VERSION, "required_stages": ["client_observed"],
                             "postconditions": [{"id": "lamp_state", "description": "当前灯的实测状态等于目标值"}]},
     "redo_policy": "idempotent", "model_exposable": True,
     "cancellation": {"supported": True, "stops_future_steps": True,
                      "releases_owned_inputs": False, "rolls_back_effects": False}},
    set_lamp, required_actions=(SET_LAMP,), required_observations=("state",),
    required_observation_fields=OBSERVATION_FIELDS,
)

COMPLETE_ENTRY = Registration(
    {"name": COMPLETE, "version": VERSION, "summary": "点亮三盏信号灯并独立确认花园通关",
     "parameters_schema": object_schema({}),
     "completion_contract": {"contract_id": COMPLETE, "version": VERSION, "required_stages": [],
                             "postconditions": [{"id": "garden_complete", "description": "三盏灯均亮且实测通关"}]},
     "completion_contract_ref": {"name": COMPLETE, "version": VERSION}},
    complete_garden, required_actions=(SET_LAMP,), required_observations=("state",),
    required_observation_fields=OBSERVATION_FIELDS, allowed_behaviors=((SET_LAMP, VERSION),), check_goal=check_goal,
    model_fields=OBSERVATION_FIELDS, allow_parameters=lambda _goal, step: step["lit"] is True,
    model_preconditions=("从当前实测状态选出一盏未点亮的灯，提交 lit=true，随后按最新事实继续。",),
    model_replan=True, optional_knowledge=("signal_garden.rules.lamps",),
)


def register(registry, _drivers):
    registry.add("behavior", SET_LAMP_ENTRY)
    registry.add("goal", COMPLETE_ENTRY)
