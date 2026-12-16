"""Routes calibrated against the town 40 corridor."""

from dataclasses import replace

from . import business, town
from .town_route import TownRoute


def transition(before, after):
    return (all(before.get(key) == after.get(key) for key in ("target", "driver", "build", "character"))
            and before.get("scene") == "town" and after.get("scene") in ("town", "dungeon_select"))


async def follow(ctx, p):
    character, area, destination = p["character"], p["from_area"], p["destination"]
    properties = ctx.target_description["version_properties"]
    town_id = properties["town_id"]
    route = properties["town_routes"].get(f"{area}:{destination}")
    business.require(route is not None, "The requested crossing is not a calibrated route", "PRECONDITION_FAILED")
    replay = TownRoute(ctx, character, town_id)
    await replay.state("town", **{"/details/town_id": town_id, "/details/town_area_id": area})
    waypoints, boundary, direction, tolerance, ceiling = route
    await replay.waypoints(area, waypoints)
    await replay.go(area, *boundary, crossing=(destination, direction), tolerance=tolerance, ceiling=ceiling)
    return business.done(ctx, "town_route_arrived", path="input", character=character,
                         town_id=town_id, from_area=area, destination=destination)


def register(registry):
    entry = business.behavior(
        "town.follow_route", "沿已校准的城镇 40 路线跨区或进入普通选图",
        follow, {**business.OWNER, "from_area": {"enum": [1, 3, 7]},
                 "destination": {"enum": [1, 3, 7, "dungeon_select"]}},
        actions=("move", "stop_move"), events=("scene.changed", "scene.town_area_changed"),
        transition=transition, paths=("input",), release=town.move_released,
    )
    registry.add("behavior", replace(entry, requires_sampling_freshness=True, required_version_properties=("town_routes", "town_id")))
