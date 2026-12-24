"""Consumer policy. Component releases and protocol versions evolve independently."""
from importlib.metadata import version
from game_automation_framework.contracts import CONTRACT_VERSION
from .manifest import DNF_CONTRACTS, DNF_PROFILES, outdated_content

FRAMEWORK = version("game-automation-framework")
PROFILES = {"mock": ("mock", "fixture-v1"), "signal-garden": ("signal_garden", None),
            "s9a5": ("dnf", "S9A5")}
FILES = {"tools": "game-driverctl.exe", "mock": "driver-mock.exe",
         "signal-garden": "driver-signal-garden.exe", "s9a5": "driver_s9a5.dll"}


def assess(components, profile, *, verified=False, required=()):
    """A missing optional action only affects a request that requires it."""
    try:
        driver = components["driver"]
        api = driver["provides"]
        if "1.2" not in api["agent_api"] or api["driver_api"] != "1.1":
            return "incompatible", "需要 Agent API 1.2 和 Driver API 1.1"
        if profile not in driver["adapters"] or not set(required) <= set(driver.get("capabilities", [])):
            return "incompatible", "缺少目标适配或所需能力"
        if profile in DNF_PROFILES and api.get("dnf_contracts") != DNF_CONTRACTS:
            return "incompatible", f"DNF 契约代次不匹配，Framework 需要 {DNF_CONTRACTS}"
        if "knowledge" in components:
            api = components["knowledge"]["provides"]
            if api["knowledge_api"] != "v1" or api["knowledge_schema"] != "1.0":
                return "incompatible", "需要 Knowledge API v1 和 Schema 1.0"
        if "content" in components:
            if "knowledge" not in components or components["content"]["provides"]["knowledge_schema"] != "1.0":
                return "incompatible", "知识包与服务不兼容"
            if stale := outdated_content(components["content"]["assets"]):
                return "incompatible", f"{stale} 未覆盖当前模块契约"
    except (TypeError, KeyError, AttributeError):
        return "unknown", "清单缺少契约或适配信息"
    return ("verified" if verified else "compatible"), ""


def protocols(components, profile):
    result = {"framework_api": CONTRACT_VERSION, "agent_api": "1.2", "driver_api": "1.1"}
    if "knowledge" in components:
        result.update(knowledge_api="v1", knowledge_schema="1.0")
    generation = components["driver"]["provides"].get("dnf_contracts")
    if profile in DNF_PROFILES and generation is not None:
        result["dnf_contracts"] = generation
    return result
