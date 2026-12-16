import asyncio
import hashlib
from time import monotonic, perf_counter
from uuid import uuid4

from ..contracts import (ApiFault, KNOWLEDGE_IDS, PLANNER_REQUEST_SCHEMA, PLANNER_SCHEMA, PLANNER_SYSTEM_PROMPT,
                         object_schema, validate, validate_model_reply, validate_model_request)
from ..knowledge import collect_for_registration
from ..ports import ModelFault, ModelReply, ModelRequest, PlannerPolicy
from .context_builder import build_context
from .repository import dump
from .service import action_result, goal_result


PROMPT_VERSION = "planner-system/3"
FLASH_GUIDE = """
优先根据当前角色进度和任务约束选择一个已注册行为。世界知识用于定位目标，材料、开放条件和已完成状态须由本次事实确认。
以下是互斥的 JSON 输出形式。只选目录中可用的项。引用须换成本轮真实 fact_ref 或 operation_ref。
刷新状态 {"schema_version":"planner-decision/1","decision":"observe","queries":[{"query":"goal.observe","version":"1.0","parameters":{}}]}
查原提交 {"schema_version":"planner-decision/1","decision":"observe","queries":[{"query":"goal.operation_status","version":"1.0","parameters":{}}]}
缺规则 {"schema_version":"planner-decision/1","decision":"observe","queries":[{"query":"knowledge.expand","version":"1.0","parameters":{"query":"当前版本的任务前置条件"}}]}
已满足 {"schema_version":"planner-decision/1","decision":"finish","evidence_refs":["本轮事实引用"]}
无法确认 {"schema_version":"planner-decision/1","decision":"blocked","code":"insufficient_evidence","message":"缺少独立读回","evidence_refs":[]}
若 constraints 含 execute_example，给出的是本次参数格式，仍需判断是否应当执行。否则按 behavior_catalog 填写 steps 中的 behavior、version、parameters，decision 为 execute，schema_version 同上。
query_history 只列最近查询。changed_ids 为空表示没有获得新的知识正文。不要重复查询，缺少关键条件请停止。
已提交、读回矛盾或效果未决时先查原操作，不能重交。无可用查询时用 blocked 和 unresolved_operation。
"""
MAX_MODEL_BYTES = 65536
QUERY = {
    "name": "goal.observe", "version": "1.0", "summary": "Refresh current goal observations",
    "read_only": True, "parameters_schema": {"type": "object", "additionalProperties": False},
    "result_description": "Read the registered goal's client fields including availability and age.",
}


STATUS_QUERY = {
    "name": "goal.operation_status", "version": "1.0", "summary": "Resolve the original native operation",
    "read_only": True, "parameters_schema": {"type": "object", "additionalProperties": False},
    "result_description": "Query the outstanding native ID without resending the action.",
}

KNOWLEDGE_QUERY = {
    "name": "knowledge.expand", "version": "1.0", "summary": "Retrieve more reference material for the current task",
    "read_only": True,
    "parameters_schema": object_schema({
        "query": {"type": "string", "minLength": 1, "maxLength": 500},
        "knowledge_ids": {**KNOWLEDGE_IDS, "maxItems": 8},
    }, "query"),
    "result_description": "Update the same knowledge context revision within its scope and budget.",
}


def query_step(query):
    return {"query": query["name"], "version": query["version"], "parameters": {}}


def planner_references(references):
    # Full sources stay in the run's knowledge_context, keyed by ID and revision.
    return [dict(row, source_refs=[{"evidence": "knowledge_context"}])
            if row.get("source_refs") and row.get("projection") == "summary"
            and row.get("package_id") in ("game.dnf", "game.dnf.local") else row for row in references]


def behavior_catalog(registration, registry, target, *, read_only=False):
    entries = {}
    for key in registration.allowed_behaviors:
        selected = registry.entries["behavior"].get(key)
        if (selected and (selected.read_only or not (registration.read_only or read_only))
                and selected.available(target) and selected.descriptor["model_exposable"]):
            entries[key] = selected
    return entries


