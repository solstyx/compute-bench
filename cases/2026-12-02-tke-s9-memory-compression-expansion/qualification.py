"""Run one approved S9 item or replay its sealed evidence. Run with the repo on PYTHONPATH."""

import argparse
import json
from pathlib import Path
import sys

from compute_bench.common import digest, file_hash, load, relative_difference, require
from compute_bench.comparisons import comparison_controls
from compute_bench.execution import run
from compute_bench.plans import read_frozen, read_plan
from compute_bench.results import evaluate


CASE = Path(__file__).resolve().parent
ORDER = ("java-native-plain", "java-compressed", "go-native-plain", "go-compressed")
NODES = dict(zip(ORDER, ("10.218.0.127", "10.218.0.107", "10.218.0.139", "10.218.0.56")))
NODES.update({"java-amplified": "10.218.0.138", "go-amplified": "10.218.0.14"})


def reviewed_evidence(directory, record):
    path = (directory / record["evidence"]).resolve()
    require(
        path.is_relative_to(directory) and path.is_file() and path.stat().st_size > 0,
        "reviewed raw evidence must be in the attempt",
    )
    require(
        file_hash(path) == record["sha256"] and record["status"] == "passed",
        f"missing approval of matching evidence: {path.name}",
    )


def expected_plan(attempt, item, admission):
    language = item.split("-", 1)[0]
    plan = read_plan(CASE / "plans" / f"{language}.json")
    deployment = plan["workload"]["deployment"]
    deployment.pop("image_binding")
    deployment["image"] = admission["images"][language]
    path = attempt / "frozen" / f"{language}.json"
    require(read_frozen(path)["plan"] == plan, "frozen plan differs from reviewed template or bound image")
    return path, plan


def check_environment(environment, item, admission):
    group = item.split("-", 1)[1]
    require(
        environment["cluster_uid"] == admission["cluster_uid"] and bool(environment["cluster_uid"]),
        "cluster differs from reviewed admission",
    )
    groups, nodes = environment["node_groups"], environment["nodes"]
    require(len(groups) == len(nodes) == 1, "one group and one node required per item")
    meta, node = groups[0], nodes[0]
    ratio = 2 if group == "amplified" else 1
    require(
        meta["id"] == node["group"] == group
        and meta["kind"] == "native"
        and meta["instance_type"] == "S9.2XLARGE16"
        and meta["cpu_ratio"] == meta["memory_ratio"] == ratio
        and meta["compression"] is (group != "native-plain"),
        "incorrect CXM comparison group",
    )
    require(
        node["name"] == NODES[item] and node["uid"] == admission["node_uids"][node["name"]] and bool(node["uid"]),
        "incorrect dedicated node",
    )


def assessed(attempt, item, admission):
    bundle = attempt / "bundles" / item
    verdict = evaluate(bundle)
    _, plan = expected_plan(attempt, item, admission)
    require(verdict["plan_sha256"] == digest(plan) and len(verdict["trials"]) == 1, "unexpected sealed trial")
    row = verdict["trials"][0]
    require(verdict["status"] == "passed", f"{item}: {row['status']}: {row['reasons']}")
    require(
        row["round"] == 1
        and row["case"]["id"] == "equal-qps"
        and row["profile"] == {**plan["profiles"]["qualification"], "name": "qualification"},
        "unexpected case, round or profile",
    )
    trial = bundle / load(bundle / "execution.json")["trials"][0]["path"]
    check_environment(load(trial / "environment.json"), item, admission)
    targets = load(trial / "targets.json")
    require(
        row["group"] == item.split("-", 1)[1] and {t["node"] for t in targets} == {NODES[item]},
        "observed workload placement differs from binding",
    )
    return row, targets


def accepted(attempt, item, admission):
    row, targets = assessed(attempt, item, admission)
    review = load(attempt / "reviews" / f"{item}.json")
    reviewed_evidence(attempt, review)
    require(
        review["bundle_sha256"] == file_hash(attempt / "bundles" / item / "manifest.json")
        and sorted(review["pod_uids"]) == sorted(t["pod_uid"] for t in targets)
        and review["component_digests"] == admission["component_digests"],
        "platform or cleanup review does not match this trial",
    )
    return row


