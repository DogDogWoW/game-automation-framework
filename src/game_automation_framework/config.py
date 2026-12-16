"""Versioned machine profiles. Scenario inputs are owned by the registry."""

from hashlib import sha256
import tomllib
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from .contracts import ApiFault, load_json, object_schema, validate
from .ports import PlannerPolicy

DEFAULT_ROOT = Path(os.environ.get("GAME_AUTOMATION_ROOT", Path.cwd() / ".local")).resolve()
HOST_SKILL_DIGEST_HEADER = "X-Game-Automation-Selected-Skill-SHA256"
SHA256_PATTERN = r"[0-9a-f]{64}"
_TEXT = {"type": "string", "minLength": 1}
_MILLISECONDS = {"type": "integer", "minimum": 1}
_TARGET = object_schema({
    "environment_id": _TEXT,
    "pipe": {"type": "string", "pattern": r"^\\\\\.\\pipe\\[^\\/]+$"},
    "endpoint": _TEXT,
    "backend_options": {"type": "object"},
    "expected_driver": _TEXT,
    "expected_build": _TEXT,
    "game_id": _TEXT,
    "game_version": _TEXT,
    "driver_version": _TEXT,
    "backend_version": _TEXT,
    "knowledge_package_version": _TEXT,
    "expected_instance_id": _TEXT,
    "xui_source": _TEXT,
    "xui_text_resources": _TEXT,
    "xui_language": _TEXT,
    "xui_resource_version": _TEXT,
}, "environment_id", "expected_driver")
# Context, knowledge allowance, output cap and logical deadline (ms).
FLASH_TIERS = {
    "none": (16384, 4096, 512, 8000), "low": (65536, 24576, 2048, 20000),
    "high": (131072, 65536, 8192, 60000), "max": (262144, 131072, 16384, 120000),
}
_MODEL = object_schema({
    "adapter": {"enum": ["llamacpp_chat", "deepseek_responses"]},
    "base_url": {"type": "string", "pattern": r"^https?://"},
    "model": _TEXT,
    "credential_env": _TEXT,
    "api_kind": {"enum": ["chat_completions", "responses"]},
    "output_mode": {"enum": ["json_schema", "json_object"]},
    "stream": {"type": "boolean"},
    "max_output_tokens": _MILLISECONDS,
    "total_deadline_ms": _MILLISECONDS,
    "max_response_bytes": _MILLISECONDS,
    "max_requests_per_run": _MILLISECONDS,
    "max_retries": {"type": "integer", "minimum": 0},
    "context_tokens": _MILLISECONDS,
    "max_cost_microusd": _MILLISECONDS,
    "attempt_cost_upper_bound_microusd": _MILLISECONDS,
    "reasoning_mode": {"const": "off"},
    "reasoning_effort": {"enum": list(FLASH_TIERS)},
    "escalation_effort": {"enum": ["off", "high", "max"]},
    "knowledge_tokens": _MILLISECONDS,
    "temperature": {"type": "number", "minimum": 0, "maximum": 2},
}, "adapter", "base_url", "model")
_SOURCE = object_schema({
    "source_ref": _TEXT,
    "source": {"enum": ["server", "client", "agent"]},
    "path": _TEXT,
    "environment_id": _TEXT,
    "client_instance_id": _TEXT,
    "rotated_paths": {"type": "array", "items": _TEXT},
    "encoding": {"const": "utf-8"},
}, "source_ref", "source", "path", "environment_id")
_IDENTITY = {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.+@-]{0,255}$"}
_DIGEST = {"type": "string", "pattern": "^" + SHA256_PATTERN + "$", "maxLength": 64}
_UTC = {"type": "string", "format": "date-time", "pattern": "[Zz]$"}
_SCOPE = {"environment_id": _IDENTITY, "client_instance_id": _IDENTITY}
_DEPLOYMENT_FIELDS = {
    "driver": _IDENTITY, "client_build": _IDENTITY, "driver_revision": _IDENTITY,
    "client_sha256": _DIGEST, "dll_sha256": _DIGEST,
    "server_pid": {"type": "integer", "minimum": 1, "maximum": 4294967295},
    "server_build": _IDENTITY, "server_sha256": _DIGEST,
}
_STARTUP_EVIDENCE = object_schema({
    **_SCOPE, **_DEPLOYMENT_FIELDS, "observed_at_utc": _UTC, "valid_until_utc": _UTC,
}, *_SCOPE, "driver", "client_build", "observed_at_utc")
_DEPLOYMENT_RECORD = {"oneOf": [
    object_schema({
        **_SCOPE, **_DEPLOYMENT_FIELDS, "source": {"const": "configured_declaration"},
    }, *_SCOPE, "source"),
    object_schema({
        **_SCOPE, "source": {"const": "verified_startup"}, "startup_evidence_file": _TEXT,
    }, *_SCOPE, "source", "startup_evidence_file"),
]}
_CONFIG = object_schema({
    "config_version": {"const": "1.0"},
    "machine": object_schema({"data_root": _TEXT, "endpoint_file": _TEXT}),
    "runtime": object_schema({
        "port": {"type": "integer", "minimum": 0, "maximum": 65535},
        "cleanup_grace_ms": _MILLISECONDS, "max_timeout_ms": _MILLISECONDS,
        "rpc_timeout_ms": _MILLISECONDS,
        "backend": _TEXT,
        "xui_enabled": {"type": "boolean"},
    }),
    "targets": {"type": "array", "items": _TARGET},
    "log_sources": {"type": "array", "items": _SOURCE},
    "deployment_records": {"type": "array", "items": _DEPLOYMENT_RECORD},
    "model_profiles": {"type": "object", "additionalProperties": _MODEL},
    "knowledge": object_schema({
        "base_url": {"type": "string", "pattern": r"^https?://"},
        "mode": {"enum": ["automatic", "explicit"]},
        "projection_overrides": {"type": "object", "additionalProperties": {
            "enum": ["summary", "operational", "detailed", "source"]}},
        "token_env": _TEXT,
        "project_id": _TEXT,
        "inquiry_root": _TEXT,
        "token_budget": _MILLISECONDS,
        "timeout_ms": _MILLISECONDS,
    }, "base_url", "token_env", "project_id"),
}, "config_version")


