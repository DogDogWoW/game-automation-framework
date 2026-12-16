"""Read-only evidence port for a single, explicitly bound local S9A5 fixture."""
from contextlib import closing
import ctypes
from ctypes import wintypes
import hashlib
import json
import re
import sqlite3
import subprocess
from uuid import uuid4

from game_automation_framework.contracts import ApiFault
from game_automation_framework.dev_sandbox_files import slot, task_dir


def settlement_controls(words):
    lines = ["".join(line.split()) for line in words]
    def visible(label):
        return any(label in line for line in lines)
    next_task = visible("开始下个任务") or visible("开始下一个任务")
    again = visible("再次挑战")
    town = visible("返回城镇")
    return {"return_town": town, "challenge_again": again, "next_task": next_task,
            "space": visible("空格") and not (town or again or next_task or visible("是否继续"))}


def persisted_pair(db, character_id, bag, worn):
    # Keep instance identity in local evidence only. Match by slot, never by template alone.
    # S9A5 crates/wire/src/inventory.rs maps the equipment page to client slots 9..64.
    if type(bag) is not int or not 9 <= bag <= 64 or type(worn) is not int or not 0 <= worn <= 13:
        raise ApiFault("EVIDENCE_GAP", "Not a mapped main equipment slot")
    rows = db.execute("""SELECT container,origin_character,id,template,quantity FROM character_items
        WHERE character_id=? AND ((container=0 AND slot=?) OR (container=1 AND slot=?))""",
                      (character_id, bag - 9, worn))
    pair = [None, None]
    for container, origin, code, template, quantity in rows:
        if pair[container] is not None or quantity != 1:
            raise ApiFault("EVIDENCE_GAP", "Ambiguous equipment slot")
        pair[container] = [origin, code, template, quantity]
    return pair


class Fixture:
    def __init__(self, root):
        state = json.loads((root / "session.json").read_text(encoding="utf-8"))
        self.target = {"environment_id": "s9a5-local-debug", "client_instance_id": state["instance"]}
        self.base = root / state["profile"]
        cfg = json.loads((root / "machine.json").read_text(encoding="utf-8"))
        self.actor = cfg["profiles"][state["profile"]]
        self.server = state["processes"]["server"]["pid"]
        pid = state["processes"]["client"]["pid"]
        self.client = state["processes"]["client"]
        logs = root / "client/logs"
        if cfg.get("sandbox_path"):
            client = slot(cfg["sandbox_path"], "S9A5")
            archived = task_dir(root, cfg["client_lease_id"], create=False) / "archive/logs"
            logs = archived if archived.exists() else client / "logs"
        self.log = max(logs.glob(f"client-{pid}-*.log"), key=lambda f: f.stat().st_mtime_ns)
        self.ready = self._ready()

    def _ready(self):
        data = json.loads((self.base / "ready.json").read_text(encoding="utf-8"))
        if data["pid"] != self.server:
            raise ApiFault("STALE_CONTEXT", "Server identity changed")
        return data["instance"]

    def controls(self):
        from game_automation_framework.dev import birth
        pid = self.client["pid"]
        windows = []
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.IsWindowVisible.argtypes = [wintypes.HWND]
        user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def visit(hwnd, _):
            owner = wintypes.DWORD()
            user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and user.IsWindowVisible(hwnd):
                name = ctypes.create_unicode_buffer(128)
                if user.GetClassNameW(hwnd, name, len(name)) and name.value == "地下城与勇士":
                    windows.append(hwnd)
            return True

        user.EnumWindows(visit, 0)
        if len(windows) != 1 or birth(pid) != self.client["birth"]:
            raise ApiFault("STALE_CONTEXT", "Ambiguous client window")
        root = self.base.parent
        folder = root / "frames"
        folder.mkdir(exist_ok=True)
        path = folder / (uuid4().hex + ".png")
        path.touch(exist_ok=False)
        proc = subprocess.run([root / "settlement-window.exe", str(windows[0]), str(pid), path],
                              capture_output=True, timeout=9, creationflags=subprocess.CREATE_NO_WINDOW)
        if proc.returncode:
            raise ApiFault("SOURCE_UNAVAILABLE", "Settlement window capture failed")
        words = proc.stdout.decode("utf-8").splitlines()
        return {"frame": path.name, "text_digest": hashlib.sha256(proc.stdout).hexdigest(),
                **settlement_controls(words)}

    def __call__(self, target, *, character, character_id=None, quest_id=None, since=None, controls=False,
                 town_check=False, pair_slots=None):
        if town_check and character_id is None:
            character_id = self.actor["character_id"]
        if (target != self.target or self.ready != self._ready() or character != self.actor["character"]
                or character_id != self.actor["character_id"]):
            raise ApiFault("STALE_CONTEXT", "Fixture actor or client changed")
        result = {}
        uri = (self.base / "fixture.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=.4)) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT state FROM characters WHERE id=?", (character_id,)).fetchone()
            if not row or (actor := json.loads(row[0]))["name"] != character:
                raise ApiFault("STALE_CONTEXT", "Fixture actor mismatch")
            result["town"] = actor.get("last_town")
            if town_check:
                result["actor_confirmed"] = True
            if pair_slots is not None:
                bag, worn = pair_slots
                result["slots"] = [bag, worn]
                result["pair"] = persisted_pair(db, character_id, bag, worn)
            if quest_id:
                progress = db.execute("SELECT accepted,completed,claimed FROM character_progress "
                                      "WHERE character_id=? AND milestone_id=?",
                                      (character_id, (1 << 31) + quest_id)).fetchone()
                result["quest"] = list(progress or (0, 0, 0))
                if quest_id == 3169:
                    followup = db.execute("SELECT accepted,completed,claimed FROM character_progress "
                                          "WHERE character_id=? AND milestone_id=?",
                                          (character_id, (1 << 31) + 3170)).fetchone()
                    result["next_quest"] = list(followup or (0, 0, 0))
                    result["next_accepted"] = result["next_quest"] == [1, 0, 0]
            row = db.execute("SELECT state FROM solo_runs WHERE character_id=?", (character_id,)).fetchall()
            if len(row) > 1:
                raise ApiFault("EVIDENCE_GAP", "Ambiguous checkpoint")
            if row:
                checkpoint = json.loads(row[0][0])
                result["run"] = {k: checkpoint[k] for k in ("id", "dungeon", "map", "loaded", "settled", "cleared", "killed")}
                if quest_id == 3169 and checkpoint["map"] == 57911:
                    result["boss"] = [uid for uid, enemy in zip(checkpoint["keys"], checkpoint["monsters"], strict=True)
                                      if enemy[1] == 59522]
        with self.log.open("rb") as stream:
            end = stream.seek(0, 2)
            result["offset"] = end
            if since is not None:
                if not 0 <= since <= end or end - since > 8388608:
                    raise ApiFault("EVIDENCE_GAP", "Client log coverage lost")
                stream.seek(since)
                raw = stream.read(end - since)
                result["sent"] = [int(n) for n in re.findall(rb"\[CMD SEND\] Packet : \[(31|34)\]", raw)]
                result["dialogue_count"] = raw.count(b"Open IRDPopupWindow Type : 1003")
                result["confirmed"] = sorted({int(n) for n in re.findall(
                    rb"\[CMD RECV\] (31|34|46|72) \(Size : \d+\) Result : Ok", raw)})
        if controls:
            result["controls"] = self.controls()
        return result
