"""Only the original failure signature and a proven post-fix run can resolve a gap."""
from pathlib import Path
import re
import subprocess

from .dev_feedback import check_proof, digest, evidence, receipt, registration, source, verify_manifest

STATES = {"open", "investigating", "fixed", "revalidation_required", "verified", "superseded"}


def contains_fix(fix, previous, current):
    """A local Framework fix must be present only on the new side of the pair."""
    before, after = [r.get("provenance", {}).get("framework", {}) for r in (previous, current)]
    refs = (fix, before.get("revision"), after.get("revision"))
    if (not all(re.fullmatch("[a-f0-9]{7,40}", r or "") for r in refs)
            or after.get("source_modified") is not False):
        return False
    def contains(revision):
        return subprocess.run(["git", "merge-base", "--is-ancestor", fix, revision],
                              cwd=Path(__file__).resolve().parents[2], capture_output=True).returncode
    return contains(refs[1]) == 1 and contains(refs[2]) == 0


def proof(adapter, gap, origin, root, run, fix):
    from .dev_domain import independent, receipt_policy
    old_run = gap["run_id"]
    if run == old_run or not verify_manifest(origin, old_run) or not verify_manifest(root, run):
        return None
    previous_data = evidence(origin, old_run, "runtime_error", "manifest", "business_check")
    previous, = previous_data["manifest"]
    original = receipt(origin, old_run)
    problem = (previous_data["runtime_error"] or [{}])[-1].get("message", "")
    stage, goal = gap["stage"], gap["goal"]
    if (original["goal"] != goal or not any(r["stage"] == stage and r["reason"] == gap["actual"]
            for r in original["capability_gaps"]) or gap.get("error_fingerprint") != digest(problem.encode())
            or not previous_data["business_check"] or previous_data["business_check"][-1]["stage"] != stage):
        return None
    policy = adapter.require("knowledge").regression
    entry = registration(adapter, goal, previous)
    if not entry or not entry.learning:
        return None
    rule = entry.learning
    data = evidence(root, run, "manifest", "business_check", "verification_read", "runtime_error",
                    "operation", "scene_state", "town_readback", *rule.evidence, *receipt_policy(goal, rule))
    current, = data["manifest"]
    result = receipt(root, run)
    if (not fix or gap["version"] != adapter.build or result["goal"] != goal
            or previous["target"]["driver"] != adapter.driver or previous["target"]["build"] != adapter.build
            or previous["target"]["target"]["environment_id"] != adapter.environment
            or previous["registration"]["version"] != current["registration"]["version"]
            or previous["request"]["parameters"] != current["request"]["parameters"]
            or previous["knowledge_checked_at"] >= current["knowledge_checked_at"]
            or current["learning"] != rule.fingerprint(entry.execute)
            or not check_proof(result, data, adapter) or not independent(goal, rule, data)
            or not contains_fix(fix, previous, current)):
        return None
    if rule.review_required and origin.resolve() == root.resolve():
        return None
    retired = policy.RETIRED.get((stage, problem))
    match = retired or policy.proof(stage, problem, data)
    if not match:
        return None
    return dict(status="superseded" if retired else "verified", verified_stage=None if retired else match,
                regression=run, replay_root=str(root), fix_commit=fix, review_commit=source(entry.execute)["commit"],
                validator=current["learning"], replacement=retired or (match if match != stage else None))


def audit(home, adapter, *, instance=None, summary=None, gap_id=None, fix_commit=None, run_id=None):
    from .dev import read, write
    from .dev_feedback import feedback_writer
    if (fix_commit or run_id) and not (gap_id and instance and re.fullmatch("[a-f0-9]{32}", run_id or "")
                                       and re.fullmatch("[a-f0-9]{7,40}", fix_commit or "")):
        raise ValueError("Bind --task, --instance, --run-id and a --fix-commit together")
    results = {}
    with feedback_writer(home):
        for path in sorted((home / "feedback").glob(adapter.driver + ".*.json")):
            if summary and path.stem not in (summary["goal"], adapter.driver + "." + summary["goal"]):
                continue
            gaps = read(path)
            changed = False
            for key, gap in gaps.items():
                if gap_id and key != gap_id or gap["status"] not in STATES:
                    continue
                results[key] = dict(stage=gap["stage"], status=gap["status"], checked=None)
                if not gap.get("run_id") or gap["stage"] == "admission":
                    results[key]["requires"] = "capability_preflight"
                    continue
                origin = Path(gap["instance"])
                root = instance or Path(gap.get("replay_root", origin))
                run = summary["run_id"] if summary else run_id or gap.get("regression")
                fix = fix_commit or gap.get("fix_commit")
                if not run or not fix:
                    results[key]["requires"] = "linked_fix_and_independent_receipt"
                    continue
                try:
                    result = proof(adapter, gap, origin, root, run, fix)
                except (IndexError, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
                    result = None
                if not result:
                    results[key]["requires"] = "matching_failure_and_post_fix_proof"
                    continue
                if result not in gap.get("reviews", []):
                    gap.setdefault("reviews", []).append(result)
                    gap.update(result)
                    changed = True
                results[key].update(status=result["status"], run=run, checked=result["verified_stage"])
            if changed:
                write(path, gaps)
    if gap_id and not results:
        raise ValueError("Unknown gap")
    return results