def project(entry):
    descriptor = entry.descriptor
    result = {key: descriptor[key] for key in ("name", "version", "summary", "parameters_schema",
                                               "completion_contract", "redo_policy")}
    result["execution_path"] = descriptor["execution_paths"][0]
    if entry.model_preconditions:
        result["preconditions"] = list(entry.model_preconditions)
    return result


def model_payload(registration, request, observation, observation_ref, entries, remaining, remaining_ms,
                  feedback, recent, pending, *, projection=None):
    descriptor = registration.descriptor
    completion = descriptor["completion_contract"]
    # Goal-specific parameters stay data. They do not change the system policy or registered completion.
    constraints = [{"id": name, "text": dump(value)} for name, value in request["parameters"].items()]
    payload = {
        "goal": {"id": descriptor["name"], "description": request.get("description") or descriptor["summary"],
                 "completion_contract_ref": f"{completion['contract_id']}/{completion['version']}",
                 "completion_description": "；".join(condition["description"] for condition in completion["postconditions"])},
        "constraints": constraints,
        "facts": [{"fact_ref": observation_ref, "source": observation["source"], "authority": observation["authority"],
                   "context_scope": "current", "source_revision": str(observation["snapshot_ref"] or observation["version"]),
                   "capture_age_upper_bound_ms": observation["capture_age_upper_bound_ms"],
                   "values": observation["fields"]}],
        "recent_outcomes": recent[-8:], "inflight_operations": pending,
        "behavior_catalog": [project(entry) for entry in entries.values()],
        "query_catalog": [QUERY, STATUS_QUERY] if any(item["resolution_query"] for item in pending) else [QUERY],
        "evidence_excerpts": [],
        "limits": {"max_plan_steps": registration.model_max_steps, "max_queries": 1,
                   "remaining_planning_attempts": remaining, "remaining_run_ms": remaining_ms},
    }
    if projection is not None:
        payload["query_catalog"].append(projection.query_descriptor)
    if feedback:
        payload["validation_feedback"] = feedback
    return payload


def projection_query(projection, query):
    return projection is not None and (query["query"], query["version"]) == (
        projection.query_descriptor["name"], projection.query_descriptor["version"])


def validate_decision(content, entries, registration, request, permitted_refs, pending, used, *, observation=None,
                      projection=None, knowledge_active=False):
    if not isinstance(content, dict) or len(dump(content).encode("utf-8")) > MAX_MODEL_BYTES:
        raise ValueError("Model response exceeded supported limits")
    decision = content
    validate(PLANNER_SCHEMA, decision)
    if not set(decision.get("evidence_refs", ())) <= permitted_refs:
        raise ValueError("Model cited unavailable evidence")
    if pending and decision["decision"] in ("execute", "finish"):
        raise ValueError("An earlier operation has unresolved side effects")
    if decision["decision"] == "execute":
        steps = decision["steps"]
        if len(steps) > registration.model_max_steps:
            raise ValueError("Plan exceeds the registered step limit")
        for step in steps:
            key = step["behavior"], step["version"]
            registration_entry = entries.get(key)
            if registration_entry is None:
                raise ValueError("Plan selected an unavailable behavior")
            if getattr(registration, "read_only", False) and not registration_entry.read_only:
                raise ValueError("Read-only goal cannot request a write")
            if key in used and registration_entry.descriptor["redo_policy"] != "idempotent":
                raise ValueError("An earlier attempt does not permit repeating this behavior")
            validate(registration_entry.descriptor["parameters_schema"], step["parameters"])
            if registration_entry.validate_parameters and not registration_entry.validate_parameters(step["parameters"]):
                raise ValueError("Behavior parameters violate registration constraints")
            if registration.allow_parameters and not registration.allow_parameters(request["parameters"], step["parameters"]):
                raise ValueError("Plan changed a protected goal parameter")
            if projection is not None:
                projection.validate_step(step, observation)
    if decision["decision"] == "observe":
        allowed = [query_step(QUERY)] + [item["resolution_query"] for item in pending if item["resolution_query"]]
        if len(decision["queries"]) != 1:
            raise ValueError("Exactly one observation query is permitted")
        query = decision["queries"][0]
        if projection_query(projection, query):
            projection.validate_query(query["parameters"], observation)
        elif knowledge_active and (query["query"], query["version"]) == (KNOWLEDGE_QUERY["name"], KNOWLEDGE_QUERY["version"]):
            validate(KNOWLEDGE_QUERY["parameters_schema"], query["parameters"])
        elif query not in allowed:
            raise ValueError("Query is not in the read-only directory")
    return decision


