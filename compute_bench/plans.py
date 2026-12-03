"""Platform-independent, versioned test plans."""

from copy import deepcopy
from pathlib import Path
import re

from .common import digest, finite, load, positive, quantity, require, utc, write
from . import scenarios
from .drivers import driver_type
from .workloads import ATTACH_ONLY, HOOKS, owned


PROFILES = {
    "smoke": {"rounds": 1, "duration_seconds": 60, "warmup_seconds": 5},
    "explore": {"rounds": 1, "duration_seconds": 180, "warmup_seconds": 15},
    "formal": {"rounds": 3, "duration_seconds": 1800, "warmup_seconds": 15},
    "long": {"rounds": 1, "duration_seconds": 28800, "warmup_seconds": 15},
}


def validate(plan, frozen=False):
    require(
        not ({"context", "connection_ref", "node_groups", "provisioning", "cluster_id"} & set(plan)),
        "environment fields do not belong in a test plan",
    )
    require(plan.get("schema_version") == 1, "unsupported plan schema")
    require(bool(re.fullmatch(r"[a-z][a-z0-9-]{0,48}", plan.get("id", ""))), "invalid plan id")
    workload = plan["workload"]
    require(bool(workload.get("id")), "workload.id required")
    deployment = workload["deployment"]
    require(owned(deployment) or deployment["kind"] in ATTACH_ONLY, "unsupported deployment kind")
    if "image_binding" in deployment:
        require(
            deployment["kind"] == "image" and deployment["image_binding"] is True and "image" not in deployment,
            "image_binding: true is only valid on an image deployment without an image",
        )
        require(not frozen, "freeze requires a bound workload image")
    if owned(deployment):
        template = deployment.get("template", {})
        if deployment["kind"] == "manifests":
            controllers = [o for o in deployment["manifests"] if o["kind"] in ("Deployment", "StatefulSet")]
            require(len(controllers) == 1, "manifest deployment requires one controller")
            template = controllers[0]["spec"]["template"]
        image = deployment.get("image") or template.get("spec", {}).get("containers", [{}])[0].get("image", "")
        images = list(image.values()) if isinstance(image, dict) else [image]
        if "image_binding" not in deployment:
            require(bool(images) and all(isinstance(item, str) and item for item in images), "workload image required")
        if frozen:
            require(
                all(bool(re.fullmatch(r".+@sha256:[a-f0-9]{64}", item)) for item in images),
                "freeze requires immutable image digests for every architecture",
            )
            for container in template.get("spec", {}).get("containers", [])[1:] + template.get("spec", {}).get(
                "initContainers", []
            ):
                require(
                    bool(re.fullmatch(r".+@sha256:[a-f0-9]{64}", container["image"])),
                    "all sidecar/init images must be immutable",
                )
        for field in ("requests", "limits"):
            resources = deployment["resources"][field]
            require(quantity(resources["cpu"]) > 0 and quantity(resources["memory"]) > 0, "resources must be positive")
        for resource in ("cpu", "memory"):
            require(
                quantity(deployment["resources"]["requests"][resource])
                <= quantity(deployment["resources"]["limits"][resource]),
                "request exceeds limit",
            )
    else:
        require(
            bool(deployment.get("targets")) or bool(deployment.get("selector")),
            "existing deployment needs targets or selector",
        )
    driver = plan["driver"]
    setup = workload.get("setup", {"kind": "none"})
    require(setup["kind"] in ("none", "command"), "pre-deployment setup must be none or command")
    if setup["kind"] == "command":
        require(bool(setup.get("argv")) and bool(setup.get("version")), "setup command needs argv and version")
    driver_type(driver).validate(driver)
    for hook_name in ("readiness", "prepare", "verify", "runtime_stats"):
        hook = workload.get(hook_name, {"kind": "none"})
        require(hook["kind"] in HOOKS, f"unsupported {hook_name} hook")
        if hook["kind"] == "command":
            require(
                isinstance(hook.get("argv"), list) and bool(hook.get("version")),
                "command hook requires argv and version",
            )
    profiles = plan.get("profiles", PROFILES)
    for profile in profiles.values():
        require(type(profile["rounds"]) is int and profile["rounds"] > 0, "rounds must be a positive integer")
        require(
            positive(profile["duration_seconds"]) and profile.get("warmup_seconds", 0) >= 0,
            "invalid measurement duration",
        )
    measurement = plan["measurement"]
    if "verify_warmup" in measurement:
        require(type(measurement["verify_warmup"]) is bool, "verify_warmup must be boolean")
    if measurement.get("verify_warmup"):
        require(driver["kind"] == "http" and all(p.get("warmup_seconds", 0) > 0 for p in profiles.values()),
                "warmup verification requires an HTTP driver and a positive warmup in every profile")
        require(workload.get("runtime_stats", {}).get("kind") == "http"
                and "HOT_PAGES_PER_REQUEST" in deployment.get("env", {}),
                "warmup verification requires per-target HTTP workload access counters")
    require(positive(measurement["sample_interval_seconds"]), "invalid sample interval")
    require(
        measurement["max_sample_gap_seconds"] >= measurement["sample_interval_seconds"],
        "maximum gap below sample interval",
    )
    for key in ("prepare_timeout_seconds", "converge_seconds", "cooldown_seconds", "readiness_failure_grace_seconds"):
        if key in measurement:
            require(finite(measurement[key]) and measurement[key] >= 0, f"invalid {key}")
    if measurement.get("readiness_failure_grace_seconds", 0):
        require(
            measurement["readiness_failure_grace_seconds"] < measurement.get("prepare_timeout_seconds", 300),
            "scheduling failure grace must be below readiness timeout",
        )
    require(measurement.get("case_order", "random") in ("random", "ascending"), "invalid case ordering")
    acceptance = plan["acceptance"]
    require(
        acceptance.get("density_memory_metric", "physical_memory") in ("physical_memory", "unavailable_memory"),
        "invalid density memory metric",
    )
    for key in (
        "qps_min_ratio",
        "error_rate_max",
        "memory_headroom_min_ratio",
        "qps_comparison_tolerance",
        "memory_comparison_tolerance",
    ):
        require(0 <= acceptance[key] <= 1, f"invalid {key}")
    require(acceptance["qps_min_ratio"] > 0 and positive(acceptance["p99_max_ms"]), "invalid SLO")
    require(bool(plan["scenarios"]), "at least one scenario required")
    for case in plan["scenarios"]:
        scenario = scenarios.get(case["kind"])
        require(positive(case["target_qps"]), "target QPS must be positive")
        require(case["qps_scope"] in ("total", "per_replica"), "QPS scope must be explicit")
        values = case.get("replica_steps", [case.get("replicas", 1)])
        require(all(type(n) is int and n > 0 for n in values) and values, "invalid replica steps")
        scenario.validate(case, plan)
    ids = [case_id(case, index) for index, case in enumerate(plan["scenarios"])]
    require(len(ids) == len(set(ids)), "scenario ids must be unique")
    return plan


