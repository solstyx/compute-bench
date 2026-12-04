"""The sole business CLI: prepare and run Java compression/density in an existing environment."""

import argparse
import json
from pathlib import Path
import sys

from compute_bench.common import digest, load, require
from compute_bench.plans import freeze, read_frozen
from case_inputs import bound_plan, capture, read_inputs, scenario, seal_runner, selection
import density
import qualification

COMPRESSION = qualification.ORDER


def density_items(inputs):
    return {density.step_name(arm, n): (arm, n) for arm in density.ARMS
            for n in scenario(inputs, "density")["replica_steps"]}


def compression_spec(item):
    return {"schema_version": 1, "plan_ref": "../frozen/java.json",
            "environment_refs": [f"../environments/{item}.json"], "profile": "qualification",
            "stop_on_incomplete": True, "output": f"../bundles/{item}"}


def prepare(directory, scope="density-only", compression_reference=None):
    """Seal inputs and runner sources offline; never create cloud resources or start tests."""
    require(directory.parent == qualification.CASE / ".artifacts/attempts", "expected a new case attempt")
    require(not directory.exists(), "attempt already exists; never overwrite or switch an existing batch")
    inputs = capture(qualification.CASE, scope, compression_reference)
    specs = {item: density.run_spec(arm, n) for item, (arm, n) in density_items(inputs).items()}
    if scope == "full":
        specs.update({item: compression_spec(item) for item in COMPRESSION})
    for name in ("artifacts", "bound", "frozen", "specs", "environments", "reviews", "reports", "bundles", "references"):
        (directory / name).mkdir(parents=True, exist_ok=False)
    seal_runner(inputs, directory / "artifacts/source.tar.gz", qualification.CASE)
    density.save_new(directory / "frozen/case-inputs.json", {
        "schema_version": 1, "kind": "FrozenCaseInputs", "sha256": digest(inputs), "inputs": inputs})
    density.save_new(directory / "selection.json", selection(inputs))
    for name, identifier in (("java.json", "equal-qps"), ("java-density.json", "density")):
        bound, frozen = directory / "bound" / name, directory / "frozen" / name
        plan = bound_plan(inputs, identifier)
        density.save_new(bound, plan)
        freeze(bound, frozen)
        require(read_frozen(frozen)["plan"] == plan, "frozen plan differs: " + name)
    for name, spec in specs.items():
        density.save_new(directory / "specs" / f"{name}.json", spec)
    return {"prepared_steps": len(specs), "execution_scope": scope, "tests_started": False,
            "cloud_resources_created": False, "inputs_sha256": selection(inputs)["inputs_sha256"]}


def next_item(attempt, admission):
    inputs = read_inputs(attempt)
    require(admission.get("plan_id") == qualification.PLAN_ID
            and admission["execution_scope"] == inputs["execution_scope"]
            and admission["inputs_sha256"] == selection(inputs)["inputs_sha256"], "admission scope or inputs changed")
    qualification.reviewed_evidence(attempt, admission)
    items = density_items(inputs)
    bundles = {p.name for p in (attempt / "bundles").iterdir()}
    scope = inputs["execution_scope"]
    permitted = set(items) | (set(COMPRESSION) if scope == "full" else set())
    require(bundles <= permitted, "unexpected bundles in Java case")
    if scope == "density-only":
        return density.next_item(attempt, admission)
    require(not admission.get("compression_reference"), "full same-batch test cannot borrow a prior pair")
    for position, item in enumerate(COMPRESSION):
        if item not in bundles:
            earlier = COMPRESSION[:position]
            require(bundles == set(earlier), "Java compression steps out of order")
            for completed in earlier:
                qualification.accepted(attempt, completed, admission)
            return item
    pair = qualification.compare(attempt, "java", admission)
    if not pair["pod_target_met"]:
        require(not bundles & items.keys(), "density ran before the Java compression gate passed")
        return None
    return density.next_item(attempt, admission)


def run_one(attempt, item, admission):
    require(item is not None and next_item(attempt, admission) == item, "Java item is not admitted")
    if item in COMPRESSION:
        require(load(attempt / "specs" / f"{item}.json") == compression_spec(item), "Java compression run spec changed")
        return qualification.run_one(attempt, item, admission)
    arm, replicas = density_items(read_inputs(attempt))[item]
    return density.run_step(attempt, arm, replicas, admission)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "next", "run-one", "verify-item", "compare"))
    parser.add_argument("attempt", type=Path)
    parser.add_argument("selection", nargs="?")
    parser.add_argument("--scope", choices=("full", "density-only"), default=None,
                        help="prepare only: full means same-batch compression plus density, not environment provisioning")
    parser.add_argument("--compression-reference", type=Path,
                        help="prepare density-only: operator-supplied private reference JSON; never stored as repo config")
    args = parser.parse_args()
    attempt = args.attempt.resolve()
    if args.action == "prepare":
        return prepare(attempt, args.scope or "density-only", args.compression_reference)
    require(args.scope is None and args.compression_reference is None,
            "--scope and --compression-reference are prepare-only; existing batches cannot switch inputs")
    admission = qualification.read_admission(attempt)
    if args.action == "next":
        return {"next": next_item(attempt, admission)}
    if args.action == "run-one":
        return run_one(attempt, args.selection, admission)
    if args.action == "verify-item":
        if args.selection in COMPRESSION:
            require(admission["execution_scope"] == "full", "compression review is outside density-only scope")
            return qualification.accepted(attempt, args.selection, admission)
        items = density_items(read_inputs(attempt))
        require(args.selection in items, "unknown Java density step")
        row, outcome = density.reviewed(attempt, *items[args.selection], admission)
        return {"step": args.selection, "outcome": outcome, "trial": row}
    return {"compression": qualification.compression_gate(attempt, admission),
            "density": density.capacity_result(attempt, "java", admission)}


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False, indent=2))
    except (ValueError, KeyError, TypeError, OSError) as error:
        sys.exit(f"case: {error}")
