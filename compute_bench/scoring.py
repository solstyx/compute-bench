"""Offline, workload-specific worker selection from verified evidence bundles."""

import csv
import html
import itertools
import json
import math
from pathlib import Path
import statistics

from .common import digest, exact_round_coverage, finite, load, relative_difference, require, write
from .comparisons import comparison_controls
from .plans import cases as expanded_cases
from .results import evaluate
from .workloads import owned


# Direction is part of the scoring contract, not a user-controlled interpretation.
METRICS = {
    "capacity_qps": "higher",
    "p99_ms": "lower",
    "memory_gib": "lower",
    "cpu_seconds_per_1000": "lower",
    "repeat_p99_cv": "lower",
    "long_p99_ratio": "lower",
    "cost_per_million": "lower",
    "ready_seconds": "lower",
}


def validate_policy(policy):
    require(policy.get("schema_version") == 1 and policy.get("id") and policy.get("currency"), "invalid scoring policy")
    require(type(policy.get("calibrated")) is bool, "policy.calibrated must be explicit")
    require(policy.get("fixed_case") and policy.get("density_case"), "scoring case IDs required")
    require(policy["fixed_case"] != policy["density_case"], "scoring case IDs must differ")
    require(set(policy["metrics"]) == set(METRICS), "scoring policy must define exactly the supported metrics")
    for name, direction in METRICS.items():
        item = policy["metrics"][name]
        require(finite(item["weight"]) and item["weight"] >= 0, f"invalid weight: {name}")
        require(all(finite(item[k]) and item[k] >= 0 for k in ("good", "bad")), f"invalid anchors: {name}")
        require(
            item["good"] > item["bad"] if direction == "higher" else item["good"] < item["bad"],
            f"anchors contradict metric direction: {name}",
        )
    require(math.isclose(sum(m["weight"] for m in policy["metrics"].values()), 100), "weights must sum to 100")
    return policy


def metric_score(value, anchors):
    """Frozen absolute anchors keep scores independent of competing candidates."""
    require(finite(value) and value >= 0, "metric must be finite and nonnegative")
    return 100 * max(0.0, min(1.0, (value - anchors["bad"]) / (anchors["good"] - anchors["bad"])))


def components(values, policy):
    result = {}
    for name, anchors in policy["metrics"].items():
        value = values.get(name)
        result[name] = {
            **anchors,
            "value": value,
            "score": metric_score(value, anchors) if finite(value) and value >= 0 else None,
        }
    active = [item for item in result.values() if item["weight"] > 0]
    coverage = sum(item["weight"] for item in active if item["score"] is not None) / 100
    total = None
    if all(item["score"] is not None for item in active):
        total = (
            0.0
            if any(item["score"] == 0 for item in active)
            else 100 * math.exp(sum(item["weight"] / 100 * math.log(item["score"] / 100) for item in active))
        )
    return result, coverage, total


def _rounds(items, profile, reasons, *, density=False):
    """Reject missing/duplicate rounds and short tests, including relabelled smoke."""
    if not items:
        reasons.append(f"missing {profile} trials")
        return False
    count = items[0]["profile"]["rounds"]
    minimum_rounds, minimum_seconds = (3, 1800) if profile == "formal" else (1, 28800)
    valid = (
        type(count) is int
        and count >= minimum_rounds
        and exact_round_coverage((t["round"] for t in items), count)
        and all(
            t["profile"]["name"] == profile
            and t["profile"]["rounds"] == count
            and t["profile"]["duration_seconds"] >= minimum_seconds
            and (
                (finite(t.get("measurement_seconds")) and t["measurement_seconds"] >= minimum_seconds)
                or (density and t["status"] == "failed" and "scheduler resource capacity exhausted" in t["reasons"])
            )
            for t in items
        )
    )
    if not valid:
        reasons.append(f"{profile}: incomplete rounds or insufficient measurement duration")
    return valid


def _select(verdict, candidate, case):
    return [
        t
        for t in verdict["trials"]
        if t["environment"] == candidate["environment"] and t["group"] == candidate["group"] and t["case"]["id"] == case
    ]


