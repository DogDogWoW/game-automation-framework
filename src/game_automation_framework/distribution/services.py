"""Project-owned local services. External endpoints are never process owners."""
import asyncio
import ctypes
from ctypes import wintypes
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import httpx

from .environment import LOCAL, local, lockfile, require_framework
from .installer import cached, check_driver, check_engine, executable, knowledge_cli, location, run_json, write
from .manifest import fingerprint, read_json

STATE = LOCAL / "state"
RUN = STATE / "processes.json"
ENDPOINT = STATE / "resident" / "endpoint.json"
TOKEN_ENV = "GAME_AUTOMATION_KNOWLEDGE_TOKEN"


def endpoint():
    return Path(os.environ.get("GAME_AUTOMATION_ENDPOINT_FILE") or local().get("endpoint_file") or ENDPOINT)


def process(record, *, stop=False):
    """Compare creation time and image on the same handle used for termination."""
    if sys.platform != "win32":
        raise ValueError("服务管理当前支持 Windows x64")
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.OpenProcess.restype = wintypes.HANDLE
    raw = dll.OpenProcess(0x1000 | 0x100000 | int(stop), False, record["pid"])
    if not raw:
        return None
    handle = wintypes.HANDLE(raw)
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        path = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(path))
        if (not dll.GetProcessTimes(handle, *map(ctypes.byref, times))
                or not dll.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size))
                or dll.WaitForSingleObject(handle, 0) != 258):
            return None
        identity = {"pid": record["pid"], "born": times[0].dwHighDateTime << 32 | times[0].dwLowDateTime,
                    "exe": path.value}
        if "born" in record and identity != record:
            return None
        if stop and (identity != record or not dll.TerminateProcess(handle, 0)
                     or dll.WaitForSingleObject(handle, 5000) != 0):
            raise ValueError("无法关闭已登记的子进程")
        return identity
    finally:
        dll.CloseHandle(handle)


def running():
    if not RUN.is_file():
        return {}
    records = read_json(RUN)
    return {key: value for key, value in records.items()
            if key in {"runtime", "driver", "knowledge"} and process(value) == value}


