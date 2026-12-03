"""Pairwise comparisons, single-factor feature effects and verified frontiers.

Everything here works on assessed trial rows; nothing reads raw evidence. Which
node-type features exist and which may be isolated as an effect come from the
environment usage face published by the adapter.
"""

from collections import defaultdict
import itertools

from .common import digest, exact_round_coverage, positive, relative_difference
from . import scenarios
from .workloads import owned


def comparison_controls(a, b, memory_tolerance):
    """Separate observed node shape from software and the declared network path."""
    ea, eb = (item.get("comparison_environment") or {} for item in (a, b))
    paths = [e.get("network_path") for e in (ea, eb)]
    hardware_fields = ("architecture", "cpu_model")
    software_fields = ("os_image", "kernel", "container_runtime", "kubelet")
    kind_a, kind_b = ((item.get("node_type") or {}).get("kind") for item in (a, b))
    checks = {
        "same_node_kind": kind_a == kind_b,
        "same_cluster": bool(ea.get("cluster_uid") and ea["cluster_uid"] == eb.get("cluster_uid")),
        "same_platform": bool(ea.get("platform") and ea["platform"] == eb.get("platform")),
        "same_network_path": all(isinstance(path, str) and path.strip() for path in paths) and paths[0] == paths[1],
    }
    nodes = [item.get("node_shapes") or [] for item in (a, b)]

    def shape(rows):
        values = []
        for n in rows:
            capacity = n.get("cpu_logical_count")
            memory = n.get("physical_memory_bytes")
            if (
                not positive(capacity)
                or int(capacity) != capacity
                or not positive(memory)
                or not all(isinstance(n.get(k), str) and n[k].strip() for k in hardware_fields)
            ):
                return []
            values.append((n["architecture"], n["cpu_model"], capacity, memory))
        return sorted(values)

    left, right = (shape(rows) for rows in nodes)
    checks["same_observed_hardware"] = (
        bool(left)
        and len(left) == len(right)
        and all(x[:3] == y[:3] and relative_difference(x[3], y[3]) <= memory_tolerance for x, y in zip(left, right))
    )
    software = [[tuple(n.get(k) for k in software_fields) for n in rows] for rows in nodes]
    checks["same_runtime_stack"] = all(
        group and all(all(isinstance(v, str) and v.strip() for v in node) for node in group) for group in software
    ) and sorted(software[0]) == sorted(software[1])
    reasons = [
        label
        for key, label in (
            ("same_node_kind", "recorded node types differ or only one is known"),
            ("same_observed_hardware", "observed CPU model/count, architecture or OS-visible RAM missing or different"),
            ("same_runtime_stack", "OS, kernel, container runtime or kubelet version missing or different"),
            ("same_network_path", "declared network path missing or different"),
        )
        if not checks[key]
    ]
    return {**checks, "same_specification": not reasons, "reasons": reasons, "network_paths": paths}


def feature_effect(a, b, tolerances, factor, rule, *, same_program=False, controls=None):
    """Effect of one node-type feature from a pair that differs only in that feature.

    A valid pair is the same frozen case and round, both passed with comparable QPS,
    identical on every other declared feature (including instance type), both meeting
    the adapter's rule preconditions, and with a truthy/falsy split on the factor.
    The measured quantity is a general metric chosen by the rule, reported as a
    ratio for the tested pair only.
    """
    ta, tb = a.get("node_type", {}), b.get("node_type", {})
    ca, cb = a["case"], b["case"]
    metric = rule["metric"]
    if controls is None:
        controls = comparison_controls(a, b, tolerances["memory_comparison_tolerance"])
    if not (
        same_program
        and bool(a.get("observed_program_sha256"))
        and a["observed_program_sha256"] == b.get("observed_program_sha256")
        and controls["same_specification"]
        and controls["same_cluster"]
        and controls["same_platform"]
        and bool(a.get("profile"))
        and a["profile"] == b.get("profile")
        and digest(ca) == digest(cb)
        and a["status"] == "passed"
        and b["status"] == "passed"
        and a["round"] == b["round"]
        and ca["id"] == cb["id"]
        and scenarios.get(ca["kind"]).feature_effects
        and ca["replicas"] == cb["replicas"]
        and ca["target_qps"] == cb["target_qps"]
        and relative_difference(a["success_qps"], b["success_qps"]) <= tolerances["qps_comparison_tolerance"]
        and set(ta) == set(tb)
        and all(value is not None for k, value in ta.items() if k != factor)
        and factor in ta
        and {k for k in ta if ta[k] != tb[k]} == {factor}
        and ta.get(factor) is not None
        and tb.get(factor) is not None
        and bool(ta[factor]) != bool(tb[factor])
        and all(ta.get(k) == v and tb.get(k) == v for k, v in rule.get("require", {}).items())
        and a.get(metric) is not None
        and b.get(metric) is not None
    ):
        return None
    without, with_ = (a, b) if not ta[factor] else (b, a)
    return {
        "kind": "feature_effect",
        "factor": factor,
        "without": without["group"],
        "with": with_["group"],
        "controls": {k: v for k, v in ta.items() if k != factor},
        "metric": metric,
        "without_value": without[metric],
        "with_value": with_[metric],
        "reduction_ratio": relative_difference(without[metric], with_[metric]),
        "with_is_lower": with_[metric] < without[metric],
        "profile": a["profile"]["name"],
        "round": a["round"],
        "comparison_level": "single_factor",
        "control_evidence": controls,
        "scope": rule.get("scope", "paired general metrics for the tested pair only"),
    }


