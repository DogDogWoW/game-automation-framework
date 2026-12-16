"""Local diagnostics use the same metadata and RPC contract as sync and start."""
from .compatibility import FRAMEWORK
from .environment import LOCK, local, lockfile, summary, verify_binding
from .installer import cached, check_driver, check_engine, location, matches, run_json
from .services import driver_file, endpoint, knowledge_request, running, targets


def diagnose():
    if not LOCK.exists():
        return {"framework": FRAMEWORK, "status": "unknown", "reason": "项目尚未同步"}
    data = lockfile()
    verify_binding(data)
    result = summary(data)
    components = data["components"]
    for kind, source in components.items():
        if not all(matches(cached(asset), asset) for asset in source["assets"]):
            raise ValueError(f"{kind} 缓存损坏或缺失，请重新 sync")
    driver = components["driver"]
    if not local().get("driver_dir"):
        check_driver(driver, location(driver))
    report = run_json([driver_file(data, "tools"), "version", "--json"])
    if report["version"] != driver["version"] or "1.2" not in report["agent_api"]:
        raise ValueError("本机工具与锁定的 Driver 不一致")
    result["sessions"] = run_json([driver_file(data, "tools"), "sessions"])["endpoints"]
    result["running"] = list(running())
    result["targets"] = targets() if endpoint().is_file() else []
    if "knowledge" in components and not local().get("knowledge_url"):
        check_engine(components["knowledge"])
    if "knowledge" in result["running"] or local().get("knowledge_url"):
        result["knowledge"] = knowledge_request("system/health")
    if data["framework"] != FRAMEWORK:
        result.update(status="unknown", reason="Framework 与锁文件不同，请核对安装版本")
    return result
