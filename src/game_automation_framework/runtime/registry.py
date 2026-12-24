from dataclasses import dataclass
from typing import Awaitable, Callable

from jsonschema import Draft202012Validator, SchemaError

from ..ports import PlanningObservation


@dataclass(frozen=True)
class LearningContract:
    summary: str
    assertions: dict
    stages: tuple[str, ...]
    evidence: tuple[str, ...]
    verify: Callable[[dict], bool]
    revision: str = "1"
    dependencies: tuple[Callable, ...] = ()

    review_required: bool = False

    def sources(self, execute):
        return (execute, self.verify, *self.dependencies)

    def fingerprint(self, execute):
        import hashlib
        import inspect
        from pathlib import Path
        digest = hashlib.sha256(self.revision.encode())
        for fn in self.sources(execute):
            path = inspect.getsourcefile(fn)
            if not path:
                return None
            digest.update(Path(path).read_bytes().replace(b"\r\n", b"\n"))
        return digest.hexdigest()


@dataclass(frozen=True)
class Registration:
    descriptor: dict
    execute: Callable[..., Awaitable[dict]]
    required_actions: tuple[str, ...] = ()
    required_observations: tuple[str, ...] = ()
    allowed_behaviors: tuple[tuple[str, str], ...] = ()
    check_goal: Callable[..., Awaitable[dict]] | None = None
    model_fields: tuple[str, ...] = ()
    allow_parameters: Callable[[dict, dict], bool] | None = None
    validate_parameters: Callable[[dict], bool] | None = None
    model_preconditions: tuple[str, ...] = ()
    model_max_steps: int = 1
    model_replan: bool = False
    read_only: bool = False
    confirm_release: Callable[[dict, dict], bool] | None = None
    # The callback distinguishes a behavior result from an exact native receipt.
    confirm_not_executed: Callable[[str, dict], bool] | None = None

    requires_sampling_freshness: bool = False
    required_observation_fields: tuple[str, ...] = ()
    required_native_queries: tuple[str, ...] = ()
    allow_context_transition: Callable[[dict, dict], bool] | None = None
    model_fallback_after: int | None = None
    execute_policy: Callable[..., Awaitable[dict]] | None = None
    required_semantic_reads: tuple[str, ...] = ()
    required_version_properties: tuple[str, ...] = ()
    target_predicate: Callable[[dict], bool] | None = None
    required_event_kinds: tuple[str, ...] = ()
    observation_profile: str | None = None
    required_driver_capabilities: tuple[str, ...] = ()
    mandatory_knowledge: tuple[str, ...] = ()
    optional_knowledge: tuple[str, ...] = ()
    learning: LearningContract | None = None

    parameter_requirements: Callable[[dict], dict] | None = None

    def missing(self, target: dict, parameters=None) -> list[dict]:
        """Report precisely what this instance cannot establish for a given request."""
        needed = {"action": self.required_actions, "observation": self.required_observations,
                  "query": self.required_native_queries, "read": self.required_semantic_reads,
                  "event": self.required_event_kinds, "capability": self.required_driver_capabilities,
                  "property": self.required_version_properties, "field": self.required_observation_fields}
        actual = {"action": target.get("actions"), "observation": target.get("observations"),
                  "query": target.get("native_queries"), "read": target.get("semantic_reads"),
                  "event": target.get("event_kinds"), "capability": target.get("driver_capabilities"),
                  "property": [k for k, v in (target.get("version_properties") or {}).items() if v],
                  "field": [f.get("path") for f in target.get("observation_fields") or ()]}
        # The Runtime stops the original move by ID when generic cancellation is negotiated.
        if "stop_action" in (actual["action"] or ()) and any(
                item.get("kind") == "move" and item.get("cancellable") is True
                for item in target.get("action_capabilities", ())):
            actual["action"] = (*actual["action"], "stop_move")
        if parameters is not None and self.parameter_requirements:
            for key, values in self.parameter_requirements(parameters).items():
                needed[key] = (*needed[key], *values)
        gaps = [dict(kind=key, name=name, owner="Driver")
                for key, names in needed.items() for name in sorted(set(names) - set(actual[key] or ()))]
        if self.requires_sampling_freshness and target.get("sampling_freshness") is not True:
            gaps.append(dict(kind="capability", name="sampling_freshness", owner="Driver"))
        if self.target_predicate and not self.target_predicate(target):
            gaps.append(dict(kind="target", name="registration_scope", owner="Environment"))
        return gaps

    def available(self, target: dict, parameters=None) -> bool:
        return not self.missing(target, parameters)


class Registry:
    def __init__(self):
        self.entries = {"behavior": {}, "test": {}, "goal": {}}
        self.planning_observations: dict[str, PlanningObservation] = {}
        self.observation_formats: dict[str, Callable[..., Awaitable[dict]]] = {}
        self.conditional_inputs: set[str] = set()

    def add(self, kind: str, registration: Registration) -> None:
        descriptor = registration.descriptor
        key = descriptor["name"], descriptor["version"]
        if key in self.entries[kind]:
            raise ValueError(f"Duplicate {kind} registration: {key}")
        self.entries[kind][key] = registration

    def get(self, kind: str, ref: dict) -> Registration | None:
        return self.entries[kind].get((ref["name"], ref["version"]))

    def validate(self) -> None:
        for kind, entries in self.entries.items():
            for (name, version), entry in entries.items():
                descriptor = entry.descriptor
                label = f"{kind} {name}@{version}"
                try:
                    Draft202012Validator.check_schema(descriptor["parameters_schema"])
                    if "result_schema" in descriptor:
                        Draft202012Validator.check_schema(descriptor["result_schema"])
                except (KeyError, SchemaError) as error:
                    raise ValueError(f"Invalid registration schema for {label}") from error
                if missing := set(entry.allowed_behaviors) - self.entries["behavior"].keys():
                    raise ValueError(f"Unregistered behavior dependencies for {label}: {sorted(missing)}")
                contract = descriptor.get("completion_contract") if kind != "test" else descriptor.get("validation_scope")
                if not isinstance(contract, dict) or not contract:
                    raise ValueError(f"Missing completion contract for {label}")
                if kind == "goal" and not callable(entry.check_goal):
                    raise ValueError(f"Missing completion check for {label}")
                if entry.observation_profile is not None and entry.observation_profile not in self.planning_observations:
                    raise ValueError(f"Unregistered planning observation for {label}: {entry.observation_profile}")
