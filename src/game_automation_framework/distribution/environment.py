"""Resolve a portable project lock; keep endpoints and client paths private."""
from pathlib import Path
import json
import re
import tomllib

from .compatibility import FRAMEWORK, PROFILES, assess, protocols
from .installer import home, install, write
from .manifest import CATALOG, DIGEST, SEMVER, clean, fetch, fingerprint, read_json, select

CONFIG = Path("automation.toml")
LOCK = Path("automation.lock")
LOCAL = Path(".automation")
PREVIOUS = LOCAL / "state" / "previous.json"


def settings(path):
    return tomllib.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}


def local():
    result = settings(LOCAL / "local.toml")
    binding = LOCAL / "driver-external.json"
    if binding.exists():
        result["driver_dir"] = read_json(binding)["directory"]
    return result


def external_driver(path, name):
    from .external import bind
    info = bind(Path(path), name, dry_run=True)
    return {"schema_version": "1.0", "origin": "external", "component": "driver",
            "platform": "windows-x64", "version": info["version"],
            "tag": "external:" + fingerprint(info["files"]), "commit": None,
            "provides": info["provides"], "files": info["files"], "adapters": [name], "assets": []}


def verify_binding(data):
    driver = data["components"]["driver"]
    directory = local().get("driver_dir")
    if directory or driver.get("origin") == "external":
        if not directory or external_driver(directory, data["profile"]) != driver:
            raise ValueError("外部 Driver 与锁文件不同，请检查目录或重新绑定")


def profile():
    item = settings(CONFIG).get("project", {})
    for key, (game, version) in PROFILES.items():
        if (item.get("game"), item.get("version")) == (game, version):
            return key
    raise ValueError("先执行 init，或检查 automation.toml 的游戏与版本组合")


def init(args):
    game = args.game.replace("-", "_")
    names = [p for p, pair in PROFILES.items() if pair[0] == game and (
        args.version in (None, pair[1]) or pair[1] is None and re.fullmatch(SEMVER, args.version))]
    if len(names) != 1 or CONFIG.exists() or LOCK.exists():
        raise ValueError("项目已存在或游戏版本无效")
    name = names[0]
    game, version = PROFILES[name]
    packages = ["driver.core", "framework.core", "game.signal_garden" if game == "signal_garden" else "game.dnf"]
    # Signal Garden ships with the Driver. An explicit version pins that component.
    game_version = f'version = "{version}"\n' if version else ""
    driver = args.version if version is None and args.version else "stable"
    config = (f'[project]\ngame = "{game}"\n{game_version}\n[components]\ndriver = "{driver}"\n'
              + ('knowledge = "stable"\n' if args.with_knowledge else "")
              + f'\n[knowledge]\npackages = {json.dumps(packages)}\n')
    if not args.dry_run:
        ignore = Path(".gitignore")
        if ".automation/" not in (ignore.read_text(encoding="utf-8").splitlines() if ignore.exists() else []):
            with ignore.open("a", encoding="utf-8") as stream:
                stream.write("\n.automation/\n")
        if not (LOCAL / "local.toml").exists():
            write(LOCAL / "local.toml", "# 本机覆盖项\n")
        write(CONFIG, config)
    return {"profile": name, "config": config}


def lockfile(path=LOCK):
    data = read_json(path)
    name = profile()
    if data.get("schema_version") != "1.0" or data["profile"] != name or data["platform"] != "windows-x64":
        raise ValueError("项目与锁文件的格式、平台或适配不一致")
    components = data["components"]
    for kind, source in components.items():
        if kind not in ("driver", "knowledge", "content") or clean(source, kind) != source:
            raise ValueError("锁文件中的组件清单无效")
        if kind != "content" and source.get("origin") != "external":
            expected = {"driver": {"tools", name}, "knowledge": {"wheel", "requirements"}}[kind]
            if {a["id"] for a in source["assets"]} != expected:
                raise ValueError("锁文件组件不完整")
    if (data.get("status") not in {"verified", "compatible"}
            or data.get("status") == "verified" and not re.fullmatch(DIGEST, data.get("revision") or "")):
        raise ValueError("锁文件缺少有效的配套修订标识")
    status, reason = assess(components, name)
    if status != "compatible":
        raise ValueError(reason)
    if data["protocols"] != protocols(components, name):
        raise ValueError("锁定的组件契约不兼容")
    return data


