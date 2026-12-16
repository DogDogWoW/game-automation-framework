"""Task views of preserved XUI snapshots."""

import json
from collections import Counter
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from time import perf_counter
from typing import Callable
from uuid import uuid4

from ..contracts import ApiFault, validate
from .binding import binding_token


FACT_PATH = "/ui/xui"
MAX_ITEMS = 20
MAX_BYTES = 12_000
MAX_QUERY_ROUNDS = 3
PROJECTION_BUDGET = "XUI_PROJECTION_BUDGET"
FIELD_NAMES = ("role", "text", "selected", "effective_visible", "enabled", "supported_operations",
               "content", "value", "self_visible", "checked", "control_name")
REF = {"type": "string", "minLength": 1, "maxLength": 512}
QUERY_NAME = "ui.observe_xui"
QUERY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["observation_id", "consistency", "target_ref", "fields"],
    "properties": {
        "observation_id": REF,
        "consistency": {"enum": ["same_snapshot", "fresh"]},
        "target_ref": REF,
        "fields": {"type": "array", "items": {"enum": list(FIELD_NAMES)}, "maxItems": len(FIELD_NAMES),
                   "uniqueItems": True},
        "cursor": REF,
    },
    "if": {"required": ["cursor"]},
    "then": {"properties": {"consistency": {"const": "same_snapshot"}}},
}
QUERY = {
    "name": QUERY_NAME, "version": "1.0",
    "summary": "Read selected XUI fields from the retained snapshot or refresh the same scope.",
    "read_only": True, "parameters_schema": QUERY_SCHEMA,
    "result_description": "Returns scoped field evidence, original and current snapshot IDs, and remaining coverage.",
}


@dataclass(frozen=True)
class DecisionProfile:
    """Task rules supplied by the scenario when projecting a captured snapshot."""

    goal: str
    scope: str
    roles: tuple[str, ...]
    fields: tuple[str, ...]
    incomplete_fields: tuple[str, ...]
    coverage_complete: Callable[[dict], bool] | None = None
    presentation_key: str | None = None
    annotate: Callable[..., None] | None = None


def scope_selector(target, scope):
    path = target.get("xui_scopes", {}).get(scope)
    if not path:
        raise ApiFault("UNSUPPORTED_CAPABILITY", f"Target has no XUI scope {scope}")
    return {"kind": "xui", "id": path}


@cache
def decision_schema():
    return json.loads(files("game_automation_framework.contracts").joinpath(
        "ui-decision-1.0.schema.json").read_text(encoding="utf-8"))


def field(runtime, key):
    value = runtime.get(key)
    if isinstance(value, dict) and "status" in value and "value" in value:
        return value
    # Legacy XUI values are valid observations, but have no field-level provenance.
    if key in runtime and value is not None:
        return {"status": "known", "value": value, "source": "runtime"}
    return {"status": "unknown", "value": None, "reason": "field_not_sampled"}


def known(runtime, key):
    evidence = field(runtime, key)
    return evidence["value"] if evidence["status"] == "known" else None


def runtime_rows(root):
    stack = [(root, None)]
    while stack:
        node, parent = stack.pop()
        ref = node.get("node_ref")
        runtime = node.get("runtime")
        if isinstance(ref, str) and isinstance(runtime, dict):
            yield ref, node.get("parent_ref") or parent, {
                **runtime, **{key: node[key] for key in
                              ("binding_generation", "source_ref_status", "native_node_id") if key in node},
            }
            parent = ref
        stack.extend((child, parent) for child in reversed(node.get("children", ())))


def binding(runtime):
    source = runtime.get("binding") or {}
    generation = source.get("binding_generation", runtime.get("binding_generation"))
    return generation if source.get("status", runtime.get("source_ref_status")) in ("exact", "derived") and (
        type(generation) is int and generation >= 0
    ) else None


def binding_identity(runtime):
    generation = binding(runtime)
    native = runtime.get("native_node_id")
    if generation is None or not isinstance(native, str) or not native:
        return None
    return binding_token(native, generation)


