"""Named replacements and independent failure predicates for the original S9A5 incidents."""
RETIRED = {
    ("npc_route", "Quest panel still open"): "accept / C31，无 NPC 前置",
    ("return_route", "Town portal did not open"): "post_claim / 停在同帧剧情结算控件",
}


def proof(stage, problem, data):
    last = data["verification_read"][-1]
    stages = {a["stage"] for a in data["business_check"]}
    actions = {a["binding"].get("action", {}).get("kind"): a["detail"].get("detail", {})
               for a in data["operation"] if a["phase"] == "receipt" and a["detail"].get("status") == "dispatched"}
    scenes = [a["values"] for a in data["scene_state"]]
    packets = set(last.get("confirmed", ()))
    controls = last.get("controls", {})
    walked = any(row["stage"] == "gate_arrival" and row.get("assertions", {}).get("walking_steps", 0) > 0
                 for row in data["business_check"]) and actions.get("move", {}).get("released") is True
    waypoint = ("gate_arrival" in stages and walked and
                any(abs(pos.get("x", 0) - 1010) <= 8 and abs(pos.get("y", 0) - 214) <= 8
                    for s in scenes if (pos := s.get("/position"))))
    mapped = "fast_gate" if stage == "story_gate" else stage
    checks = {
        ("gate", "Movement release not confirmed"): actions.get("move", {}).get("released")
            and any(s.get("/scene") == "dungeon_select" for s in scenes),
        ("reward", "Town return not observed"): 72 in packets and not last.get("run")
            and bool(scenes) and scenes[-1].get("/scene") == "town",
        ("town", "Town actor is unconfirmed"): bool(data["town_readback"])
            and all(r["matched"] and r["scene"] == "town" for r in data["town_readback"]),
        ("accept", "No client C31"): 31 in packets and "accept_persistence" in stages,
        ("claim", "3169 reward button missing"): 34 in packets and last.get("quest") == [1, 1, 1],
        ("story_gate", "Town position missing"): waypoint,
        ("fast_gate", "Town actor is moving or unavailable"): waypoint,
        ("post_claim", "Ambiguous client window"): controls.get("text_digest") and controls.get("frame"),
        ("post_claim", "Both final controls are not visible"): controls.get("return_town") and controls.get("next_task"),
    }
    return mapped if mapped in stages and checks.get((stage, problem)) else None
