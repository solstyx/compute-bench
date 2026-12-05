"""Internal Java compression execution and evidence checks; use case.py as the CLI."""

from base64 import b64decode
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

from compute_bench.common import digest, file_hash, load, relative_difference, require
from compute_bench.comparisons import comparison_controls
from compute_bench.execution import run
from compute_bench.plans import read_frozen
from compute_bench.results import evaluate


CASE = Path(__file__).resolve().parent
ORDER = ("java-native-plain", "java-compressed")
from case_inputs import PLAN_ID, bound_plan, read_inputs, selection
from sealed_reference import replay_reference
from case_environment import verify_binding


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
    require(item.split("-", 1)[0] == "java", "this case accepts only Java")
    inputs = read_inputs(attempt)
    plan = bound_plan(inputs, "equal-qps")
    require(admission["images"] == {"java": inputs["workload_lock"]["image"]}, "image differs from frozen workload")
    path = attempt / "frozen/java.json"
    require(read_frozen(path)["plan"] == plan, "frozen plan differs from sealed case inputs")
    return path, plan


def check_environment(environment, item, admission, inputs):
    contract = inputs["environment_contract"]
    binding = inputs["environment_binding"]
    require(environment.get("connection_ref") == binding["connection_ref"]
            and environment.get("context") == binding["context"], "environment connection differs from management binding")
    group = item.split("-", 1)[1]
    require(environment["cluster_uid"] == admission["cluster_uid"] and bool(environment["cluster_uid"]), "cluster differs from reviewed admission")
    groups, nodes = environment["node_groups"], environment["nodes"]
    require(len(groups) == len(nodes) == 1, "one group and one node required per item")
    meta, node = groups[0], nodes[0]
    ratio = 2 if group == "amplified" else 1
    require(meta["id"] == node["group"] == group and meta["kind"] == "native"
            and meta["instance_type"] == contract["instance_type"]
            and meta["cpu_ratio"] == meta["memory_ratio"] == ratio
            and meta["compression"] is (group != "native-plain"), "incorrect CXM comparison group")
    expected_node = contract["test_nodes"][item]
    require(node["name"] == expected_node and node["uid"] == admission["node_uids"][expected_node]
            and bool(node["uid"]), "incorrect dedicated node")
    check_node_info(node["node_info"], contract)
    # No adapter defaults are accepted when reading a sealed environment.
    from compute_bench.environments import usage_face
    usage_face(environment)


