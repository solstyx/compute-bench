"""Per-trial offline assessment of sealed evidence against the frozen plan and SLO."""

from collections import Counter
from pathlib import Path

from .calibration import access_qualification, verify_warmup
from .common import BenchError, digest, load, quantity, write  # noqa: F401  (write kept for callers)
from .drivers import latency_split, percentile, validate_result
from .environments import usage_face
from .metrics import complete_window_samples, summarize
from . import scenarios
from .workloads import capacity_failure, frozen_app_container, memory_evictions, owned, ready


def assess(directory):
    directory = Path(directory)
    trial = load(directory / "trial.json")
    plan, environment = load(directory / "plan.json"), load(directory / "environment.json")
    usage = usage_face(environment)
    # Node-type identity comes from the adapter-declared feature keys of the group,
    # never from a measurement. It only decides which trials form a comparable pair.
    group_meta = next((g for g in environment.get("node_groups", []) if g.get("id") == trial["group"]), {})
    result = {
        "id": trial["id"],
        "environment": trial["environment"],
        "group": trial["group"],
        "node_type": {key: group_meta.get(key) for key in usage["feature_keys"]},
        "case": trial["case"],
        "profile": trial["profile"],
        "status": "inconclusive",
        "reasons": [],
        "total_seconds": trial["total_seconds"],
        "metrics": None,
        "replicas": trial["case"]["replicas"],
    }
    for field in (
        "ready_seconds",
        "data_preparation_seconds",
        "cooldown_seconds",
        "converge_seconds",
        "measurement_seconds",
        "capture_cleanup_seconds",
    ):
        result[field] = trial.get(field)
    if trial.get("cleanup_incomplete"):
        result["reasons"] = ["resource cleanup not complete"]
        return result
    if trial["execution_status"] == "policy_blocked":
        result["reasons"] = ["scheduler overload protection blocked readiness; not physical capacity evidence"]
        return result
    if trial["execution_status"] == "capacity_failed":
        proven = capacity_failure(
            load(directory / "pods-after.json"), load(directory / "events.json"), trial["case"]["replicas"]
        )
        result.update(
            status="failed" if proven else "inconclusive",
            reasons=[
                "scheduler resource capacity exhausted" if proven else "scheduler failure lacks resource evidence"
            ],
        )
        return result
    if not trial.get("capture_error") and owned(plan["workload"]["deployment"]) and all(
        (directory / name).exists() for name in ("pods-before.json", "pods-after.json", "events.json")
    ):
        evicted = memory_evictions(
            load(directory / "pods-before.json"), load(directory / "pods-after.json"),
            load(directory / "events.json"), trial["case"]["replicas"],
        )
        if evicted:
            result.update(status="failed", reasons=["kubelet memory eviction; workload cannot sustain frozen replica count"], memory_evictions=evicted)
            return result
    if trial["execution_status"] != "completed" or trial.get("capture_error"):
        result["reasons"] = [trial.get("error", trial.get("capture_error", "incomplete trial"))]
        return result
    requests = load(directory / "requests.json")
    targets = load(directory / "targets.json")
    samples = load(directory / "samples.json")
    try:
        if plan["measurement"].get("verify_warmup"):
            original = {p["metadata"]["name"]: p["metadata"]["uid"] for p in load(directory / "pods-before.json")}
            if original != {t["id"]: t["pod_uid"] for t in targets}:
                raise BenchError("observer targets differ from original Pods")
            start_stats = load(directory / "workload-stats-start.json")
            verify_warmup(plan, trial["case"], trial["profile"], targets, load(directory / "warmup-requests.json"),
                          load(directory / "workload-stats-prewarm.json"), start_stats,
                          load(directory / "observer-ready.json"), samples)
            if any(v["ended"] > requests["window"]["start"] for v in start_stats.values()):
                raise BenchError("measurement began before the warmup finished")
            end_stats = load(directory / "workload-stats-end.json")
            if set(start_stats) != set(end_stats) or any(v["started"] < requests["window"]["end"] for v in end_stats.values()):
                raise BenchError("runtime counters do not bracket the measurement")
            counters = access_qualification(plan, start_stats, end_stats)["targets"]
            if any(counters[t["id"]]["requests"] != t["counters"]["started"] for t in requests["targets"]):
                raise BenchError("measurement business request count mismatch")
            samples = complete_window_samples(samples, requests["window"]["start"], requests["window"]["end"])
        validate_result(
            requests,
            targets,
            qps=trial["case"]["target_qps"],
            scope=trial["case"]["qps_scope"],
            duration=trial["profile"]["duration_seconds"],
            driver=plan["driver"],
        )
    except (ValueError, KeyError, TypeError, OSError) as error:
        result["reasons"] = [str(error)]
        return result
    ids = [t["id"] for t in targets]
    nodes = sorted({t["node"] for t in targets if t.get("node")})
    window = requests["window"]
    metrics = summarize(
        samples,
        window["start"],
        window["end"],
        plan["measurement"]["max_sample_gap_seconds"],
        ids,
        nodes,
    )
    result["metrics"] = metrics
    failures, incomplete = [], list(metrics["incomplete_reasons"])
    acceptance = plan["acceptance"]
    target_qps = trial["case"]["target_qps"] / (1 if trial["case"]["qps_scope"] == "per_replica" else len(ids))
    latency = Counter()
    classes = {}
    split = latency_split(plan["driver"])
    if split:
        classes = {label: Counter() for label in (split["true_label"], split["false_label"], "unclassified")}
    success_count, errors = 0, 0
    for request in requests["targets"]:
        count = request["counters"]
        succeeded = count.get("success", 0)
        failed = count.get("errors", 0) + count.get("after_window_errors", 0)
        success_count += succeeded
        errors += failed
        latency.update(request["latency_histogram"])
        for label, bins in classes.items():
            bins.update(request["latency_histograms_by_class"][label])
        valid_load = count.get("dropped", 0) == 0 and count.get("started", 0) > 0
        if request["success_qps"] < target_qps * acceptance["qps_min_ratio"] and valid_load:
            failures.append(f"{request['id']}: successful QPS below SLO")
        if count.get("started", 0) and (not succeeded or failed / count["started"] > acceptance["error_rate_max"]):
            failures.append(f"{request['id']}: request error budget exceeded")
        p99 = percentile(request["latency_histogram"], 0.99)
        if valid_load and (p99 is None or p99 > acceptance["p99_max_ms"]):
            failures.append(f"{request['id']}: P99 exceeds SLO")
        if not valid_load:
            incomplete.append(f"{request['id']}: offered load incomplete; cannot infer service capacity")
    service_limits = list(failures)
    before = load(directory / "pods-before.json")
    after = load(directory / "pods-after.json")
    result["observed_program_sha256"] = (
        digest(
            sorted(
                [
                    {
                        "containers": [
                            {key: c.get(key) for key in ("image", "command", "args", "env", "resources")}
                            for c in p["spec"]["containers"]
                        ],
                        "image_ids": sorted(c.get("imageID", "") for c in p["status"].get("containerStatuses", [])),
                    }
                    for p in before
                ],
                key=lambda value: digest(value),
            )
        )
        if before
        else None
    )
    actual = {p["metadata"]["uid"]: p for p in after}
    if set(actual) != {p["metadata"]["uid"] for p in before}:
        failures.append("workload replica set changed")
    deployment = plan["workload"]["deployment"]
    if before and usage["pod_feature_checks"]:
        measured_pods = (
            load(directory / "pods-measurement-start.json")
            if (directory / "pods-measurement-start.json").exists()
            else []
        )
        expected = {n["name"]: n.get("expected_features", {}) for n in environment["nodes"]}
        for feature, rule in sorted(usage["pod_feature_checks"].items()):
            truthy = [value.lower() for value in rule["true_values"]]
            if len(measured_pods) != len(before) or any(
                (p["metadata"].get("annotations", {}).get(rule["annotation"], "").lower() in truthy)
                != bool(expected.get(p["spec"]["nodeName"], {}).get(feature, False))
                for p in measured_pods + after
            ):
                incomplete.append(f"actual Pod {feature} state not verified")
    preparation = load(directory / "preparation.json")
    if set(preparation) != set(ids):
        incomplete.append("preparation target coverage mismatch")
    for identifier, stages in preparation.items():
        for stage in ("readiness", "prepare", "verify"):
            required = plan["workload"].get(stage, {}).get("kind", "none") != "none"
            if stages.get(stage, {}).get("status") != ("passed" if required else "not_required"):
                incomplete.append(f"{identifier}: required preparation evidence missing")
    for pod in before:
        current = actual.get(pod["metadata"]["uid"])
        if not current or not ready(current) or current["spec"].get("nodeName") != pod["spec"].get("nodeName"):
            failures.append("pod identity/readiness/placement changed")
        for container in (current or {}).get("status", {}).get("containerStatuses", []):
            initial = next(
                (c for c in pod.get("status", {}).get("containerStatuses", []) if c["name"] == container["name"]), {}
            )
            initial_count = 0 if owned(deployment) else initial.get("restartCount", 0)
            if container.get("restartCount", 0) > initial_count:
                failures.append("pod restarted")
        for container in (current or {}).get("spec", {}).get("containers", []):
            observed = next(
                (s for s in current.get("status", {}).get("containerStatuses", []) if s["name"] == container["name"]),
                {},
            )
            expected_digest = container["image"].split("@", 1)[-1]
            if "@sha256:" in container["image"] and not observed.get("imageID", "").endswith(expected_digest):
                incomplete.append("actual image digest not verified")
        if owned(deployment) and current:
            app = current["spec"]["containers"][0]
            expected = frozen_app_container(deployment)
            for field in ("image", "command", "args"):
                value = deployment.get(field, expected.get(field))
                if field == "image" and isinstance(value, dict):
                    node_info = next(n for n in environment["nodes"] if n["name"] == current["spec"]["nodeName"])
                    value = value.get(node_info["node_info"].get("architecture"))
                if value is not None and app.get(field) != value:
                    incomplete.append("actual application differs from frozen workload")
            if deployment.get("env"):
                actual_env = {v["name"]: v.get("value") for v in app.get("env", [])}
                if any(actual_env.get(k) != str(v) for k, v in deployment["env"].items()):
                    incomplete.append("actual application environment differs from plan")
            for scope in ("requests", "limits"):
                for key in ("cpu", "memory"):
                    if quantity(app.get("resources", {}).get(scope, {}).get(key, "0")) != quantity(
                        deployment["resources"][scope][key]
                    ):
                        incomplete.append("actual resource declaration differs from plan")
    cleanup = load(directory / "cleanup.json")
    if any(not c.get("deleted") for c in cleanup):
        incomplete.append("resource cleanup not complete")
    scenario = scenarios.get(trial["case"]["kind"])
    budget_metric = acceptance.get("density_memory_metric", "physical_memory")
    result["density_memory_metric"] = budget_metric
    for kind in ("nodes", "pods"):
        for name, item in metrics[kind].items():
            if item.get("min_headroom") is not None and item["min_headroom"] < acceptance["memory_headroom_min_ratio"]:
                reason = f"{kind}/{name}: insufficient memory headroom"
                failures.append(reason)
                service_limits.append(reason)
            oom = item.get("oom_kills_total" if owned(deployment) else "oom_kills")
            if kind == "pods" and oom is not None and oom > 0:
                failures.append(f"{name}: OOM")
            gate = scenario.node_gate(item, trial["case"], acceptance) if kind == "nodes" else None
            if gate and gate[0] == "failed":
                reason = f"{name}: {gate[1]}"
                failures.append(reason)
                service_limits.append(reason)
            elif gate and gate[0] == "inconclusive":
                incomplete.append(f"{name}: {gate[1]}")
    result["status"] = "failed" if failures else "inconclusive" if incomplete else "passed"
    result["reasons"] = sorted(set(failures + incomplete))
    if scenario.frontier and service_limits and not incomplete and failures == service_limits:
        result["density_limit_reasons"] = sorted(set(service_limits))
    result["success_qps"] = success_count / window["duration_seconds"]
    result["successful_requests"] = success_count
    result["errors"] = errors
    result["p99_ms"] = percentile(latency, 0.99)
    result["p50_ms"] = percentile(latency, 0.5)
    result["p95_ms"] = percentile(latency, 0.95)
    if classes:
        result["latency_by_class"] = {
            label: {
                "samples": sum(bins.values()),
                "p50_ms": percentile(bins, 0.5),
                "p95_ms": percentile(bins, 0.95),
                "p99_ms": percentile(bins, 0.99),
            }
            for label, bins in classes.items()
        }
    result["latency_mean_ms"] = (
        sum(r.get("latency_total_ms", 0) for r in requests["targets"]) / sum(latency.values())
        if sum(latency.values()) and all("latency_total_ms" in r for r in requests["targets"])
        else None
    )
    per_pod_p99 = [percentile(r["latency_histogram"], 0.99) for r in requests["targets"]]
    result["worst_pod_p99_ms"] = max((p for p in per_pod_p99 if p is not None), default=None)
    result["node_count"] = len(nodes)
    result["physical_memory_p95"] = (
        sum(n["physical_memory"]["p95"] for n in metrics["nodes"].values() if n["physical_memory"])
        if nodes and not incomplete
        else None
    )
    result["unavailable_memory_p95"] = (
        sum(n["unavailable_memory"]["p95"] for n in metrics["nodes"].values() if n.get("unavailable_memory"))
        if nodes and not incomplete
        else None
    )
    # Business-level Pod cgroup memory: a general-purpose metric available on any
    # Kubernetes Pod. Feature-effect rules may select it as their paired metric.
    result["pod_memory_p95"] = (
        sum(p["memory"]["p95"] for p in metrics["pods"].values() if p.get("memory")) if not incomplete else None
    )
    result["node_cpu_mean_cores"] = (
        sum(n["cpu"]["mean_cores"] for n in metrics["nodes"].values() if n["cpu"]) if nodes and not incomplete else None
    )
    result["node_cpu_seconds_per_1000_success"] = (
        result["node_cpu_mean_cores"] * window["duration_seconds"] / success_count * 1000
        if result["node_cpu_mean_cores"] is not None and success_count
        else None
    )
    result["comparison_environment"] = {
        "cluster_uid": environment.get("cluster_uid"),
        "platform": environment.get("platform"),
        "network_path": group_meta.get("network_path", environment.get("network_path")),
    }
    result["node_shapes"] = [
        {
            "cpu": n["capacity"].get("cpu"),
            "memory": n["capacity"].get("memory"),
            "physical_memory_bytes": node_metrics.get("physical_memory_total_bytes"),
            "cpu_model": node_metrics.get("cpu_model"),
            "cpu_logical_count": node_metrics.get("cpu_logical_count"),
            "architecture": n["node_info"].get("architecture"),
            "os_image": n["node_info"].get("osImage"),
            "kernel": n["node_info"].get("kernelVersion"),
            "container_runtime": n["node_info"].get("containerRuntimeVersion"),
            "kubelet": n["node_info"].get("kubeletVersion"),
        }
        for n in environment["nodes"]
        if n["name"] in nodes
        for node_metrics in [metrics["nodes"][n["name"]]]
    ]
    return result
