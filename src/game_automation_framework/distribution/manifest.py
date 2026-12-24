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
DNF_CONTRACTS = "1.0"
DNF_PROFILES = {"mock", "s9a5"}
# First content releases documenting the module contracts instead of legacy calls.
MIN_CONTENT = {"driver.core": (1, 4, 0), "framework.core": (0, 2, 0),
               "game.dnf": (1, 2, 3), "game.signal_garden": (1, 0, 2)}
CONTRACT_INDEX = "contracts-manifest.json"
MOCK_CONTRACT = "mock-contracts/fixture.json"
FRAMEWORK_REQUIRES = {"agent_api": "1.2", "knowledge_api": "v1", "knowledge_schema": "1.0"}


def outdated_content(assets):
    for asset in assets:
        minimum = MIN_CONTENT.get(asset["id"])
        if minimum and tuple(map(int, asset["version"].split("."))) < minimum:
            return asset["id"]
    return None


def dnf_generation(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})", value):
        raise ValueError("DNF 契约代次应为主次版本字符串")
    return value


def contract_paths(files):
    if (not isinstance(files, dict) or MOCK_CONTRACT not in files or len(files) < 2
            or not all((name == MOCK_CONTRACT or re.fullmatch(r"contracts/[a-z][a-z0-9_]*\.json", name)
                        and not Path(name).is_reserved())
                       and isinstance(value, str) and re.fullmatch(DIGEST, value)
                       for name, value in files.items())):
        raise ValueError("Driver 契约文件清单缺失或无效")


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
            native = {k: v for k, v in files.items() if re.fullmatch(r"[a-z0-9_-]+\.(exe|dll)", k)}
            resources = {k: v for k, v in files.items() if k not in native}
            if (source["assets"] or len(native) != 2
                    or not all(isinstance(v, str) and re.fullmatch(DIGEST, v) for v in native.values())):
                raise ValueError("外部程序摘要不完整")
            if resources:
                if "dnf_contracts" not in source["provides"] or CONTRACT_INDEX not in resources:
                    raise ValueError("外部 Driver 契约文件清单缺失")
                index = resources.pop(CONTRACT_INDEX)
                if not isinstance(index, str) or not re.fullmatch(DIGEST, index):
                    raise ValueError("外部 Driver 契约文件清单摘要无效")
                contract_paths(resources)
            elif "dnf_contracts" in source["provides"] and DNF_PROFILES.intersection(source["adapters"]):
                raise ValueError("外部 Driver 缺少当前适配需要的契约文件摘要")
            result["files"] = files
    provided = source["provides"]
    keys = {"driver": ("agent_api", "driver_api"), "knowledge": ("knowledge_api", "knowledge_schema"),
            "framework": ("framework_api",), "content": ("knowledge_schema",)}[component]
    result["provides"] = {key: provided[key] for key in keys}
    if component == "driver":
        if "dnf_contracts" in provided:
            result["provides"]["dnf_contracts"] = dnf_generation(provided["dnf_contracts"])
        result["adapters"] = source["adapters"]
        if not isinstance(provided["agent_api"], list) or not isinstance(source["adapters"], list):
            raise ValueError("适配器和协议应为列表")
    if component == "framework" and "requires" in source:
        required = source["requires"]
        if not isinstance(required, dict) or {k: v for k, v in required.items() if k != "dnf_contracts"} != FRAMEWORK_REQUIRES:
            raise ValueError("Framework 发行清单的依赖契约无效")
        result["requires"] = dict(required)
        if "dnf_contracts" in required:
            dnf_generation(required["dnf_contracts"])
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
