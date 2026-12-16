from __future__ import annotations

import os
from hashlib import file_digest
from pathlib import Path
import tomllib
from urllib.parse import urlsplit

import httpx

from game_automation_framework.config import HOST_SKILL_DIGEST_HEADER
from game_automation_framework.contracts import (
    ApiFault, CONTRACT_VERSION, SHARED_SCHEMA, SKILL_KNOWLEDGE, load_json, object_schema, validate, validate_request,
)


_RESULT_SCHEMA = {
    "$defs": SHARED_SCHEMA["$defs"],
    "oneOf": [
        object_schema({
            "contract_version": {"const": CONTRACT_VERSION},
            "ok": {"const": True},
            "data": {"type": "object"},
        }, "contract_version", "ok", "data"),
        object_schema({
            "contract_version": {"const": CONTRACT_VERSION},
            "ok": {"const": False},
            "error": {"$ref": "#/$defs/ApiError"},
        }, "contract_version", "ok", "error"),
    ],
}


class ConnectionFailure(Exception):
    """The client has no confirmed response from its configured Runtime."""


class RuntimeClient:
    def __init__(
        self, endpoint_file: Path | str | None, http: httpx.AsyncClient, *, skill_dir: Path | None = None,
    ) -> None:
        self.endpoint_file = endpoint_file
        self.http = http
        self.skill_dir = skill_dir

    async def call(self, name: str, params: dict) -> dict:
        params = validate_request(name, params)
        endpoint_file = self.endpoint_file or os.environ.get("GAME_AUTOMATION_ENDPOINT_FILE")
        if not endpoint_file and Path("automation.toml").is_file():
            from ..distribution.services import endpoint
            endpoint_file = endpoint()
        if not endpoint_file:
            raise ConnectionFailure("请用 --endpoint-file 或 GAME_AUTOMATION_ENDPOINT_FILE 指定 Runtime 描述文件")
        try:
            descriptor = load_json(Path(endpoint_file).read_text(encoding="utf-8"))
            raw_url = descriptor["url"]
            if not isinstance(raw_url, str):
                raise ValueError
            url = urlsplit(raw_url)
            token = descriptor["token"]
            port = url.port
            if (
                url.scheme != "http"
                or url.hostname != "127.0.0.1"
                or port is None
                or url.username is not None
                or url.password is not None
                or url.path not in {"", "/"}
                or url.query
                or url.fragment
                or not isinstance(token, str)
                or not token
            ):
                raise ValueError
        except (ValueError, OSError, TypeError, KeyError, RecursionError):
            raise ConnectionFailure("Runtime 描述文件无效或无法读取") from None
        if descriptor.get("contract_version") != CONTRACT_VERSION:
            raise ConnectionFailure("Runtime 公共契约版本不匹配")

        method = name.removeprefix("game_automation_")
        headers = {"Authorization": f"Bearer {token}"}
        if self.skill_dir is not None and method in {"start_behavior", "start_test", "start_goal"}:
            try:
                with (self.skill_dir / "SKILL.md").open("rb") as skill:
                    headers[HOST_SKILL_DIGEST_HEADER] = file_digest(skill, "sha256").hexdigest()
                sidecar = self.skill_dir / "knowledge.toml"
                if sidecar.exists():
                    with sidecar.open("rb") as stream:
                        content = stream.read(16385)
                    if len(content) > 16384:
                        raise ValueError
                    declaration = tomllib.loads(content.decode("utf-8"))
                    validate(SKILL_KNOWLEDGE, declaration)
                    if "skill_knowledge" in params and params["skill_knowledge"] != declaration:
                        raise ConnectionFailure("请求与所选 Skill 的知识声明不一致")
                    params = {**params, "skill_knowledge": declaration}
            except OSError:
                raise ConnectionFailure("无法读取选定的宿主 Skill") from None
            except (ApiFault, ValueError):
                raise ConnectionFailure("宿主 Skill 的知识声明无效") from None

        # A wait is explicitly bounded by the Runtime. Leave time for the reply.
        timeout = max(15, params.get("wait_timeout_ms", 0) / 1000 + 5)
        try:
            response = await self.http.post(
                f"http://127.0.0.1:{port}/rpc",
                json={"method": method, "params": params}, headers=headers,
                timeout=timeout,
                follow_redirects=False,
            )
            response.raise_for_status()
            result = load_json(response.content)
        except httpx.HTTPStatusError as error:
            raise ConnectionFailure(f"Runtime HTTP 响应 {error.response.status_code}") from None
        except (httpx.HTTPError, ValueError, RecursionError):
            raise ConnectionFailure("未收到可解析的 Runtime 响应，提交结果可能未知") from None
        try:
            validate(_RESULT_SCHEMA, result)
        except (ApiFault, RecursionError):
            raise ConnectionFailure("Runtime 返回的 ApiResult 无效，提交结果可能未知") from None
        return result