def decision_checks(results, policy):
    """Show dominance and one-at-a-time weight sensitivity, not statistical certainty."""
    eligible = [r for r in results if r["score"] is not None]
    active = [k for k, m in policy["metrics"].items() if m["weight"] > 0]
    ranges = {
        r["id"]: {"score_min": r["score"], "score_max": r["score"], "rank_min": r["rank"], "rank_max": r["rank"]}
        for r in eligible
    }
    for candidate in eligible:
        dominated = []
        for other in eligible:
            if other is candidate:
                continue
            differences = [
                (other["components"][k]["value"] - candidate["components"][k]["value"])
                * (1 if METRICS[k] == "higher" else -1)
                for k in active
            ]
            if all(d >= 0 for d in differences) and any(d > 0 for d in differences):
                dominated.append(other["id"])
        candidate["pareto_dominated_by"] = dominated
    for metric in active:
        for factor in (0.8, 1.2):
            weights = {k: m["weight"] * (factor if k == metric else 1) for k, m in policy["metrics"].items()}
            denominator = sum(weights.values())
            variant = {
                "metrics": {k: {**m, "weight": weights[k] * 100 / denominator} for k, m in policy["metrics"].items()}
            }
            scores = {
                r["id"]: components({k: m["value"] for k, m in r["components"].items()}, variant)[2] for r in eligible
            }
            for name, value in scores.items():
                rank = 1 + sum(s > value and not math.isclose(s, value, abs_tol=1e-9) for s in scores.values())
                bounds = ranges[name]
                bounds["score_min"] = min(bounds["score_min"], value)
                bounds["score_max"] = max(bounds["score_max"], value)
                bounds["rank_min"] = min(bounds["rank_min"], rank)
                bounds["rank_max"] = max(bounds["rank_max"], rank)
    return {
        "method": "one active weight at a time +/-20%, renormalized; not a confidence interval",
        "scenarios": len(active) * 2,
        "ranges": ranges,
    }


