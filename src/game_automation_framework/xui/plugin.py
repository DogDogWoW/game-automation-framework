"""Register XUI facts, public projections and guarded model proposals."""

import asyncio
from dataclasses import dataclass
from functools import partial
import json
from pathlib import Path

from ..contracts import ApiFault, dump_json
from . import observation as xui


def definition_source(config):
    from .definition import DefinitionSource

    resolver = None
    if resource_path := config.get("xui_text_resources"):
        with Path(resource_path).open(encoding="utf-8-sig") as stream:
            texts = json.load(stream)
        if not isinstance(texts, dict) or not all(isinstance(value, str) for value in texts.values()):
            raise ValueError("XUI text resources must map references to strings")

        def resolver(category, key):
            return texts.get(key) if category == "text" else None

    source = DefinitionSource(config["xui_source"], resolve=resolver)
    return partial(source.get, resource_version=config.get("xui_resource_version"), language=config.get("xui_language"))


def requires_scope(scope, *, guarded=False):
    def available(target):
        return (scope in target.get("xui_scopes", {})
                and (not guarded or (target.get("xui_capability") or {}).get("guarded_actions") is True))

    return available


@dataclass(frozen=True)
class XuiPlanningObservation:
    profile: xui.DecisionProfile
    query_descriptor = xui.QUERY
    serialization_span = "xui_planner_serialize"

    async def observe(self, ctx, registration, pending, recent, *, deadline):
        return await xui.observe_for_planning(ctx, registration, pending, recent, profile=self.profile,
                                              deadline=deadline)

    def validate_step(self, step, observation):
        doc = observation["fields"][xui.FACT_PATH]["value"]
        params = step["parameters"]
        if (params["snapshot_id"] != doc["snapshot_id"] or params["client_epoch"] != doc["context"]["client_epoch"]
                or not any(target["ref"] == params["node_ref"]
                           and target.get("binding_generation") == params["binding_generation"]
                           and step["behavior"] in target["operations"] for target in doc["targets"])):
            raise ValueError("XUI proposal is outside the current observation or unavailable")

    def validate_query(self, parameters, observation):
        xui.validate_query(parameters, observation["fields"][xui.FACT_PATH]["value"])

    async def read_query(self, ctx, registration, pending, recent, observation, query, seen, *, deadline):
        parameters = query["parameters"]
        key = (observation["snapshot_ref"] if parameters["consistency"] == "same_snapshot" else None,
               dump_json({name: sorted(value) if name == "fields" else value
                          for name, value in parameters.items() if name != "observation_id"}))
        if key in seen or len(seen) >= xui.MAX_QUERY_ROUNDS:
            ref = ctx.save("xui_query_result", {"query": query, "status": "query_limit_or_repeat"})
            raise ApiFault("PRECONDITION_FAILED", "XUI query limit or repeat",
                           {"reason": "xui_query_limit_or_repeat"}, evidence_refs=[ref])
        seen.add(key)
        try:
            async with asyncio.timeout_at(deadline):
                return await xui.observe_for_planning(ctx, registration, pending, recent, profile=self.profile,
                                                      previous=observation, query=parameters, deadline=deadline)
        except (ApiFault, TimeoutError) as exc:
            code = exc.code if isinstance(exc, ApiFault) else "DEADLINE_EXCEEDED"
            ref = ctx.save("xui_query_result", {"query": query, "status": code.lower(),
                                               "previous_snapshot_id": observation["snapshot_ref"],
                                               "snapshot_valid": False if code == "SNAPSHOT_EXPIRED" else None})
            raise ApiFault(code, str(exc), evidence_refs=[ref]) from exc


async def public_observation(client, params, *, active_operations, profiles, defaults):
    capture = getattr(client, "xui_observe", None)
    if capture is None:
        raise ApiFault("UNSUPPORTED_CAPABILITY", "目标未声明 XUI 快照能力")
    selector = params["selector"]
    view = selector.get("view", "filled")
    observation = await capture(
        params["target"], selector={key: selector[key] for key in ("kind", "id", "base_snapshot_ref", "match")
                                    if key in selector},
        view="filled" if view == "decision" else view, snapshot_ref=params.get("snapshot_ref"),
        cursor=params.get("cursor"), fields=params.get("fields", ()), max_items=params["max_items"],
    )
    presentation = observation.get("_projection_data")
    observation = {key: value for key, value in observation.items() if key != "_projection_data"}
    if view == "decision":
        profile = selector.get("profile") or defaults.get(observation["coverage"].get("capture_domain", "native_controls"))
        if profile not in profiles:
            code = "INVALID_ARGUMENT" if "profile" in selector else "UNSUPPORTED_CAPABILITY"
            raise ApiFault(code, "目标未注册该 XUI 投影")
        observation["document"] = xui.project_decision(
            observation, profile=profiles[profile], blocking_dialogs=None,
            pending=active_operations(params["target"]), presentation=presentation,
        )
    return observation


def register(registry, profiles, *, defaults):
    registry.planning_observations.update({name: XuiPlanningObservation(profile) for name, profile in profiles.items()})
    registry.observation_formats["xui"] = partial(public_observation, profiles=profiles, defaults=defaults)
