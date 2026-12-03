"""Read-only verdicts: verify a sealed bundle, assess every trial, compare and summarise.

assessment.py judges one trial, comparisons.py relates passing trials and
reporting.py renders files; this module wires them into the single verdict used by
verify, report, suite and scoring.
"""

from pathlib import Path

from .assessment import assess
from .common import check_bundle, digest, load, require
from .comparisons import frontiers, pairwise
from .environments import usage_face


def evaluate(bundle):
    bundle = Path(bundle).resolve()
    check_bundle(bundle)
    frozen = load(bundle / "frozen-plan.json")
    require(digest(frozen["plan"]) == frozen["sha256"], "frozen plan changed")
    index = load(bundle / "execution.json")["trials"]
    results, effect_factors = [], {}
    for item in index:
        path = (bundle / item["path"]).resolve()
        require(path.is_relative_to(bundle / "trials"), "trial path escapes bundle")
        require(digest(load(path / "plan.json")) == frozen["sha256"], "trial plan differs from frozen plan")
        result = assess(path)
        result["round"] = item["round"]
        results.append(result)
        if (path / "environment.json").exists():
            rules = usage_face(load(path / "environment.json"))["effect_factors"]
            key = (result["environment"], result["group"])
            if effect_factors.setdefault(key, rules) != rules:
                effect_factors[key] = {}  # Conflicting adapter rules cannot justify an attribution.
    status = (
        "inconclusive"
        if not results or (bundle / "run-error.json").exists() or any(r["status"] == "inconclusive" for r in results)
        else "failed"
        if any(r["status"] == "failed" for r in results)
        else "passed"
    )
    steps, verified = frontiers(results, frozen["plan"].get("profiles", {}))
    evidence_issues = []
    if any(
        not step["round_coverage_complete"] or step["planned_qualification"] == "unverified_profile" for step in steps
    ):
        evidence_issues.append(
            "density step has invalid round coverage or does not match the frozen measurement profile"
        )
        status = "inconclusive"
    return {
        "schema_version": 1,
        "plan_sha256": frozen["sha256"],
        "status": status,
        "evidence_issues": evidence_issues,
        "trials": results,
        "comparisons": pairwise(results, frozen, effect_factors),
        "density_steps": steps,
        "density_frontiers": verified,
    }


def exit_code(verdict):
    return {"passed": 0, "failed": 1, "inconclusive": 2}[verdict["status"]]
