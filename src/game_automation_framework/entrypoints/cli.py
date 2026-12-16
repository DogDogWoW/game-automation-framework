from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx

from game_automation_framework.contracts import ApiFault, TOOLS, load_json

from .connection import ConnectionFailure, RuntimeClient


async def _call(options: argparse.Namespace, params: dict) -> dict:
    async with httpx.AsyncClient(trust_env=False) as http:
        return await RuntimeClient(options.endpoint_file, http, skill_dir=options.skill_dir).call(options.command, params)


def main(argv: list[str] | None = None) -> int:
    from ..distribution.cli import COMMANDS, main as manage
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in COMMANDS:
        return manage(argv)
    parser = argparse.ArgumentParser(prog="game-automation", epilog="本地管理 " + ", ".join(COMMANDS))
    parser.add_argument("--endpoint-file", type=Path, help="Runtime 描述文件")
    parser.add_argument("--skill-dir", type=Path, help="本次选用的已安装 Skill 目录")
    subcommands = parser.add_subparsers(dest="command", required=True)
    for name, definition in TOOLS.items():
        command = subcommands.add_parser(
            name.removeprefix("game_automation_"),
            aliases=[name],
            help=definition["description"],
            description=definition["description"],
        )
        command.add_argument(
            "--request", metavar="FILE", help="UTF-8 JSON 参数文件，- 从 stdin 读取",
        )
        command.add_argument("--schema", action="store_true", help="输出请求 JSON Schema")
    options = parser.parse_args(argv)

    if options.schema:
        if options.request is not None:
            parser.error("--schema 与 --request 互斥")
        name = "game_automation_" + options.command.removeprefix("game_automation_")
        print(json.dumps(TOOLS[name]["inputSchema"]))
        return 0

    try:
        if options.request == "-":
            params = load_json(sys.stdin.buffer.read())
        elif options.request:
            params = load_json(Path(options.request).read_bytes())
        else:
            params = {}
        if not isinstance(params, dict):
            raise ValueError("请求必须是 JSON 对象")
        result = asyncio.run(_call(options, params))
    except (ApiFault, OSError, ValueError, RecursionError) as error:
        parser.exit(2, f"{error}\n")
    except ConnectionFailure as error:
        parser.exit(3, f"{error}\n")

    print(json.dumps(result, allow_nan=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
