"""Prepare single-step density runs and replay the two compression-enabled arms per language."""

import argparse
import json
from pathlib import Path
import sys

from compute_bench.common import digest, file_hash, load, quantity, relative_difference, require
from compute_bench.comparisons import comparison_controls
from compute_bench.execution import run
from compute_bench.plans import freeze, read_frozen, selected_cases
from compute_bench.results import evaluate
from qualification import (
    CASE,
    NODES,
    check_environment,
    compare as compression_result,
    expected_plan,
    read_admission,
    reviewed_evidence,
)


ARMS = ("java-compressed", "java-amplified", "go-compressed", "go-amplified")
SCENARIO = load(CASE / "plans/density.json")
STEPS = SCENARIO["replica_steps"]


def step_name(arm, replicas):
    return f"{arm}-density-{replicas}"


def run_spec(arm, replicas):
    language = arm.split("-")[0]
    return {
        "schema_version": 1,
        "plan_ref": f"../frozen/{language}-density.json",
        "environment_refs": [f"../environments/{arm}.json"],
        "profile": "qualification",
        "stop_on_incomplete": True,
        "case_filters": [{"id": "density", "node_count": 1, "replicas": replicas}],
        "output": f"../bundles/{step_name(arm, replicas)}",
    }


def density_plan(attempt, language, admission=None):
    if admission is None:
        plan = read_frozen(attempt / "frozen" / f"{language}.json")["plan"]
    else:
        _, plan = expected_plan(attempt, f"{language}-compressed", admission)
    return {**plan, "scenarios": [SCENARIO]}


def save_new(path, value):
    if path.exists():
        require(load(path) == value, f"existing input differs: {path.name}")
        return
    with path.open("x") as out:
        json.dump(value, out, indent=2)
        out.write("\n")


def prepare(attempt):
    for language in ("java", "go"):
        plan = density_plan(attempt, language)
        bound = attempt / "bound" / f"{language}-density.json"
        frozen = attempt / "frozen" / bound.name
        save_new(bound, plan)
        if not frozen.exists():
            freeze(bound, frozen)
        require(read_frozen(frozen)["plan"] == plan, "existing density plan differs")
    for arm in ARMS:
        for replicas in STEPS:
            name = step_name(arm, replicas)
            save_new(attempt / "specs" / f"{name}.json", run_spec(arm, replicas))
    return {"prepared_steps": len(ARMS) * len(STEPS)}


def check_binding(environment, arm, admission):
    check_environment(environment, arm, admission)
    require(digest(environment) == admission["density_environment_sha256"][arm], "density binding changed")
    node = environment["nodes"][0]
    annotations = node["annotations"]
    ratio = 2 if arm.endswith("-amplified") else 1
    require(
        all(float(annotations.get(f"expansion.scheduling.crane.io/{r}", 1)) == ratio for r in ("cpu", "memory")),
        "observed expansion ratios differ from arm",
    )
    require(
        all(
            node["feature_checks"].get(k) is True
            for k in (
                "native",
                "compression",
                "kernel_compression",
                "qos_agent",
                "scheduler",
                "cpu_ratio",
                "memory_ratio",
            )
        ),
        "node feature evidence incomplete",
    )
    require(
        quantity(node["capacity"]["memory"]) * 9 // 10 == int(SCENARIO["memory_budget"]),
        "physical memory differs from the approved budget",
    )


def measured(attempt, arm, replicas, admission):
    name = step_name(arm, replicas)
    bundle = attempt / "bundles" / name
    verdict = evaluate(bundle)
    plan = density_plan(attempt, arm.split("-")[0], admission)
    spec = run_spec(arm, replicas)
    require(
        load(bundle / "run.json") == spec and verdict["plan_sha256"] == digest(plan) and len(verdict["trials"]) == 1,
        "unexpected sealed density input",
    )
    row = verdict["trials"][0]
    require(
        row["case"] == selected_cases(plan, filters=spec["case_filters"])[0]
        and row["round"] == 1
        and row["group"] == arm.split("-", 1)[1]
        and row["profile"] == {**plan["profiles"]["qualification"], "name": "qualification"},
        "unexpected density trial",
    )
    trial = bundle / load(bundle / "execution.json")["trials"][0]["path"]
    check_binding(load(trial / "environment.json"), arm, admission)
    record = load(trial / "trial.json")
    pods = load(trial / "pods-after.json")
    uids = {p["metadata"]["uid"] for p in pods}
    require(
        len(uids) == len(pods) == replicas and all(p["spec"].get("nodeName") in (None, NODES[arm]) for p in pods),
        "unverified Pod set or placement",
    )
    cleanup = load(trial / "cleanup.json")
    require(
        not record.get("capture_error")
        and not record.get("safety_stop")
        and record["cleanup_incomplete"] is False
        and cleanup
        and all(obj.get("deleted") for obj in cleanup),
        "unsafe termination or incomplete cleanup",
    )
    if verdict["status"] == "passed":
        require(all(p["spec"].get("nodeName") == NODES[arm] for p in pods), "incomplete placement")
        outcome = "passed"
    elif verdict["status"] == "failed" and record["execution_status"] == "capacity_failed":
        outcome = "scheduling_limit"
    elif verdict["status"] == "failed" and row.get("density_limit_reasons"):
        outcome = "service_limit"
    else:
        raise ValueError(f"{name}: stop and retain evidence: {row['reasons']}")
    return row, outcome, uids