def spawn(name, args, env=None):
    logs = LOCAL / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / f"{name}.out").open("wb") as out, (logs / f"{name}.err").open("wb") as err:
        return subprocess.Popen(args, stdout=out, stderr=err, stdin=subprocess.DEVNULL, env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def wait(child, probe):
    for _ in range(160):
        if child.poll() is not None:
            break
        try:
            if result := probe():
                return result
        except (OSError, ValueError, httpx.HTTPError, subprocess.CalledProcessError):
            pass
        time.sleep(.1)
    raise ValueError("服务未就绪，请检查 .automation/logs")


def knowledge_request(operation, body=None, *, url=None, token=None):
    if url is None:
        url = local().get("knowledge_url")
        if not url:
            owned = read_json(STATE / "knowledge.json")
            url, token = owned["url"], owned["token"]
    if not re.fullmatch(r"http://127\.0\.0\.1:[1-9]\d{0,4}", url):
        raise ValueError("知识服务仅可连接本机回环地址")
    secret = token or os.environ[TOKEN_ENV]
    reply = httpx.request("GET" if body is None else "POST", f"{url}/api/v1/{operation}",
                          headers={"Authorization": f"Bearer {secret}"}, trust_env=False, timeout=5,
                          json=None if body is None else {**body, "schema_version": "1.0"})
    reply.raise_for_status()
    data = reply.json()
    if data["schema_version"] != "1.0":
        raise ValueError("Knowledge API 契约不兼容")
    return data["result"]


def store_path(data):
    managed = {k: v for k, v in data["components"].items() if k in {"knowledge", "content"}}
    return STATE / "knowledge" / fingerprint(managed)


def launch_knowledge(components, root, trial=False):
    root.mkdir(parents=True, exist_ok=True)
    keys = [secrets.token_hex(32) for _ in range(2)]
    principals = [{"principal_id": role, "agent_id": role, "workspace_id": "local", "project_ids": ["local"],
                   "roles": [role], "scopes": [], "package_ids": ["*"], "token_sha256": sha256(key.encode()).hexdigest()}
                  for key, role in zip(keys, ("agent", "admin"))]
    write(root / "principals.json", {"principals": principals if trial else principals[:1]})
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    cli = knowledge_cli(components["knowledge"])
    args = [cli, "serve", "--port", str(port), "--data-dir", root / "data",
            "--principals", root / "principals.json", "--staging", root / "staging"]
    isolated = {k: v for k, v in os.environ.items() if k not in {
        "PYTHONPATH", "PYTHONHOME", TOKEN_ENV, "AUTOMATION_KNOWLEDGE_TOKEN"}}
    child = spawn("knowledge", args, isolated)
    try:
        health = wait(child, lambda: knowledge_request("system/health", url=url, token=keys[0]))
        if health["status"] != "ready":
            raise ValueError("知识服务没有活动代次")
        if trial and "content" in components:
            folder = root / "content"
            write(folder / "index.json", components["content"])
            for asset in components["content"]["assets"]:
                shutil.copyfile(cached(asset), folder / asset["name"])
            subprocess.run([cli, "--url", url, "package", "update", "--staging", (root / "staging").resolve(),
                            "--index", folder / "index.json", "--offline"],
                           check=True, capture_output=True, timeout=120,
                           env={**isolated, "AUTOMATION_KNOWLEDGE_TOKEN": keys[1]})
        items = knowledge_request("packages", url=url, token=keys[0])["items"]
        if "content" in components and not all(any(x["active"] and x["id"] == a["id"] and x["version"] == a["version"]
            for x in items) for a in components["content"]["assets"]):
            raise ValueError("激活后的知识包与锁文件不匹配")
        return child, {"url": url, "token": keys[0]}
    except BaseException:
        child.kill()
        child.wait()
        raise


def stage_knowledge(data, previous):
    root = store_path(data)
    if root.exists():
        if not previous or store_path(previous) != root:
            child, _ = launch_knowledge(data["components"], root)
            child.terminate()
            child.wait(timeout=10)
        return
    root.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root.parent) as tmp:
        candidate = Path(tmp) / "candidate"
        if previous and "knowledge" in previous["components"]:
            source = store_path(previous) / "data"
            if source.is_dir():
                shutil.copytree(source, candidate / "data")
        child, _ = launch_knowledge(data["components"], candidate, trial=True)
        child.terminate()
        child.wait(timeout=10)
        candidate.rename(root)


def runtime_config(name, target, url):
    folder = STATE / "resident"
    backend = "loopback-tcp" if name == "signal-garden" else "named-pipe"
    text = ('config_version = "1.0"\n[machine]\ndata_root = ' + json.dumps(folder.resolve().as_posix())
            + f'\n[runtime]\nport = 0\nbackend = "{backend}"\nxui_enabled = '
            + ("false" if name == "signal-garden" else "true") + "\n[[targets]]\n")
    text += "".join(f"{k} = {json.dumps(v)}\n" for k, v in target.items())
    if url:
        text += (f'\n[knowledge]\nbase_url = {json.dumps(url)}\nproject_id = "local"\n'
                 f'token_env = "{TOKEN_ENV}"\ntoken_budget = 6000\ntimeout_ms = 5000\n')
    write(LOCAL / "runtime.toml", text)


def driver_file(data, key):
    from .compatibility import FILES
    if directory := local().get("driver_dir"):
        return Path(directory).resolve() / FILES[key]
    return executable(data["components"]["driver"], key)


def stop():
    owned = running()
    for name in ("runtime", "driver", "knowledge"):
        if name not in owned:
            continue
        identity = owned[name]
        if name == "runtime":
            write(STATE / "stop", "stop")
            for _ in range(80):
                if not process(identity):
                    break
                time.sleep(.1)
        if process(identity):
            process(identity, stop=True)
    RUN.unlink(missing_ok=True)
    (STATE / "knowledge.json").unlink(missing_ok=True)
    return {"stopped": list(owned)}


def profile_requires_driver():
    return lockfile()["profile"] in {"mock", "signal-garden"}


