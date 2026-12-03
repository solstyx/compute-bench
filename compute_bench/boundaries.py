"""One boundary-selection algorithm for every scenario with a search axis.

Exploration runs every frozen step of a scenario once; selection chooses which tested
steps get a formal re-run. Two strategies share the same pivot/neighbour rule:

- strict: the exploration must cover exactly the frozen steps, every step must be
  passed/failed and the pass/fail pattern must be monotonic; anything else needs
  diagnosis and raises instead of guessing a boundary.
- lenient: gaps and non-monotonic patterns are recorded (frontier_verified=False)
  and the tested points around the last pass are still confirmed.

Neither strategy invents an untested step.
"""

from .common import BenchError, digest, require
from . import scenarios


def case_key(case):
    return {"id": case["id"], "replicas": case["replicas"], "node_count": case.get("node_count")}


def _indices(pivot, count, scenario):
    if scenario.neighbors == "both":
        return sorted({max(0, pivot - 1), pivot, min(count - 1, pivot + 1)})
    if scenario.direction == "min":
        return sorted({pivot, pivot - 1 if pivot > 0 else min(1, count - 1)})
    return sorted({pivot, pivot + 1 if pivot < count - 1 else max(0, count - 2)})


def select(candidates, observations, strategy="strict"):
    """Choose confirmation filters from exploration observations of one scenario.

    candidates: expanded frozen cases of one scenario id (the exploration scope).
    observations: rows with "case" and "status" (passed/failed/inconclusive).
    """
    require(strategy in ("strict", "lenient"), "boundary strategy must be strict or lenient")
    require(bool(candidates), "no candidate steps for boundary selection")
    require(len({c["id"] for c in candidates}) == 1, "boundary selection covers one scenario id")
    scenario = scenarios.get(candidates[0]["kind"])
    require(scenario.axis is not None, f"scenario kind {scenario.kind} has no boundary axis")
    axis = scenario.axis
    ordered = sorted(candidates, key=lambda c: c[axis])
    require(len({c[axis] for c in ordered}) == len(ordered), "boundary candidates must differ along the axis")
    keys = {digest(case_key(c)): c for c in ordered}
    results = {}
    for row in observations:
        key = digest(case_key(row["case"]))
        if row["case"]["id"] != ordered[0]["id"]:
            continue
        require(key not in results, "duplicate exploration observation")
        require(key in keys, "exploration observation is not a frozen candidate step")
        results[key] = row["status"]
    coverage = set(results) == set(keys)
    if strategy == "strict":
        require(coverage, "exploration does not cover the exact frozen candidate set")
    measured = [c for c in ordered if digest(case_key(c)) in results]
    statuses = [results[digest(case_key(c))] for c in measured]
    definitive = all(s in ("passed", "failed") for s in statuses)
    if strategy == "strict":
        require(definitive, "inconclusive exploration requires diagnosis")
    passed = [i for i, s in enumerate(statuses) if s == "passed"]
    exploration = [{"case": case_key(c), "status": s} for c, s in zip(measured, statuses)]
    base = {
        "strategy": strategy,
        "kind": scenario.kind,
        "case": ordered[0]["id"],
        "axis": axis,
        "coverage_complete": coverage,
        "exploration": exploration,
        "scope": "tested steps only; exploration is not formal capacity",
    }
    if not passed:
        if strategy == "strict":
            raise BenchError("no passing exploration point; no verified boundary")
        return {**base, "status": "blocked", "reason": "no measured passing point", "filters": []}
    pivot = max(passed) if scenario.direction == "max" else min(passed)
    expected = [(i <= pivot if scenario.direction == "max" else i >= pivot) for i in range(len(measured))]
    monotonic = [s == "passed" for s in statuses] == expected
    if strategy == "strict":
        require(monotonic, "non-monotonic exploration requires additional diagnosis, not a guessed boundary")
    return {
        **base,
        "status": "ready",
        "exploration_pivot": measured[pivot][axis],
        "filters": [case_key(measured[i]) for i in _indices(pivot, len(measured), scenario)],
        "frontier_verified": coverage and definitive and monotonic and "failed" in statuses,
        "all_measured_points_passed": len(passed) == len(measured),
    }