@dataclass(frozen=True)
class Settings:
    data_root: Path
    endpoint_file: Path
    port: int
    cleanup_grace_ms: int
    max_timeout_ms: int
    rpc_timeout_ms: int
    targets: list[dict]
    log_sources: list[dict]
    model_profiles: dict[str, dict]
    planner_policies: dict[str, PlannerPolicy]
    config_sha256: str
    deployment_records: dict[tuple[str, str], dict] = field(default_factory=dict)
    backend: str = "named-pipe"
    xui_enabled: bool = True
    knowledge: dict | None = None


def _deployment_records(items, targets):
    records = {}
    environments = {target["environment_id"] for target in targets}
    for item in items:
        scope = item["environment_id"], item["client_instance_id"]
        if scope in records or scope[0] not in environments:
            raise ApiFault("INVALID_ARGUMENT", "部署记录重复或环境未配置")
        if item["source"] == "configured_declaration":
            records[scope] = item
            continue
        path = Path(item["startup_evidence_file"])
        try:
            if not path.is_absolute():
                raise ValueError
            raw = path.read_bytes()
            evidence = load_json(raw)
        except (OSError, ValueError, RecursionError):
            raise ApiFault("INVALID_ARGUMENT", "无法读取部署启动证据") from None
        validate(_STARTUP_EVIDENCE, evidence)
        if tuple(evidence[key] for key in _SCOPE) != scope:
            raise ApiFault("INVALID_ARGUMENT", "部署启动证据与配置目标不符")
        expires = evidence.get("valid_until_utc")
        observed = evidence["observed_at_utc"]
        if expires and datetime.fromisoformat(expires.upper()) <= datetime.fromisoformat(observed.upper()):
            raise ApiFault("INVALID_ARGUMENT", "部署启动证据的截止时间早于观测时间")
        records[scope] = {**evidence, "source": item["source"], "evidence_sha256": sha256(raw).hexdigest()}
    return records


