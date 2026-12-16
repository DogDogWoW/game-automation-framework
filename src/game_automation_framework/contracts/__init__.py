"""Version 1.0 public contracts and shared model schemas."""

from datetime import datetime
import json
from pathlib import Path
import re

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

CONTRACT_VERSION = "1.0"
_ASSETS = Path(__file__).parent
SHARED_SCHEMA = json.loads((_ASSETS / "shared.schema.json").read_text(encoding="utf-8"))
PLANNER_SCHEMA = json.loads((_ASSETS / "planner-decision.schema.json").read_text(encoding="utf-8"))
PLANNER_REQUEST_SCHEMA = json.loads((_ASSETS / "planner-request.schema.json").read_text(encoding="utf-8"))
MODEL_SERVICE_SCHEMA = json.loads((_ASSETS / "model-service.schema.json").read_text(encoding="utf-8"))
PLANNER_SYSTEM_PROMPT = (_ASSETS / "planner-system.txt").read_text(encoding="utf-8")
_FORMATS = FormatChecker()
_SHARED_RESOURCES = Registry().with_resource(SHARED_SCHEMA["$id"], Resource.from_contents(SHARED_SCHEMA))
_MODEL_VALIDATORS = {
    name: Draft202012Validator({**MODEL_SERVICE_SCHEMA, "$ref": f"#/$defs/{name}"}, registry=_SHARED_RESOURCES)
    for name in ("ModelRequest", "ModelReply")
}
_RFC3339 = re.compile(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})")


@_FORMATS.checks("date-time")
def _check_date_time(value):
    if not isinstance(value, str):
        return True
    if not _RFC3339.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value.upper())
    except ValueError:
        return False
    return True


