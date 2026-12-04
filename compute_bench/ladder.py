"""Reusable reviewed density ladder: one frozen step at a time, stop at a proven limit.

This is distinct from boundaries.select, which selects formal confirmation points
AFTER a complete exploration. Callbacks provide experiment/platform review only;
steps, arms and limits must come from the caller's frozen inputs, never case imports.
"""

from .common import digest, file_hash, load, positive, relative_difference, require
from .comparisons import comparison_controls
from .execution import run
from .plans import read_frozen, selected_cases
from .results import evaluate

LIMITS = ("scheduling_limit", "service_limit")


# FRAMEWORK LIFT: formerly the case's step_name/run_spec helpers.
def step_name(arm, scenario_id, replicas):
    return f"{arm}-{scenario_id}-{replicas}"


def single_step_spec(*, plan_ref, environment_ref, profile, scenario_id, replicas, node_count, output):
    require(type(replicas) is int and replicas > 0 and type(node_count) is int and node_count > 0,
            "single step requires positive replica and node counts")
    return {"schema_version": 1, "plan_ref": str(plan_ref), "environment_refs": [str(environment_ref)],
            "profile": profile, "stop_on_incomplete": True,
            "case_filters": [{"id": scenario_id, "node_count": node_count, "replicas": replicas}],
            "output": str(output)}


# FRAMEWORK LIFT: generic sealed input, trial/Pod identity and limit classification.
def classify_outcome(verdict, record, cleanup):
    require(len(verdict["trials"]) == 1, "reviewed density step requires exactly one trial")
    row = verdict["trials"][0]
    require(row["case"]["kind"] == "density", "reviewed ladder requires a density scenario")
    require(not record.get("capture_error") and not record.get("safety_stop")
            and record["cleanup_incomplete"] is False and cleanup
            and all(obj.get("deleted") for obj in cleanup), "unsafe termination or incomplete cleanup")
    status = verdict["status"]
    require(row["status"] == status, "step status differs from its sealed trial")
    if status == "passed":
        return "passed"
    if status == "failed" and record["execution_status"] == "capacity_failed":
        return "scheduling_limit"
    if status == "failed" and row.get("density_limit_reasons"):
        return "service_limit"
    require(False, f"stop and retain evidence: {row['reasons']}")


def assess_step(bundle, spec, plan, group):
    verdict = evaluate(bundle)
    require(load(bundle / "run.json") == spec and verdict["plan_sha256"] == digest(plan)
            and len(verdict["trials"]) == 1, "unexpected sealed density input")
    selected = selected_cases(plan, filters=spec["case_filters"])
    require(len(selected) == 1 and selected[0]["kind"] == "density", "expected one frozen density case")
    row = verdict["trials"][0]
    profile = spec["profile"]
    require(plan["profiles"][profile]["rounds"] == 1, "reviewed one-step strategy requires a one-round profile")
    require(row["case"] == selected[0] and row["round"] == 1 and row["group"] == group
            and row["profile"] == {**plan["profiles"][profile], "name": profile}, "unexpected density trial")
    execution = load(bundle / "execution.json")
    require(len(execution["trials"]) == 1, "expected one execution trial")
    trial = (bundle / execution["trials"][0]["path"]).resolve()
    require(trial.is_relative_to(bundle.resolve()), "trial path must stay inside the sealed bundle")
    environment = load(trial / "environment.json")
    nodes = {node["name"] for node in environment["nodes"]}
    require(len(nodes) == selected[0]["node_count"], "unexpected frozen node count")
    pods = load(trial / "pods-after.json")
    uids = {p["metadata"]["uid"] for p in pods}
    require(len(uids) == len(pods) == selected[0]["replicas"] and all(uids)
            and all(p["spec"].get("nodeName") is None or p["spec"]["nodeName"] in nodes for p in pods),
            "unverified Pod set or placement")
    outcome = classify_outcome(verdict, load(trial / "trial.json"), load(trial / "cleanup.json"))
    if outcome == "passed":
        require(all(p["spec"].get("nodeName") in nodes for p in pods), "incomplete placement")
    return {"row": row, "outcome": outcome, "pod_uids": uids, "environment": environment, "trial": trial}


def check_review_identity(bundle, review, outcome, pod_uids):
    """Platform-specific evidence approval is separate and remains with the adapter/caller."""
    require(review["bundle_sha256"] == file_hash(bundle / "manifest.json")
            and sorted(review["pod_uids"]) == sorted(pod_uids) and review["outcome"] == outcome,
            "review identity differs from sealed density step")


def execute_step(spec_path, spec, plan, check_environment):
    """Validate frozen inputs and invoke the existing generic execution engine once.

    The caller must obtain approval and select the admitted next step beforehand.
    check_environment performs platform evidence checks, never implements a ladder.
    """
    require(load(spec_path) == spec
            and read_frozen(spec_path.parent / spec["plan_ref"])["plan"] == plan,
            "density run binding differs")
    require(len(spec["environment_refs"]) == 1 and spec["stop_on_incomplete"] is True,
            "one environment and stop-on-incomplete required")
    check_environment(load(spec_path.parent / spec["environment_refs"][0]))
    run(spec_path)


# FRAMEWORK LIFT: formerly progression/next_item's generic prefix and stop rules.
def _steps(steps):
    steps = list(steps)
    require(steps and all(type(n) is int and n > 0 for n in steps)
            and steps == sorted(set(steps)), "density steps must be unique, positive and ascending")
    return steps


