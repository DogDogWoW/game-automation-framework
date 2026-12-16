"""Composition root and the resident Runtime's local control endpoint."""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
import hashlib
from importlib.metadata import PackageNotFoundError, entry_points, version
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys

from starlette.applications import Starlette
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse
from starlette.routing import Route
import uvicorn

from .config import DEFAULT_ROOT, HOST_SKILL_DIGEST_HEADER, SHA256_PATTERN, read_settings
from .contracts import ApiFault, CONTRACT_VERSION, TOOLS, failure, load_json, ok, validate_request

LOGGER = logging.getLogger(__name__)
MAX_REQUEST_BYTES = 1024 * 1024


class ToolService:
    def __init__(self, runtime, client, evidence, *, disabled_observation_formats=()):
        self.runtime = runtime
        self.client = client
        self.evidence = evidence
        self.disabled_observation_formats = disabled_observation_formats
        self.handlers = {
            "list_targets": self.list_targets,
            "get_capabilities": self.get_capabilities,
            "observe": self.observe,
            "query_logs": evidence.query_logs,
            "read_log_context": evidence.read_log_context,
            "get_operation_trace": evidence.get_operation_trace,
            "read_artifact": evidence.read_artifact,
        }
        for method in ("start_behavior", "start_test", "start_goal",
                       "lookup_submission", "get_run", "cancel_run"):
            self.handlers[method] = getattr(runtime, method)
        assert set(self.handlers) == {name.removeprefix("game_automation_") for name in TOOLS}

    async def observe(self, params):
        kind = params["selector"]["kind"]
        if kind in self.disabled_observation_formats:
            raise ApiFault("UNSUPPORTED_CAPABILITY", "目标未声明该观察能力")
        observe = self.runtime.registry.observation_formats.get(kind)
        if observe is not None:
            return await observe(self.client, params, active_operations=self.runtime.active_operations)
        return await self.client.observe(params)

    async def list_targets(self, params):
        environment_id = params.get("environment_id")
        entries = await self.client.list_targets(environment_id)
        version_errors = getattr(self.client, "discovery_version_errors", None)
        errors = version_errors(environment_id) if callable(version_errors) else []
        logs = await asyncio.gather(*(self.evidence.describe_sources(entry["target"]) for entry in entries))
        return {"targets": [{**entry, "control_state": self.runtime.control_state(entry["target"]),
                             "source_health": {**entry["source_health"], "logs": sources}}
                            for entry, sources in zip(entries, logs, strict=True)],
                **({"version_errors": errors} if errors else {})}

    async def get_capabilities(self, params):
        catalog = await self.runtime.get_capabilities(params)
        if "diagnostics" in catalog:
            sources = await self.evidence.describe_sources(catalog["target"])
            queries = ("game_automation_query_logs", "game_automation_read_log_context", "game_automation_get_operation_trace", "game_automation_read_artifact")
            limits = {
                name: {key: rule["maximum"] for key, rule in TOOLS[name]["inputSchema"]["properties"].items()
                       if "maximum" in rule}
                for name in queries
            }
            catalog["diagnostics"] = {**catalog["diagnostics"], "log_sources": sources,
                                      "queries": list(queries), "limits": limits}
        return catalog

    async def call(self, method, params, *, host_skill_sha256=None):
        try:
            params = validate_request(method, params)
            name = method.removeprefix("game_automation_")
            handler = self.handlers[name]
            if host_skill_sha256 is not None and name in {"start_behavior", "start_test", "start_goal"}:
                return ok(await handler(params, host_skill_sha256=host_skill_sha256))
            return ok(await handler(params))
        except ApiFault as error:
            return failure(error)
        except Exception:
            LOGGER.exception("Runtime tool failed: %s", method)
            return failure(ApiFault("INTERNAL_ERROR", "运行时发生内部错误"))