def compare(attempt, language, admission):
    plain, compressed = (
        accepted(attempt, f"{language}-{group}", admission) for group in ("native-plain", "compressed")
    )
    controls = comparison_controls(plain, compressed, 0)
    require(
        controls["same_specification"] and controls["same_cluster"] and controls["same_platform"],
        f"incomparable node or runtime: {controls}",
    )
    require(
        plain["node_type"].get("instance_type") == compressed["node_type"].get("instance_type") == "S9.2XLARGE16"
        and plain["observed_program_sha256"]
        and plain["observed_program_sha256"] == compressed["observed_program_sha256"],
        "observed node type or workload differs",
    )
    _, plan = expected_plan(attempt, f"{language}-compressed", admission)
    qps_gap = relative_difference(plain["success_qps"], compressed["success_qps"])
    require(qps_gap <= plan["acceptance"]["qps_comparison_tolerance"], f"successful QPS mismatch: {qps_gap:.4%}")
    metrics = {}
    for field in ("pod_memory_p95", "unavailable_memory_p95", "physical_memory_p95"):
        baseline, enabled = plain[field], compressed[field]
        require(baseline is not None and baseline > 0 and enabled is not None and enabled >= 0, f"missing {field}")
        metrics[field] = {
            "plain_bytes": baseline,
            "compressed_bytes": enabled,
            "saved_bytes": baseline - enabled,
            "saved_ratio": (baseline - enabled) / baseline,
        }
    return {
        "language": language,
        "plain_success_qps": plain["success_qps"],
        "compressed_success_qps": compressed["success_qps"],
        "qps_gap_ratio": qps_gap,
        "metrics": metrics,
        "pod_target_met": metrics["pod_memory_p95"]["saved_ratio"] >= 0.30,
    }


def run_one(attempt, item, admission):
    if item.startswith("go-"):
        compare(attempt, "java", admission)
    if item.endswith("-compressed"):
        accepted(attempt, item.replace("-compressed", "-native-plain"), admission)
    plan_path, _ = expected_plan(attempt, item, admission)
    spec_path = attempt / "specs" / f"{item}.json"
    spec = load(spec_path)
    env_path = attempt / "environments" / f"{item}.json"
    require(
        (spec_path.parent / spec["plan_ref"]).resolve() == plan_path
        and [(spec_path.parent / ref).resolve() for ref in spec["environment_refs"]] == [env_path]
        and (spec_path.parent / spec["output"]).resolve() == attempt / "bundles" / item
        and spec["profile"] == "qualification"
        and spec["stop_on_incomplete"] is True,
        "incorrect run binding",
    )
    check_environment(load(env_path), item, admission)
    run(spec_path)
    row, _ = assessed(attempt, item, admission)
    return {"item": item, "benchmark": row["status"], "platform_review": "pending"}


def read_admission(attempt):
    require(attempt.parent == CASE / ".artifacts" / "attempts", "expected a case attempt directory")
    admission = load(attempt / "admission.json")
    reviewed_evidence(attempt, admission)
    release = load(CASE / "release.json")
    require(
        admission["addon_version"] == release["addon_version"]
        and admission["component_digests"] == {k: v["manifest"] for k, v in release["components"].items()},
        "observed components differ from reviewed release",
    )
    return admission


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run-one", "verify-item", "compare"))
    parser.add_argument("attempt", type=Path)
    parser.add_argument("selection")
    args = parser.parse_args()
    attempt = args.attempt.resolve()
    admission = read_admission(attempt)
    if args.action == "compare":
        require(args.selection in ("java", "go"), "select java or go")
        result = compare(attempt, args.selection, admission)
    else:
        require(args.selection in ORDER, "unknown qualification item")
        if args.action == "run-one":
            result = run_one(attempt, args.selection, admission)
        else:
            result = accepted(attempt, args.selection, admission)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError) as error:
        sys.exit(f"qualification: {error}")