def project_decision(observation, *, profile: DecisionProfile, blocking_dialogs=None, pending=(),
                     last_operation=None, allow_actions=False, query_result=None, presentation=None):
    document = observation["document"]
    snapshot = document["snapshot"]
    if snapshot["id"] != observation["snapshot_ref"]:
        raise ApiFault("EVIDENCE_GAP", "XUI snapshot identity did not match the envelope")
    rows = tuple(runtime_rows(document["root"]))
    window = next(({"ref": ref, "name": known(runtime, "text")} for ref, _, runtime in rows
                   if known(runtime, "role") == "window"), None)
    coverage = observation["coverage"]
    cursor = observation.get("next_cursor")
    page_is_partial = coverage.get("returned", 0) < coverage.get("captured", 0)
    complete = coverage.get("scope_read_complete", coverage.get("complete")) is True and (
        cursor is None and not page_is_partial
    )
    if profile.coverage_complete is not None:
        complete = complete and profile.coverage_complete(coverage)
    if blocking_dialogs is None and observation.get("modal") is not None:
        blocking_dialogs = [{"modal": observation["modal"]}]
    scope_ref = f"scope:{profile.scope}"
    matches = [(ref, parent, runtime) for ref, parent, runtime in rows
               if known(runtime, "role") in profile.roles
               or known(runtime, "role") is None]
    if len(matches) > MAX_ITEMS:
        raise ApiFault("EVIDENCE_GAP", "XUI required facts exceed the projected item budget",
                       {"reason": PROJECTION_BUDGET})
    ref_counts = Counter(ref for ref, _, _ in rows)
    context = {
        "window": window, "scope_ref": scope_ref, "client_epoch": snapshot["client_epoch"],
        "blocking_dialogs": list(blocking_dialogs or ()), "pending_operations": list(pending or ()),
        "last_operation": last_operation,
    }
    if query_result is not None:
        context["query_result"] = query_result
    required = profile.fields
    unknown = ["blocking_dialogs"] if blocking_dialogs is None else []
    if pending is None:
        unknown.append("pending_operations")
    if not complete:
        unknown.extend(profile.incomplete_fields)
    targets = []
    for ref, parent, runtime in matches:
        evidence = {key: field(runtime, key) for key in required}
        unknown.extend(f"{ref}/{key}" for key in required if evidence[key]["status"] != "known")
        target = {
            "ref": ref, "role": known(runtime, "role") or "unknown", "text": known(runtime, "text"),
            "state": evidence, "constraints": [], "operations": [],
        }
        if parent is not None:
            target["parent"] = parent
        generation = binding(runtime)
        if generation is not None:
            target["binding_generation"] = generation
        if ref_counts[ref] != 1:
            target["constraints"].append("ambiguous_identity")
        targets.append(target)
    if profile.annotate is not None:
        can_offer_actions = (complete and snapshot.get("consistency") != "unstable" and allow_actions
                             and blocking_dialogs is not None and not blocking_dialogs
                             and pending is not None and not pending)
        profile.annotate(rows, matches, targets, context, unknown, presentation or {},
                         allow_actions=can_offer_actions)
    result = {
        "schema_version": "ui-decision/1.0", "observation_id": uuid4().hex,
        "snapshot_id": snapshot["id"], "projection_version": "1.0",
        "goal": profile.goal,
        "context": context, "targets": targets,
        "coverage": {
            "scope": coverage.get("scope") or profile.scope,
            "scope_read_complete": complete,
            "projection": "paged" if cursor or page_is_partial else "task_filtered",
            "truncated": False, "unknown_required_fields": unknown,
            "next_cursor": cursor, "details_available": bool(rows),
            **{key: coverage[key] for key in ("captured", "returned", "total", "reason", "candidates_complete") if key in coverage},
            "freshness": {key: snapshot[key] for key in ("captured_at", "sampled_at", "consistency") if key in snapshot},
        },
        "available_observations": [
            {"kind": consistency, "target_ref": ref, "fields": list(required), **options}
            for ref in dict.fromkeys([scope_ref, *(item["ref"] for item in targets),
                                      *(item["parent"] for item in targets if item.get("parent") in ref_counts),
                                      *([window["ref"]] if window else [])])
            for consistency, options in (
                ("same_snapshot", {"cursor": cursor} if cursor else {}),
                ("fresh", {}),
            )
        ],
    }
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_BYTES:
        raise ApiFault("EVIDENCE_GAP", "XUI required facts exceed the projected byte budget",
                       {"reason": PROJECTION_BUDGET})
    validate(decision_schema(), result)
    return result


def document_ref(observation, ref):
    matches = [runtime for node_ref, _, runtime in runtime_rows(observation["document"]["root"]) if node_ref == ref]
    return matches[0] if len(matches) == 1 else {}


