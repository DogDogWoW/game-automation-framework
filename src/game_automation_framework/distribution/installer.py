"""Content-addressed downloads and side-by-side installations."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from uuid import uuid4
import zipfile

from .compatibility import FILES
from .manifest import digest, fingerprint, read_json


def home():
    default = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "game-automation"
    return Path(os.environ.get("GAME_AUTOMATION_HOME", default)).resolve()


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}")
    try:
        if isinstance(data, bytes):
            tmp.write_bytes(data)
        else:
            tmp.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8", newline="\n")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def cached(asset):
    return home() / "cache" / asset["sha256"] / asset["name"]


def matches(path, asset):
    return path.is_file() and path.stat().st_size == asset["size"] and digest(path) == asset["sha256"]


def obtain(asset, directories, offline):
    target = cached(asset)
    if matches(target, asset):
        return target
    local = next((p / asset["name"] for p in directories if (p / asset["name"]).is_file()), None)
    if (offline or asset["url"].startswith("local:")) and not local:
        raise ValueError(f"离线缓存缺少 {asset['name']}")
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.with_name(uuid4().hex)
    try:
        with (local.open("rb") if local else urlopen(asset["url"], timeout=90)) as source, pending.open("xb") as out:
            total = 0
            while chunk := source.read(1024 * 1024):
                total += len(chunk)
                if total > asset["size"]:
                    raise ValueError("下载超出清单长度")
                out.write(chunk)
        if not matches(pending, asset):
            raise ValueError(f"文件摘要或长度校验失败 {asset['name']}")
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    return target


def location(component):
    return home() / "components" / component["component"] / component["version"] / fingerprint(component)


def executable(component, name):
    return location(component) / name / FILES[name]


def knowledge_cli(component):
    return location(component) / "venv" / "Scripts" / "automation-knowledge.exe"


def native_files(assets):
    for asset in assets:
        key = asset["id"]
        with zipfile.ZipFile(cached(asset)) as package:
            names = [FILES[key]] + (["adapter.json"] if key == "s9a5" else [])
            for name in names:
                if package.namelist().count(name) != 1 or package.getinfo(name).file_size > 256 * 1024**2:
                    raise ValueError(f"组件缺少唯一的 {name}")
                yield Path(key) / name, package.read(name)


def check_driver(component, folder):
    if not all(matches(cached(a), a) for a in component["assets"]):
        raise ValueError("Driver 发行缓存摘要不一致")
    for name, data in native_files(component["assets"]):
        if (folder / name).read_bytes() != data:
            raise ValueError(f"已安装文件与发行包不一致 {name}")
    report = run_json([folder / "tools" / FILES["tools"], "version", "--json"])
    if (report.get("version") != component["version"] or report.get("driver_api") != "1.1"
            or "1.2" not in report.get("agent_api", [])):
        raise ValueError("工具版本或 Agent API 与清单不符")


def run_json(args, **kwargs):
    result = subprocess.run(args, capture_output=True, timeout=30, check=True, **kwargs)
    value = json.loads(result.stdout)
    return value.get("result", value)


def install_engine(component, paths, wheelhouse, offline):
    root = location(component)
    python = root / "venv" / "Scripts" / "python.exe"
    marker = root / "ready.json"
    if not marker.exists():
        if root.exists():
            raise ValueError("知识环境不完整，需检查后移出该版本目录再同步")
        if not all(re.fullmatch(r"[\w.-]+==[\w.+-]+", line.strip()) for line in
                   paths["requirements"].read_text(encoding="utf-8").splitlines()
                   if line.strip() and not line.startswith("#")):
            raise ValueError("仅接受固定版本的知识服务依赖")
        root.mkdir(parents=True)
        try:
            # Windows venv console launchers contain absolute paths. Publish a ready marker last.
            subprocess.run([sys.executable, "-I", "-m", "venv", root / "venv"], check=True, capture_output=True)
            pip = [python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check"]
            args = ["--no-index"] if offline else ["--index-url", "https://pypi.org/simple"]
            if wheelhouse:
                args.extend(["--find-links", wheelhouse.resolve()])
            subprocess.run([*pip, "install", "--only-binary=:all:", *args, "-r", paths["requirements"],
                            paths["wheel"]], check=True, capture_output=True)
            subprocess.run([*pip, "check"], check=True, capture_output=True)
            check_engine(component, preparing=True)
            write(marker, {"sha256": digest(knowledge_cli(component))})
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise
    check_engine(component)


def check_engine(component, *, preparing=False):
    marker = location(component) / "ready.json"
    if not preparing and read_json(marker)["sha256"] != digest(knowledge_cli(component)):
        raise ValueError("知识服务入口已变化")
    info = run_json([knowledge_cli(component), "version"], env={
        k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME"}})
    if any(info.get(k) != v for k, v in {**component["provides"], "version": component["version"]}.items()):
        raise ValueError("知识服务与清单不一致")


def install(component, directories, args):
    from game_automation_framework.bootstrap import owner_lock
    kind = component["component"]
    root = location(component)
    with owner_lock(home() / "staging" / (fingerprint(component) + ".lock")):
        paths = {a["id"]: obtain(a, directories, args.offline) for a in component["assets"]}
        if kind == "knowledge":
            install_engine(component, paths, args.wheelhouse, args.offline)
        elif kind == "driver":
            if not root.exists():
                with TemporaryDirectory(dir=home() / "staging") as tmp:
                    candidate = Path(tmp) / "driver"
                    for name, data in native_files(component["assets"]):
                        write(candidate / name, data)
                    check_driver(component, candidate)
                    root.parent.mkdir(parents=True, exist_ok=True)
                    candidate.rename(root)
            check_driver(component, root)
        elif kind == "content":
            for asset in component["assets"]:
                target = home() / "packages" / asset["id"] / asset["version"] / asset["sha256"] / asset["name"]
                if not matches(target, asset):
                    write(target, cached(asset).read_bytes())