class ApiFault(Exception):
    def __init__(self, code, message, details=None, retryable=False, *, evidence_refs=(), recovery=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details if details is not None else {}
        self.retryable = retryable
        self.evidence_refs = list(evidence_refs)
        self.recovery = recovery or ("query_again" if retryable else "none")

    def as_error(self):
        return {
            "code": self.code,
            "message": self.message,
            "details": self.details,
            "evidence_refs": self.evidence_refs,
            "recovery": self.recovery,
        }


def ok(data):
    return {"contract_version": CONTRACT_VERSION, "ok": True, "data": data}


def failure(error):
    return {"contract_version": CONTRACT_VERSION, "ok": False, "error": error.as_error()}


def dump_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def load_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError("non-finite JSON number")

    def finite_float(value):
        number = float(value)
        if not -float("inf") < number < float("inf"):
            raise ValueError("non-finite JSON number")
        return number

    return json.loads(text, object_pairs_hook=pairs, parse_constant=reject_constant, parse_float=finite_float)


def _validate(validator, instance):
    error = next(validator.iter_errors(instance), None)
    if error is not None:
        raise ApiFault("INVALID_ARGUMENT", "参数不符合契约", {
            "path": list(error.absolute_path),
            "rule": error.validator,
        })


def validate(schema, instance):
    _validate(Draft202012Validator(schema, format_checker=_FORMATS), instance)


def validate_model_request(instance):
    _validate(_MODEL_VALIDATORS["ModelRequest"], instance)


def validate_model_reply(instance):
    _validate(_MODEL_VALIDATORS["ModelReply"], instance)


def object_schema(properties, *required):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def _string(maximum=512):
    return {"type": "string", "minLength": 1, "maxLength": maximum}


def _number(minimum, maximum=None, default=None):
    result = {"type": "integer", "minimum": minimum}
    if maximum is not None:
        result["maximum"] = maximum
    if default is not None:
        result["default"] = default
    return result


def _array(item, *, minimum=0):
    return {"type": "array", "items": item, "minItems": minimum}


def _enum(*values):
    return {"enum": list(values)}


_TARGET = SHARED_SCHEMA["$defs"]["TargetRef"]
_CAPABILITY = SHARED_SCHEMA["$defs"]["CapabilityRef"]
_RUN = {"run_id": _string()}
_BASE_SUBMIT = {
    "submission_id": _string(), "target": _TARGET, "timeout_ms": _number(1),
    "parameters": {"type": "object"},
}
KNOWLEDGE_ID = {"type": "string", "maxLength": 128, "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"}
KNOWLEDGE_IDS = {"type": "array", "items": KNOWLEDGE_ID, "maxItems": 32, "uniqueItems": True}
SKILL_KNOWLEDGE = object_schema({
    "skill_id": KNOWLEDGE_ID, "mandatory_ids": KNOWLEDGE_IDS,
    "optional_ids": KNOWLEDGE_IDS, "excluded_ids": KNOWLEDGE_IDS,
}, "skill_id")
_LOG_PAGE = {"cursor": _string(), "limit_bytes": _number(1024, 65536, 65536)}
_TIME = {"type": "string", "format": "date-time", "maxLength": 64}


def _tool(description, schema):
    return {"description": description, "inputSchema": schema}


def _start(ref, **optional):
    return object_schema({**_BASE_SUBMIT, ref: _CAPABILITY, "parent_run_id": _string(),
                          "skill_knowledge": SKILL_KNOWLEDGE, **optional},
                         *_BASE_SUBMIT, ref)


TOOLS = {
    "game_automation_list_targets": _tool("发现已配置且可访问的测试目标", object_schema({"environment_id": _string(128)})),
    "game_automation_get_capabilities": _tool("读取目标当前可用的行为、用例、观测和限制", object_schema({
        "target": _TARGET, "sections": _array(_enum("behaviors", "tests", "goal_profiles", "observations",
                                                   "diagnostics", "limits", "negotiated")),
    }, "target")),
    "game_automation_start_behavior": _tool("提交已注册的固定行为", _start("behavior")),
    "game_automation_start_test": _tool("提交已注册的固定测试", _start("test")),
    "game_automation_start_goal": _tool("提交已注册的目标任务", _start(
        "goal_profile", description={"type": "string", "maxLength": 2000}, policy_ref=_string())),
    "game_automation_lookup_submission": _tool("按原提交标识查回接纳记录",
                                  object_schema({"submission_id": _string()}, "submission_id")),
    "game_automation_get_run": _tool("查询运行或有界等待进度", object_schema({
        "view": _enum("full", "summary"),
        **_RUN, "cursor": _string(), "event_limit": _number(1, 200, 100),
        "wait_timeout_ms": _number(0, 10000, 0),
    }, "run_id")),
    "game_automation_cancel_run": _tool("请求取消运行并查询当前清理状态",
                           object_schema({**_RUN, "reason": _string()}, "run_id", "reason")),
    "game_automation_observe": _tool("读取指定客户端或服务端状态", object_schema({
        "target": _TARGET, "source": _enum("client", "server"),
        "selector": {"oneOf": [
            object_schema({"kind": _enum("self", "scene", "ui"), "id": _string()}, "kind"),
            object_schema({"kind": {"const": "entity"}, "id": _string()}, "kind", "id"),
            object_schema({"kind": {"const": "xui"}, "id": _string(),
                           "view": _enum("full", "filled", "decision", "presentation"),
                           "base_snapshot_ref": _string(),
                           "match": object_schema({
                               "role": _string(64), "label": _string(), "scope_label": _string(), "control_name": _string(),
                               "checked": {"type": "boolean"}, "selected": {"type": "boolean"},
                           }),
                           "profile": _string(128)},
                          "kind", "id") | {
                "dependentSchemas": {
                    "profile": {"required": ["view"], "properties": {"view": {"const": "decision"}}},
                    "match": {"required": ["view"], "properties": {"view": {"const": "presentation"}}},
                },
            },
        ]},
        "fields": _array(_string(), minimum=1), "max_age_ms": _number(0, default=0),
        "snapshot_ref": _string(), "cursor": _string(), "max_items": _number(1, 200, 200),
    }, "target", "source", "selector") | {
        "if": {"properties": {"selector": {"properties": {"kind": {"const": "xui"}}}}},
        "then": {"properties": {"source": {"const": "client"}}},
        "else": {"required": ["fields"]},
    }),
    "game_automation_query_logs": _tool("在注册来源中查询日志原文", object_schema({
        **_LOG_PAGE,
        "scope": {"oneOf": [object_schema(_RUN, "run_id"),
                           object_schema({"target": _TARGET}, "target"),
                           object_schema({"environment_id": _string(128)}, "environment_id")]},
        "sources": _array(_enum("client", "server", "agent")),
        "request_ids": _array(_string()), "operation_id": _string(),
        "from_utc": _TIME, "to_utc": _TIME, "levels": _array(_string()),
        "logger": _string(), "text": _string(4096), "limit_records": _number(1, 200, 200),
    }, "scope")),
    "game_automation_read_log_context": _tool("按记录读取日志原文和上下文", object_schema({
        **_LOG_PAGE, "log_ref": _string(1024), "before": _number(0, 200, 30), "after": _number(0, 200, 80),
    }, "log_ref")),
    "game_automation_get_operation_trace": _tool("读取动作与业务请求的关联证据",
                                    object_schema({"operation_id": _string()}, "operation_id")),
    "game_automation_read_artifact": _tool("按登记引用分块读取资料", object_schema({
        "reference": SHARED_SCHEMA["$defs"]["EvidenceRef"], "offset_bytes": _number(0, default=0),
        "limit_bytes": _number(1, 65536, 65536),
    }, "reference")),
}


def validate_request(name, params):
    tool = TOOLS.get(name if name.startswith("game_automation_") else f"game_automation_{name}")
    if tool is None:
        raise ApiFault("UNSUPPORTED_CAPABILITY", "未知公共工具")
    schema = tool["inputSchema"]
    validate(schema, params)
    if name.removeprefix("game_automation_") == "observe" and "cursor" in params and "snapshot_ref" not in params:
        raise ApiFault("INVALID_ARGUMENT", "续页需要原 snapshot_ref")
    defaults = {key: item["default"] for key, item in schema["properties"].items() if "default" in item}
    return {**defaults, **params}
