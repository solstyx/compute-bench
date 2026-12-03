"""Metrics source adapters and formal-window resource summaries."""

import json
import math
import time
from urllib.parse import urlencode
from urllib.request import urlopen

from .common import finite, require, url_ip_host


def fetch_json(url, timeout=10):
    with urlopen(url, timeout=timeout) as response:
        return json.load(response)


def prometheus_sample(source, node, targets):
    def query(expression, target=None):
        values = {"node": node["name"], "internal_ip": node["internal_ip"], **(target or {})}
        for name, value in values.items():
            expression = expression.replace("<" + name + ">", str(value))
        response = fetch_json(source["url"].rstrip("/") + "/api/v1/query?" + urlencode({"query": expression}))
        require(response.get("status") == "success", "Prometheus query failed")
        results = response["data"]["result"]
        if not results:
            return None
        require(len(results) == 1, "metric query must resolve to exactly one series")
        value = float(results[0]["value"][1])
        require(finite(value), "nonfinite Prometheus metric")
        return value

    require(source.get("freshness_query"), "Prometheus source requires a scrape freshness query")
    age = query(source["freshness_query"])
    require(age is not None and 0 <= age <= source.get("max_age_seconds", 15), "stale Prometheus scrape")
    node_values = {name: query(expression) for name, expression in source["queries"]["node"].items()}
    boot = node_values.pop("boot_id", None)
    pods = {}
    for target in targets:
        pods[target["pod_uid"]] = {
            name: query(expression, {**target, "pod": target["id"]})
            for name, expression in source["queries"]["pod"].items()
        }
    return {
        "schema_version": 1,
        "time": time.time(),
        "node": node_values,
        "boot_id": str(boot) if boot is not None else None,
        "pods": pods,
    }


def node_agent_sample(source, node, targets):
    template = source.get("url_template", "http://{internal_host}:9990/metrics")
    address = node["internal_ip"]
    fields = {"node": node["name"], "internal_ip": address}
    if "{internal_host}" in template:
        fields["internal_host"] = url_ip_host(address)
    url = template.format(**fields)
    url += ("&" if "?" in url else "?") + urlencode([("pod_uid", t["pod_uid"]) for t in targets])
    return fetch_json(url, source.get("timeout_seconds", 5))


#: Metric source kinds -> function(source, node_record, targets) returning the
#: schema_version=1 node snapshot documented in docs/workload-interface.md.
SOURCES = {"node_agent": node_agent_sample, "prometheus": prometheus_sample}


def register_source(kind, function):
    require(kind not in SOURCES, f"metrics source already registered: {kind}")
    SOURCES[kind] = function


def sample(environment, targets, *, node_names=()):
    result = {"time": time.time(), "nodes": {}, "pods": {}, "errors": []}
    groups = {name: [] for name in node_names}
    for target in targets:
        if target.get("node"):
            groups.setdefault(target["node"], []).append(target)
    source = environment.get("metrics_source", {})
    collect = SOURCES.get(source.get("kind", "node_agent"))
    for node, objects in groups.items():
        try:
            require(collect is not None, "unsupported metrics source kind")
            info = next(n for n in environment["nodes"] if n["name"] == node)
            diagnostics = [t for t in environment.get("diagnostic_pods", []) if t.get("node") == node]
            value = collect(source, info, objects + diagnostics)
            require(value.get("schema_version") == 1, "unsupported metrics contract")
            require(abs(time.time() - value["time"]) <= source.get("max_age_seconds", 15), "stale node sample")
            result["nodes"][node] = {**value["node"], "source_time": value["time"], "boot_id": value.get("boot_id")}
            # Diagnostic pods (platform agents declared by the adapter) are summed per role.
            for role in sorted({t.get("role", "diagnostic") for t in diagnostics}):
                members = [
                    value["pods"].get(t["pod_uid"], {}) for t in diagnostics if t.get("role", "diagnostic") == role
                ]
                for key in ("cpu_seconds", "memory_bytes"):
                    result["nodes"][node][role + "_" + key] = (
                        sum(p[key] for p in members) if members and all(finite(p.get(key)) for p in members) else None
                    )
            for target in objects:
                item = value["pods"].get(target["pod_uid"])
                require(item and not item.get("error"), "missing pod metrics")
                result["pods"][target["id"]] = {**item, "source_time": value["time"]}
        except Exception as error:
            result["errors"].append({"node": node, "error": str(error), "time": time.time()})
    if not groups:
        result["errors"].append({"error": "targets have no node/pod attribution"})
    return result


def complete_window_samples(samples, start, end):
    """Keep attempted samples wholly inside the window, including collector timestamps.

    Retain collection errors for summarize() to reject rather than hiding missing metrics.
    """
    selected = []
    for sample in samples:
        if not start <= sample["time"] <= end:
            continue
        require(finite(sample.get("collection_seconds")) and sample["collection_seconds"] >= 0,
                "missing sample collection time")
        if sample["time"] + sample["collection_seconds"] > end:
            continue
        members = [*sample["nodes"].values(), *sample["pods"].values()]
        require(all(finite(member.get("source_time")) for member in members), "missing source timestamp")
        if all(start <= member["source_time"] <= end for member in members):
            selected.append(sample)
    return selected


