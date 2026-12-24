"""Reads of normalized HUD window state shared by public scenarios."""

from . import business


DIRECTORY = "hud_windows"


async def hud_view(ctx, window):
    reply = await business.semantic_read(ctx, DIRECTORY)
    rows = [row["view"] for row in reply.get("windows", ()) if row.get("view", {}).get("window") == window]
    business.require(len(rows) == 1 and type(rows[0].get("open")) is bool,
                     "The HUD does not expose a unique window state")
    return rows[0]
