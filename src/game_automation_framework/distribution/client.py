"""Explicit, reversible installation into a registered Windows test copy."""
import json
from pathlib import Path
import re
import struct
import subprocess

from ..game_packages.dnf.client_versions.s9a5 import CLIENT_BUILD
from .environment import LOCAL, lockfile, profile
from .installer import digest, write
from .manifest import read_json
from .services import driver_file

REGISTRY = LOCAL / "clients.json"
PLUGIN = r"plugin\driver_s9a5.dll"


def inspect(root):
    for relative in ("DNF.exe", "GameNative.dll", "client.ini", "plugin", PLUGIN):
        path = root / relative
        if path.resolve() != path or (path.exists() and path.stat().st_nlink > 1 and path.is_file()):
            raise ValueError("请使用独立的测试副本")
    for path in (root / "DNF.exe", root / "GameNative.dll"):
        with path.open("rb") as binary:
            if binary.read(2) != b"MZ":
                raise ValueError("无效的 Windows 程序")
            binary.seek(60)
            binary.seek(struct.unpack("<I", binary.read(4))[0])
            if binary.read(6) != b"PE\0\0\x64\x86":
                raise ValueError("需要 x64 客户端和宿主")
    host = (root / "GameNative.dll").read_bytes()
    if b"SPV1" not in host or b"ClientPatchPluginHostVersion" not in host:
        raise ValueError("缺少配套 GameNative 宿主")
    script = """
$ErrorActionPreference = 'Stop'
$file = Get-Item -LiteralPath $env:GA_CHECK_EXE
$ids = @(Get-CimInstance Win32_Process -Filter "Name='DNF.exe'" | ForEach-Object {
  if (-not $_.ExecutablePath) {throw 'Cannot identify client process'}
  if ($_.ExecutablePath -eq $file.FullName) { $_.ProcessId }
})
@{version=$file.VersionInfo.FileVersion; ids=$ids} | ConvertTo-Json -Compress
"""
    import os
    system = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([system, "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True,
                            env={**os.environ, "GA_CHECK_EXE": str(root / "DNF.exe")}, check=True, timeout=20)
    report = json.loads(result.stdout)
    if report["version"] + "-x64" != CLIENT_BUILD:
        raise ValueError("客户端构建与适配声明不匹配")
    return report["ids"]


def registered(name):
    return Path(read_json(REGISTRY)[name])


def client_pid(name):
    root = registered(name)
    ids = inspect(root)
    if len(ids) != 1:
        raise ValueError("请在指定测试副本中启动一个客户端")
    return ids[0]


def configure(raw):
    """Edit only the plugin section, preserving other bytes (including legacy code pages)."""
    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "latin1"
    text = raw.decode(encoding)
    newline = "\r\n" if "\r\n" in text else "\n"
    headers = list(re.finditer(r"(?im)^[ \t]*\[Plugins\][ \t]*\r?$", text))
    if len(headers) > 1 or "driver_s9a5.dll" in text.lower():
        raise ValueError("存在重复插件配置，请先核对")
    if not headers:
        text += newline + "[Plugins]" + newline
    match = re.search(r"(?im)^[ \t]*\[Plugins\][ \t]*\r?\n?", text)
    tail = text[match.end():]
    section = re.split(r"(?m)^\s*\[", tail, maxsplit=1)[0]
    occupied = {int(v) for v in re.findall(r"(?im)^\s*Plugin(\d+)\s*=", section)}
    number = next((n for n in range(64) if n not in occupied), None)
    if number is None:
        raise ValueError("没有空闲插件编号")
    prefix = text[:match.end()]
    return (prefix + ("" if prefix.endswith("\n") else newline) +
            f"Plugin{number}={PLUGIN}" + newline + tail).encode(encoding)


def client(args):
    name, op = args.name, args.operation
    entries = read_json(REGISTRY) if REGISTRY.exists() else {}
    if op == "list":
        return {"clients": sorted(entries)}
    if profile() != "s9a5" or not re.fullmatch(r"[a-zA-Z][\w-]{0,47}", name or ""):
        raise ValueError("请在雾神项目指定测试副本名称")
    if op == "add":
        root = args.path.resolve(strict=True)
        if name in entries or str(root).casefold() in {v.casefold() for v in entries.values()}:
            raise ValueError("副本已登记")
        inspect(root)
        entries[name] = str(root)
        if not args.dry_run:
            write(REGISTRY, entries)
        return {"registered": name, "purpose": "test-copy"}
    root = registered(name)
    running = inspect(root)
    folder = LOCAL / "backups" / name
    receipt = folder / "managed.json"
    plugin, ini = root / PLUGIN, root / "client.ini"
    backup = folder / "original.ini"
    if op == "inspect":
        return {"client": name, "running": len(running), "managed": receipt.exists()}
    if running:
        raise ValueError("请先关闭指定测试副本")
    old = ini.read_bytes() if ini.exists() else None
    prior = plugin.read_bytes() if plugin.exists() else None
    if receipt.exists():
        record = read_json(receipt)
        if (record["root"] != str(root) or digest(ini) != record["ini"] or digest(plugin) != record["plugin"]
                or digest(backup) != record["backup"]):
            raise ValueError("外部修改冲突，保留当前文件")
    elif op == "restore" or prior is not None:
        raise ValueError("没有管理记录，不能覆盖或移除已有插件")
    if op == "restore":
        expected_ini, payload = backup.read_bytes() if record["had_ini"] else None, None
    else:
        from .environment import verify_binding
        verify_binding(lockfile())
        source = driver_file(lockfile(), "s9a5")
        adapter = read_json(source.with_name("adapter.json"))
        if (adapter.get("client_build") != CLIENT_BUILD or adapter.get("host") != "GameNative (SPV1)"
                or adapter.get("id") != "s9a5" or adapter.get("platform") != "windows-x64"):
            raise ValueError("插件适配声明不匹配")
        from .installer import check_driver, location
        from .environment import local
        if not local().get("driver_dir"):
            driver = lockfile()["components"]["driver"]
            check_driver(driver, location(driver))
        payload = source.read_bytes()
        expected_ini = old if receipt.exists() else configure(old or b"")
    if not args.dry_run:
        if not receipt.exists():
            write(backup, old or b"")
            record = {"root": str(root), "had_ini": old is not None, "backup": digest(backup)}
        if prior is not None:
            write(folder / "previous.dll", prior)
        try:
            replace(plugin, payload)
            replace(ini, expected_ini)
            if op == "restore":
                receipt.unlink()
            else:
                write(receipt, {**record, "plugin": digest(plugin), "ini": digest(ini)})
        except BaseException:
            replace(plugin, prior)
            replace(ini, old)
            raise
    return {"client": name, "operation": op}


def replace(path, content):
    if content is None:
        path.unlink(missing_ok=True)
    else:
        write(path, content)
