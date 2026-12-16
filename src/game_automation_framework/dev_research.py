"""Offline evidence lookup. No support for executing candidate text or changing packages."""
import json
from automation_knowledge_system.maintenance import inquiries
from automation_knowledge_system.pvf import BUILDS, connect, digest, scope
from automation_knowledge_system.pvf.journey import journey


def research(root, opt):
    version = opt.game_version
    build = opt.build or BUILDS.get(version)
    scope(version, build)
    if opt.operation == "journey":
        state = json.loads(opt.request.read_bytes()) if opt.request else {}
        allowed = {"level", "completed", "inventory", "depth"}
        if not isinstance(state, dict) or set(state) - allowed:
            raise ValueError("Invalid progression state")
        with connect(root / (version+".sqlite3"), version, build) as db:
            result = journey(db, opt.object, opt.object_id, **state)
            return result
    if opt.operation == "export":
        return dict(question=inquiries.handoff(root, version, opt.task))
    if opt.operation == "bind":
        inquiries.bind(root, version, opt.task, opt.evidence, opt.knowledge_id or "")
        return dict(status="bound", task=opt.task, reauthorize=True)
    if opt.operation == "list":
        return [dict(id=r["id"], goal=r["goal"], status=r["status"], attempts=r["attempts"],
                     selector=r["selector"], digest=digest(r["proof"]) if r["proof"] else None,
                     proof=r["proof"] if opt.full else None) for r in inquiries.list_tickets(root, version)
                if not opt.task or opt.task == r["id"]]
    raise ValueError("Expected research journey, list, export or bind")