def _candidate(candidate, policy, plan, formal, long):
    reasons, failures, values = [], [], {}
    fixed = _select(formal, candidate, policy["fixed_case"])
    density = _select(formal, candidate, policy["density_case"])
    steady = _select(long, candidate, policy["fixed_case"]) if long else []
    fixed_complete = _rounds(fixed, "formal", reasons)
    if any(t["status"] == "failed" for t in fixed):
        failures.append("fixed-load SLO/resource/lifecycle gate failed")
    if any(t["status"] == "inconclusive" for t in fixed + density):
        reasons.append("selected trial has inconclusive evidence")
    # Capacity failures above the verified frontier are valid experimental outcomes.
    selected = fixed + density
    passed = [t for t in selected if t["status"] == "passed"]
    if any(t.get("node_count") != 1 or t["case"].get("node_count", 1) != 1 for t in passed):
        reasons.append("worker scoring requires single-node trials")
    fingerprints = {t["scoring_node_sha256"] for t in selected if t.get("scoring_node_sha256")}
    workers = {t["scoring_node_uid"] for t in selected if t.get("scoring_node_uid")}
    if len(fingerprints) != 1 or len(workers) != 1 or any(not t.get("scoring_node_uid") for t in selected):
        reasons.append("selected trials must describe the same worker identity and configuration")

    if fixed_complete and all(t["status"] == "passed" for t in fixed):
        latency = [t["worst_pod_p99_ms"] for t in fixed]
        if all(finite(x) and x > 0 for x in latency):
            values["p99_ms"] = max(latency)
            values["repeat_p99_cv"] = statistics.stdev(latency) / statistics.mean(latency)
        for name, field, divisor in (
            ("memory_gib", "physical_memory_p95", 1024**3),
            ("cpu_seconds_per_1000", "node_cpu_seconds_per_1000_success", 1),
            ("ready_seconds", "ready_seconds", 1),
        ):
            readings = [t.get(field) for t in fixed]
            if all(finite(x) and x >= 0 for x in readings):
                values[name] = max(readings) / divisor

    scenario = next(s for s in plan["scenarios"] if s.get("id") == policy["density_case"])
    steps = sorted(scenario.get("replica_steps", [scenario.get("replicas", 1)]))
    frontier = None
    contiguous = True
    for replicas in steps:
        trials = [t for t in density if t["replicas"] == replicas]
        complete = _rounds(trials, "formal", reasons, density=True)
        if complete and all(t["status"] == "passed" for t in trials):
            if not contiguous:
                reasons.append("nonmonotonic density results require a retest")
            frontier = replicas
            values["capacity_qps"] = min(t["success_qps"] for t in trials)
        else:
            contiguous = False
    if frontier is None and any(t["status"] == "failed" for t in density):
        failures.append("no density step passed the admission gates")

    fixed_qps = [t["success_qps"] for t in fixed if t["status"] == "passed"]
    tolerance = plan["acceptance"]["qps_comparison_tolerance"]
    if fixed_qps and relative_difference(min(fixed_qps), max(fixed_qps)) > tolerance:
        reasons.append("fixed-load successful QPS differs beyond the frozen tolerance")
    benchmark_reasons = sorted(set(failures + reasons))
    benchmark_status = "failed" if failures else "inconclusive" if reasons else "passed"
    long_reasons = []
    long_complete = False
    if policy["metrics"]["long_p99_ratio"]["weight"] > 0 or steady:
        long_complete = _rounds(steady, "long", long_reasons)
        if long_complete and all(t["status"] == "passed" for t in steady) and values.get("p99_ms"):
            if all(finite(t.get("worst_pod_p99_ms")) and t["worst_pod_p99_ms"] > 0 for t in steady):
                values["long_p99_ratio"] = max(t["worst_pod_p99_ms"] for t in steady) / statistics.median(
                    t["worst_pod_p99_ms"] for t in fixed
                )
    qps = [t["success_qps"] for t in fixed + steady if t["status"] == "passed"]
    if qps and relative_difference(min(qps), max(qps)) > tolerance:
        long_reasons.append("fixed-load successful QPS differs beyond the frozen tolerance")
    if any(
        t.get("scoring_node_uid") not in workers or t.get("scoring_node_sha256") not in fingerprints for t in steady
    ):
        long_reasons.append("long test worker identity/configuration differs from formal evidence")
    if any(t["status"] == "inconclusive" for t in steady):
        long_reasons.append("long trial has inconclusive evidence")
    if any(t["status"] == "failed" for t in steady):
        failures.append("long fixed-load SLO/resource/lifecycle gate failed")
    long_status = (
        "not_provided"
        if not steady
        else "failed"
        if any(t["status"] == "failed" for t in steady)
        else ("passed" if long_complete and not long_reasons else "inconclusive")
    )
    reasons.extend(long_reasons)
    price = candidate.get("cost_per_node_hour")
    if price is not None:
        require(finite(price) and price > 0 and candidate.get("price_basis"), "positive cost and price_basis required")
        if values.get("capacity_qps", 0) > 0:
            values["cost_per_million"] = price * 1e6 / (3600 * values["capacity_qps"])
    detail, coverage, total = components(values, policy)
    missing = [name for name, item in detail.items() if item["weight"] > 0 and item["score"] is None]
    reasons.extend(f"missing scoring metric: {name}" for name in missing)
    if not policy["calibrated"]:
        reasons.append("example anchors have not been calibrated")
    status = "failed" if failures else "inconclusive" if reasons else "passed"
    return {
        "id": candidate["id"],
        "environment": candidate["environment"],
        "group": candidate["group"],
        "status": status,
        "benchmark_status": benchmark_status,
        "benchmark_reasons": benchmark_reasons,
        "long_stability_status": long_status,
        "pricing_status": "provided" if price is not None else "not_provided",
        "reasons": sorted(set(failures + reasons)),
        "score": total if status == "passed" else None,
        "coverage": coverage,
        "rank": None,
        "components": detail,
        "max_verified_replicas": frontier,
        "frontier_censored": frontier == max(steps),
        "capacity_scope": "tested density steps; not an estimated maximum",
        "worker_uids": sorted(workers),
        "price_basis": candidate.get("price_basis"),
        "cost_per_node_hour": price,
        "measurements": [
            {
                k: t.get(k)
                for k in (
                    "id",
                    "round",
                    "case",
                    "profile",
                    "measurement_seconds",
                    "status",
                    "reasons",
                    "node_count",
                    "node_shapes",
                    "comparison_environment",
                    "success_qps",
                    "physical_memory_p95",
                    "node_cpu_seconds_per_1000_success",
                    "worst_pod_p99_ms",
                )
            }
            for t in selected
        ],
    }