def flash_example(payload, entries, registration, request, used):
    if not registration.allow_parameters or len(payload["constraints"]) >= 32:
        return
    for name, version in entries:
        sample = dict(schema_version="planner-decision/1", decision="execute",
                      steps=[dict(behavior=name, version=version, parameters=request["parameters"])])
        try:
            validate_decision(sample, entries, registration, request, set(), [], used)
        except (ApiFault, ValueError):
            continue
        text = dump(sample)
        if len(text) <= 500:
            payload["constraints"].append({"id": "execute_example", "text": text})
            return


async def probe_pending(ctx, pending, budget_end, *, used, entries, recent):
    if not pending or ctx.active is None:
        return pending
    binding = ctx.active
    try:
        deadline = min(budget_end, monotonic() + 0.5)
        async with asyncio.timeout_at(deadline):
            receipt = await ctx.runtime.client.status(binding, deadline=deadline)
        outstanding = ctx._pending(binding, receipt)
    except (ApiFault, OSError, TimeoutError):
        return pending
    ref = ctx.mark(binding, "planning_status", receipt)
    key = (recent[-1]["behavior"], recent[-1]["version"]) if recent else None
    entry = entries.get(key)
    confirm = entry.confirm_not_executed if entry else None
    if not outstanding and confirm and confirm("native_receipt", receipt):
        ctx.runtime.change(ctx.run_id, "operation.receipt", active=None,
                           active_operation_id=None, evidence_refs=ctx.refs)
        ctx.active = None
        if entry.descriptor["redo_policy"] == "if_confirmed_not_executed":
            used.discard(key)
        return []
    # A native phase alone cannot establish the registered goal's required effects.
    return [{**pending[0], "operation_ref": ref, "status": "accepted" if outstanding else "requires_resolution"}]


def remember_outcome(ctx, step, result):
    ref = ctx.save("planning_outcome", {"step": step, "result": result})
    return {"operation_ref": ref, "behavior": step["behavior"], "version": step["version"],
            "status": result["status"], "summary": f"Registered behavior reported {result['status']}.",
            "evidence_refs": result["evidence_refs"][:16]}


def retryable_fault(error):
    metadata = error.details.get("metadata") or {}
    if metadata.get("submitted") is not True:
        return None
    status = metadata.get("status")
    if error.code == "INTERNAL_ERROR" and error.reason == "MODEL_OUTPUT_INVALID" and status in (
            "invalid_output", "interrupted"):
        return "format"
    if error.code == "SOURCE_UNAVAILABLE":
        http = error.details.get("http_status", metadata.get("http_status"))
        if (http in (408, 429) or type(http) is int and 500 <= http <= 599
                or http is None and status == "transport_error"):
            return "transient"
    return None


def record_model_fault(ctx, attempt_ref, attempt_id, started, status, code, reason, details=None):
    ctx.span("model_attempt", started, status=status, attempt_id=attempt_id)
    return ctx.save("planning_fault", {"attempt_ref": attempt_ref, "attempt_id": attempt_id,
                                       "status": status, "code": code, "reason": reason, "details": details,
                                       "elapsed_ms": int((monotonic() - started) * 1000)})


def same_facts(before, after):
    return all(before[key] == after[key] for key in ("source", "authority", "fields"))