def start(args):
    if endpoint() != ENDPOINT:
        return {"external": True, "targets": targets()}
    if active := running():
        if "runtime" not in active or profile_requires_driver() and "driver" not in active:
            raise ValueError("存在尚未关闭的服务，请先 stop")
        return {"running": list(active), "targets": targets()}
    data = lockfile()
    require_framework(data["framework"])
    components, name = data["components"], data["profile"]
    from .environment import verify_binding
    verify_binding(data)
    if not local().get("driver_dir"):
        check_driver(components["driver"], location(components["driver"]))
    owned = {}

    def remember(key, child):
        found = process({"pid": child.pid})
        if not found:
            child.kill()
            raise ValueError("无法确认进程身份")
        owned[key] = found
        write(RUN, owned)

    env = dict(os.environ, GAME_DRIVER_LOG_DIR=str((LOCAL / "logs").resolve()))
    # Keep the Knowledge token scoped to the Python Runtime.
    driver_env = {k: v for k, v in env.items() if k not in {TOKEN_ENV, "AUTOMATION_KNOWLEDGE_TOKEN"}}
    env.setdefault("GAME_AUTOMATION_ROOT", str(LOCAL.resolve()))
    url = local().get("knowledge_url")
    try:
        if "knowledge" in components and not url:
            check_engine(components["knowledge"])
            service, connection = launch_knowledge(components, store_path(data))
            remember("knowledge", service)
            write(STATE / "knowledge.json", connection)
            url, env[TOKEN_ENV] = connection["url"], connection["token"]
        ctl = driver_file(data, "tools")
        if name == "signal-garden":
            child = spawn("driver", [driver_file(data, name)], driver_env)
            remember("driver", child)
            address = wait(child, lambda: (LOCAL / "logs/driver.out").read_text().strip())
            if not re.fullmatch(r"127\.0\.0\.1:\d+", address):
                raise ValueError("信号花园地址无效")
            version = components["driver"]["version"]
            target = dict(environment_id=name, endpoint=address, expected_driver="signal_garden",
                          expected_build=version, game_id="signal_garden", game_version=version,
                          driver_version=version, backend_version=version)
        else:
            if name == "mock":
                child = spawn("driver", [driver_file(data, name)], driver_env)
                remember("driver", child)
                pid = child.pid
                target = dict(expected_build="fixture-v1")
            else:
                from ..game_packages.dnf.client_versions.s9a5 import CLIENT_BUILD
                from .client import client_pid
                pid = client_pid(args.client)
                target = dict(expected_build=CLIENT_BUILD, game_id="dnf", game_version="S9A5")
            pipe = rf"\\.\pipe\game-driver-{pid}"
            if name == "mock":
                wait(child, lambda: pipe in run_json([ctl, "sessions"])["endpoints"])
            info = run_json([ctl, "--pid", str(pid), "info"])
            if info["driver"] != name or info["build"] != target["expected_build"]:
                raise ValueError("实例与预期 Driver 或客户端不匹配")
            identity = run_json([ctl, "--pid", str(pid), "ping"])["instanceId"]
            target.update(environment_id=name, pipe=pipe, expected_driver=name, expected_instance_id=identity)
        runtime_config(name, target, url)
        (STATE / "stop").unlink(missing_ok=True)
        old = ENDPOINT.read_bytes() if ENDPOINT.exists() else None
        runtime = spawn("runtime", [sys.executable, "-m", __name__, "serve"], env)
        remember("runtime", runtime)
        wait(runtime, lambda: ENDPOINT.read_bytes() != old)
        found = targets()
        if (len(found) != 1 or found[0]["target"]["environment_id"] != name
                or found[0].get("driver") != target["expected_driver"]
                or found[0].get("agent_api") != {"major": 1, "minor": 2}
                or found[0].get("driver_api") != {"major": 1, "minor": 1}
                or found[0].get("source_health", {}).get("client") != "available"):
            raise ValueError("Runtime 未确认项目实例")
        return {"running": list(owned), "targets": found}
    except BaseException:
        stop()
        raise


def targets():
    from ..entrypoints.connection import RuntimeClient
    async def read():
        async with httpx.AsyncClient(trust_env=False) as client:
            result = await RuntimeClient(endpoint(), client).call("list_targets", {})
            return result["data"]["targets"]
    return asyncio.run(read())


if __name__ == "__main__" and sys.argv[1:] == ["serve"]:
    from ..bootstrap import serve
    from ..config import read_settings
    raise SystemExit(asyncio.run(serve(read_settings(LOCAL / "runtime.toml"), stop_file=STATE / "stop")))