async def observe_blockers(ctx):
    sample, _ = await ctx.observe(("/modal",))
    modal = sample["fields"].get("/modal", {})
    if modal.get("availability") != "known":
        return None
    return [{"modal": modal["value"]}] if modal["value"] is not None else []


async def observe_for_planning(ctx, registration, pending, recent, *, profile, previous=None, query=None,
                               deadline=None):
    requested = query["target_ref"] if query else None
    fields = tuple(query["fields"]) if query else ()
    same_snapshot = query is not None and query["consistency"] == "same_snapshot"
    # A cursor is bound to the original Driver projection. Read its retained page
    # with the same options, then select the requested facts from that page.
    options = {"max_items": previous["_xui_page_limit"] if same_snapshot else MAX_ITEMS}
    if deadline is not None:
        options["deadline"] = deadline
    if same_snapshot:
        options["snapshot_ref"] = previous["_xui_raw"]["snapshot_ref"]
        options["cursor"] = query.get("cursor")
        blockers = previous["_xui_blockers"]
    else:
        blockers = await observe_blockers(ctx)
    selector = scope_selector(ctx.target_description, profile.scope)
    raw, raw_ref = await ctx.observe_xui(selector, **options)
    if raw.get("modal") is not None:
        blockers = [{"modal": raw["modal"]}]
    query_result = None
    if query is not None:
        old = previous["_xui_raw"]
        if same_snapshot != (old["snapshot_ref"] == raw["snapshot_ref"]):
            raise ApiFault("EVIDENCE_GAP", "XUI query violated the requested snapshot consistency")
        old_decision = previous["fields"][FACT_PATH]["value"]
        if requested == old_decision["context"]["scope_ref"]:
            actual = requested
        elif same_snapshot:
            actual = requested if document_ref(raw, requested) else None
        else:
            identity = document_ref(old, requested)
            native = identity.get("native_node_id")
            matches = [ref for ref, _, runtime in runtime_rows(raw["document"]["root"])
                       if native and runtime.get("native_node_id") == native
                       and runtime.get("binding_generation") == identity.get("binding_generation")]
            actual = matches[0] if len(matches) == 1 else None
        target = document_ref(raw, actual)
        query_result = {
            "consistency": query["consistency"], "previous_snapshot_id": old["snapshot_ref"],
            "snapshot_id": raw["snapshot_ref"], "requested_target": requested, "actual_target": actual,
            "missing_fields": [key for key in fields if key not in target], "snapshot_valid": True,
            "fields": {key: field(target, key) for key in fields},
        }
    while True:
        started = perf_counter()
        try:
            decision = project_decision(raw, profile=profile, blocking_dialogs=blockers,
                                        pending=pending, last_operation=recent[-1] if recent else None,
                                        allow_actions=registration.available(ctx.target_description),
                                        presentation=ctx.target_description.get("version_properties", {}).get(
                                            profile.presentation_key),
                                        query_result=query_result)
            break
        except ApiFault as error:
            ctx.span("xui_projection", started, clock=perf_counter, status=error.code.lower())
            # Keep the original capture and page it more narrowly. An existing
            # cursor already has a bound page size and cannot be reinterpreted.
            if query is not None or options["max_items"] <= 1 or error.details.get("reason") != PROJECTION_BUDGET:
                raise
            options["max_items"] //= 2
            options["snapshot_ref"] = raw["snapshot_ref"]
            raw, raw_ref = await ctx.observe_xui(selector, **options)
    ctx.span("xui_projection", started, clock=perf_counter, nodes=len(decision["targets"]))
    evidence = ctx.save("xui_decision", {"raw_ref": raw_ref, "document": decision})
    return {
        "source": "client", "authority": "client_observed", "snapshot_ref": raw["snapshot_ref"],
        "capture_age_upper_bound_ms": None, "fields": {FACT_PATH: {"availability": "known", "value": decision}},
        "_xui_raw": raw, "_xui_blockers": blockers, "_xui_page_limit": options["max_items"],
    }, evidence


def validate_query(query, observation):
    validate(QUERY_SCHEMA, query)
    if query["observation_id"] != observation["observation_id"]:
        raise ValueError("XUI query references a different decision observation")
    if not any(query["target_ref"] == item["target_ref"] and query["consistency"] == item["kind"]
               for item in observation["available_observations"]):
        raise ValueError("XUI query target is outside the observation")
    if "cursor" in query and query["cursor"] != observation["coverage"]["next_cursor"]:
        raise ValueError("XUI query cursor is outside the observation")