def reviewed(attempt, arm, replicas, admission):
    name = step_name(arm, replicas)
    row, outcome, uids = measured(attempt, arm, replicas, admission)
    review = load(attempt / "reviews" / f"{name}.json")
    reviewed_evidence(attempt, review)
    ratio = 2 if arm.endswith("-amplified") else 1
    require(
        review["bundle_sha256"] == file_hash(attempt / "bundles" / name / "manifest.json")
        and sorted(review["pod_uids"]) == sorted(uids)
        and review["outcome"] == outcome
        and review["component_digests"] == admission["component_digests"]
        and review["observed_ratios"] == {"cpu": ratio, "memory": ratio},
        "platform review differs from sealed density step",
    )
    return row, outcome


def progression(attempt, arm, admission):
    passed = []
    existing = [n for n in STEPS if (attempt / "bundles" / step_name(arm, n)).exists()]
    require(existing == STEPS[: len(existing)], "non-contiguous density results")
    for replicas in STEPS:
        name = step_name(arm, replicas)
        if not (attempt / "bundles" / name).exists():
            return passed, None, name
        row, outcome = reviewed(attempt, arm, replicas, admission)
        if outcome != "passed":
            require(replicas == existing[-1], "density evidence exists beyond first failed step")
            return passed, {"replicas": replicas, "outcome": outcome, "reasons": row["reasons"]}, None
        passed.append(row)
    return passed, None, None


def capacity_result(attempt, language, admission):
    result = {}
    anchors = []
    for group in ("compressed", "amplified"):
        rows, boundary, pending = progression(attempt, f"{language}-{group}", admission)
        require(pending is None, f"missing density step: {pending}")
        anchors.append(rows)
        result[group] = {
            "passing_steps": [
                {"pods": r["replicas"], "success_qps": r["success_qps"], "worst_pod_p99_ms": r["worst_pod_p99_ms"]}
                for r in rows
            ],
            "highest_passing_pods": rows[-1]["replicas"] if rows else None,
            "first_failed_step": boundary,
            "upper_bound_observed": boundary is not None,
        }
    if not all(anchors):
        return {"language": language, "arms": result, "finding": "no passing reference in one or both arms"}
    tolerance = density_plan(attempt, language, admission)["acceptance"]["qps_comparison_tolerance"]
    for left, right in zip(*anchors):
        controls = comparison_controls(left, right, 0)
        require(
            controls["same_specification"]
            and controls["same_cluster"]
            and controls["same_platform"]
            and left["observed_program_sha256"]
            and left["observed_program_sha256"] == right["observed_program_sha256"]
            and relative_difference(left["success_qps"], right["success_qps"]) <= tolerance,
            "common passing step differs in hardware, network, software, workload or delivered QPS",
        )
    base, amp = result["compressed"], result["amplified"]
    report = {"language": language, "arms": result, "scope": "single-node tested ladder and frozen SLO"}
    if base["upper_bound_observed"] and amp["upper_bound_observed"]:
        extra = amp["highest_passing_pods"] - base["highest_passing_pods"]
        report.update(extra_pods=extra, gain_ratio=extra / base["highest_passing_pods"], gain_demonstrated=extra > 0)
    elif base["upper_bound_observed"]:
        extra = amp["highest_passing_pods"] - base["highest_passing_pods"]
        report.update(
            at_least_extra_pods=extra,
            at_least_gain_ratio=extra / base["highest_passing_pods"],
            gain_demonstrated=extra > 0,
        )
    elif amp["upper_bound_observed"]:
        report.update(
            at_most_extra_pods=amp["highest_passing_pods"] - base["highest_passing_pods"], gain_demonstrated=False
        )
    else:
        report["finding"] = "both arms passed the ceiling; capacity difference unresolved"
    return report


def next_item(attempt, admission):
    for language in ("java", "go"):
        compression_result(attempt, language, admission)
    for arm in ARMS:
        _, _, pending = progression(attempt, arm, admission)
        if pending:
            return pending
        if arm.endswith("-amplified"):
            capacity_result(attempt, arm.split("-")[0], admission)
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "next", "run-one", "verify-item", "compare"))
    parser.add_argument("attempt", type=Path)
    parser.add_argument("selection", nargs="?")
    args = parser.parse_args()
    attempt = args.attempt.resolve()
    require(attempt.parent == CASE / ".artifacts" / "attempts" and attempt.is_dir(), "invalid attempt directory")
    if args.action == "prepare":
        return prepare(attempt)
    admission = read_admission(attempt)
    if args.action == "next":
        return {"next": next_item(attempt, admission)}
    if args.action == "compare":
        require(args.selection in ("java", "go"), "select java or go")
        return capacity_result(attempt, args.selection, admission)
    items = {step_name(a, n): (a, n) for a in ARMS for n in STEPS}
    require(args.selection in items, "unknown density step")
    arm, replicas = items[args.selection]
    if args.action == "verify-item":
        row, outcome = reviewed(attempt, arm, replicas, admission)
        return {"step": args.selection, "outcome": outcome, "trial": row}
    require(next_item(attempt, admission) == args.selection, "step out of order or arm already closed")
    path = attempt / "specs" / f"{args.selection}.json"
    spec = run_spec(arm, replicas)
    require(
        load(path) == spec
        and read_frozen(path.parent / spec["plan_ref"])["plan"] == density_plan(attempt, arm.split("-")[0], admission),
        "density run binding differs",
    )
    check_binding(load(path.parent / spec["environment_refs"][0]), arm, admission)
    run(path)
    _, outcome, _ = measured(attempt, arm, replicas, admission)
    return {"step": args.selection, "outcome": outcome, "platform_review": "pending"}


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False, indent=2))
    except (ValueError, KeyError, TypeError, OSError) as error:
        sys.exit(f"density: {error}")
