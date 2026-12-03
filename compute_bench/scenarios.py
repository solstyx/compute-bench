"""Scenario registry: everything kind-specific about a test scenario lives in one class.

A scenario kind decides how a declared scenario expands into cases, which extra plan
rules apply, what must hold before a trial starts, which per-node acceptance gate
applies, how two passing trials are compared, and along which axis a capacity
boundary is searched. Generic modules (plans, execution, results, suite) only call
these hooks; adding a scenario kind means registering one class here.
"""

from .common import finite, quantity, relative_difference, require


class Scenario:
    kind = ""
    #: Expanded-case field that a boundary search moves along; None = no boundary.
    axis = None
    #: "max": the largest passing value is the boundary; "min": the smallest.
    direction = None
    #: Neighbours confirmed around the pivot: "both" or "toward_failure".
    neighbors = "both"
    #: Publish per-replica-step verified frontiers (max verified replicas) in the verdict.
    frontier = False
    #: Pairs of this kind may yield single-factor feature effects.
    feature_effects = False

    def validate(self, case, plan):
        """Kind-specific plan rules; generic QPS/replica checks run in plans.validate."""

    def expand(self, case):
        return case

    def pre_trial(self, case, nodes):
        """Refuse a trial whose frozen parameters cannot hold on the eligible nodes."""

    def node_gate(self, item, case, acceptance):
        """Return (status, reason) for one node summary, or None when not applicable."""
        return None

    def compare(self, a, b, context):
        return []


class FixedQps(Scenario):
    kind = "fixed_qps"
    feature_effects = True

    def compare(self, a, b, context):
        ca, cb = a["case"], b["case"]
        if ca["replicas"] != cb["replicas"] or ca["target_qps"] != cb["target_qps"]:
            return []
        return [
            {
                "a": a["id"],
                "b": b["id"],
                "kind": "equal_qps",
                "comparable": context["qps_equal"]
                and context["same_program"]
                and ca.get("qps_scope") == cb.get("qps_scope")
                and ca.get("node_count") == cb.get("node_count"),
                "qps_difference_ratio": relative_difference(a["success_qps"], b["success_qps"]),
            }
        ]


def density_budget_check(item, case, acceptance):
    metric = acceptance.get("density_memory_metric", "physical_memory")
    value = item.get(metric)
    if value is None or not finite(value.get("sampled_peak")) or value["sampled_peak"] < 0:
        return "inconclusive", f"missing or invalid node budget metric {metric}"
    if value["sampled_peak"] > quantity(case["memory_budget"]):
        label = "physical memory" if metric == "physical_memory" else "unavailable memory"
        return "failed", f"{label} budget exceeded"
    return "passed", None


class Density(Scenario):
    kind = "density"
    axis = "replicas"
    direction = "max"
    neighbors = "both"
    frontier = True

    def validate(self, case, plan):
        workload = plan["workload"]
        require(workload["deployment"]["kind"] != "existing", "density requires owned replicas")
        require(case["qps_scope"] == "per_replica", "density requires per-replica QPS")
        require(quantity(case["memory_budget"]) > 0, "density memory budget required")
        require(workload.get("verify", {}).get("kind", "none") != "none", "density requires dataset verification")

    def expand(self, case):
        case.setdefault("node_count", 1)
        return case

    def pre_trial(self, case, nodes):
        require(
            all(quantity(case["memory_budget"]) <= quantity(n["capacity"]["memory"]) for n in nodes),
            "density budget exceeds node physical capacity",
        )

    def node_gate(self, item, case, acceptance):
        return density_budget_check(item, case, acceptance)

    def compare(self, a, b, context):
        ca, cb = a["case"], b["case"]
        shape_a, shape_b = a.get("node_shapes") or [], b.get("node_shapes") or []
        same_node_count = bool(shape_a) and len(shape_a) == len(shape_b)
        memory_equal = context["memory_equal"]
        return [
            {
                "a": a["id"],
                "b": b["id"],
                "kind": "equal_memory_density",
                "comparable": memory_equal
                and ca["target_qps"] == cb["target_qps"]
                and ca.get("qps_scope") == cb.get("qps_scope")
                and context["same_program"]
                and same_node_count
                and ca["memory_budget"] == cb["memory_budget"],
                "memory_difference_ratio": relative_difference(a["physical_memory_p95"], b["physical_memory_p95"])
                if memory_equal
                else None,
            }
        ]


class NodeCapacity(Scenario):
    kind = "node_capacity"
    axis = "node_count"
    direction = "min"
    neighbors = "toward_failure"

    def validate(self, case, plan):
        require(
            isinstance(case.get("node_steps"), list)
            and bool(case["node_steps"])
            and all(type(n) is int and n > 0 for n in case["node_steps"]),
            "invalid node steps",
        )


SCENARIOS = {}


def register(scenario):
    require(bool(scenario.kind) and scenario.kind not in SCENARIOS, f"scenario already registered: {scenario.kind}")
    require(scenario.direction in (None, "max", "min"), "scenario direction must be max, min or None")
    require(scenario.neighbors in ("both", "toward_failure"), "unsupported neighbour rule")
    require((scenario.axis is None) == (scenario.direction is None), "boundary axis and direction go together")
    require(not scenario.frontier or scenario.axis == "replicas", "frontiers are published along replicas")
    SCENARIOS[scenario.kind] = scenario
    return scenario


def get(kind):
    require(kind in SCENARIOS, f"unsupported scenario kind: {kind}")
    return SCENARIOS[kind]


for _scenario in (FixedQps(), Density(), NodeCapacity()):
    register(_scenario)