def require_framework(version):
    if not re.fullmatch(SEMVER, version) or version != FRAMEWORK:
        target = version if re.fullmatch(SEMVER, version) else "<version>"
        raise ValueError(f"当前 Framework {FRAMEWORK}，先在原环境执行 pip install game-automation-framework=={target} 再 sync")


def recommendation(name, args):
    if args.catalog:
        return read_json(args.catalog), False
    cache = home() / "manifests" / name / f"{FRAMEWORK}.json"
    if args.offline:
        cached = read_json(cache)
        if cached.get("status") != "verified":
            raise ValueError("缓存缺少已验证的推荐组合")
        return cached, True
    index = fetch(f"{CATALOG}/index.json")
    if name not in index["profiles"]:
        raise ValueError(f"{name} 暂无已验证配套，保留当前环境")
    entry = index["profiles"][name]
    key = entry.get("versions", {}).get(FRAMEWORK, entry["latest"])
    if not re.fullmatch(DIGEST, key):
        raise ValueError("推荐组合标识不合法")
    data = fetch(f"{CATALOG}/combinations/{key}.json")
    if fingerprint(data) != key or data["status"] != "verified":
        raise ValueError("推荐组合摘要或验收状态不一致")
    if not args.dry_run:
        write(cache, data)
    return data, True