def technical_comparisons(results, policy, plan):
    """Unweighted, symmetric evidence; missing price/long data cannot erase a measured contrast."""
    comparisons = []
    for a, b in itertools.combinations(results, 2):
        comparison = {"a": a["id"], "b": b["id"], "status": "inconclusive", "reasons": []}
        comparisons.append(comparison)
        if any(c["benchmark_status"] != "passed" for c in (a, b)):
            comparison["reasons"].append("formal benchmark admission incomplete; consult per-trial measurements")
            continue
        rows = [[t for t in c["measurements"] if t["case"]["id"] == policy["fixed_case"]] for c in (a, b)]
        profiles = {digest(t["profile"]) for group in rows for t in group}
        shapes = [t.get("node_shapes") or [] for group in rows for t in group]
        if len(profiles) != 1 or any(len(s) != 1 for s in shapes):
            comparison["reasons"].append("measurement profile or single-node hardware shape is not comparable")
            continue
        reference = shapes[0][0]
        paired = list(zip(*(sorted(group, key=lambda t: t["round"]) for group in rows)))
        control_evidence = [
            comparison_controls(x, y, plan["acceptance"]["memory_comparison_tolerance"]) for x, y in paired
        ]
        same_specification = all(item["same_specification"] for item in control_evidence)
        comparison["comparison_level"] = "same_specification" if same_specification else "descriptive"
        comparison["control_evidence"] = control_evidence
        comparison["reasons"] = sorted({reason for item in control_evidence for reason in item["reasons"]})
        changes = {}
        for name, field in (
            ("memory", "physical_memory_p95"),
            ("cpu", "node_cpu_seconds_per_1000_success"),
            ("p99", "worst_pod_p99_ms"),
        ):
            if all(finite(x.get(field)) and x[field] > 0 and finite(y.get(field)) and y[field] >= 0 for x, y in paired):
                ratios = [y[field] / x[field] - 1 for x, y in paired]
                changes[name] = {
                    "b_vs_a_change_ratio": statistics.median(ratios),
                    "observed_range": [min(ratios), max(ratios)],
                    "round_changes": [
                        {"round": x["round"], "a": x[field], "b": y[field], "change_ratio": ratio}
                        for (x, y), ratio in zip(paired, ratios)
                    ],
                }
        comparison.update(
            status="comparable",
            changes=changes,
            controls={
                "fixed_case": policy["fixed_case"],
                "fixed_replicas": rows[0][0]["case"]["replicas"],
                "fixed_target_qps": rows[0][0]["case"]["target_qps"],
                "fixed_qps_scope": rows[0][0]["case"]["qps_scope"],
                "measurement_profile": rows[0][0]["profile"],
                "cpu_memory_architecture": reference,
                "density_case": next(s for s in plan["scenarios"] if s.get("id") == policy["density_case"]),
            },
            verified_pods_a=a["max_verified_replicas"],
            verified_pods_b=b["max_verified_replicas"],
            verified_density_change_ratio=b["max_verified_replicas"] / a["max_verified_replicas"] - 1,
            frontier_censored_a=a["frontier_censored"],
            frontier_censored_b=b["frontier_censored"],
            scope="same frozen physical budget; verified steps, not true capacity or matched actual memory",
            interpretation="same frozen business; range is not a confidence interval. "
            "Observed CPU model/count and OS-visible RAM do not prove identical physical hosts. "
            "The network path is declared, not measured; neither tier is single-factor attribution.",
        )
    return comparisons


