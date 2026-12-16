"""S9A5 local Debug experiment adapter. Only the session worker writes to the game socket."""
from contextlib import closing
import json
import re
import sqlite3
import time

import httpx

from game_automation_framework.dev import read, write
from game_automation_framework.runtime.registry import LearningContract



def slots(session, actor, frames):
    keys = sorted({str(f["slot"]) for f in frames})
    pid = session.owned["client"]["pid"]
    if not session.live("client") or session.ctl("--pid", pid, "ping")["instanceId"] != session.state["instance"]:
        raise ValueError("Client changed")
    panel = session.ctl("--pid", pid, "panel.read", json.dumps(
        dict(panel="inventory", slots=keys, fields=["occupancy", "itemId"])))
    if panel.get("status") != "loaded" or panel.get("character") != actor["character"]:
        raise ValueError("Wrong inventory owner")
    result = {}
    for row in panel["slots"]:
        if row["slot"] in keys and row.get("occupancy") in ("occupied", "empty"):
            if row["occupancy"] == "occupied" and not row.get("itemId"):
                raise ValueError("Occupied slot has no client item id")
            result[row["slot"]] = row.get("itemId") if row["occupancy"] == "occupied" else None
    if set(result) != set(keys):
        raise ValueError("Incomplete independent read")
    return result


def inventory(path, actor, frames):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        rows = dict(db.execute("SELECT slot,template FROM character_items WHERE character_id=? AND container=0",
                               (actor["character_id"],)))
    return {str(f["slot"]): rows.get(f["slot"] - 9) for f in frames}


def differences(a, b):
    if len(a) != len(b):
        raise ValueError("Frame count mismatch")
    result = []
    for expected, sent in zip(a, b):
        x, y = bytes.fromhex(expected["body"]), bytes.fromhex(sent["body"])
        result.append(dict(id=expected["id"], lengths=[len(x), len(y)], offsets=[
            i for i in range(max(len(x), len(y))) if x[i:i+1] != y[i:i+1]]))
    return result


def consistent(sample):
    return (sample["receipt"]["status"] == "sent" and sample["level"] == "verified"
            and sample["before"] != sample["after"] == sample["database_after"] == sample["database"]
            and sample["receipt"]["builder"] == sample["receipt"]["packets"])


REFRESH = LearningContract("背包刷新仅在同角色、同连接下核对指定格。发送完成后复读客户端及数据库，恢复一致再继续。",
                           {}, (), ("panel.read", "database"), consistent)


def choose_preview(session, body, caps):
    """Qwen can only name a registered template. Never send a selection from this call."""
    from game_automation_framework.dev import MODEL
    allowed = {"refresh": "push", "ordered_refresh": "sequence", "purchase_counts": "reply"}
    target = caps.get("target") or {}
    templates = body.get("templates", {})
    intent = body.get("intent")
    if not isinstance(templates, dict) or not isinstance(intent, str) or not 1 <= len(intent) <= 200:
        raise ValueError("Expected intent and registered templates")
    options = {}
    for name, candidate in templates.items():
        if name not in allowed or allowed[name] != candidate.get("mode"):
            raise ValueError("Unknown model template")
        if name == "purchase_counts":
            if candidate != {"mode": "reply", "request": 707} or 707 not in caps["read_only"]:
                raise ValueError("Only the unchanged registered query may be previewed")
        else:
            if target.get("scene") != "Town":
                continue
            frames = candidate.get("frames", [])
            if not frames or set(candidate) != {"mode", "frames"} or any(set(f) != {"slot"} for f in frames):
                raise ValueError("The planner may only preview unchanged refresh templates")
        options[name] = candidate
    if not options:
        raise ValueError("No eligible template")
    if len(options) == 1:
        name = next(iter(options))
        return options[name], dict(template=name, calls=0)
    session.qwen()
    schema = {"type": "object", "properties": {"choice": {"type": "string", "enum": list(options)}},
              "required": ["choice"], "additionalProperties": False}
    req = dict(model=MODEL, temperature=0, max_tokens=64, chat_template_kwargs={"enable_thinking": False},
               response_format={"type": "json_schema", "json_schema": {"name": "preview", "schema": schema}},
               messages=[{"role": "system", "content": "Choose one suitable read-only preview by name."},
                         {"role": "user", "content": json.dumps({"intent": intent, "choices": list(options)})}])
    started = time.monotonic()
    with httpx.Client(trust_env=False, timeout=24) as client:
        raw = client.post(f"http://127.0.0.1:{session.cfg['qwen_port']}/v1/chat/completions", json=req)
        payload = raw.raise_for_status().json()
    name = json.loads(payload["choices"][0]["message"]["content"]).get("choice")
    if name not in options:
        raise ValueError("Planner selected an unavailable template")
    usage = payload.get("usage", {})
    return options[name], dict(template=name, calls=1, input_tokens=usage.get("prompt_tokens"),
                               output_tokens=usage.get("completion_tokens"),
                               elapsed_ms=int(1000 * (time.monotonic() - started)))