def read_plan(source):
    source = Path(source)
    plan = deepcopy(load(source))
    deployment = plan["workload"]["deployment"]
    if deployment.get("manifest"):
        document = load(source.parent / deployment.pop("manifest"))
        if isinstance(document, list) or document.get("kind") == "List":
            deployment["manifests"] = document if isinstance(document, list) else document["items"]
            deployment["kind"] = "manifests"
        elif document.get("kind") in ("Deployment", "StatefulSet"):
            deployment.update(kind="manifests", manifests=[document])
        else:
            deployment["template"] = document
            deployment["kind"] = "pod_template"
    plan.setdefault("profiles", deepcopy(PROFILES))
    return plan


def freeze(source, output):
    output = Path(output)
    plan = read_plan(source)
    validate(plan, frozen=True)
    require(not output.exists(), "frozen plan output already exists")
    identity = digest(plan)
    write(output, {"schema_version": 1, "kind": "FrozenPlan", "frozen_at": utc(), "sha256": identity, "plan": plan})
    return identity


def read_frozen(path):
    value = load(path)
    require(value.get("kind") == "FrozenPlan", "run requires a frozen plan")
    require(digest(value["plan"]) == value["sha256"], "frozen plan hash mismatch")
    validate(value["plan"], frozen=True)
    return value


def case_id(scenario, index):
    return scenario.get("id", f"{scenario['kind']}-{index + 1}")


def cases(plan):
    """Expand frozen scenarios into concrete cases (replica step x node step)."""
    for index, scenario in enumerate(plan["scenarios"]):
        identifier = case_id(scenario, index)
        replicas = scenario.get("replica_steps", [scenario.get("replicas", 1)])
        steps = scenario.get("node_steps", [scenario.get("node_count")])
        for number in replicas:
            for nodes in steps:
                case = {**scenario, "id": identifier, "replicas": number}
                if nodes:
                    case["node_count"] = nodes
                yield scenarios.get(case["kind"]).expand(case)


def selected_cases(plan, selection=None, filters=None):
    """Select frozen cases, never override their business parameters."""
    available = list(cases(plan))
    require(not set(selection or []) - {c["id"] for c in available}, "unknown selected case id")
    selected = [c for c in available if not selection or c["id"] in selection]
    if filters is not None:
        require(isinstance(filters, list) and bool(filters), "case_filters must be a non-empty list")
        wanted = set()
        for item in filters:
            require(
                isinstance(item, dict) and set(item) == {"id", "replicas", "node_count"}, "invalid case filter fields"
            )
            require(
                isinstance(item["id"], str)
                and type(item["replicas"]) is int
                and item["replicas"] > 0
                and type(item["node_count"]) is int
                and item["node_count"] > 0,
                "invalid case filter values",
            )
            key = (item["id"], item["replicas"], item["node_count"])
            require(key not in wanted, "duplicate case filter")
            wanted.add(key)
        keys = {(c["id"], c["replicas"], c.get("node_count")) for c in selected}
        require(wanted <= keys, "case filter is not in the frozen selection")
        selected = [c for c in selected if (c["id"], c["replicas"], c.get("node_count")) in wanted]
    require(bool(selected), "empty case selection")
    return selected