def score(spec_path):
    spec_path = Path(spec_path).resolve()
    spec = load(spec_path)
    require(spec.get("schema_version") == 1 and spec.get("currency"), "scoring schema and currency required")
    policy = validate_policy(load(spec_path.parent / spec["policy"]))
    require(spec["currency"] == policy["currency"], "cost currency must match calibrated policy anchors")
    candidates = spec["candidates"]
    require(candidates and len({c["id"] for c in candidates}) == len(candidates), "unique candidate IDs required")
    evidence = {}
    for candidate in candidates:
        for field in ("formal_bundle", "long_bundle"):
            if not candidate.get(field):
                continue
            path = (spec_path.parent / candidate[field]).resolve()
            if path in evidence:
                continue
            verdict = evaluate(path)  # Recompute from sealed raw evidence, never trust an exported verdict.
            plan = load(path / "frozen-plan.json")["plan"]
            planned_cases = {digest(case) for case in expanded_cases(plan)}
            require(owned(plan["workload"]["deployment"]), "scoring requires a frozen owned workload")
            for selector, kind in (("fixed_case", "fixed_qps"), ("density_case", "density")):
                cases = [s for s in plan["scenarios"] if s.get("id") == policy[selector]]
                require(len(cases) == 1 and cases[0]["kind"] == kind, f"ambiguous or absent scoring case: {selector}")
                require(
                    len(cases[0].get("replica_steps", [cases[0].get("replicas", 1)])) == 1
                    if kind == "fixed_qps"
                    else True,
                    "fixed scoring case must have exactly one replica setting",
                )
                require(cases[0].get("node_count", 1) == 1, "scoring case must allow exactly one node")
            for row, entry in zip(verdict["trials"], load(path / "execution.json")["trials"]):
                require(digest(row["case"]) in planned_cases, "trial case differs from the frozen scenario")
                directory = path / entry["path"]
                trial = load(directory / "trial.json")
                environment = load(directory / "environment.json")
                eligible = trial["eligible_nodes"]
                if len(eligible) == 1:
                    node = next(n for n in environment["nodes"] if n["name"] == eligible[0])
                    if row["status"] == "passed":
                        require(
                            set(row["metrics"]["nodes"]) == set(eligible), "observed node differs from eligible worker"
                        )
                    row["scoring_node_uid"] = node["uid"]
                    row["scoring_node_sha256"] = digest(
                        {
                            "cluster_uid": environment["cluster_uid"],
                            "platform": environment["platform"],
                            "node": {
                                k: node.get(k)
                                for k in ("uid", "capacity", "allocatable", "node_info", "expected_features")
                            },
                            "platform_policies": environment.get("platform_policies"),
                        }
                    )
            evidence[path] = {
                "verdict": verdict,
                "plan": plan,
                "manifest_sha256": digest(load(path / "manifest.json")),
                "run_error": (path / "run-error.json").exists(),
            }
    require(evidence, "formal evidence bundles required")
    plans = {e["verdict"]["plan_sha256"] for e in evidence.values()}
    require(len(plans) == 1, "candidates must share the same frozen workload, SLO and test plan")
    results, comparison_qps = [], []
    for candidate in candidates:
        formal = evidence[(spec_path.parent / candidate["formal_bundle"]).resolve()]
        long = (
            evidence[(spec_path.parent / candidate["long_bundle"]).resolve()] if candidate.get("long_bundle") else None
        )
        result = _candidate(candidate, policy, formal["plan"], formal["verdict"], long["verdict"] if long else None)
        if formal["run_error"] or (long and long["run_error"]):
            result.update(status="inconclusive", score=None)
            result["reasons"].append("source run did not complete")
        if formal["run_error"]:
            result["benchmark_status"] = "inconclusive"
            result["benchmark_reasons"].append("source run did not complete")
        if long and long["run_error"]:
            result["long_stability_status"] = "inconclusive"
        if result["benchmark_status"] == "passed":
            comparison_qps.extend(t["success_qps"] for t in _select(formal["verdict"], candidate, policy["fixed_case"]))
        results.append(result)
    tolerance = next(iter(evidence.values()))["plan"]["acceptance"]["qps_comparison_tolerance"]
    if comparison_qps and relative_difference(min(comparison_qps), max(comparison_qps)) > tolerance:
        for result in results:
            if result["benchmark_status"] == "passed":
                result.update(
                    status="failed" if result["status"] == "failed" else "inconclusive",
                    score=None,
                    benchmark_status="inconclusive",
                )
                result["reasons"].append("cross-candidate successful QPS differs beyond the frozen tolerance")
                result["benchmark_reasons"].append("cross-candidate successful QPS differs beyond the frozen tolerance")
    ranked = sorted((r for r in results if r["score"] is not None), key=lambda r: (-r["score"], r["id"]))
    previous, rank = None, 0
    for position, result in enumerate(ranked, 1):
        if previous is None or not math.isclose(result["score"], previous, abs_tol=1e-9):
            rank = position
        result["rank"], previous = rank, result["score"]
    checks = decision_checks(results, policy)
    return {
        "schema_version": 1,
        "status": "inconclusive"
        if any(r["status"] == "inconclusive" for r in results)
        else "failed"
        if any(r["status"] == "failed" for r in results)
        else "passed",
        "policy_sha256": digest(policy),
        "policy": policy,
        "spec_sha256": digest(spec),
        "spec": spec,
        "plan_sha256": next(iter(plans)),
        "currency": spec["currency"],
        "candidates": results,
        "decision_checks": checks,
        "technical_comparisons": technical_comparisons(results, policy, next(iter(evidence.values()))["plan"]),
        "evidence": [{"bundle": str(p), "manifest_sha256": e["manifest_sha256"]} for p, e in evidence.items()],
        "qualification": "controlled single-worker benchmark; long test covers fixed load, not density frontier",
    }


