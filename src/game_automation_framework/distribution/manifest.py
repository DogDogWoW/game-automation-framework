"""Release metadata accepted by the local manager and catalog runner."""
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
from urllib.request import urlopen

REPOS = {"driver": "game-client-driver", "framework": "game-automation-framework",
         "knowledge": "automation-knowledge-system", "content": "automation-knowledge-system"}
OWNER = "DogDogWoW"
CATALOG = f"https://raw.githubusercontent.com/{OWNER}/{REPOS['framework']}/catalog"
SEMVER = r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
DIGEST = r"[0-9a-f]{64}"
BATCH = r"knowledge-\d{4}\.\d{2}\.\d{2}\.\d+"


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def fingerprint(obj):
    return sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def release_url(component, tag):
    return f"https://github.com/{OWNER}/{REPOS[component]}/releases/download/{tag}/"


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def fetch(url):
    with urlopen(url, timeout=30) as response:
        return json.loads(response.read(4 * 1024 * 1024))


def clean(source, component):
    """Allowlist public fields before persisting a lock. Never copy local provenance."""
    if not isinstance(source, dict) or component not in REPOS or source["schema_version"] != "1.0" or source["component"] != component:
        raise ValueError("发行清单标识或格式不匹配")
    tag, version = source["tag"], source["version"]
    origin_type = source.get("origin")
    if origin_type is not None and (component != "driver" or origin_type not in {"local", "external"}):
        raise ValueError("无效的本地来源")
    is_content = component == "content"
    if is_content:
        if not re.fullmatch(BATCH, tag) or version not in (tag, tag.removeprefix("knowledge-")):
            raise ValueError("内容标签无效")
    elif origin_type:
        identity = source["files"] if origin_type == "external" else source["assets"]
        if (tag != origin_type + ":" + fingerprint(identity) or source["commit"] is not None
                or not re.fullmatch(SEMVER, version) or source["platform"] != "windows-x64"):
            raise ValueError("本地来源标识不匹配")
    elif not re.fullmatch(SEMVER, version) or tag != "v" + version or source["platform"] != "windows-x64":
        raise ValueError("平台、软件版本或标签无效")
    if not origin_type and not re.fullmatch(r"[0-9a-f]{40}", source["commit"]):
        raise ValueError("缺少完整来源提交")
    result = {k: source[k] for k in ("schema_version", "component", "tag", "version", "commit")}
    result["platform"] = "windows-x64"
    if origin_type:
        result["origin"] = origin_type
        if origin_type == "external":
            files = source["files"]
            if source["assets"] or len(files) != 2 or not all(
                re.fullmatch(r"[a-z0-9_-]+\.(exe|dll)", k) and re.fullmatch(DIGEST, v) for k, v in files.items()
            ):
                raise ValueError("外部程序摘要不完整")
            result["files"] = files
    provided = source["provides"]
    keys = {"driver": ("agent_api", "driver_api"), "knowledge": ("knowledge_api", "knowledge_schema"),
            "framework": ("framework_api",), "content": ("knowledge_schema",)}[component]
    result["provides"] = {key: provided[key] for key in keys}
    if component == "driver":
        result["adapters"] = source["adapters"]
        if not isinstance(provided["agent_api"], list) or not isinstance(source["adapters"], list):
            raise ValueError("适配器和协议应为列表")
    for field in [*result["provides"].values(), result.get("adapters", [])]:
        if not all(re.fullmatch(r"[\w.-]{1,48}", v, re.ASCII) for v in (field if isinstance(field, list) else [field])):
            raise ValueError("非法协议或适配标识")
    assets = {}
    names = set()
    for asset in source["assets"]:
        item = {k: asset[k] for k in ("id", "name", "size", "sha256", "url")}
        key, name = item["id"], item["name"]
        if (name.casefold() in names or name.endswith(".") or Path(name).is_reserved()
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}", name)
                or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,80}", key) or key in assets
                or type(item["size"]) is not int or not 0 < item["size"] < 1024**3
                or not re.fullmatch(DIGEST, item["sha256"])):
            raise ValueError("发行文件名、标识、长度或摘要无效")
        names.add(name.casefold())
        origin = tag
        if is_content:
            origin = item["url"].split("/")[-2]
            if not re.fullmatch(BATCH, origin) or not re.fullmatch(SEMVER, asset["version"]):
                raise ValueError("知识内容版本或来源无效")
            if asset["tag"] != origin or not re.fullmatch(DIGEST, asset["digest"]):
                raise ValueError("知识内容摘要或标签不匹配")
            item.update(version=asset["version"], digest=asset["digest"], tag=origin)
        expected_url = ("local:" + item["sha256"] + "/" + name if origin_type == "local"
                        else release_url(component, origin) + name)
        if item["url"] != expected_url:
            raise ValueError("发行地址与公开仓库或文件不一致")
        assets[key] = item
    result["assets"] = list(assets.values())
    return result


def select(source, component, ids):
    data = clean(source, component)
    assets = {i["id"]: i for i in data["assets"]}
    data["assets"] = [assets[i] for i in sorted(ids)]
    return data