def summarize(samples, start, end, max_gap, target_ids, nodes):
    formal = [s for s in samples if start <= s["time"] <= end]
    reasons = []
    times = [start, *(s["time"] for s in formal), end]
    if not formal or max(b - a for a, b in zip(times, times[1:])) > max_gap:
        reasons.append("monitoring gap")
    for item in formal:
        if item["errors"] or set(item["pods"]) != set(target_ids) or set(item["nodes"]) != set(nodes):
            reasons.append("incomplete monitoring")
            break

    def series(kind, name, field):
        points = [
            (s[kind].get(name, {}).get("source_time", s["time"]), s[kind].get(name, {}).get(field)) for s in formal
        ]
        points = [(t, value) for t, value in points if start <= t <= end]
        if not points or any(
            not finite(v) or v < 0 or (field in ("memory_limit_bytes", "memory_total_bytes") and v == 0)
            for _, v in points
        ):
            reasons.append(f"missing {kind}/{name}/{field}")
            return None
        boundaries = [start, *(t for t, _ in points), end]
        if max(b - a for a, b in zip(boundaries, boundaries[1:])) > max_gap:
            reasons.append(f"source timestamp gap: {kind}/{name}/{field}")
        return points

    def gauge(points):
        if points is None:
            return None
        values = sorted(v for _, v in points)
        weighted = sum((b[0] - a[0]) * (a[1] + b[1]) / 2 for a, b in zip(points, points[1:]))
        span = points[-1][0] - points[0][0]
        return {
            "mean": weighted / span if span else values[0],
            "p95": values[math.ceil(0.95 * len(values)) - 1],
            "sampled_peak": max(values),
        }

    def cpu(points):
        if not points or len(points) < 2:
            reasons.append("insufficient CPU samples")
            return None
        intervals = [(b[1] - a[1], b[0] - a[0]) for a, b in zip(points, points[1:])]
        if any(delta < 0 or elapsed <= 0 for delta, elapsed in intervals):
            reasons.append("CPU counter reset")
            return None
        elapsed = points[-1][0] - points[0][0]
        return {
            "seconds": points[-1][1] - points[0][1],
            "window_seconds": elapsed,
            "mean_cores": (points[-1][1] - points[0][1]) / elapsed,
            "sampled_peak_cores": max(d / t for d, t in intervals),
            "p95_cores": sorted(d / t for d, t in intervals)[math.ceil(0.95 * len(intervals)) - 1],
        }

    def stable_node_value(name, field):
        values = [s["nodes"].get(name, {}).get(field) for s in formal]
        first = values[0] if values else None
        return first if first is not None and all(value == first for value in values) else None

    output = {"nodes": {}, "pods": {}}
    for name in nodes:
        physical = gauge(series("nodes", name, "physical_used_bytes"))
        available = series("nodes", name, "memory_available_bytes")
        total = series("nodes", name, "memory_total_bytes")
        unavailable_points = None
        if available and total:
            aligned = len(available) == len(total) and all(
                at == tt and 0 <= av <= tv for (at, av), (tt, tv) in zip(available, total)
            )
            ordered = all(b[0] > a[0] for a, b in zip(total, total[1:]))
            if aligned and ordered:
                unavailable_points = [(t, tv - av) for (_, av), (t, tv) in zip(available, total)]
            else:
                reasons.append(f"invalid paired node memory samples: {name}")
        unavailable = gauge(unavailable_points)
        node_cpu = cpu(series("nodes", name, "cpu_seconds"))
        boots = {s["nodes"].get(name, {}).get("boot_id") for s in formal}
        if len(boots) != 1 or None in boots:
            reasons.append("node boot identity missing or changed")
        output["nodes"][name] = {
            "physical_memory": physical,
            "unavailable_memory": unavailable,
            "physical_memory_total_bytes": total[0][1] if total and len({v for _, v in total}) == 1 else None,
            "cpu": node_cpu,
            "cpu_model": stable_node_value(name, "cpu_model"),
            "cpu_logical_count": stable_node_value(name, "cpu_logical_count"),
            "min_headroom": min(v for _, v in available) / max(v for _, v in total)
            if available and total and max(v for _, v in total) > 0
            else None,
        }
    for name in target_ids:
        memory = gauge(series("pods", name, "memory_bytes"))
        pod_cpu = cpu(series("pods", name, "cpu_seconds"))
        oom = series("pods", name, "oom_kills")
        if oom and any(b[1] < a[1] for a, b in zip(oom, oom[1:])):
            reasons.append("OOM counter reset")
        limit = series("pods", name, "memory_limit_bytes")
        output["pods"][name] = {
            "memory": memory,
            "cpu": pod_cpu,
            "oom_kills": oom[-1][1] - oom[0][1] if oom else None,
            "oom_kills_total": max(v for _, v in oom) if oom else None,
            "min_headroom": 1 - memory["sampled_peak"] / min(v for _, v in limit)
            if memory and limit and min(v for _, v in limit) > 0
            else None,
        }
    output["incomplete_reasons"] = sorted(set(reasons))
    output["sample_count"] = len(formal)
    return output
