"""Shared guards for the S9A5 x64 scenario registrations."""

import asyncio
from dataclasses import replace
from time import monotonic

from ...scenarios.business import behavior, require, submit
from ...scenarios.dungeon import confirm_release


def register_behavior(registry, name, summary, run, fields, knowledge, *, actions=(), direct=False,
                      validate=None, model=False, driver_capabilities=(), **options):
    entry = behavior("s9a5." + name, summary, run, fields, actions=actions,
                     driver_capabilities=("state.native_scene", *driver_capabilities), **options)
    entry = replace(entry, read_only=not actions, optional_knowledge=("dnf.s9a5." + knowledge,),
                    validate_parameters=validate, descriptor={**entry.descriptor, "model_exposable": model},
                    required_version_properties=("s9a5", "direct_room") if direct else ("s9a5",))
    registry.add("behavior", entry)
    return entry


async def sample(ctx, scene):
    state, _ = await ctx.scene_state(("/scene", "/modal"))
    require(state["context_ref"] == ctx.context_ref, "S9A5 context changed", "STALE_CONTEXT")
    # S9A5 reports an unknown generic modal. Each action also needs its own concrete control or model.
    require(state["values"].get("/scene") == scene and state["values"].get("/modal") in (None, "unknown"),
            "Unexpected scene or blocking modal", "PRECONDITION_FAILED")
    return state


async def command(ctx, state, operation, **args):
    receipt = await submit(ctx, state, "s9a5_" + operation, **args)
    detail = receipt["detail"]
    require(detail.get("extension") == "s9a5." + operation and detail.get("requestId") == receipt["actionId"],
            "Extension receipt belongs to another command", "RESULT_UNKNOWN")
    return detail["reply"]


async def press(ctx, state, kind, **args):
    receipt = await submit(ctx, state, kind, **args)
    require(confirm_release(ctx.target_description, receipt) and receipt["detail"].get("keyPublished") is True,
            "S9A5 key publication or release was not confirmed", "RESULT_UNKNOWN")


async def wait_for(ctx, read, matches, reason, seconds=4):
    deadline = min(ctx.deadline, monotonic() + seconds)
    while True:
        value = await read()
        if matches(value):
            return value
        require(monotonic() < deadline, reason)
        await asyncio.sleep(.12)


def transitions(*scenes):
    def allowed(before, after):
        return (all(before[k] == after[k] for k in ("target", "driver", "build"))
                and (before["scene"], after["scene"]) in scenes)
    return allowed
