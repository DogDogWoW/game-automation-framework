"""Bounded run projection. Full observations and artifacts stay in the evidence store."""
from ..contracts import dump_json


COUNTERS = ("input_tokens", "output_tokens", "cached_tokens", "uncached_tokens", "reasoning_tokens", "peak_cost_microusd")


def cache_ratio(usage):
    hits, total = usage.get("cached_tokens"), usage.get("input_tokens")
    return hits / total if total and hits is not None and 0 <= hits <= total else None


class RunMetrics:
    def __init__(self):
        self.attempts = []
        self.fallbacks = 0
        self.failures = 0
        self.timeouts = 0
        self.retries = 0
        self.first_output = []
        self.decisions = []
        self.error = None
        self.stage = None
        self.checks = {}
        self.knowledge = []

    def record(self, kind, data):
        if kind == "model_attempt":
            reply = data["reply"]
            self.attempts.append((reply.get("usage", {}), reply.get("elapsed_ms")))
            self.failures += int(reply.get("status") != "completed")
            self.timeouts += int(reply.get("status") == "timeout")
            self.first_output.append(reply.get("first_token_ms"))
        elif kind == "planning_request":
            self.retries += int(data.get("retry", False))
        elif kind == "planning_reply" and data.get("valid"):
            self.decisions.append(data.get("decision_ms"))
        elif kind in ("planning_fallback", "combat_fallback"):
            self.fallbacks += 1
        elif kind == "runtime_error":
            self.error = data.get("code", data.get("reason"))
        elif kind == "planning_reply" and data.get("valid") is False:
            self.failures += 1
        elif kind == "business_check":
            self.stage = data.get("stage")
            self.checks.update(data.get("assertions", {}))
        elif kind == "knowledge_context":
            self.knowledge = [r["knowledge_id"] for r in data["references"]]

    def finish(self, name, elapsed, actions):
        usage = {}
        for key in COUNTERS:
            values = [u.get(key) if u.get("measurement") == "reported" else None for u, _ in self.attempts]
            usage[key] = sum(values) if all(type(v) is int for v in values) else None
        usage.update(cache_hit_ratio=cache_ratio(usage), timeouts=self.timeouts, retries=self.retries)
        for key, values in (("first_output_ms", self.first_output), ("decision_ms", self.decisions)):
            usage[key] = sum(values) if values and all(type(v) is int for v in values) else None
        durations = [d for _, d in self.attempts]
        usage.update(elapsed_ms=sum(durations) if all(type(v) is int for v in durations) else None,
                     failures=self.failures, fallbacks=self.fallbacks)
        return {"name": name, "duration_ms": int(elapsed * 1000), "actions": actions,
                "attempts": len(self.attempts), "usage": usage, "stage": self.stage,
                "error": self.error, "checks": self.checks, "knowledge": self.knowledge}


def project(view, metrics):
    result = view["goal_result"] or view["test_result"] or view["action_result"] or {}
    outcome = result.get("completion") or result.get("verdict") or result.get("status")
    status = {"satisfied": "passed", "PASS": "passed", "succeeded": "passed", "FAIL": "failed",
              "failed": "failed", "not_satisfied": "failed", "cancelled": "cancelled",
              "CANCELLED": "cancelled"}.get(outcome, "unknown")
    reason = metrics.get("error") or result.get("termination_reason")
    if view["state"] not in ("finished", "interrupted"):
        status = "running"
    elif (view.get("active_operation_id") or view["state"] == "interrupted"
          or reason in ("event_source_gap", "evidence_commit_failed", "result_unknown")):
        status = "unknown"
    elif reason in ("UNSUPPORTED_CAPABILITY", "PRECONDITION_FAILED", "SOURCE_UNAVAILABLE", "missing_capability"):
        status = "blocked"
    count = view["model_call_count"]
    usage = dict(metrics.get("usage", {}), calls=count)
    if count != metrics.get("attempts"):
        usage.update(dict.fromkeys((*COUNTERS, "cache_hit_ratio", "first_output_ms", "decision_ms", "elapsed_ms")))
    refs = view["evidence_refs"]
    summary = {"run_id": view["run_id"], "status": status, "goal": metrics.get("name"),
               "duration_ms": metrics.get("duration_ms"), "model_usage": usage,
               "actions": metrics.get("actions"), "knowledge": metrics.get("knowledge", []),
               "assertions": {"outcome": outcome, **metrics.get("checks", {})},
               "capability_gaps": [] if status in ("running", "passed") else [
                   {"stage": metrics.get("stage"), "reason": str(reason or outcome or status)[:96]}],
               "evidence_refs": refs[-2:]}
    if len(dump_json(summary).encode()) > 2000:
        summary.update(knowledge=[], assertions={"outcome": outcome, "detail_in_run": True},
                       evidence_refs=[ref for ref in refs[-1:] if len(ref) < 180])
    return summary