def make_application(service, token, lifespan=None):
    async def rpc(request):
        authorization = request.headers.get("authorization", "").encode("utf-8")
        if not secrets.compare_digest(authorization, ("Bearer " + token).encode("ascii")):
            return JSONResponse(failure(ApiFault("PRECONDITION_FAILED", "无法验证本机端点令牌")), status_code=401)
        try:
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                    raise ValueError("request size")
                body.extend(chunk)
            payload = load_json(body.decode("utf-8"))
            if (not isinstance(payload, dict) or set(payload) != {"method", "params"}
                    or not isinstance(payload["method"], str)):
                raise ValueError("request envelope")
        except (ValueError, ClientDisconnect, RecursionError):
            return JSONResponse(failure(ApiFault("INVALID_ARGUMENT", "无效的本机工具请求")))
        skill_sha256 = request.headers.get(HOST_SKILL_DIGEST_HEADER)
        if skill_sha256 is not None:
            skill_headers = request.headers.getlist(HOST_SKILL_DIGEST_HEADER)
            if len(skill_headers) != 1 or not re.fullmatch(SHA256_PATTERN, skill_sha256):
                return JSONResponse(failure(ApiFault("INVALID_ARGUMENT", "宿主 Skill 摘要无效")))
            return JSONResponse(await service.call(payload["method"], payload["params"], host_skill_sha256=skill_sha256))
        return JSONResponse(await service.call(payload["method"], payload["params"]))

    return Starlette(routes=[Route("/rpc", rpc, methods=["POST"])], lifespan=lifespan)


@contextmanager
def owner_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            from msvcrt import LK_NBLCK, LK_UNLCK, locking

            lock.seek(0)
            try:
                locking(lock.fileno(), LK_NBLCK, 1)
            except OSError as error:
                raise ApiFault("CONTROL_BUSY", "已有常驻 Runtime 持有此位置") from error
            try:
                yield
            finally:
                lock.seek(0)
                locking(lock.fileno(), LK_UNLCK, 1)
        else:
            from fcntl import LOCK_EX, LOCK_NB, flock

            try:
                flock(lock, LOCK_EX | LOCK_NB)
            except OSError as error:
                raise ApiFault("CONTROL_BUSY", "已有常驻 Runtime 持有此位置") from error
            yield


