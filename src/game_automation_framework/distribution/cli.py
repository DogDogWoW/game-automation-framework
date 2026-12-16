"""Management commands are deliberately separate from the Runtime tool registry."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import zipfile

import httpx

from ..bootstrap import owner_lock
from ..contracts import ApiFault, CONTRACT_VERSION
from ..entrypoints.connection import ConnectionFailure
from .compatibility import FRAMEWORK
from .environment import LOCAL, LOCK, PREVIOUS, init, lockfile, summary, sync
from .installer import home, write
from . import services

GROUPS = {"driver": ("list", "install", "inspect", "remove"), "client": ("add", "list", "setup", "inspect", "restore"),
          "knowledge": ("status", "list", "search", "update", "rollback"), "mcp": ("config",)}
COMMANDS = ("skill", "init", "sync", "doctor", "version", "status", "start", "stop", "update", "rollback", *GROUPS)
MUTATING = {"init", "sync", "start", "stop", "update", "rollback", "install", "remove", "add", "setup", "restore"}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def parser_for(command, operation):
    name = f"game-automation {command}" + (" " + operation if operation else "")
    parser = Parser(prog=name, allow_abbrev=False)
    op = operation or command
    for flag in ("json", "schema", "non-interactive"):
        parser.add_argument("--" + flag, action="store_true")
    parser.set_defaults(command=command, operation=operation, dry_run=False, locked=False, change=None,
                        allow_compatible=False, with_knowledge=False, catalog=None, offline=False,
                        asset_dir=[], manifest=[], wheelhouse=None)
    if command == "skill":
        parser.add_argument("--output", type=Path, help="将内置 Skill 导出到指定父目录")
        parser.add_argument("--dry-run", action="store_true")
    if op in MUTATING:
        parser.add_argument("--dry-run", action="store_true")
    if op == "init":
        parser.add_argument("--game", default="mock")
        parser.add_argument("--version")
    if op in {"init", "sync", "install"}:
        parser.add_argument("--with", dest="enable", choices=["knowledge"])
    if op in {"sync", "install", "update", "rollback"}:
        parser.add_argument("--offline", action="store_true")
        parser.add_argument("--wheelhouse", type=Path)
        parser.add_argument("--asset-dir", type=Path, action="append")
        if op != "rollback":
            parser.add_argument("--catalog", type=Path)
            parser.add_argument("--manifest", type=Path, action="append")
            parser.add_argument("--allow-compatible", action="store_true")
        if op in ("sync", "install"):
            parser.add_argument("--locked", action="store_true")
    if op in ("install", "sync") or command == "update":
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--driver-dir", type=Path)
        group.add_argument("--file", type=Path, action="append", default=[])
        parser.add_argument("--sha256", action="append", default=[])
    else:
        parser.set_defaults(driver_dir=None, file=[], sha256=[])
    if command == "update":
        parser.add_argument("component", nargs="?", choices=["driver", "knowledge"])
        parser.add_argument("--all", action="store_true")
    if command == "client" and op != "list":
        parser.add_argument("name")
        if op == "add":
            parser.add_argument("--path", type=Path, required=True)
    if command == "start":
        parser.add_argument("--client", default="s9a5")
    if op == "search":
        parser.add_argument("query")
    return parser


def handle(args):
    cmd, op = args.command, args.operation or args.command
    if cmd == "skill":
        from ..skill import skill
        return skill(args.output, args.dry_run)
    if cmd == "init":
        return init(args)
    if cmd == "client":
        from .client import client
        return client(args)
    if op in ("sync", "install", "update", "rollback"):
        if cmd == "knowledge":
            args.change = "content"
            if op == "rollback":
                previous = lockfile(PREVIOUS)
                current = lockfile()
                if (any(previous["components"].get(key) != current["components"].get(key)
                        for key in ("driver", "knowledge"))
                        or previous["components"].get("content") == current["components"].get("content")):
                    raise ValueError("上一次变更并非单独的知识内容更新，请使用项目 rollback")
                args.command = "rollback"
        elif cmd == "update":
            if bool(args.component) == args.all:
                raise ValueError("请指定 driver、knowledge 或 --all")
            args.change = "all" if args.all else args.component
        return sync(args)
    if op == "version":
        return {"framework": FRAMEWORK, "framework_api": CONTRACT_VERSION,
                "project": summary(lockfile()) if LOCK.exists() else None}
    if op == "doctor":
        from .diagnostics import diagnose
        return diagnose()
    if cmd == "mcp":
        return {"mcpServers": {"game-automation": {"command": sys.executable,
                "args": ["-m", "game_automation_framework.entrypoints.mcp", "--endpoint-file",
                         str(services.endpoint().resolve())]}}}
    if cmd == "knowledge":
        if op == "search":
            return services.knowledge_request("knowledge/search", {"query": args.query, "project_id": "local",
                                                                     "scope": {}, "limit": 20})
        return services.knowledge_request("packages" if op == "list" else "system/health")
    if cmd == "driver":
        if op == "list":
            folder = home() / "components" / "driver"
            return {"installed": sorted({p.parent.name for p in folder.glob("*/*") if p.is_dir()}),
                    "project": lockfile()["components"]["driver"]["version"] if LOCK.exists() else None}
        if op == "inspect":
            return lockfile()["components"]["driver"]
        if op == "remove":
            if services.running():
                raise ValueError("请先执行 stop")
            previous = lockfile()
            if not args.dry_run:
                write(PREVIOUS, previous)
                LOCK.unlink()
                (LOCAL / "driver-external.json").unlink(missing_ok=True)
            return {"detached": previous["profile"], "shared_files_removed": False}
    if args.dry_run:
        return {"operation": op, "running": list(services.running())}
    if op == "status":
        return {"running": list(services.running()), "endpoint": services.endpoint().exists(),
                "project": summary(lockfile()) if LOCK.exists() else None}
    return services.start(args) if op == "start" else services.stop()


def main(argv):
    command, rest = argv[0], argv[1:]
    operation = None
    try:
        if command in GROUPS:
            if not rest or rest[0] not in GROUPS[command]:
                raise ValueError("可选操作 " + ", ".join(GROUPS[command]))
            operation, rest = rest[0], rest[1:]
        parser = parser_for(command, operation)
        if "--schema" in rest:
            data = {"command": parser.prog, "arguments": [
                {"name": a.dest, "options": a.option_strings, "required": a.required,
                 "choices": a.choices, "nargs": a.nargs} for a in parser._actions if a.dest != "help"],
                    "result": {"type": "object", "required": ["ok", "schema_version"],
                               "oneOf": [{"required": ["data"]}, {"required": ["error"]}]}}
        else:
            args = parser.parse_args(rest)
            args.with_knowledge = getattr(args, "enable", None) == "knowledge"
            if not args.dry_run and (operation or command) in MUTATING:
                with owner_lock(LOCAL / "state" / "management.lock"):
                    data = handle(args)
            else:
                data = handle(args)
        result = {"schema_version": "1.0", "ok": True, "data": data}
    except (ApiFault, ConnectionFailure, ValueError, KeyError, TypeError, OSError, RuntimeError, IndexError, AttributeError,
            subprocess.SubprocessError, httpx.HTTPError, zipfile.BadZipFile) as exc:
        reason = str(exc)
        if isinstance(exc, subprocess.CalledProcessError):
            reason = f"子命令 {Path(exc.cmd[0]).name} 执行失败 ({exc.returncode})"
        result = {"schema_version": "1.0", "ok": False, "error": {
            "code": "management_" + type(exc).__name__.lower(), "component": command,
            "reason": reason, "remedy": "检查项目配置、发行清单及本地日志，运行 doctor 后重试"}}
    print(json.dumps(result, ensure_ascii=True, indent=None if "--json" in argv else 2))
    return 0 if result["ok"] else 2
