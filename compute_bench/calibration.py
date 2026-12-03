"""Validate retained workload observations without claiming OS page temperatures."""

import json
import math

from .common import finite, require
from .drivers import validate_result
from .metrics import complete_window_samples, summarize


def access_qualification(plan, starts, ends):
    env = plan["workload"]["deployment"].get("env", {})
    if "HOT_PAGES_PER_REQUEST" not in env:
        return {"status": "not_required"}
    require(set(starts) == set(ends), "runtime stats target set changed")
    rate = float(plan["driver"]["request"].get("query", {}).get("coldRate", 0))
    observations = {}
    for target in starts:
        pair = []
        for result in (starts[target], ends[target]):
            require(result["status"] == "passed", "runtime stats request failed")
            pair.append(json.loads(result["attempts"][-1]["response"]))
        before, after = pair
        for key in ("data_crc32", "data_bytes", "data_seed", "data_pattern", "version", "page_count"):
            require(before[key] == after[key], "workload data or version changed during measurement")
        require(after["probability_algorithm"] == "splitmix64-counter-v1", "unverified probability algorithm")
        requests = after["work_requests"] - before["work_requests"]
        cold = after["cold_requests"] - before["cold_requests"]
        require(requests > 0 and 0 <= cold <= requests, "invalid workload request deltas")
        require(
            after["hot_page_accesses"] - before["hot_page_accesses"] == requests * int(env["HOT_PAGES_PER_REQUEST"]),
            "hot-page access counters do not match completed requests",
        )
        require(
            after["cold_page_accesses"] - before["cold_page_accesses"] == cold * int(env["COLD_PAGES_PER_REQUEST"]),
            "cold-page access counters do not match cold requests",
        )
        tolerance = 6 * math.sqrt(rate * (1 - rate) / requests) + 1 / requests
        require(abs(cold / requests - rate) <= tolerance, "observed cold-request probability inconsistent with plan")
        pages = after["page_count"]
        require(
            pages > 0 and 0 <= after["cold_pages_300s"] <= after["cold_pages_120s"] <= pages,
            "invalid application page-age counters",
        )
        observations[target] = {
            "requests": requests,
            "cold_requests": cold,
            "cold_request_rate": cold / requests,
            "data_crc32": after["data_crc32"],
            "cold_page_fraction_120s": after["cold_pages_120s"] / pages,
            "cold_page_fraction_300s": after["cold_pages_300s"] / pages,
        }
    return {
        "status": "passed",
        "scope": "application explicit accesses, not GC or kernel page temperature",
        "targets": observations,
    }


def verify_warmup(plan, case, profile, targets, raw, before, after, handshake, samples):
    """Recompute the admission decision from the same raw inputs live and offline."""
    duration = profile["warmup_seconds"]
    validate_result(
        raw, targets, qps=case["target_qps"], scope=case["qps_scope"], duration=duration, driver=plan["driver"]
    )
    ids = {target["id"] for target in targets}
    uids = {target["id"]: target["pod_uid"] for target in targets}
    nodes = {target["node"] for target in targets}
    require(
        len(set(uids.values())) == len(ids) == case["replicas"] and all(uids.values()),
        "warmup Pod UID binding incomplete",
    )
    require(handshake["pod_uids"] == uids and set(before) == set(after) == ids, "warmup identity mismatch")
    first = handshake["sample"]
    start, end = raw["window"]["start"], raw["window"]["end"]
    require(
        first in samples and not first["errors"] and set(first["pods"]) == ids and set(first["nodes"]) == nodes,
        "warmup observer first sample incomplete",
    )
    require(
        first["time"] <= handshake["completed"] <= min(v["started"] for v in before.values())
        and all(v["ended"] <= start for v in before.values())
        and all(v["started"] >= end for v in after.values()),
        "warmup evidence does not bracket the load window",
    )
    window_samples = complete_window_samples(samples, start, end)
    metrics = summarize(window_samples, start, end, plan["measurement"]["max_sample_gap_seconds"], ids, nodes)
    require(not metrics["incomplete_reasons"], f"warmup monitoring: {metrics['incomplete_reasons']}")
    require(
        finite(first.get("collection_seconds")) and first["collection_seconds"] >= 0,
        "first sample collection time missing",
    )
    observations = access_qualification(plan, before, after)["targets"]
    target_qps = case["target_qps"] / (len(ids) if case["qps_scope"] == "total" else 1)
    for target in raw["targets"]:
        counts = target["counters"]
        errors = counts.get("errors", 0) + counts.get("after_window_errors", 0)
        require(counts.get("dropped", 0) == 0 and counts["started"] > 0, "warmup dropped requests")
        require(errors / counts["started"] <= plan["acceptance"]["error_rate_max"], "warmup error budget exceeded")
        require(target["success_qps"] >= target_qps * plan["acceptance"]["qps_min_ratio"], "warmup QPS below SLO")
        require(observations[target["id"]]["requests"] == counts["started"], "warmup business request count mismatch")