def progression(bundle_root, arm, steps, review_step, *, scenario_id="density"):
    """Review an exact observed prefix; missing review/incomplete evidence blocks advancement.

    review_step(arm, replicas) returns (row, outcome). Only a proven scheduling or
    service limit closes the arm; failed/inconclusive/unknown outcomes never do.
    """
    steps = _steps(steps)
    passed = []
    names = {step_name(arm, scenario_id, n) for n in steps}
    prefix = f"{arm}-{scenario_id}-"
    require(not bundle_root.exists() or all(p.name in names for p in bundle_root.iterdir() if p.name.startswith(prefix)),
            "density result is outside the frozen ladder")
    existing = [n for n in steps if (bundle_root / step_name(arm, scenario_id, n)).exists()]
    require(existing == steps[:len(existing)], "non-contiguous density results")
    for replicas in steps:
        name = step_name(arm, scenario_id, replicas)
        if not (bundle_root / name).exists():
            return passed, None, name
        row, outcome = review_step(arm, replicas)
        require(outcome in ("passed", *LIMITS), "incomplete or unreviewed step cannot define a capacity boundary")
        require(row["replicas"] == replicas, "reviewed replica count differs from frozen step")
        if outcome != "passed":
            require(replicas == existing[-1], "density evidence exists beyond first failed step")
            return passed, {"replicas": replicas, "outcome": outcome, "reasons": row["reasons"]}, None
        passed.append(row)
    return passed, None, None


def next_step(bundle_root, arms, steps, review_step, *, scenario_id="density"):
    arms, steps = list(arms), _steps(steps)
    require(arms and len(arms) == len(set(arms)), "explicit unique density arms required")
    for index, arm in enumerate(arms):
        _, _, pending = progression(bundle_root, arm, steps, review_step, scenario_id=scenario_id)
        if pending:
            require(not any((bundle_root / step_name(later, scenario_id, n)).exists()
                            for later in arms[index + 1:] for n in steps), "density arms out of order")
            return pending
    return None


# FRAMEWORK LIFT: formerly capacity_result's common-point comparison and bounds.
def capacity_result(states, baseline, candidate, *, qps_tolerance):
    """Compute two-arm tested capacity bounds, independent of workload or platform names.

    states maps arm id to the tuple returned by progression. Both complete arms
    must share a frozen ladder/profile; callers select baseline/candidate explicitly.
    """
    require(baseline != candidate and set(states) == {baseline, candidate}, "expected distinct baseline and candidate arms")
    require(0 <= qps_tolerance <= 1, "invalid QPS comparison tolerance")
    arms, anchors = {}, {}
    for arm, (rows, boundary, pending) in states.items():
        require(pending is None, f"missing density step: {pending}")
        require(boundary is None or boundary["outcome"] in LIMITS, "unproven capacity boundary")
        values = [r["replicas"] for r in rows]
        require(not rows or (values == _steps(values) and all(r["status"] == "passed" for r in rows)),
                "capacity anchors must be ascending passed steps")
        require(boundary is None or (type(boundary["replicas"]) is int and boundary["replicas"] > 0
                and (not values or boundary["replicas"] > values[-1])), "invalid adjacent capacity boundary")
        arms[arm] = {"passing_steps": [
            {"pods": r["replicas"], "success_qps": r["success_qps"], "worst_pod_p99_ms": r["worst_pod_p99_ms"]}
            for r in rows], "highest_passing_pods": rows[-1]["replicas"] if rows else None,
            "first_failed_step": boundary, "upper_bound_observed": boundary is not None}
        anchors[arm] = {r["replicas"]: r for r in rows}
        require(len(anchors[arm]) == len(rows), "duplicate passing density points")
    report = {"arms": arms, "scope": "tested density ladder and frozen SLO"}
    if not all(anchors.values()):
        return {**report, "finding": "no passing reference in one or both arms"}
    left, right = anchors[baseline], anchors[candidate]
    require(set(left) & set(right), "no common passing density step")
    shorter, longer = sorted((list(left), list(right)), key=len)
    require(shorter == longer[:len(shorter)], "capacity arms do not share the same frozen step prefix")
    for replicas in sorted(set(left) & set(right)):
        a, b = left[replicas], right[replicas]
        controls = comparison_controls(a, b, 0)
        require(controls["same_specification"] and controls["same_cluster"] and controls["same_platform"]
                and a["case"] == b["case"] and a["profile"] == b["profile"] and a["round"] == b["round"]
                and a["observed_program_sha256"] and a["observed_program_sha256"] == b["observed_program_sha256"]
                and relative_difference(a["success_qps"], b["success_qps"]) <= qps_tolerance,
                "common passing step differs in hardware, network, software, workload or delivered QPS")
    base, enhanced = arms[baseline], arms[candidate]
    extra = enhanced["highest_passing_pods"] - base["highest_passing_pods"]
    require(positive(base["highest_passing_pods"]), "positive baseline capacity required")
    if base["upper_bound_observed"] and enhanced["upper_bound_observed"]:
        report.update(extra_pods=extra, gain_ratio=extra / base["highest_passing_pods"], gain_demonstrated=extra > 0)
    elif base["upper_bound_observed"]:
        report.update(at_least_extra_pods=extra, at_least_gain_ratio=extra / base["highest_passing_pods"], gain_demonstrated=extra > 0)
    elif enhanced["upper_bound_observed"]:
        report.update(at_most_extra_pods=extra, gain_demonstrated=False)
    else:
        report["finding"] = "both arms passed the ceiling; capacity difference unresolved"
    return report