def _planner_policy(name: str, profile: dict) -> PlannerPolicy:
    api, streaming = {
        "llamacpp_chat": ("chat_completions", False),
        "deepseek_responses": ("responses", True),
    }[profile["adapter"]]
    try:
        endpoint = urlsplit(profile["base_url"])
        valid_port = endpoint.port is None or endpoint.port > 0
    except ValueError:
        raise ApiFault("INVALID_ARGUMENT", "模型端点无效", {"profile": name}) from None
    if (not endpoint.hostname or not valid_port or endpoint.username is not None or endpoint.password is not None
            or endpoint.query or endpoint.fragment or profile.get("api_kind", api) != api
            or profile.get("stream", streaming) != streaming or (streaming and "temperature" in profile)):
        raise ApiFault("INVALID_ARGUMENT", "模型端点或协议设置与适配器不符", {"profile": name})
    flash = streaming and profile.get("model") == "deepseek-flash"
    if "escalation_effort" in profile and not flash:
        raise ApiFault("INVALID_ARGUMENT", "复核档仅支持 DeepSeek Flash", {"profile": name})
    if not streaming and "reasoning_effort" in profile:
        raise ApiFault("INVALID_ARGUMENT", "推理档仅支持 Responses", {"profile": name})
    if streaming:
        implicit = flash and "reasoning_mode" not in profile and "reasoning_effort" not in profile
        effort = profile.setdefault("reasoning_effort", "low" if implicit else "none")
        if flash:
            profile.setdefault("output_mode", "json_object")
            profile.setdefault("max_response_bytes", 8 * 1024 * 1024)
            if implicit:
                profile.setdefault("escalation_effort", "max")
            if profile.get("escalation_effort", "off") != "off" and effort != "low":
                raise ApiFault("INVALID_ARGUMENT", "仅 low 规划可指定复核档", {"profile": name})
        if "reasoning_mode" in profile and effort != "none":
            raise ApiFault("INVALID_ARGUMENT", "推理档与关闭思考冲突", {"profile": name})
        for key, default in zip(("context_tokens", "knowledge_tokens", "max_output_tokens", "total_deadline_ms"),
                                FLASH_TIERS[effort]):
            profile.setdefault(key, default)
        if (profile["max_output_tokens"] > 393216 or profile["total_deadline_ms"] > 360000
                or profile["context_tokens"] > 1048576):
            raise ApiFault("INVALID_ARGUMENT", "模型输出或超时超过契约上限", {"profile": name})
    policy = PlannerPolicy(flash=flash, **{field: profile[field] for field in (
        "max_requests_per_run", "max_retries", "total_deadline_ms", "context_tokens", "max_output_tokens",
        "max_cost_microusd", "attempt_cost_upper_bound_microusd", "reasoning_effort", "knowledge_tokens",
        "escalation_effort",
    ) if field in profile})
    cost_fields = (policy.max_cost_microusd, policy.attempt_cost_upper_bound_microusd)
    if (cost_fields.count(None) == 1
            or (policy.context_tokens is not None and policy.context_tokens <= policy.max_output_tokens + 256)):
        raise ApiFault("INVALID_ARGUMENT", "模型配置缺少费用配对字段或上下文无法容纳预留输出", {"profile": name})
    return policy


def read_settings(path: Path) -> Settings:
    raw_config = path.read_bytes()
    settings = tomllib.loads(raw_config.decode("utf-8"))
    validate(_CONFIG, settings)
    machine = settings.get("machine", {})
    runtime = settings.get("runtime", {})
    data_root = Path(machine.get("data_root", DEFAULT_ROOT / "resident"))
    endpoint_file = Path(machine.get("endpoint_file", data_root / "endpoint.json"))
    sources = settings.get("log_sources", [])
    if any(not Path(file).is_absolute() for item in sources
           for file in [item["path"], *item.get("rotated_paths", [])]) or not (
        data_root.is_absolute() and endpoint_file.is_absolute()
    ):
        raise ApiFault("INVALID_ARGUMENT", "机器资料、端点和日志需要绝对路径")
    targets = settings.get("targets", [])
    backend = runtime.get("backend", "named-pipe")
    if any(not Path(target[key]).is_absolute() for target in targets
           for key in ("xui_source", "xui_text_resources") if key in target):
        raise ApiFault("INVALID_ARGUMENT", "XUI 布局和文字资源需要绝对路径")
    if backend == "named-pipe" and any("pipe" not in target for target in targets):
        raise ApiFault("INVALID_ARGUMENT", "命名管道后端需要为每个目标配置 pipe")
    if backend != "named-pipe" and any("endpoint" not in target for target in targets):
        raise ApiFault("INVALID_ARGUMENT", "后端需要为每个目标配置 endpoint")
    identities = {t["pipe"].lower() if backend == "named-pipe" else t["endpoint"] for t in targets}
    if len(identities) != len(targets):
        raise ApiFault("INVALID_ARGUMENT", "目标管道配置重复")
    deployments = _deployment_records(settings.get("deployment_records", []), targets)
    profiles = settings.get("model_profiles", {})
    if "none" in profiles or "rules" in profiles:
        raise ApiFault("INVALID_ARGUMENT", "none 和 rules 为内置策略")
    policies = {name: _planner_policy(name, value) for name, value in profiles.items()}
    if len({source["source_ref"] for source in sources}) != len(sources):
        raise ApiFault("INVALID_ARGUMENT", "日志来源标识重复")
    return Settings(
        data_root.resolve(), endpoint_file.resolve(), runtime.get("port", 0), runtime.get("cleanup_grace_ms", 2000),
        runtime.get("max_timeout_ms", 600000), runtime.get("rpc_timeout_ms", 2000), targets, sources, profiles,
        policies, sha256(raw_config).hexdigest(), deployments,
        backend, runtime.get("xui_enabled", True), settings.get("knowledge"),
    )
