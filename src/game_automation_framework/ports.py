"""Interfaces between task orchestration and integration adapters."""

from dataclasses import asdict, dataclass, field
from typing import Callable, ClassVar, Protocol


@dataclass(frozen=True)
class PlannerPolicy:
    """Limits shared by all planning requests within one registered profile."""

    max_requests_per_run: int = 3
    max_retries: int = 0
    total_deadline_ms: int = 8000
    context_tokens: int | None = None
    max_output_tokens: int = 512
    max_cost_microusd: int | None = None
    attempt_cost_upper_bound_microusd: int | None = None
    knowledge_tokens: int | None = None
    reasoning_effort: str | None = None
    escalation_effort: str = "off"
    flash: bool = False

    @property
    def attempt_limit(self) -> int:
        if self.max_cost_microusd is not None and self.attempt_cost_upper_bound_microusd:
            return min(self.max_requests_per_run,
                       self.max_cost_microusd // self.attempt_cost_upper_bound_microusd)
        return self.max_requests_per_run


@dataclass(frozen=True)
class ModelRequest:
    schema_version: ClassVar[str] = "model-request/1"
    model_request_id: str
    attempt_id: str
    profile_ref: str
    messages: tuple[dict, ...]
    response_schema: dict
    limits: dict
    audit_sink: Callable[[dict], str] | None = field(default=None, kw_only=True, repr=False, compare=False)

    def as_dict(self) -> dict:
        return {"schema_version": self.schema_version, "model_request_id": self.model_request_id,
                "attempt_id": self.attempt_id, "profile_ref": self.profile_ref,
                "messages": list(self.messages), "response_schema": self.response_schema, "limits": self.limits}


@dataclass(frozen=True)
class ModelReply:
    schema_version: ClassVar[str] = "model-reply/1"
    model_request_id: str
    attempt_id: str
    status: str
    output: dict | None
    error: dict | None
    elapsed_ms: int
    usage: dict
    metadata: dict
    first_token_ms: int | None = None
    raw_output_ref: str | None = None

    def as_dict(self) -> dict:
        result = asdict(self)
        for optional in ("first_token_ms", "raw_output_ref"):
            if result[optional] is None:
                del result[optional]
        return {"schema_version": self.schema_version, **result}


class ModelFault(Exception):
    def __init__(self, code: str, reason: str, details: dict | None = None):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.details = details if details is not None else {}


class ModelService(Protocol):
    async def generate(self, request: ModelRequest, *, deadline: float) -> ModelReply: ...


class KnowledgeProvider(Protocol):
    async def start(self, *, task_id: str, scope: dict, deadline: float,
                    policy_ref: str | None = None) -> "KnowledgeContext": ...


class KnowledgeContext(Protocol):
    scope: dict
    bundle: dict | None
    session_id: str
    owner: str

    async def expand(self, *, query, mandatory, optional, excluded, skill_ids, deadline) -> list[dict]: ...
    def metadata(self) -> dict: ...
    async def usage(self, attempt_id, usage, *, deadline) -> None: ...
    async def close(self) -> None: ...


class PlanningObservation(Protocol):
    """Observe retained facts whose action bindings are checked again by the behavior."""

    query_descriptor: dict
    serialization_span: str

    async def observe(self, ctx, registration, pending, recent, *, deadline) -> tuple[dict, str]: ...
    def validate_step(self, step: dict, observation: dict) -> None: ...
    def validate_query(self, parameters: dict, observation: dict) -> None: ...
    async def read_query(self, ctx, registration, pending, recent, observation, query, seen, *,
                         deadline) -> tuple[dict, str]: ...


@dataclass(frozen=True)
class DriverRead:
    """One allowlisted read and its optional normalization into a logical result."""

    method: str
    native_name: str | None = None
    params: dict = field(default_factory=dict)
    normalize: Callable[[dict | list], dict | list] | None = None
    # Mixed read/write extensions must restrict the arguments of their read form.
    allowed_args: frozenset[str] | None = None


@dataclass(frozen=True)
class ClientVersion:
    reads: dict[str, DriverRead] = field(default_factory=dict)
    xui_scopes: dict[str, str] = field(default_factory=dict)
    properties: dict = field(default_factory=dict)
    ui_sampling: str = "unknown"
    ui_sampled_during_read: Callable[[str, str, str], bool] | None = None
    legacy_move_transport: Callable[[dict], str | None] | None = None
    field_aliases: dict[str, str] = field(default_factory=dict)
    state_fields: frozenset[str] = frozenset()
    context_paths: tuple[str, ...] = ()
    sampled_fields: frozenset[str] = frozenset()
    describe: Callable[[dict], dict] | None = None
    xui_capture_domains: dict[str, str] = field(default_factory=dict)
    xui_private_fields: dict[str, dict] = field(default_factory=dict)
    xui_definition_source: Callable[[dict], Callable[[str], dict]] | None = None
    extension_actions: dict[str, str] = field(default_factory=dict)


class VersionFactory(Protocol):
    """Version 1 of the in-process driver adapter factory."""

    def __call__(self, config: dict, info: dict) -> ClientVersion: ...


class ClientPort(Protocol):
    async def list_targets(self, environment_id: str | None = None) -> list[dict]: ...
    async def describe(self, target: dict) -> dict: ...
    async def observe(self, params: dict) -> dict: ...
    async def submit(self, binding: dict, *, deadline: float) -> dict: ...
    async def status(self, binding: dict, *, deadline: float) -> dict: ...
    async def scene_state(self, target: dict, fields, *, deadline: float, operation_id: str) -> dict: ...
    async def wait_scene_event(self, target: dict, kind: str | tuple[str, ...], data: dict, cursor: int, *,
                               deadline: float, operation_id: str) -> dict | None: ...
    async def subscribe(self, target: dict, *, kinds, cursor=None, data=None, deadline=None) -> str: ...
    async def finish_subscription(self, target: dict, subscription_id: str, *,
                                  deadline: float) -> tuple[list[dict], dict | None]: ...
    async def unsubscribe(self, target: dict, subscription_id: str, *, deadline=None) -> None: ...
    async def native_query(self, target: dict, method: str, params: dict, *,
                           deadline: float, operation_id: str) -> dict: ...


class XuiPort(Protocol):
    async def xui_observe(self, target: dict, *, selector: dict, view: str = "filled",
                          snapshot_ref: str | None = None, cursor: str | None = None,
                          fields=(), max_items: int = 32, deadline: float | None = None) -> dict: ...
    async def xui_action(self, target: dict, *, snapshot_ref: str, node_ref: str,
                         binding_generation: int, expected_binding: str,
                         deadline: float | None = None) -> dict: ...


class EventStreamPort(ClientPort, Protocol):
    """A subscription supports live delivery when both streaming methods are available."""

    async def next_event(self, target: dict, subscription_id: str, *, deadline: float) -> dict: ...
    async def ack_event(self, target: dict, subscription_id: str, event: dict) -> None: ...


class WaitStatusPort(Protocol):
    """Wait for an action receipt using the cursor from acceptance."""

    async def wait_status(self, binding: dict, *, deadline: float, cursor: int | None = None) -> dict: ...


class WaitActionEventPort(Protocol):
    """Wait for a scoped event after an action cursor."""

    async def wait_action_event(self, target: dict, action_id: str, kind: str, cursor: int, *,
                                deadline: float, operation_id: str) -> dict | None: ...


class EvidencePort(Protocol):
    def put(self, *, run_id: str, kind: str, data: dict) -> str: ...
    def operation(self, binding: dict, *, run_id: str, phase: str, detail: dict) -> str: ...
    async def describe_sources(self, target: dict) -> list[dict]: ...
    async def query_logs(self, params: dict) -> dict: ...
    async def read_log_context(self, params: dict) -> dict: ...
    async def read_artifact(self, params: dict) -> dict: ...
    async def get_operation_trace(self, params: dict) -> dict: ...