def deployment_provenance(config_sha256):
    try:
        package_version = version("game-automation-framework")
    except PackageNotFoundError:
        package_version = None
    root = Path(__file__).resolve().parents[2]
    framework = {"version": package_version, "revision": None, "source_modified": None}
    if (root / ".git").exists():
        options = {"cwd": root, "capture_output": True, "text": True, "check": True, "timeout": 2,
                   "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        try:
            revision = subprocess.run(["git", "rev-parse", "HEAD"], **options).stdout.strip()
            changes = subprocess.run(["git", "status", "--porcelain", "--", "src/game_automation_framework", "pyproject.toml"],
                                     **options).stdout
            framework.update(revision=revision, source_modified=bool(changes))
        except (OSError, subprocess.SubprocessError):
            pass
    skill_sha256 = None
    try:
        from .skill import BUNDLED_SKILL
        skill = BUNDLED_SKILL / "SKILL.md"
        skill_sha256 = hashlib.sha256(skill.read_bytes()).hexdigest()
    except OSError:
        pass
    return {"framework": framework, "contract_version": CONTRACT_VERSION, "config_sha256": config_sha256,
            "skill": {"bundled_sha256": skill_sha256, "host_version": None,
                      "host_sha256": None, "host_source": "unknown"}}


def installed_component(group, name, builtins):
    if name in builtins:
        return builtins[name]
    matches = tuple(entry_points(group=f"game_automation_framework.{group}", name=name))
    if len(matches) != 1:
        raise ApiFault("INVALID_ARGUMENT", "未唯一配置已安装的组件", {"group": group, "name": name})
    return matches[0].load()


async def serve(settings, *, stop_file=None, verification=None, supplemental_knowledge=None):
    from .adapters import DriverAdapter
    from .diagnostics import Diagnostics
    from .game_packages import dnf
    from .knowledge import HttpKnowledgeProvider
    from .models import HttpModelService
    from .ports import ClientVersion
    from .registry import build_registry
    from .runtime import Runtime
    targets = [{**target, "game_id": target.get("game_id", "dnf"), "backend_id": settings.backend}
               for target in settings.targets]
    packages = {name: installed_component("game_packages", name, {dnf.GAME_ID: dnf})
                for name in sorted({target["game_id"] for target in targets})}
    backend = installed_component("backends", settings.backend, {"named-pipe": DriverAdapter})
    registry = build_registry(packages=[
        (package, [target["expected_driver"] for target in targets if target["game_id"] == name])
        for name, package in packages.items()
    ])
    if supplemental_knowledge:
        from dataclasses import replace
        for entries in registry.entries.values():
            for key, entry in entries.items():
                if unit := supplemental_knowledge.get(key[0]):
                    entries[key] = replace(entry, optional_knowledge=(*entry.optional_knowledge, unit))

    def version_factory(config, info):
        factory = getattr(packages[config["game_id"]], "create_version", None)
        return factory(config, info) if factory else ClientVersion()

    async with AsyncExitStack() as owners:
        owners.enter_context(owner_lock(settings.data_root / "runtime.lock"))
        owners.enter_context(owner_lock(settings.endpoint_file.with_suffix(settings.endpoint_file.suffix + ".lock")))
        for target in targets:
            endpoint = (target["pipe"].lower() if settings.backend == "named-pipe"
                        else f"{settings.backend}:{target['endpoint']}")
            digest = hashlib.sha256(endpoint.encode()).hexdigest()
            owners.enter_context(owner_lock(DEFAULT_ROOT / "targets" / f"{digest}.lock"))
        listener = owners.enter_context(socket.socket())
        listener.bind(("127.0.0.1", settings.port))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        token = secrets.token_urlsafe(32)
        async with AsyncExitStack() as resources:
            evidence = Diagnostics(settings.data_root / "evidence", settings.log_sources)
            client = backend(targets, evidence, rpc_timeout_ms=settings.rpc_timeout_ms,
                             version_factory=version_factory, xui_enabled=settings.xui_enabled)
            resources.push_async_callback(client.close)
            knowledge = HttpKnowledgeProvider(settings.knowledge, policies=settings.planner_policies) if settings.knowledge else None
            if knowledge is not None:
                resources.push_async_callback(knowledge.close)
            models = {}
            for name, profile in settings.model_profiles.items():
                model = models[name] = HttpModelService(profile, profile_ref=name)
                resources.push_async_callback(model.close)
            provenance = deployment_provenance(settings.config_sha256)
            framework_version = provenance["framework"]["version"]
            runtime = Runtime(database=settings.data_root / "runs.sqlite3", client=client, evidence=evidence,
                              models=models,
                              registry=registry, knowledge=knowledge, verification=verification,
                              cleanup_grace_ms=settings.cleanup_grace_ms,
                              max_timeout_ms=settings.max_timeout_ms, planner_policies=settings.planner_policies,
                              provenance=provenance,
                              knowledge_scope={"backend_id": settings.backend, "framework_id": "game-automation-framework", **(
                                  {"framework_version": framework_version} if framework_version else {})},
                              deployment_records=settings.deployment_records)
            service = ToolService(runtime, client, evidence,
                                  disabled_observation_formats=() if settings.xui_enabled else ("xui",))

            @asynccontextmanager
            async def lifespan(_):
                resources.push_async_callback(runtime.close)
                tmp = settings.endpoint_file.with_suffix(settings.endpoint_file.suffix + ".pending")
                try:
                    await runtime.initialize()
                    descriptor = {"url": url, "token": token, "contract_version": CONTRACT_VERSION,
                                  "runtime_instance_id": runtime.runtime_instance_id}
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        json.dump(descriptor, stream)
                    tmp.replace(settings.endpoint_file)
                    yield
                finally:
                    # Uvicorn can re-raise the console signal after lifespan has shut down.
                    # Finish the run while its Driver connection is still open.
                    try:
                        await resources.aclose()
                    finally:
                        tmp.unlink(missing_ok=True)
                        settings.endpoint_file.unlink(missing_ok=True)

            application = make_application(service, token, lifespan)
            server = uvicorn.Server(uvicorn.Config(application, access_log=False, lifespan="on",
                                                   timeout_graceful_shutdown=12, log_level="warning"))
            async def watch_stop():
                while not stop_file.exists():
                    await asyncio.sleep(.4)
                server.should_exit = True

            watcher = asyncio.create_task(watch_stop()) if stop_file else None
            try:
                await server.serve(sockets=[listener])
            finally:
                if watcher:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
            return 0 if server.started else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="启动验证框架的本机常驻 Runtime")
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    console_break = getattr(signal, "SIGBREAK", None)
    previous_handler = signal.signal(console_break, signal.default_int_handler) if console_break is not None else None
    try:
        return asyncio.run(serve(read_settings(args.config)))
    except KeyboardInterrupt:
        return 0
    except ApiFault as error:
        print(f"{error.code} {error.message} {error.details}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"启动失败 {error}", file=sys.stderr)
        return 1
    finally:
        if console_break is not None:
            signal.signal(console_break, previous_handler)


if __name__ == "__main__":
    raise SystemExit(main())
