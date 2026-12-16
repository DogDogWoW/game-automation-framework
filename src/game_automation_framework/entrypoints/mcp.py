from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

from game_automation_framework.contracts import ApiFault, TOOLS

from .connection import ConnectionFailure, RuntimeClient


_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_LOCAL_WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, openWorldHint=False,
)
_TOOL_HINTS = {
    "game_automation_list_targets": _READ_ONLY,
    "game_automation_get_capabilities": _READ_ONLY,
    "game_automation_lookup_submission": _READ_ONLY,
    "game_automation_get_run": _READ_ONLY,
    "game_automation_observe": _READ_ONLY,
    "game_automation_query_logs": _READ_ONLY,
    "game_automation_read_log_context": _READ_ONLY,
    "game_automation_get_operation_trace": _READ_ONLY,
    "game_automation_read_artifact": _READ_ONLY,
    "game_automation_start_behavior": _LOCAL_WRITE,
    "game_automation_start_test": _LOCAL_WRITE,
    "game_automation_cancel_run": _LOCAL_WRITE,
    # An explicitly configured goal policy can call an external model.
    "game_automation_start_goal": ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, openWorldHint=True,
    ),
}


def make_server(client: RuntimeClient) -> Server:
    server = Server("game-automation-framework")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(name=name, annotations=_TOOL_HINTS.get(name), **definition)
            for name, definition in TOOLS.items()
        ]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict) -> CallToolResult:
        try:
            result = await client.call(name, arguments)
        except (ApiFault, ConnectionFailure) as error:
            return CallToolResult(
                isError=True, content=[TextContent(type="text", text=str(error))],
            )
        return CallToolResult(
            structuredContent=result,
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
        )

    return server


async def _run(endpoint_file: Path | None, skill_dir: Path | None = None) -> None:
    async with httpx.AsyncClient(trust_env=False) as http:
        server = make_server(RuntimeClient(endpoint_file, http, skill_dir=skill_dir))
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="game-automation-mcp")
    parser.add_argument("--endpoint-file", type=Path, help="Runtime 描述文件")
    parser.add_argument("--skill-dir", type=Path, help="本次选用的已安装 Skill 目录")
    options = parser.parse_args(argv)
    asyncio.run(_run(options.endpoint_file, options.skill_dir))


if __name__ == "__main__":
    main()