def experiment(session):
    opt = session.opt
    if not session.cfg.get("lab") or not session.live("server") or session.borrowed:
        raise ValueError("Requires an owned --lab instance")
    base = session.root / session.state["profile"]
    actor = session.cfg["profiles"][session.state["profile"]]
    ready = read(base / "ready.json")
    if ready["pid"] != session.owned["server"]["pid"] or ready["gm"] != read(base / "server.json")["gm"]:
        raise ValueError("Server changed")
    task = opt.task or opt.owner
    operation, key = opt.operation, opt.experiment_id
    folder = session.root / "experiments"
    folder.mkdir(exist_ok=True)

    def send(action, **kwargs):
        with httpx.Client(trust_env=False, timeout=6) as client:
            response = client.post(f"http://127.0.0.1:{ready['gm']}/debug/experiment",
                headers={"X-Lab-Key": (base / "lab.key").read_text(encoding="ascii")},
                json=dict(instance=ready["instance"], operation=action, task=task, **kwargs))
            if response.status_code != 200:
                raise ValueError("Experiment rejected: " + response.text[:120])
            return response.json()

    caps = send("capabilities")
    if operation == "capabilities":
        return caps
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key or ""):
        raise ValueError("Specify a unique --experiment-id")
    path = folder / (key + ".json")
    if operation in ("preview", "submit"):
        if not opt.request:
            raise ValueError("Missing experiment JSON")
        if operation == "submit" and session.state.get("pending_experiment"):
            raise ValueError("Check the prior experiment by id first")
        body = read(opt.request)
        usage = {"calls": 0}
        if opt.qwen:
            if operation != "preview":
                raise ValueError("Model selection only allowed for preview")
            body, usage = choose_preview(session, body, caps)
        if not isinstance(body, dict):
            raise ValueError("Expected an experiment object")
        if not set(body) <= {"mode", "frames", "request", "ttl_ms", "trailer"}:
            raise ValueError("Unknown experiment fields")
        frames = body.get("frames", [])
        if session.state.get("recovery") and (not frames or any(set(f) != {"slot"} for f in frames)
                or sorted({f["slot"] for f in frames}) != session.state["recovery"]):
            raise ValueError("Restore affected slots using official frames first")
        row = dict(task=task, id=key, target=caps["target"], instance=ready["instance"], request=body)
        kwargs = dict(id=key, target=caps["target"], role=actor["character_id"], **body)
        preview = send("preview", **kwargs)
        if operation == "preview":
            write(folder / (key + ".preview.json"), dict(row, preview=preview, model_usage=usage))
            return dict(status="preview", model_usage=usage, differences=differences(preview["builder"], preview["packets"]))
        if path.exists():
            raise ValueError("Experiment id exists. Query status instead")
        if frames:
            row["before"] = slots(session, actor, frames)
            row["database"] = inventory(base / "fixture.sqlite3", actor, frames)
            session.state["recovery"] = sorted({f["slot"] for f in frames})
        session.state["pending_experiment"] = key
        session.save()
        write(path, row)
        try:
            receipt = send("submit", **kwargs)
        except (httpx.HTTPError, ValueError):
            raise ValueError("Unconfirmed. Query status before proceeding") from None
        if frames:
            for _ in range(24):
                if receipt["status"] != "queued":
                    break
                time.sleep(.1)
                receipt = send("status", id=key)
    else:
        row = read(path)
        if row["task"] != task or row["instance"] != ready["instance"]:
            raise ValueError("Task or server changed")
        frames = row["request"].get("frames", [])
        receipt = send("cancel" if operation == "cancel" else "status", id=key)
    row["receipt"] = receipt
    write(path, row)
    status = receipt["status"]
    delta = differences(receipt["builder"], receipt["packets"])
    if session.state.get("pending_experiment") == key and status in ("sent", "expired", "invalidated", "cancelled"):
        session.state.pop("pending_experiment", None)
    level = row.get("level", "candidate")
    if status == "sent" and frames and not row.get("after"):
        expected = dict(row["database"])
        for f in frames:
            expected[str(f["slot"])] = None if f.get("empty") else row["database"][str(f["slot"])]
        for _ in range(18):
            time.sleep(.12)
            after = slots(session, actor, frames)
            if after == expected:
                break
        current = inventory(base / "fixture.sqlite3", actor, frames)
        row.update(after=after, database_after=current)
        level = "observed"
        if after == expected and current == row["database"] and not any("packet" in f for f in frames):
            level = "verified" if row["before"] != after else "observed"
        if current == after == row["database"] and not any("packet" in f for f in frames):
            session.state.pop("recovery", None)
    if status == "sent" and not frames and not row.get("scene"):
        state = session.ctl("--pid", session.owned["client"]["pid"], "state")
        if state.get("snapshot", state).get("scene") == "town" and (caps.get("target") or {}).get("role") == actor["character_id"]:
            level = "observed"
            row["scene"] = "town"
    from automation_knowledge_system.development import protocol_level
    level = protocol_level(sent=status == "sent", observation=bool(row.get("after") or row.get("scene")),
                           independent=level == "verified")
    row["level"] = level
    write(path, row)
    session.save()
    if consistent(row):
        from game_automation_framework.dev_feedback import external
        external(session, "packet_refresh", REFRESH, row)
    return dict(id=key, status=status, level=level, differences=delta, recovery=bool(session.state.get("recovery")),
                evidence_refs=["experiments/" + path.name])
