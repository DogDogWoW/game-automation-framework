
"""Validate explicitly supplied native tools and offline Driver archives."""
from hashlib import file_digest, sha256
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from uuid import uuid4
import zipfile

from .compatibility import FILES, PROFILES
from .environment import LOCAL
from .installer import archive_contract_files, cached, digest, directory_contract_files, matches, run_json, write
from .manifest import DIGEST, DNF_PROFILES, SEMVER, dnf_generation, fingerprint


BINDING = LOCAL / "driver-external.json"
MAX_ARCHIVE = 1024**3
MAX_NATIVE = 256 * 1024**2


def _names(profile):
    if profile not in PROFILES:
        raise ValueError("未知 Driver 适配")
    return FILES["tools"], FILES[profile]


def _check_pe(source):
    header = source.read(64)
    if len(header) != 64 or not header.startswith(b"MZ"):
        raise ValueError("需要 Windows x64 原生组件")
    offset = int.from_bytes(header[60:64], "little")
    if not 64 <= offset <= 1024**2:
        raise ValueError("Windows PE 文件头无效")
    source.seek(offset)
    if source.read(6) != b"PE\0\0\x64\x86":
        raise ValueError("原生组件平台与 Windows x64 不匹配")


def _version(tool):
    info = run_json([tool, "version", "--json"], cwd=tool.parent)
    version, agent, driver = (info.get(key) for key in ("version", "agent_api", "driver_api"))
    if (not isinstance(version, str) or not re.fullmatch(SEMVER, version)
            or not isinstance(agent, list) or "1.2" not in agent or driver != "1.1"
            or any(not isinstance(item, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", item)
                   for item in agent)):
        raise ValueError("Driver 工具须提供有效的软件版本、Agent API 1.2 和 Driver API 1.1")
    provides = {"agent_api": list(dict.fromkeys(agent)), "driver_api": driver}
    if "dnf_contracts" in info:
        provides["dnf_contracts"] = dnf_generation(info["dnf_contracts"])
    return version, provides


def bind(directory: Path, profile: str, *, dry_run: bool) -> dict:
    """Probe a developer-owned Driver from an explicit local directory."""
    tool, adapter = _names(profile)
    directory = directory.resolve(strict=True)
    hashes = {}
    for name in (tool, adapter):
        file = directory / name
        if not file.resolve().is_relative_to(directory) or not file.is_file():
            raise ValueError(f"Driver 目录缺少 {name}")
        with file.open("rb") as source:
            _check_pe(source)
            source.seek(0)
            hashes[name] = file_digest(source, "sha256").hexdigest()
    version, provides = _version(directory / tool)
    if profile in DNF_PROFILES and "dnf_contracts" in provides:
        hashes.update({name: sha256(content).hexdigest()
                       for name, content in directory_contract_files(directory).items()})
    data = {"origin": "external", "profile": profile, "version": version, "provides": provides, "files": hashes}
    if not dry_run:
        write(BINDING, {"directory": str(directory), **data})
    return data


def _archive(path, hash_value, profile, candidate):
    size = path.stat().st_size
    if path.suffix.casefold() != ".zip" or not 0 < size < MAX_ARCHIVE:
        raise ValueError("仅支持小于 1 GiB 的 Driver ZIP")
    tools, adapter = _names(profile)
    with path.open("rb") as source:
        if file_digest(source, "sha256").hexdigest() != hash_value:
            raise ValueError("本地 ZIP 的 SHA-256 与指定值不符")
        source.seek(0)
        with zipfile.ZipFile(source) as package:
            names = package.namelist()
            binaries = [name for name in (tools, adapter) if name in names]
            if len(binaries) != 1 or names.count(binaries[0]) != 1:
                raise ValueError("每个 ZIP 需在根目录提供唯一的工具或目标适配")
            binary = binaries[0]
            if not 0 < package.getinfo(binary).file_size <= MAX_NATIVE:
                raise ValueError("ZIP 中的原生组件大小无效")
            key = "tools" if binary == tools else profile
            if key == "s9a5" and (names.count("adapter.json") != 1
                                  or package.getinfo("adapter.json").file_size > 65536):
                raise ValueError("雾神插件 ZIP 缺少有效的 adapter.json")
            with package.open(binary) as item:
                _check_pe(item)
                if binary == tools:
                    item.seek(0)
                    with candidate.open("xb") as out:
                        shutil.copyfileobj(item, out)
    canonical = f"driver-{key}-windows-x64.zip"
    return {"id": key, "name": canonical, "size": size, "sha256": hash_value,
            "url": f"local:{hash_value}/{canonical}"}


def from_archives(files: list[Path], digests: list[str], profile: str) -> dict:
    """Inspect two explicitly trusted ZIPs and emit path-free local metadata."""
    if len(files) != 2 or len(digests) != 2 or any(not re.fullmatch(DIGEST, value) for value in digests):
        raise ValueError("请为两个 Driver ZIP 分别提供小写 SHA-256")
    tool, _ = _names(profile)
    with TemporaryDirectory(prefix="driver-archive-") as temporary:
        candidate = Path(temporary) / tool
        try:
            assets = [_archive(path, hash_value, profile, candidate)
                      for path, hash_value in zip(files, digests, strict=True)]
            if {item["id"] for item in assets} != {"tools", profile}:
                raise ValueError("需要工具 ZIP 和当前游戏适配 ZIP")
            version, provides = _version(candidate)
            if "dnf_contracts" in provides:
                tools_zip = files[0] if assets[0]["id"] == "tools" else files[1]
                with zipfile.ZipFile(tools_zip) as package:
                    archive_contract_files(package)
        except (zipfile.BadZipFile, RuntimeError, FileExistsError) as error:
            raise ValueError("Driver ZIP 无法读取或重复提供工具包") from error
    assets.sort(key=lambda item: item["id"])
    return {"schema_version": "1.0", "origin": "local", "component": "driver",
            "platform": "windows-x64", "version": version,
            "tag": f"local:{fingerprint(assets)}", "commit": None,
            "provides": provides, "adapters": [profile], "assets": assets}


def cache_archives(manifest: dict, files: list[Path]) -> None:
    """Seed the normal download cache after checking the original ZIPs again."""
    by_digest = {digest(path): path for path in files}
    for asset in manifest["assets"]:
        source = by_digest.get(asset["sha256"])
        if source is None or source.stat().st_size != asset["size"]:
            raise ValueError("本地 ZIP 在验证后发生变化")
        target = cached(asset)
        if matches(target, asset):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        pending = target.with_name(uuid4().hex)
        try:
            shutil.copyfile(source, pending)
            if not matches(pending, asset):
                raise ValueError("本地 ZIP 在缓存时发生变化")
            pending.replace(target)
        finally:
            pending.unlink(missing_ok=True)
