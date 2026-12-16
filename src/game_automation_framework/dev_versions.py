"""Deployment-specific version ports, independent of the client wire protocol."""
from dataclasses import dataclass
from importlib import import_module
from pkgutil import iter_modules
from typing import Protocol

from .game_packages.dnf import client_versions


class ServerLifecycle(Protocol):
    def start_server(self, session, profile): ...
    def stop_server(self, session): ...


class ClientLifecycle(Protocol):
    SANDBOX_VERSION: str
    def prepare_sandbox(self, session, profile, path, lease_id): ...
    def sync_sandbox(self, home, path): ...
    def bind_client(self, session, profile): ...
    def close_client(self, session): ...


class FixtureProvider(Protocol):
    def profile_config(self, root, profile): ...
    def provision(self, root, dest, profile, ports, options): ...


class PacketExperimentProvider(Protocol):
    def experiment(self, session): ...


class ResourceProvider(Protocol):
    def resources(self, session): ...
    def compare_cost(self, session): ...


class VerificationProvider(Protocol):
    def verification(self, root): ...


class KnowledgeProvider(Protocol):
    def learning(self, name, kind="goal", version="1.0"): ...


@dataclass(frozen=True)
class ValidationCase:
    workflow: object
    profile: str
    steps: tuple[str, ...]
    report: object
    parameters: object
    authorize: object

    @property
    def goal(self):
        return self.steps[-1]

    @property
    def case_id(self):
        return self.workflow.CASE

    def stream(self, db, home, opt, adapter, policy, fingerprint, approval):
        from .dev_mission import audit_runs

        def goals(session, receipts):
            for name in self.steps:
                current = self.workflow.prepare(db, home, opt, session.cfg, adapter, policy, fingerprint)[0]
                if current != approval["review_id"]:
                    raise ValueError("Reviewed inputs changed before submission")
                if receipts and not audit_runs(home, adapter, session.opt.instance, receipts):
                    raise ValueError("Unverified prerequisite")
                if name == self.goal:
                    self.authorize(session.opt, current, approval["binding"]["revision"])
                yield dict(name=name)
        return goals


@dataclass(frozen=True)
class Missions:
    profiles: dict
    cases: tuple[ValidationCase, ...] = ()
    itinerary: object = None
    itinerary_only: tuple[str, ...] = ()
    story_consent: tuple[str, ...] = ()

    def checklist(self, *, name=None, goal=None):
        return next((c for c in self.cases if c.case_id == name or c.goal == goal), None)


def mission_routes(driver):
    name = client_versions.__name__ + "." + driver + ".missions"
    try:
        return import_module(name).ROUTES
    except ModuleNotFoundError as error:
        if error.name not in (name, name.rsplit(".", 1)[0]):
            raise
        return Missions({})


@dataclass(frozen=True)
class VersionAdapter:
    game: str
    version: str
    driver: str
    build: str
    capabilities: tuple[str, ...] = ()
    provider: object = None
    units: tuple[str, ...] = ()
    model_goals: tuple[str, ...] = ()
    long_goals: tuple[str, ...] = ()

    @property
    def missions(self):
        return mission_routes(self.driver)

    @property
    def environment(self):
        return f"{self.driver}-local-debug"

    def check(self, info):
        if (info.get("driver"), info.get("build")) != (self.driver, self.build):
            raise ValueError("Version or build mismatch")

    def require(self, capability):
        if capability not in self.capabilities or self.provider is None:
            raise ValueError(f"{self.version}: unsupported {capability}")
        return self.provider

    def describe(self):
        return dict(game=self.game, version=self.version, driver=self.driver, build=self.build,
                    capabilities=self.capabilities, development=self.provider is not None)


def adapters():
    found = {}
    for mod in iter_modules(client_versions.__path__):
        if not mod.ispkg:
            continue
        name = client_versions.__name__ + "." + mod.name + ".development"
        try:
            spec = import_module(name).ADAPTER
        except ModuleNotFoundError as error:
            if error.name != name:
                raise
            continue
        if spec.version in found or spec.driver != mod.name:
            raise ValueError("Duplicate or mismatched development adapter")
        found[spec.version] = spec
    return found


def resolve(cfg, version=None, *, registry=None):
    registry = adapters() if registry is None else registry
    configured = cfg.get("game_version")
    if not configured and "versions" not in cfg and cfg and registry.get(client_versions.LEGACY_DEVELOPMENT_VERSION):
        configured = client_versions.LEGACY_DEVELOPMENT_VERSION
    if configured and version and version != configured:
        raise ValueError("Wrong game version for this deployment")
    if not version and not configured and cfg.get("versions"):
        raise ValueError("Specify --game-version for a multi-version configuration")
    key = version or configured or client_versions.LEGACY_DEVELOPMENT_VERSION
    if key not in registry:
        raise ValueError("Unknown development version")
    if "versions" in cfg:
        versions = cfg["versions"]
        if not isinstance(versions, (dict, list)) or key not in versions:
            raise ValueError("Version not configured for this deployment")
        if isinstance(versions, dict):
            registry[key].check(versions[key])
    elif "build" in cfg or "driver" in cfg:
        registry[key].check(cfg)
    return registry[key]


def deployment(cfg, adapter):
    """Only shared tools and limits may cross the version boundary."""
    if not isinstance(cfg.get("versions"), dict):
        return cfg
    shared = {k: cfg[k] for k in ("ctl", "python", "dependencies", "model", "llama", "qwen_port",
                                  "knowledge_port", "max_instances", "minimum_free") if k in cfg}
    return {**shared, **cfg["versions"][adapter.version], "game_version": adapter.version}