def pairwise(results, frozen, effect_factors):
    tolerances = frozen["plan"]["acceptance"]
    owned_program = owned(frozen["plan"]["workload"]["deployment"])
    comparisons = []
    for a, b in itertools.combinations(results, 2):
        if (
            a["status"] != "passed"
            or b["status"] != "passed"
            or (a["environment"], a["group"]) == (b["environment"], b["group"])
            or a["round"] != b["round"]
            or not a.get("profile")
            or a["profile"] != b.get("profile")
        ):
            continue
        ca, cb = a["case"], b["case"]
        if ca["id"] != cb["id"] or ca["kind"] != cb["kind"]:
            continue
        controls = comparison_controls(a, b, tolerances["memory_comparison_tolerance"])
        context = {
            "tolerances": tolerances,
            "qps_equal": relative_difference(a["success_qps"], b["success_qps"])
            <= tolerances["qps_comparison_tolerance"],
            "same_program": owned_program
            or bool(
                a.get("observed_program_sha256")
                and a.get("observed_program_sha256") == b.get("observed_program_sha256")
            ),
            "memory_equal": a["physical_memory_p95"] is not None
            and b["physical_memory_p95"] is not None
            and relative_difference(a["physical_memory_p95"], b["physical_memory_p95"])
            <= tolerances["memory_comparison_tolerance"],
        }
        for comparison in scenarios.get(ca["kind"]).compare(a, b, context):
            comparison["comparison_level"] = (
                "same_specification"
                if comparison.get("comparable") and controls["same_specification"]
                else "descriptive"
            )
            comparison["control_evidence"] = controls
            comparisons.append(comparison)
        rules_a = effect_factors.get((a["environment"], a["group"]), {})
        rules_b = effect_factors.get((b["environment"], b["group"]), {})
        for factor, rule in sorted(rules_a.items()):
            if rule != rules_b.get(factor):
                continue
            effect = feature_effect(
                a, b, tolerances, factor, rule, same_program=context["same_program"], controls=controls
            )
            if effect:
                comparisons.append(effect)
    return comparisons


def qualification(profile):
    if profile["name"] == "formal" and profile["rounds"] >= 3 and profile["duration_seconds"] >= 1800:
        return "formal"
    if profile["name"] == "long" and profile["duration_seconds"] >= 28800:
        return "long_stability"
    if profile["name"] == "explore":
        return "exploration_only"
    return "smoke_only"


def frontiers(results, profiles=None):
    """Verify independently by exact case and frozen measurement profile."""
    grouped = defaultdict(list)
    for item in results:
        if scenarios.get(item["case"]["kind"]).frontier:
            grouped[(item["environment"], item["group"], digest(item["case"]), digest(item["profile"]))].append(item)
    steps = []
    frontiers_by_case = defaultdict(list)
    for items in grouped.values():
        first = items[0]
        case, profile = first["case"], first["profile"]
        name = profile["name"]
        frozen = profiles.get(name) if profiles is not None else None
        profile_matches = profiles is None or (frozen is not None and {**frozen, "name": name} == profile)
        rounds = sorted((item.get("round") for item in items), key=str)
        coverage = exact_round_coverage(rounds, profile["rounds"])
        tier = qualification(profile) if profile_matches else "unverified_profile"
        # The planned tier is useful even when a step has not satisfied it.
        step = {
            "environment": first["environment"],
            "group": first["group"],
            "case": case["id"],
            "replicas": case["replicas"],
            "profile": name,
            "planned_qualification": tier,
            "observed_rounds": rounds,
            "expected_rounds": profile["rounds"],
            "round_coverage_complete": coverage,
            "all_rounds_passed": profile_matches and coverage and all(x["status"] == "passed" for x in items),
        }
        step["qualification"] = tier if step["all_rounds_passed"] else "unverified"
        steps.append(step)
        case_family = {k: v for k, v in case.items() if k != "replicas"}
        frontiers_by_case[
            (first["environment"], first["group"], case["id"], digest(case_family), digest(profile))
        ].append(step)
    verified = []
    for (environment, group, case, _, _), selected in sorted(frontiers_by_case.items()):
        stable = [s["replicas"] for s in selected if s["all_rounds_passed"]]
        verified.append(
            {
                "environment": environment,
                "group": group,
                "case": case,
                "profile": selected[0]["profile"],
                "max_verified_replicas": max(stable) if stable else None,
                "scope": "tested steps only",
                "qualification": selected[0]["planned_qualification"] if stable else "unverified",
            }
        )
    return steps, verified
