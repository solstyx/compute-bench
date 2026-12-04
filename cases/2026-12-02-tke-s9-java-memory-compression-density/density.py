"""S9 experiment bindings only; generic density machinery lives in compute_bench.ladder.

The case owns Java/1x/2x selection, platform evidence and compression admission.
It does not implement ladder progression, generic trial assessment or capacity math.
"""

import json

from compute_bench import ladder
from compute_bench.common import digest, load, quantity, require
from compute_bench.plans import read_frozen
from case_inputs import bound_plan, read_inputs, scenario
from qualification import CASE, check_environment, compression_gate, reviewed_evidence

ARMS = ("java-compressed", "java-amplified")


def step_name(arm, replicas):
    # FRAMEWORK DELEGATION: naming and single-step binding moved to ladder.py.
    return ladder.step_name(arm, "density", replicas)


def run_spec(arm, replicas):
    require(arm in ARMS, "unknown Java density arm")
    return ladder.single_step_spec(
        plan_ref="../frozen/java-density.json", environment_ref=f"../environments/{arm}.json",
        profile="qualification", scenario_id="density", replicas=replicas, node_count=1,
        output=f"../bundles/{step_name(arm, replicas)}")


def density_plan(attempt, language, admission=None):
    require(language == "java", "this case accepts only Java")
    inputs = read_inputs(attempt)
    plan = bound_plan(inputs, "density")
    require(read_frozen(attempt / "frozen/java-density.json")["plan"] == plan, "density plan differs from sealed inputs")
    if admission is not None:
        require(admission["images"] == {"java": inputs["workload_lock"]["image"]}, "density image differs from frozen workload")
    return plan


def step_values(attempt):
    return density_plan(attempt, "java")["scenarios"][0]["replica_steps"]


def save_new(path, value):
    if path.exists():
        require(load(path) == value, f"existing input differs: {path.name}")
        return
    with path.open("x") as out:
        json.dump(value, out, indent=2)
        out.write("\n")


def check_binding(environment, arm, admission, inputs):
    # CASE ONLY: S9/CXM platform evidence and this experiment's physical budget.
    check_environment(environment, arm, admission, inputs)
    require(digest(environment) == admission["density_environment_sha256"][arm], "density binding changed")
    node = environment["nodes"][0]
    annotations = node["annotations"]
    ratio = 2 if arm.endswith("-amplified") else 1
    require(all(float(annotations.get(f"expansion.scheduling.crane.io/{r}", 1)) == ratio for r in ("cpu", "memory")),
            "observed expansion ratios differ from arm")
    require(all(node["feature_checks"].get(k) is True for k in (
        "native", "compression", "kernel_compression", "qos_agent", "scheduler", "cpu_ratio", "memory_ratio")),
        "node feature evidence incomplete")
    require(quantity(node["capacity"]["memory"]) * 9 // 10 == int(scenario(inputs, "density")["memory_budget"]),
            "physical memory differs from the approved budget")


def measured(attempt, arm, replicas, admission):
    inputs = read_inputs(attempt)
    bundle = attempt / "bundles" / step_name(arm, replicas)
    # FRAMEWORK DELEGATION: sealed trial/Pod checks and valid-limit classification.
    assessed = ladder.assess_step(bundle, run_spec(arm, replicas), density_plan(attempt, "java", admission),
                                  arm.split("-", 1)[1])
    check_binding(assessed["environment"], arm, admission, inputs)
    return assessed["row"], assessed["outcome"], assessed["pod_uids"]


def reviewed(attempt, arm, replicas, admission):
    name = step_name(arm, replicas)
    row, outcome, uids = measured(attempt, arm, replicas, admission)
    review = load(attempt / "reviews" / f"{name}.json")
    reviewed_evidence(attempt, review)
    ladder.check_review_identity(attempt / "bundles" / name, review, outcome, uids)
    ratio = 2 if arm.endswith("-amplified") else 1
    require(review["component_digests"] == admission["component_digests"]
            and review["observed_ratios"] == {"cpu": ratio, "memory": ratio},
            "platform review differs from sealed density step")
    return row, outcome


def progression(attempt, arm, admission):
    # FRAMEWORK DELEGATION: no local continuity, stop or advancement algorithm.
    return ladder.progression(attempt / "bundles", arm, step_values(attempt),
                              lambda a, n: reviewed(attempt, a, n, admission))


def capacity_result(attempt, language, admission):
    require(language == "java", "this case accepts only Java")
    states = {arm: progression(attempt, arm, admission) for arm in ARMS}
    # FRAMEWORK DELEGATION: bounds, gain arithmetic and common-point comparability.
    result = ladder.capacity_result(states, ARMS[0], ARMS[1],
                                    qps_tolerance=density_plan(attempt, language, admission)["acceptance"]["qps_comparison_tolerance"])
    # CASE ONLY: retain the Java report labels; generic results carry caller arm ids.
    result["arms"] = {arm.split("-", 1)[1]: value for arm, value in result["arms"].items()}
    return {**result, "language": language}


def next_item(attempt, admission):
    # CASE ONLY: compression admission precedes this experiment's two density arms.
    compression_gate(attempt, admission)
    pending = ladder.next_step(attempt / "bundles", ARMS, step_values(attempt),
                               lambda a, n: reviewed(attempt, a, n, admission))
    if pending is None:
        capacity_result(attempt, "java", admission)
    return pending


def run_step(attempt, arm, replicas, admission):
    item = step_name(arm, replicas)
    # FRAMEWORK DELEGATION: frozen spec/plan check and one generic execution call.
    ladder.execute_step(attempt / "specs" / f"{item}.json", run_spec(arm, replicas),
                        density_plan(attempt, "java", admission),
                        lambda env: check_binding(env, arm, admission, read_inputs(attempt)))
    _, outcome, _ = measured(attempt, arm, replicas, admission)
    return {"step": item, "outcome": outcome, "platform_review": "pending"}