def resolve(args):
    name = profile()
    old = lockfile() if LOCK.exists() else {}
    conf = settings(CONFIG)
    pins = conf.get("components", {})
    packages = conf.get("knowledge", {}).get("packages", [])
    if (not isinstance(packages, list) or not all(isinstance(p, str) for p in packages)
            or len(set(packages)) != len(packages)):
        raise ValueError("知识包列表无效或存在重复标识")
    if args.locked and not old:
        raise ValueError("缺少 automation.lock")
    if args.locked and (args.change or args.with_knowledge and "knowledge" not in old["components"]
                        and not local().get("knowledge_url")):
        raise ValueError("严格恢复不能改变组件")
    if old and args.locked:
        require_framework(old["framework"])
    sources, directories = {}, list(args.asset_dir)
    for path in args.manifest:
        data = read_json(path)
        kind = data["component"]
        if kind not in {"driver", "knowledge", "content"} or kind in sources:
            raise ValueError("不支持或重复的组件清单")
        sources[kind] = data
        directories.append(path.parent)
    from .external import cache_archives, from_archives
    directory = args.driver_dir or local().get("driver_dir")
    if args.file or args.sha256:
        if "driver" in sources or directory:
            raise ValueError("不能混用目录、ZIP 和 Driver 清单")
        sources["driver"] = from_archives(args.file, args.sha256, name)
        if not args.dry_run:
            cache_archives(sources["driver"], args.file)
    if directory:
        if "driver" in sources:
            raise ValueError("外部目录与 Driver 清单冲突")
        sources["driver"] = external_driver(directory, name)
    components = dict(old.get("components", {}))
    knowledge = (args.with_knowledge or "knowledge" in pins or "knowledge" in components or "knowledge" in sources)
    if local().get("knowledge_url"):
        if "knowledge" in components or sources.keys() & {"content", "knowledge"}:
            raise ValueError("外部 Knowledge 与托管组件冲突，请核对 local.toml 和锁文件")
        if args.change in {"knowledge", "content"}:
            raise ValueError("外部知识服务和内容由使用者维护")
        knowledge = False
    if ("content" in sources or args.change in {"knowledge", "content"}) and not knowledge:
        raise ValueError("先用 sync --with knowledge 启用知识服务")
    desired = {"driver": ["tools", name]}
    if knowledge:
        desired["knowledge"] = ["wheel", "requirements"]
        if packages:
            desired["content"] = packages
    if not sources.keys() <= desired.keys():
        raise ValueError("项目没有选择对应组件")
    if args.change not in (None, "all") and sources.keys() - {args.change} - ({"driver"} if directory else set()):
        raise ValueError("仅可提供目标组件的清单")
    baseline = None
    official = False
    if old and old["framework"] != FRAMEWORK and not args.change:
        baseline, official = recommendation(name, args)
        if baseline["profile"] != name:
            raise ValueError("推荐组合适配不匹配")
        require_framework(baseline["framework"])
    for kind, ids in desired.items():
        refresh = args.change in ("all", kind)
        candidate = sources.get(kind)
        if candidate is None and (kind not in components or refresh):
            if baseline is None:
                baseline, official = recommendation(name, args)
                if baseline["profile"] != name:
                    raise ValueError("推荐组合适配不匹配")
                require_framework(baseline["framework"])
            candidate = baseline["components"][kind]
        if candidate is not None:
            component = (clean(candidate, kind) if candidate.get("origin") == "external"
                         else select(candidate, kind, ids))
            if kind in components and component != components[kind] and not refresh:
                raise ValueError(f"{kind} 与锁定版本冲突，请显式 update")
            components[kind] = component
        if pins.get(kind, "stable") not in ("stable", components[kind]["version"]):
            raise ValueError(f"{kind} 不满足项目版本约束，可用 --manifest 指定历史发行")
        if components[kind].get("origin") != "external" and set(ids) != {a["id"] for a in components[kind]["assets"]}:
            raise ValueError("项目组件与锁文件不同，请显式更新对应组件")
    unchanged = old and old["components"] == components and old["framework"] == FRAMEWORK
    verified = (official and not sources and all(
        select(baseline["components"][k], k, ids) == components[k] for k, ids in desired.items()))
    if not unchanged and not sources and not verified and not args.catalog and not args.allow_compatible:
        raise ValueError("组合未经整体验收，使用 --allow-compatible 显式选择")
    status, reason = assess(components, name, verified=verified)
    if reason:
        raise ValueError(status + " " + reason)
    data = old if unchanged else {
        "schema_version": "1.0", "profile": name, "framework": FRAMEWORK, "platform": "windows-x64",
        "components": components, "protocols": protocols(components, name), "status": status,
        "revision": fingerprint(baseline) if verified else None,
    }
    return data, directories


def summary(data):
    return {"profile": data["profile"], "framework": data["framework"], "status": data["status"],
            "components": {k: v["version"] for k, v in data["components"].items()},
            "protocols": data["protocols"], "revision": data["revision"]}


def sync(args):
    from .services import running, stage_knowledge
    if args.command == "rollback":
        data, directories = lockfile(PREVIOUS), args.asset_dir
        require_framework(data["framework"])
    else:
        data, directories = resolve(args)
    previous = lockfile() if LOCK.exists() else None
    if args.locked and previous != data:
        raise ValueError("严格恢复要求完全一致的锁文件")
    if args.dry_run:
        return summary(data)
    if previous != data and running():
        raise ValueError("切换前请先执行 stop")
    for key, component in data["components"].items():
        if (args.change == key and key == "driver" and local().get("driver_dir")
                and not args.driver_dir):
            raise ValueError("外部组件由使用者维护")
        if component.get("origin") == "external":
            if not args.driver_dir:
                verify_binding(data)
            continue
        install(component, directories, args)
    if "knowledge" in data["components"] and not local().get("knowledge_url"):
        stage_knowledge(data, previous)
    if args.driver_dir:
        from .external import bind
        bind(args.driver_dir, data["profile"], dry_run=False)
    if previous != data:
        recovery = PREVIOUS.read_bytes() if PREVIOUS.exists() else None
        if previous:
            write(PREVIOUS, previous)
        try:
            write(LOCK, data)
        except OSError:
            if recovery is None:
                PREVIOUS.unlink(missing_ok=True)
            else:
                write(PREVIOUS, recovery)
            raise
    return summary(data)