def assessed(attempt, item, admission):
    bundle = attempt / "bundles" / item
    verdict = evaluate(bundle)
    plan = expected_plan(attempt, item, admission)[1]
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
    check_environment(load(trial / "environment.json"), item, admission, read_inputs(attempt))
    targets = load(trial / "targets.json")
    require(
        row["group"] == item.split("-", 1)[1] and {t["node"] for t in targets} == {read_inputs(attempt)["environment_contract"]["test_nodes"][item]},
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
    require(language == "java", "this case accepts only Java")
    plain, compressed = (
        accepted(attempt, f"{language}-{group}", admission) for group in ("native-plain", "compressed")
    )
    controls = comparison_controls(plain, compressed, 0)
    require(
        controls["same_specification"] and controls["same_cluster"] and controls["same_platform"],
        f"incomparable node or runtime: {controls}",
    )
    require(
        plain["node_type"].get("instance_type") == compressed["node_type"].get("instance_type") == read_inputs(attempt)["environment_contract"]["instance_type"]
        and plain["observed_program_sha256"]
        and plain["observed_program_sha256"] == compressed["observed_program_sha256"],
        "observed node type or workload differs",
    )
    plan = expected_plan(attempt, f"{language}-compressed", admission)[1]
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
    require(item in ORDER, "unknown Java compression item")
    require(admission.get("execution_scope", "full") == "full", "compression runs are outside density-only scope")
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
    check_environment(load(env_path), item, admission, read_inputs(attempt))
    run(spec_path)
    row, _ = assessed(attempt, item, admission)
    return {"item": item, "benchmark": row["status"], "platform_review": "pending"}


def reference_attempt(attempt_ref, expected_name, current_attempt):
    """Resolve an explicit prior batch inside this single case only."""
    source = (CASE / attempt_ref).resolve()
    require(source.parent.name == "attempts" and source.parent.parent.name == ".artifacts"
            and source.parent == CASE.resolve() / ".artifacts/attempts"
            and source != current_attempt and source.name == expected_name and source.is_dir(),
            "invalid reference attempt")
    return source


def compression_gate(attempt, admission):
    """Gate density with a same-batch pair or pinned, independently replayed prior evidence."""
    inputs = read_inputs(attempt)
    scope = inputs["execution_scope"]
    require(admission["execution_scope"] == scope, "execution scope changed")
    if scope == "full":
        require(not admission.get("compression_reference"), "full same-batch test cannot borrow a prior pair")
        pair = compare(attempt, "java", admission)
        require(pair["pod_target_met"], "Java compression gate below 30%; retain the observed result")
        return pair
    record = admission["compression_reference"]
    reviewed_evidence(attempt, record)
    reference = inputs["compression_reference"]
    source = reference_attempt(record["attempt_ref"], reference["attempt"], attempt)
    root = (source / record["bundle_root_ref"]).resolve()
    require(root == (source / reference["bundle_root_ref"]).resolve() and root.is_relative_to(source) and root.is_dir(),
            "reference bundles differ from the pinned historical run root")
    archive_hash = file_hash(source / "artifacts/cloud-evidence.tar.gz")
    require(archive_hash == reference["archive_sha256"] == record["archive_sha256"], "reference archive changed")
    prior_admission = load(root / "admission.json")
    reviewed_evidence(root, prior_admission)
    require(all(prior_admission[k] == admission[k] for k in ("cluster_uid", "images", "component_digests", "support_level")),
            "reference platform or workload changed; require same-batch full testing")
    for item in ORDER:
        node = inputs["environment_contract"]["test_nodes"][item]
        require(prior_admission["node_uids"][node] == admission["node_uids"][node], "reference node identity changed")
    prior_frozen = load(root / "frozen/java.json")
    require(prior_frozen["sha256"] == digest(prior_frozen["plan"]), "reference frozen plan changed")
    previous, current = deepcopy(prior_frozen["plan"]), bound_plan(inputs, "equal-qps")
    old_guard = previous["driver"].pop("arrival_guard_seconds", 0)
    new_guard = current["driver"].pop("arrival_guard_seconds", 0)
    declared = reference.get("arrival_guard_change")
    require(previous == current and (old_guard == new_guard or
            declared == {"from": old_guard, "to": new_guard}), "reference workload or undeclared measurement change")
    # Never evaluate legacy bundles with current templates, adapters or assessment code.
    pair = replay_reference(source, reference)
    require(pair["language"] == "java", "unexpected reference workload")
    return {**pair, "source_attempt": source.name, "source_archive_sha256": archive_hash,
            "reused_for": "density_admission_only", "arrival_guard_seconds": {"reference": old_guard, "current": new_guard}}


def check_node_info(info, contract):
    version = info["kubeletVersion"].lstrip("v")
    require(version.startswith(contract["kubernetes_minor"] + "."), "Kubernetes minor differs from contract")
    require(info["osImage"].startswith(contract["os_image"]), "OS image differs from contract")
    require(info["kernelVersion"].startswith(contract["kernel_prefix"]), "kernel differs from contract")


def check_component_image(status, manifest, platform, official, runtime):
    require(status.get("ready") is True, "observed component containers differ from frozen contract")
    if status["imageID"].endswith(manifest):
        return
    error = "observed component containers differ from frozen contract"
    require(official and status["imageID"].endswith(official["index"]) and runtime, error)
    index_bytes = b64decode(runtime["index_bytes_base64"], validate=True)
    manifest_bytes = b64decode(runtime["manifest_bytes_base64"], validate=True)
    require("sha256:" + sha256(index_bytes).hexdigest() == official["index"]
            and "sha256:" + sha256(manifest_bytes).hexdigest() == manifest, error)
    system, architecture = platform.split("/", 1)
    selected = [row["digest"] for row in json.loads(index_bytes)["manifests"]
                if row.get("platform", {}).get("os") == system
                and row.get("platform", {}).get("architecture") == architecture]
    container = runtime["container_inspect"]["status"]
    image = runtime["image_inspect"]["status"]
    require(selected == [manifest] and container["state"] == "CONTAINER_RUNNING"
            and status["containerID"].split("://", 1)[-1] == container["id"]
            and container["imageRef"] in [image["id"], *image.get("repoDigests", [])]
            and image["id"] == json.loads(manifest_bytes)["config"]["digest"], error)


def check_contract(attempt, admission, inputs):
    contract, release = inputs["environment_contract"], inputs["release"]
    require(contract["schema_version"] == 1 and contract["mode"] == "approved_custom_repair_cgroup_v1"
            and contract["official_components_required"] is False
            and contract["performance_metrics"] == "generic_only", "unsupported frozen environment contract")
    components = {k: v["manifest"] for k, v in release["components"].items()}
    require(set(contract["component_overrides"]) <= components.keys(), "unknown component override")
    components.update(contract["component_overrides"])
    require(admission["component_digests"] == components and admission["addon_version"] == release["addon_version"]
            and admission["support_level"] == contract["support_level"], "components differ from frozen environment contract")
    evidence = admission["contract_evidence"]
    reviewed_evidence(attempt, evidence)
    observed = load(attempt / evidence["evidence"])
    nodes = set(contract["test_nodes"].values())
    require(set(observed["nodes"]) == set(admission["node_uids"]) == nodes, "contract evidence needs all three dedicated nodes")
    for name, raw in observed["nodes"].items():
        reviewed_evidence(attempt, raw)
        facts = load(attempt / raw["evidence"])
        node = facts["node"]
        require(node["metadata"]["name"] == name and node["metadata"]["uid"] == admission["node_uids"][name], "contract evidence node identity mismatch")
        info = node["status"]["nodeInfo"]
        check_node_info(info, contract)
        require(info["operatingSystem"] + "/" + info["architecture"] == inputs["workload_lock"]["platform"],
                "node platform differs from frozen workload artifact")
        pod = facts["component_pod"]
        require(pod["metadata"]["uid"] and pod["spec"]["nodeName"] == name, "component evidence node identity mismatch")
        observed_components = {s["name"]: s for s in pod["status"]["containerStatuses"]}
        require(components.keys() <= observed_components.keys(), "observed component containers differ from frozen contract")
        for component, manifest in components.items():
            official = None if component in contract["component_overrides"] else release["components"][component]
            check_component_image(observed_components[component], manifest, inputs["workload_lock"]["platform"],
                                  official, facts.get("component_runtime", {}).get(component))
        require(all(facts[k] == contract[k] for k in ("cgroup_version", "cgroup_driver", "native_mode")), "observed runtime differs from contract")
        require(not contract["runtime_compression_required"] or facts["runtime_compression"] is True, "runtime compression capability unverified")


def read_admission(attempt):
    require(attempt.parent == CASE / ".artifacts/attempts", "expected a case attempt directory")
    inputs = read_inputs(attempt)
    admission = load(attempt / "admission.json")
    reviewed_evidence(attempt, admission)
    require(admission.get("plan_id") == PLAN_ID and admission["execution_scope"] == inputs["execution_scope"]
            and admission["inputs_sha256"] == selection(inputs)["inputs_sha256"], "admission differs from sealed case inputs")
    require(admission["images"] == {"java": inputs["workload_lock"]["image"]}, "image differs from frozen workload lock")
    verify_binding(CASE, inputs["environment_binding"], admission)
    check_contract(attempt, admission, inputs)
    return admission
