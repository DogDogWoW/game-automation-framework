"""Read-only acceptance for a registered S9A5 test client and signed result verification."""
import argparse
import base64
import binascii
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys

TOOL_VERSION = "1.0.0"
AGENT_API = "1.2"
DRIVER_API = "1.1"
HOST = "GameNative (SPV1)"
DOMAIN = b"game-automation/s9a5-read-only/v1\n"
CHECKS = (
    "client_and_host_initialized", "release_plugin_loaded", "instance_discovered",
    "identity_matches", "agent_api_negotiated", "capabilities_declared", "state_readable",
    "framework_target_matches",
)
SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)
VERSION = re.compile(r"\d+\.\d+\.\d+", re.ASCII)
FIELDS = {
    "schema_version", "game_version", "platform", "host", "agent_api", "driver_api",
    "plugin_sha256", "host_sha256", "asset_sha256", "tool_version", "driver_version",
    "framework_version", "verified_at", "checks",
}


def canonical(payload):
    return DOMAIN + json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                               allow_nan=False).encode("ascii")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def check_payload(payload, plugin_sha256, *, asset_sha256=None, host_sha256=None):
    require(isinstance(payload, dict) and set(payload) == FIELDS, "验收摘要字段不符合规范")
    fixed = {"schema_version": "1.0", "game_version": "S9A5", "platform": "windows-x64",
             "host": HOST, "agent_api": AGENT_API, "driver_api": DRIVER_API}
    require(all(payload[key] == expected for key, expected in fixed.items()),
            "验收摘要的版本、宿主或协议不匹配")
    for key in ("plugin_sha256", "asset_sha256", "host_sha256"):
        require(isinstance(payload[key], str) and SHA256.fullmatch(payload[key]), "不合法的资产摘要")
    require(payload["plugin_sha256"] == plugin_sha256, "验收插件摘要不符")
    require(asset_sha256 is None or payload["asset_sha256"] == asset_sha256, "验收资产摘要不符")
    require(host_sha256 is None or payload["host_sha256"] == host_sha256, "验收宿主摘要不符")
    for key in ("tool_version", "driver_version", "framework_version"):
        require(isinstance(payload[key], str) and VERSION.fullmatch(payload[key]), "不合法的软件版本")
    timestamp = payload["verified_at"]
    require(isinstance(timestamp, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d{2}:\d{2}:\d{2}Z", timestamp),
            "需要 UTC 验收时间")
    require(datetime.fromisoformat(timestamp) <= datetime.now(timezone.utc) + timedelta(minutes=5),
            "验收时间晚于当前时间")
    checks = payload["checks"]
    require(isinstance(checks, dict) and set(checks) == set(CHECKS) and all(v is True for v in checks.values()),
            "验收项未全部通过")


def verify(report: dict, plugin_sha256: str, public_key: str, *, asset_sha256=None, host_sha256=None):
    """Accept a complete summary for the exact plugin and trusted Ed25519 public key."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    require(isinstance(report, dict) and set(report) == {"payload", "signature"}, "验收文件结构无效")
    payload = report["payload"]
    check_payload(payload, plugin_sha256, asset_sha256=asset_sha256, host_sha256=host_sha256)
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
        signature = base64.b64decode(report["signature"], validate=True)
        key.verify(signature, canonical(payload))
    except (InvalidSignature, ValueError, TypeError, binascii.Error):
        raise ValueError("Ed25519 验收签名校验失败") from None


def modules(pid, root):
    """Ask Windows for modules of the selected local process; never disclose its output."""
    script = """
$ErrorActionPreference = 'Stop'
$proc = Get-Process -Id ([int]$env:GA_ATTEST_PID)
ConvertTo-Json -InputObject @($proc.Modules | ForEach-Object FileName) -Compress
"""
    system = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([system, "-NoProfile", "-NonInteractive", "-Command",
                             "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n" + script],
                            capture_output=True, check=True, timeout=20,
                            env=dict(os.environ, GA_ATTEST_PID=str(pid)))
    paths = {os.path.normcase(os.path.realpath(path)) for path in json.loads(result.stdout)}
    requested = [root / "GameNative.dll", root / "plugin/driver_s9a5.dll"]
    require(all(os.path.normcase(os.path.realpath(path)) in paths for path in requested),
            "客户端未加载指定副本的宿主及插件")
    return requested


def version_object(value):
    return {"major": int(value.split(".")[0]), "minor": int(value.split(".")[1])}


def inspect_release(client):
    from game_automation_framework.distribution import client as clients, services
    from game_automation_framework.distribution.environment import local, lockfile, require_framework
    from game_automation_framework.distribution.installer import cached, check_driver, digest, location, matches, run_json
    from game_automation_framework.distribution.manifest import read_json

    lock = lockfile()
    require(lock["profile"] == "s9a5" and lock["platform"] == "windows-x64" and not local().get("driver_dir"),
            "需要雾神测试项目和锁定的托管 Driver")
    require_framework(lock["framework"])
    driver = lock["components"]["driver"]
    for asset in driver["assets"]:
        require(matches(cached(asset), asset), "托管发行包缺失或摘要不符")
    asset = next(asset for asset in driver["assets"] if asset["id"] == "s9a5")
    check_driver(driver, location(driver))
    plugin = services.driver_file(lock, "s9a5")
    control = services.driver_file(lock, "tools")
    info_file = read_json(plugin.with_name("adapter.json"))
    require(info_file.get("host") == HOST, "宿主适配要求不符")
    plugin_sha256 = digest(plugin)

    root = clients.registered(client)
    pid = clients.client_pid(client)
    identity = services.process({"pid": pid})
    require(identity and Path(identity["exe"]).resolve() == root / "DNF.exe",
            "隔离客户端进程身份不符")
    host, loaded_plugin = modules(pid, root)
    require(digest(loaded_plugin) == plugin_sha256, "测试进程的插件与托管发行不符")
    host_sha256 = digest(host)
    require(rf"\\.\pipe\game-driver-{pid}" in run_json([control, "sessions"])["endpoints"],
            "未发现该客户端的本机管道")

    def call(method):
        return run_json([control, "--pid", str(pid), method])

    version = driver["version"]
    instance = call("ping")["instanceId"]
    info = call("info")
    declared = info.get("identity", {})
    expect = {"gameId": "dnf", "gameVersion": "S9A5", "driverId": "s9a5", "driverVersion": version,
              "backendId": "named-pipe"}
    require(info.get("driver") == "s9a5" and info.get("build") == info_file.get("client_build")
            and all(declared.get(key) == value for key, value in expect.items()),
            "Driver、客户端构建或实例声明不符")
    require(info.get("api") == version_object(DRIVER_API)
            and "state.read" in info["capabilities"], "Driver API 或读取能力未声明")
    state = call("state")
    require(isinstance(state["snapshot"].get("scene"), str) and bool(state["snapshot"]["scene"]),
            "当前状态不可读")

    all_targets = services.targets()
    expected = [t for t in all_targets if t["target"]["environment_id"] == "s9a5"]
    require(len(expected) == 1, "Framework 目标不可用或不唯一")
    target = expected[0]
    require(target["target"]["client_instance_id"] == instance and target["driver"] == "s9a5"
            and target["build"] == info["build"] and target["agent_api"] == version_object(AGENT_API)
            and target["driver_api"] == version_object(DRIVER_API)
            and target["source_health"]["client"] == "available",
            "Framework 未以指定协议识别同一个实例")
    require(instance == call("ping")["instanceId"] and services.process(identity)
            and modules(pid, root) == [host, loaded_plugin]
            and digest(loaded_plugin) == plugin_sha256 and digest(host) == host_sha256,
            "验收期间客户端、宿主或插件发生变化")

    return {
        "schema_version": "1.0", "game_version": "S9A5", "platform": "windows-x64", "host": HOST,
        "agent_api": AGENT_API, "driver_api": DRIVER_API, "plugin_sha256": plugin_sha256,
        "host_sha256": host_sha256, "asset_sha256": asset["sha256"], "tool_version": TOOL_VERSION,
        "driver_version": version, "framework_version": lock["framework"],
        "verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "checks": dict.fromkeys(CHECKS, True),
    }


def sign(payload, key):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    require(isinstance(key, Ed25519PrivateKey), "需要 Ed25519 PKCS8 PEM 私钥")
    check_payload(payload, payload["plugin_sha256"])
    return {"payload": payload, "signature": base64.b64encode(key.sign(canonical(payload))).decode("ascii")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    signer = commands.add_parser("sign")
    signer.add_argument("--client", default="s9a5")
    signer.add_argument("--key", type=Path, required=True)
    signer.add_argument("--out", type=Path, required=True)
    verifier = commands.add_parser("verify")
    verifier.add_argument("--report", type=Path, required=True)
    verifier.add_argument("--plugin-sha256", required=True)
    verifier.add_argument("--public-key", required=True)
    args = parser.parse_args()
    try:
        if args.command == "sign":
            from cryptography.hazmat.primitives.serialization import load_pem_private_key
            key = load_pem_private_key(args.key.read_bytes(), password=None)
            payload = inspect_release(args.client)
            report = sign(payload, key)
            with args.out.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(report, indent=2) + "\n")
        else:
            report = json.loads(args.report.read_text(encoding="utf-8"))
            verify(report, args.plugin_sha256, args.public_key)
    except ImportError:
        parser.exit(1, "缺少验收依赖，请在运行环境安装 cryptography 并确认 Framework 已安装。\n")
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        # Do not pass through raw paths, target details or subprocess output.
        parser.exit(1, f"雾神只读验收 {args.command} 失败。请核对签名密钥、发行物及隔离测试实例。\n")
    print(json.dumps({"verified": True, "game_version": "S9A5"}))


if __name__ == "__main__":
    main()