async def plan_goal(ctx, registration, request, *, initial_knowledge=None):
    registry = ctx.runtime.registry
    projection = (registry.planning_observations[registration.observation_profile]
                  if registration.observation_profile is not None else None)
    model = ctx.runtime.models[request["policy_ref"]]
    plan_id = uuid4().hex
    epoch = 0
    feedback = []
    outcomes, recent, pending = [], [], []
    used = set()
    last_result = None
    prior_entries = None
    attempts_for_plan = 0
    format_retried = False
    recoverable_failures = []
    side_effect_attempted = False
    policy = ctx.runtime.planner_policies.get(request["policy_ref"], PlannerPolicy())
    budget_end = min(ctx.deadline, monotonic() + policy.total_deadline_ms / 1000)
    if policy.max_cost_microusd is not None and not policy.attempt_cost_upper_bound_microusd:
        raise ApiFault("PRECONDITION_FAILED", "Model cost budget has no configured attempt upper bound")
    max_attempts = policy.attempt_limit
    reserved_cost = (policy.attempt_cost_upper_bound_microusd or 0) if policy.max_cost_microusd is not None else 0
    refreshed = None
    context_epoch = ctx.context_epoch
    projection_queries = set()
    knowledge_queries = set()
    query_history = []
    knowledge = initial_knowledge
    review_next = reviewed = False
    system = PLANNER_SYSTEM_PROMPT + FLASH_GUIDE if policy.flash else PLANNER_SYSTEM_PROMPT
    read_only = policy.flash and policy.reasoning_effort == "none"

    def catalog(target):
        return behavior_catalog(registration, registry, target, read_only=read_only)

    async def read_observation():
        if projection is None:
            return await ctx.observe(registration.model_fields)
        async with asyncio.timeout_at(budget_end):
            return await projection.observe(ctx, registration, pending, recent, deadline=budget_end)

    def advance():
        nonlocal plan_id, epoch, feedback, attempts_for_plan, budget_end, format_retried
        plan_id, epoch, feedback, attempts_for_plan, format_retried = uuid4().hex, epoch + 1, [], 0, False
        recoverable_failures.clear()
        budget_end = min(ctx.deadline, monotonic() + policy.total_deadline_ms / 1000)

    async def describe_for_plan():
        nonlocal context_epoch, last_result, refreshed, knowledge, review_next
        target = await ctx.describe(allow_transition=True, unresolved=bool(pending))
        changed = context_epoch != ctx.context_epoch
        if changed:
            context_epoch = ctx.context_epoch
            outcomes.clear()
            query_history.clear()
            knowledge_queries.clear()
            recent.clear()
            refreshed = None
            knowledge = None
            review_next = False
            last_result = None
            advance()
        return target, changed

    async def before_write():
        if read_only or registration.read_only or pending or ctx.active is not None:
            return goal_result(registration, "unknown", "write_not_permitted")
        if not policy.flash:
            return None
        if projection is None and any(observation["fields"].get(path, {}).get("availability") != "known"
                                      for path in registration.model_fields):
            return goal_result(registration, "unknown", "insufficient_evidence", [observation_ref])
        # Some workflows require new run evidence even with fully known input fields.
        current = await registration.check_goal(ctx, request["parameters"], [])
        if current["completion"] == "not_satisfied" or (
                current["completion"] == "unknown" and current["termination_reason"] == "current_run_required"):
            return None
        return current

    async def fixed_fallback(failure_ref):
        recoverable_failures.append(failure_ref)
        threshold = registration.model_fallback_after
        ctx.guard()
        if (threshold is None or read_only or registration.read_only or len(recoverable_failures) < threshold
                or side_effect_attempted or pending or ctx.active is not None or monotonic() >= budget_end):
            return None
        try:
            async with asyncio.timeout_at(budget_end):
                target = await ctx.describe()
                if not registration.available(target) or catalog(target) != entries:
                    return None
                stop = await before_write()
                if stop is not None:
                    return stop
                current, current_ref = await ctx.observe(registration.model_fields)
        except TimeoutError:
            return None
        ctx.guard()
        if not same_facts(observation, current) or monotonic() >= budget_end:
            return None
        ref = ctx.save("planning_fallback", {"planning_request_id": plan_id, "planner_epoch": epoch,
                                            "profile_ref": request["policy_ref"], "context_ref": ctx.context_ref,
                                            "failure_refs": list(recoverable_failures),
                                            "observation_ref": current_ref})
        ctx.guard()
        if monotonic() >= budget_end:
            return None
        result = await registration.execute(ctx, request["parameters"])
        refs = dict.fromkeys([*result["evidence_refs"], *recoverable_failures, ref])
        return {**result, "evidence_refs": list(refs)}

    if not max_attempts:
        ref = ctx.save("planning_budget", {"attempt_limit": 0, "reserved_cost_microusd": 0,
                                           "max_cost_microusd": policy.max_cost_microusd})
        return goal_result(registration, "unknown", "planning_budget_exhausted", [ref])
    for attempt in range(max_attempts):
        ctx.guard()
        if monotonic() >= budget_end:
            break
        target, changed = await describe_for_plan()
        if knowledge is None:
            knowledge = await collect_for_registration(ctx, registration, request, include_optional=True,
                                                       deadline=budget_end)
        if changed:
            precheck = await registration.check_goal(ctx, request["parameters"], [])
            if precheck["completion"] == "satisfied":
                return precheck
        entries = catalog(target)
        if not entries and not pending:
            return goal_result(registration, "unknown", "missing_capability")
        if attempts_for_plan:
            if prior_entries != entries:
                return goal_result(registration, "unknown", "catalog_changed")
        else:
            prior_entries = entries
            pending = await probe_pending(ctx, pending, budget_end, used=used, entries=entries, recent=recent)
            try:
                observation, observation_ref = refreshed or await read_observation()
            except TimeoutError:
                if projection is None:
                    raise
                break
            refreshed = None
        remaining_ms = int((budget_end - monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        context_started = monotonic()
        payload = model_payload(registration, request, observation, observation_ref, entries, max_attempts - attempt,
                                remaining_ms, feedback, recent, pending, projection=projection)
        if policy.flash and query_history:
            payload["query_history"] = query_history[-6:]
        if policy.flash and not pending and not side_effect_attempted and projection is None:
            flash_example(payload, entries, registration, request, used)
        if hasattr(ctx.knowledge_context, "authorize"):
            await ctx.knowledge_context.authorize(budget_end)
        if hasattr(ctx.knowledge_context, "recheck"):
            removed = ctx.knowledge_context.recheck()
            if removed:
                review_next = False
            knowledge = [r for r in knowledge if r["knowledge_id"] not in removed]
        if knowledge:
            payload["knowledge_references"] = planner_references(knowledge)
        knowledge_context = ctx.knowledge_context
        knowledge_active = knowledge_context is not None and knowledge_context.bundle is not None
        if knowledge_active:
            payload["knowledge_context"] = knowledge_context.metadata()
            payload["query_catalog"].append(KNOWLEDGE_QUERY)
        catalog_revision = hashlib.sha256(dump([payload["behavior_catalog"], payload["query_catalog"]]).encode()).hexdigest()
        envelope = {"schema_version": "planner-request/1", "planning_request_id": plan_id,
                    "run_id": ctx.run_id, "planner_epoch": epoch, "context_ref": ctx.context_ref,
                    "prompt_version": "planner-flash/1" if policy.flash else PROMPT_VERSION,
                    "catalog_revision": catalog_revision, "payload": payload}
        validate(PLANNER_REQUEST_SCHEMA, envelope)
        serialized_started = perf_counter()
        payload_json, prefixes = build_context(system, payload,
                                               cache=getattr(knowledge_context, "projection_cache", None))
        if projection is not None:
            ctx.span(projection.serialization_span, serialized_started, clock=perf_counter,
                     bytes=len(payload_json.encode("utf-8")))
        input_estimate = sum(len(part.encode("utf-8")) for part in (
            system, payload_json, dump(PLANNER_SCHEMA)))
        if (policy.context_tokens is not None
                and input_estimate + policy.max_output_tokens + 256 > policy.context_tokens):
            raise ApiFault("PRECONDITION_FAILED", "Model context cannot fit required planning data",
                           {"reason": "CONTEXT_BUDGET_EXCEEDED", "input_estimate": input_estimate,
                            "context_tokens": policy.context_tokens})
        ctx.span("context_build", context_started, planning_request_id=plan_id)
        remaining_ms = int((budget_end - monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        attempt_id = uuid4().hex
        limits = {"total_deadline_ms": remaining_ms, "max_output_tokens": policy.max_output_tokens}
        if review_next and knowledge_active and not pending and ctx.active is None and not side_effect_attempted:
            limits["reasoning_effort"] = policy.escalation_effort
            reviewed = True
        review_next = False
        model_request = ModelRequest(
            plan_id, attempt_id, request["policy_ref"],
            ({"role": "system", "content": system}, {"role": "user", "content": payload_json}),
            PLANNER_SCHEMA, limits,
            audit_sink=lambda data: ctx.save("model_transport", data),
        )
        validate_model_request(model_request.as_dict())
        attempt_ref = ctx.save("planning_request", {"request": envelope, "model_request": model_request.as_dict(),
                                                       "attempt_id": attempt_id,
                                                       "profile_ref": request["policy_ref"],
                                                       "reasoning_effort": limits.get("reasoning_effort", policy.reasoning_effort),
                                                       "prefixes": prefixes, "retry": attempts_for_plan > 0,
                                                       "input_token_upper_estimate": input_estimate,
                                                       "reserved_cost_microusd": reserved_cost,
                                                       "total_reserved_cost_microusd": (attempt + 1) * reserved_cost,
                                                       "maximum_cost_microusd": policy.max_cost_microusd,
                                                       "attempt_limit": max_attempts,
                                                       "logical_timeout_ms": policy.total_deadline_ms})
        ctx.runtime.change(ctx.run_id, "model.request", phase="planning",
                           model_call_count=attempt + 1, evidence_refs=ctx.refs)
        started = monotonic()
        attempts_for_plan += 1
        fault = reply = None
        try:
            async with asyncio.timeout_at(budget_end):
                reply = await model.generate(model_request, deadline=budget_end)
        except TimeoutError:
            record_model_fault(ctx, attempt_ref, attempt_id, started, "timeout",
                               "DEADLINE_EXCEEDED", "MODEL_REQUEST_TIMEOUT")
            break
        except asyncio.CancelledError as exc:
            cancelled = getattr(exc, "model_attempt", None)
            if (isinstance(cancelled, dict) and cancelled.get("schema_version") == ModelReply.schema_version
                    and (cancelled.get("model_request_id"), cancelled.get("attempt_id")) == (plan_id, attempt_id)):
                ctx.save("model_attempt", {"attempt_ref": attempt_ref, "reply": cancelled})
                ctx.span("model_attempt", started, status="cancelled", attempt_id=attempt_id)
            else:
                record_model_fault(ctx, attempt_ref, attempt_id, started, "cancelled",
                                   "SOURCE_UNAVAILABLE", "MODEL_REQUEST_CANCELLED")
            raise
        except ModelFault as exc:
            fault = exc
            status = "invalid_output" if fault.reason == "MODEL_OUTPUT_INVALID" else "provider_error"
            actual_ref = record_model_fault(ctx, attempt_ref, attempt_id, started, status,
                                            fault.code, fault.reason, fault.details)
        except Exception as exc:
            record_model_fault(ctx, attempt_ref, attempt_id, started, "provider_error",
                               "INTERNAL_ERROR", "MODEL_REQUEST_FAILED", {"error_type": type(exc).__name__})
            raise
        if fault is None:
            try:
                serialized = reply.as_dict()
                validate_model_reply(serialized)
                if (reply.model_request_id, reply.attempt_id, reply.metadata["profile_ref"]) != (
                        plan_id, attempt_id, request["policy_ref"]):
                    raise ValueError("Model reply identity does not match the active attempt")
                if reply.output is not None and len(dump(reply.output).encode("utf-8")) > MAX_MODEL_BYTES:
                    raise ValueError("Model reply exceeded supported limits")
            except (ApiFault, AttributeError, TypeError, ValueError, RecursionError):
                ref = record_model_fault(ctx, attempt_ref, attempt_id, started, "invalid_output",
                                         "INTERNAL_ERROR", "MODEL_REPLY_INVALID")
                return goal_result(registration, "unknown", "model_unavailable", [ref])
            ctx.span("model_attempt", started, status=reply.status, attempt_id=attempt_id)
            actual_ref = ctx.save("model_attempt", {"attempt_ref": attempt_ref, "reply": serialized})
            if knowledge_active:
                try:
                    await knowledge_context.usage(attempt_id, reply.usage, deadline=min(budget_end, monotonic() + 0.15))
                except ApiFault as error:
                    ctx.save("knowledge_usage_unavailable", {"code": error.code, "attempt_id": attempt_id})
            ctx.guard()
            if reply.status == "timeout":
                break
            if reply.status != "completed":
                detail = reply.error["details"]
                reason = detail.get("reason", "MODEL_OUTPUT_INVALID" if reply.status == "invalid_output"
                                    else "MODEL_PROVIDER_FAILURE")
                retry_status = detail.get("failure_stage") if reply.status == "provider_error" else reply.status
                fault = ModelFault(reply.error["code"], reason, {
                    **detail, "metadata": {"submitted": detail.get("submitted"), "status": retry_status},
                })
        if fault is not None:
            retry = retryable_fault(fault)
            if retry:
                fallback = await fixed_fallback(actual_ref)
                if fallback is not None:
                    return fallback
            if attempts_for_plan <= policy.max_retries:
                if retry == "transient":
                    continue
                if retry == "format" and not format_retried:
                    format_retried = True
                    feedback = [{"code": "invalid_decision", "pointer": "",
                                 "message": "Provider returned an incomplete or invalid decision."}]
                    continue
            return goal_result(registration, "unknown", "model_unavailable", [actual_ref])
        if hasattr(knowledge_context, "authorize"):
            await knowledge_context.authorize(budget_end)
        if hasattr(knowledge_context, "recheck") and (removed := knowledge_context.recheck()):
            knowledge = [r for r in knowledge if r["knowledge_id"] not in removed]
            continue
        latest, changed = await describe_for_plan()
        if monotonic() >= budget_end:
            break
        if changed or catalog(latest) != entries:
            reason = "context_changed" if changed else "catalog_changed"
            ctx.save("planning_reply", {"attempt_ref": attempt_ref, "valid": False, "reason": reason})
            if changed:
                precheck = await registration.check_goal(ctx, request["parameters"], [])
                if precheck["completion"] == "satisfied":
                    return precheck
            else:
                advance()
            continue
        permitted_refs = {observation_ref, *(item["operation_ref"] for item in pending)}
        for item in recent[-8:]:
            permitted_refs.update([item["operation_ref"], *item["evidence_refs"]])
        validation_started = monotonic()
        try:
            decision = validate_decision(reply.output, entries, registration, request, permitted_refs, pending, used,
                                         observation=observation, projection=projection, knowledge_active=knowledge_active)
        except (ApiFault, ValueError, RecursionError) as exc:
            ctx.span("decision_validate", validation_started, status="invalid", attempt_id=attempt_id)
            error = "Proposal violates the decision contract" if isinstance(exc, ApiFault) else str(exc)[:300]
            failure_ref = ctx.save("planning_reply", {"attempt_ref": attempt_ref, "actual_ref": actual_ref,
                                                      "valid": False, "validation_error": error})
            fallback = await fixed_fallback(failure_ref)
            if fallback is not None:
                return fallback
            feedback = [{"code": "invalid_decision", "pointer": "", "message": error}]
            if format_retried or attempts_for_plan > policy.max_retries:
                break
            format_retried = True
            continue
        ctx.span("decision_validate", validation_started, attempt_id=attempt_id)
        reply_ref = ctx.save("planning_reply", {"attempt_ref": attempt_ref, "actual_ref": actual_ref,
                                               "decision": decision, "valid": True,
                                               "decision_ms": int((monotonic() - started) * 1000)})
        branch = decision["decision"]
        if branch == "blocked":
            return goal_result(registration, "unknown", decision["code"], [reply_ref, *decision["evidence_refs"]])
        if branch == "observe":
            query = decision["queries"][0]
            if query["query"] == STATUS_QUERY["name"]:
                pending = await probe_pending(ctx, pending, ctx.deadline, used=used, entries=entries, recent=recent)
            elif query["query"] == KNOWLEDGE_QUERY["name"]:
                parameters = query["parameters"]
                key = (parameters["query"].strip(), tuple(sorted(parameters.get("knowledge_ids", ()))))
                if key in knowledge_queries:
                    return goal_result(registration, "unknown", "knowledge_query_repeat", [reply_ref])
                knowledge_queries.add(key)
                prior = {r["knowledge_id"]: r["content"] for r in knowledge}
                knowledge = await collect_for_registration(ctx, registration, request, include_optional=True,
                                                            deadline=budget_end, expansion=parameters)
                changed_ids = sorted(r["knowledge_id"] for r in knowledge if r["content"]
                                     and prior.get(r["knowledge_id"]) != r["content"])
                query_history.append(dict(query="knowledge.expand", changed_ids=changed_ids[:8]))
                review_next = (not reviewed and policy.flash and policy.reasoning_effort == "low"
                               and policy.escalation_effort in ("high", "max")
                               and bool(changed_ids))
            elif projection_query(projection, query):
                try:
                    refreshed = await projection.read_query(ctx, registration, pending, recent, observation,
                                                            query, projection_queries, deadline=budget_end)
                except (ApiFault, TimeoutError) as exc:
                    status = exc.code.lower() if isinstance(exc, ApiFault) else "deadline_exceeded"
                    if isinstance(exc, ApiFault):
                        status = exc.details.get("reason", status)
                    refs = exc.evidence_refs if isinstance(exc, ApiFault) else ()
                    return goal_result(registration, "unknown", status, [reply_ref, *refs])
            else:
                try:
                    refreshed = await read_observation()
                except TimeoutError:
                    if projection is None:
                        raise
                    break
            if query["query"] != KNOWLEDGE_QUERY["name"]:
                query_history.append(dict(query=query["query"]))
            advance()
            continue
        if branch == "finish":
            # A goal's explicit finish check validates current facts.
            last_result = await registration.check_goal(ctx, request["parameters"], [])
        else:
            invalidated = False
            for step in decision["steps"]:
                target, changed = await describe_for_plan()
                if changed:
                    invalidated = True
                    break
                key = step["behavior"], step["version"]
                selected = entries[key]
                current = catalog(target)
                if current != entries or (key in used and selected.descriptor["redo_policy"] != "idempotent"):
                    break
                if not selected.read_only:
                    stop = await before_write()
                    if stop is not None:
                        return stop
                now_ref = observation_ref
                changed_facts = False
                if projection is None:
                    now, now_ref = await read_observation()
                    changed_facts = not same_facts(observation, now)
                if changed_facts or monotonic() >= budget_end:
                    ctx.save("proposal_invalidated", {"reply_ref": reply_ref, "original_fact_ref": observation_ref,
                                                      "current_fact_ref": now_ref, "reason": "facts_or_budget_changed"})
                    invalidated = True
                    break
                try:
                    if not selected.read_only:
                        side_effect_attempted = True
                    result = await selected.execute(ctx, step["parameters"])
                except ApiFault as exc:
                    if ctx.active is None or exc.code not in {"RESULT_UNKNOWN", "SOURCE_UNAVAILABLE", "DEADLINE_EXCEEDED"}:
                        raise
                    result = action_result(ctx.root_operation_id, "unknown", refs=ctx.refs)
                outcome = remember_outcome(ctx, step, result)
                outcomes.append(result)
                recent.append(outcome)
                if not selected.read_only and selected.descriptor["redo_policy"] != "idempotent":
                    confirm = selected.confirm_not_executed
                    if not (selected.descriptor["redo_policy"] == "if_confirmed_not_executed"
                            and confirm and confirm("behavior_result", result)):
                        used.add(key)
                if ctx.active is not None or (not selected.read_only and result["status"] == "unknown"):
                    pending = [{"operation_ref": outcome["operation_ref"], "status": "requires_resolution",
                                "effect_summary": "The registered behavior has unconfirmed effects.",
                                "resolution_query": query_step(STATUS_QUERY) if ctx.active is not None else None}]
                if result["status"] != "succeeded" or pending:
                    break
            _, changed_after = await describe_for_plan()
            if invalidated or changed_after:
                last_result = await registration.check_goal(ctx, request["parameters"], [])
                if last_result["completion"] == "satisfied" or not registration.model_replan:
                    return last_result
                if not (changed or changed_after):
                    advance()
                continue
            last_result = await registration.check_goal(ctx, request["parameters"], outcomes)
        if pending:
            last_result = goal_result(registration, "unknown", "unresolved_operation",
                                      [item["operation_ref"] for item in pending])
        if last_result["completion"] == "satisfied" or not registration.model_replan:
            return last_result
        advance()
    return last_result or goal_result(registration, "unknown", "planning_budget_exhausted")