def report_scores(spec_path, output):
    output = Path(output).resolve()
    spec_path = Path(spec_path).resolve()
    spec = load(spec_path)
    for candidate in spec["candidates"]:
        for key in ("formal_bundle", "long_bundle"):
            if candidate.get(key):
                require(
                    not output.is_relative_to((spec_path.parent / candidate[key]).resolve()),
                    "score output must be outside evidence bundles",
                )
    require(not output.exists(), "score output directory already exists")
    value = score(spec_path)
    output.mkdir(parents=True)
    write(output / "scores.json", value)
    columns = [
        "id",
        "benchmark_status",
        "long_stability_status",
        "pricing_status",
        "status",
        "score",
        "rank",
        "coverage",
        "max_verified_replicas",
    ]
    metric_columns = [f"{key}_{field}" for key in METRICS for field in ("value", "score")]
    flat = [
        {**r, **{f"{key}_{field}": r["components"][key][field] for key in METRICS for field in ("value", "score")}}
        for r in value["candidates"]
    ]
    with (output / "scores.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns + metric_columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(flat)

    def display(number):
        return f"{number:.4g}" if finite(number) else "unavailable"

    def percent(number):
        return f"{number:+.1%}" if finite(number) else "未评估"

    comparison_rows = []
    for comparison in value["technical_comparisons"]:
        changes = comparison.get("changes", {})
        memory = changes.get("memory", {}).get("b_vs_a_change_ratio")
        comparison_rows.append(
            {
                "a": comparison["a"],
                "b": comparison["b"],
                "status": comparison["status"],
                "comparison_level": comparison.get("comparison_level", "unavailable"),
                "control_notes": "; ".join(comparison["reasons"]),
                "memory_saving_ratio": -memory if finite(memory) else None,
                "memory_saving_observed_range": str([-v for v in reversed(changes["memory"]["observed_range"])])
                if "memory" in changes
                else "",
                "cpu_change_ratio": changes.get("cpu", {}).get("b_vs_a_change_ratio"),
                "p99_change_ratio": changes.get("p99", {}).get("b_vs_a_change_ratio"),
                "verified_density_change_ratio": comparison.get("verified_density_change_ratio"),
                "scope": comparison.get("scope", "; ".join(comparison["reasons"])),
                "frontier_censored_a": comparison.get("frontier_censored_a"),
                "frontier_censored_b": comparison.get("frontier_censored_b"),
            }
        )
    comparison_columns = [
        "a",
        "b",
        "status",
        "comparison_level",
        "control_notes",
        "memory_saving_ratio",
        "memory_saving_observed_range",
        "cpu_change_ratio",
        "p99_change_ratio",
        "verified_density_change_ratio",
        "scope",
        "frontier_censored_a",
        "frontier_censored_b",
    ]
    with (output / "comparisons.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=comparison_columns)
        writer.writeheader()
        writer.writerows(comparison_rows)
    comparisons_html = "".join(
        "<tr>"
        + "".join(
            "<td>" + html.escape(percent(r[k]) if k.endswith("_ratio") else str(r[k])) + "</td>"
            for k in comparison_columns
        )
        + "</tr>"
        for r in comparison_rows
    )
    measurement_columns = [
        "candidate",
        "trial",
        "case",
        "replicas",
        "round",
        "profile",
        "seconds",
        "status",
        "success_qps",
        "physical_memory_gib",
        "worst_pod_p99_ms",
        "cpu_seconds_per_1000",
        "reasons",
    ]
    measurements = [
        {
            "candidate": c["id"],
            "trial": t["id"],
            "case": t["case"]["id"],
            "replicas": t["case"]["replicas"],
            "round": t["round"],
            "profile": t["profile"]["name"],
            "seconds": t["measurement_seconds"],
            "status": t["status"],
            "success_qps": t["success_qps"],
            "physical_memory_gib": t["physical_memory_p95"] / 1024**3 if finite(t["physical_memory_p95"]) else None,
            "worst_pod_p99_ms": t["worst_pod_p99_ms"],
            "cpu_seconds_per_1000": t["node_cpu_seconds_per_1000_success"],
            "reasons": "; ".join(t["reasons"]),
        }
        for c in value["candidates"]
        for t in c["measurements"]
    ]
    with (output / "measurements.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=measurement_columns)
        writer.writeheader()
        writer.writerows(measurements)
    measurements_html = "".join(
        "<tr>" + "".join("<td>" + html.escape(str(r[k])) + "</td>" for k in measurement_columns) + "</tr>"
        for r in measurements
    )
    rows = "".join(
        "<tr>"
        + "".join(f"<td>{html.escape(str(r[k]))}</td>" for k in columns)
        + "".join(
            f"<td>{display(r['components'][key]['value'])}<br>score: {display(r['components'][key]['score'])}</td>"
            for key in METRICS
        )
        + "</tr>"
        for r in value["candidates"]
    )
    detail = html.escape(json.dumps(value, ensure_ascii=False, indent=2))
    (output / "scores.html").write_text(
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>Worker benchmark evidence</title>'
        "<style>body{font:15px system-ui;margin:2rem}table{border-collapse:collapse;display:block;overflow:auto}td,th{border:1px solid #ccc;"
        "padding:.4rem}pre{white-space:pre-wrap}</style><h1>Worker 节点实测对照报告</h1>"
        "<p>技术对照、长稳和价格分别报告。缺少后两项不否定已验证的技术差异；缺少必要证据时，完整总分和排名保留为空。"
        "差异按 B 相对 A 展示，同时保留优势和代价；实测范围不是置信区间，也不构成压缩因果证明。"
        "最高密度档仍通过时，只能报告已验证档位差异。冒烟测量保留在逐轮数据中，不发布正式收益。</p>"
        "<h2>已验证技术对照（不依赖价格与长稳，不使用评分权重）</h2><table><tr>"
        + "".join(f"<th>{c}</th>" for c in comparison_columns)
        + "</tr>"
        + comparisons_html
        + "</table>"
        + "<h2>分项证据与完整选型资格</h2><table><tr>"
        + "".join(f"<th>{c}</th>" for c in columns + list(METRICS))
        + "</tr>"
        + rows
        + "</table><h2>逐轮原始汇总（含未达标档位和冒烟结果）</h2><table><tr>"
        + "".join(f"<th>{c}</th>" for c in measurement_columns)
        + "</tr>"
        + measurements_html
        + "</table><details><summary>Components, admission reasons, sensitivity, policy and evidence</summary><pre>"
        + detail
        + "</pre></details></html>"
    )
    return value
