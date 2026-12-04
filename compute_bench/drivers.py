"""Fixed-arrival HTTP load and a versioned external driver contract."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import math
import os
from pathlib import Path
import queue
import re
import threading
import time
from urllib.parse import urlencode, urlsplit

from .common import digest, execute, finite, load, pointer, positive, require, write


class Histogram:
    """Logarithmic buckets with <= 0.1% relative upper-bound error."""

    def __init__(self):
        self.bins = Counter()
        self.total_ms = 0.0
        self.maximum_ms = 0.0

    def add(self, milliseconds):
        bucket = int(math.ceil(math.log1p(max(0, milliseconds)) * 1000))
        self.bins[bucket] += 1
        self.total_ms += milliseconds
        self.maximum_ms = max(self.maximum_ms, milliseconds)
        return bucket

    def export(self):
        return {str(k): n for k, n in sorted(self.bins.items())}


def percentile(histogram, fraction):
    count = sum(histogram.values())
    if not count:
        return None
    threshold, seen = math.ceil(count * fraction), 0
    for key in sorted(histogram, key=int):
        seen += histogram[key]
        if seen >= threshold:
            return math.expm1(int(key) / 1000)


def assertions(status, body, expected):
    return _response_result(status, body, expected)[0]


def _response_result(status, body, expected, split=None):
    if status not in expected["status_codes"]:
        return False, None
    checks = expected.get("json_checks", [])
    try:
        value = json.loads(body) if checks or split else None
        if not all(pointer(value, c["pointer"]) == c["equals"] for c in checks):
            return False, None
    except (ValueError, KeyError, IndexError, TypeError):
        return (False, None) if checks else (True, "unclassified")
    if not split:
        return True, None
    try:
        flag = pointer(value, split["pointer"])
    except (ValueError, KeyError, IndexError, TypeError):
        flag = None
    label = split["true_label"] if flag is True else split["false_label"] if flag is False else "unclassified"
    return True, label


def _split_labels(split):
    return split["true_label"], split["false_label"], "unclassified"


def latency_split(driver):
    return driver.get("latency_split") if driver and driver.get("kind") == "http" else None


def http_request(base, request, timeout=10, connection=None):
    parsed = urlsplit(base)
    require(parsed.scheme in ("http", "https") and parsed.hostname, "invalid HTTP target")
    if connection is None:
        cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        connection = cls(parsed.hostname, parsed.port, timeout=timeout)
    headers = dict(request.get("headers", {}))
    for name, reference in request.get("secret_headers", {}).items():
        require(reference in os.environ, f"missing secret reference: {reference}")
        headers[name] = os.environ[reference]
    body = request.get("body")
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
    path = parsed.path.rstrip("/") + request["path"]
    query = request.get("query", {})
    if query:
        path += ("&" if "?" in path else "?") + urlencode(query)
    connection.request(request.get("method", "GET"), path, body=body, headers=headers)
    response = connection.getresponse()
    payload = response.read()
    return response.status, payload, connection


def http_load(targets, driver, *, qps, scope, duration, warmup=0, start_at=None):
    """Schedule independently of completions; bounded queues expose missed load."""
    require(bool(targets) and positive(qps) and positive(duration), "positive load and nonempty targets required")
    require(scope in ("total", "per_replica") and finite(warmup) and warmup >= 0, "invalid load scope/warmup")
    per_target_qps = qps if scope == "per_replica" else qps / len(targets)
    concurrency = driver.get("concurrency", 8)
    timeout = driver.get("timeout_seconds", 10)
    arrival_guard = driver.get("arrival_guard_seconds", 0)
    require(type(concurrency) is int and concurrency > 0 and positive(timeout), "invalid HTTP concurrency/timeout")
    require(type(driver.get("queue_size", 1)) is int and driver.get("queue_size", 1) > 0, "invalid HTTP queue size")
    require(finite(arrival_guard) and 0 <= arrival_guard < duration, "HTTP arrival guard must fit inside the window")
    # Keep the full offered count and reserve time for dispatcher wake-up before the cutoff.
    dispatch_fraction = (duration - arrival_guard) / duration
    split = driver.get("latency_split")
    if "latency_split" in driver:
        _validate_split(split)
    request = driver["request"]
    sequence_query = request.get("sequence_query")
    if "sequence_query" in request:
        _validate_sequence_query(request)
    for reference in request.get("secret_headers", {}).values():
        require(reference in os.environ, f"missing secret reference: {reference}")
    if warmup:
        http_load(targets, driver, qps=qps, scope=scope, duration=warmup, start_at=time.time() + 0.05)
    wall_start = max(start_at or 0, time.time() + 0.1)
    process_start = time.process_time()
    client_start = time.monotonic()
    mono_start = time.monotonic() + max(0, wall_start - time.time())
    stop_at = mono_start + duration

    def one(target):
        work = queue.Queue(maxsize=driver.get("queue_size", concurrency * 2))
        successes, failures, wire = Histogram(), Histogram(), Histogram()
        split_bins = {label: Counter() for label in _split_labels(split)} if split else None
        counters = Counter()
        drop_reasons, drop_events = Counter(), []
        timeline = {}

        def record_drop(reason, scheduled, index):
            # Bounded diagnostic evidence only; arrival, queue and window semantics stay unchanged.
            counters["dropped"] += 1
            drop_reasons[reason] += 1
            if len(drop_events) < 64:
                drop_events.append({"reason": reason, "index": index, "scheduled_offset_seconds": scheduled - mono_start, "observed_offset_seconds": time.monotonic() - mono_start})
        lock = threading.Lock()

        def worker():
            connection = None
            while True:
                arrival = work.get()
                try:
                    if arrival is None:
                        if connection:
                            connection.close()
                        return
                    scheduled, index = arrival
                    began = time.monotonic()
                    if began >= stop_at:
                        with lock:
                            record_drop("window_closed_before_start", scheduled, index)
                        continue
                    status = None
                    try:
                        offered = request
                        if sequence_query:
                            offered = {**request, "query": {**request.get("query", {}), sequence_query: index}}
                        status, payload, connection = http_request(target["url"], offered, timeout, connection)
                        good, label = _response_result(status, payload, driver["success"], split)
                        category = "business" if status in driver["success"]["status_codes"] else "http"
                    except Exception:
                        good, category = False, "transport"
                        if connection:
                            connection.close()
                        connection = None
                    ended = time.monotonic()
                    with lock:
                        counters["started"] += 1
                        bucket = (successes if good else failures).add((ended - scheduled) * 1000)
                        if good and split_bins is not None:
                            split_bins[label][bucket] += 1
                        wire.add((ended - began) * 1000)
                        if ended >= stop_at:
                            counters["after_window_success" if good else "after_window_errors"] += 1
                        else:
                            counters["success" if good else "errors"] += 1
                            if not good:
                                counters[category + "_errors"] += 1
                            second = int(ended - mono_start)
                            item = timeline.setdefault(str(second), {"success": 0, "errors": 0})
                            item["success" if good else "errors"] += 1
                finally:
                    work.task_done()

        workers = [threading.Thread(target=worker, daemon=True) for _ in range(concurrency)]
        for thread in workers:
            thread.start()
        scheduled_count = int(math.ceil(duration * per_target_qps))
        for index in range(scheduled_count):
            scheduled = mono_start + (index / per_target_qps) * dispatch_fraction
            delay = scheduled - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            counters["scheduled"] += 1
            try:
                work.put_nowait((scheduled, index))
            except queue.Full:
                with lock:
                    record_drop("queue_full", scheduled, index)
        remaining = stop_at - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        for _ in workers:
            work.put(None)
        for thread in workers:
            thread.join(timeout + 2)
        require(all(not thread.is_alive() for thread in workers), "HTTP worker did not finish")
        attempts = counters["started"]
        histogram = successes.export()
        result = {
            "id": target["id"],
            "pod_uid": target.get("pod_uid"),
            "url": target["url"],
            "counters": dict(counters),
            "success_qps": counters["success"] / duration,
            "error_rate": (counters["errors"] + counters["after_window_errors"]) / attempts if attempts else None,
            "latency_histogram": histogram,
            "failed_histogram": failures.export(),
            "wire_histogram": wire.export(),
            "p99_ms": percentile(histogram, 0.99),
            "p50_ms": percentile(histogram, 0.5),
            "p95_ms": percentile(histogram, 0.95),
            "latency_total_ms": successes.total_ms,
            "latency_max_ms": successes.maximum_ms,
            "timeline": timeline,
            "drop_diagnostics": {"reasons": dict(drop_reasons), "events": drop_events, "event_limit": 64},
        }
        if split_bins is not None:
            result["latency_histograms_by_class"] = {
                label: {str(k): v for k, v in sorted(bins.items())} for label, bins in split_bins.items()
            }
        return result

    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        results = list(pool.map(one, targets))
    window = {"start": wall_start, "end": wall_start + duration, "duration_seconds": duration}
    if arrival_guard:
        window["arrival_guard_seconds"] = arrival_guard
    return {
        "schema_version": 1,
        "driver": "http-v1",
        "request_sha256": digest(driver),
        "window": window,
        "target_qps": qps,
        "qps_scope": scope,
        "latency_scope": "requests started in the formal window, including their drain completions",
        "client": {
            "cpu_seconds": time.process_time() - process_start,
            "elapsed_seconds": time.monotonic() - client_start,
            "logical_cpus": os.cpu_count(),
        },
        "targets": results,
    }


def _validate_histogram(histogram, *, canonical=False):
    require(
        isinstance(histogram, dict)
        and all(
            (re.fullmatch(r"0|[1-9][0-9]{0,4}", str(k)) if canonical else str(k).isdigit())
            and int(k) <= 50000
            and type(v) is int
            and v >= 0
            for k, v in histogram.items()
        ),
        "invalid histogram",
    )


def validate_result(result, targets, *, qps, scope, duration, driver=None):
    require(result.get("schema_version") == 1, "invalid driver result version")
    if driver is not None:
        expected = driver if driver["kind"] == "http" else driver.get("request", {})
        require(result.get("request_sha256") == digest(expected), "driver request definition differs from frozen plan")
    require({r["id"] for r in result["targets"]} == {t["id"] for t in targets}, "driver target coverage mismatch")
    require(len(result["targets"]) == len(targets), "duplicate driver targets")
    window = result["window"]
    require(
        abs(window["duration_seconds"] - duration) <= 0.01 and abs(window["end"] - window["start"] - duration) <= 0.01,
        "driver window mismatch",
    )
    require(result["target_qps"] == qps and result["qps_scope"] == scope, "driver load differs from plan")
    if driver is not None and driver["kind"] == "http":
        require(
            window.get("arrival_guard_seconds", 0) == driver.get("arrival_guard_seconds", 0),
            "HTTP arrival guard differs from frozen plan",
        )
    split = latency_split(driver)
    if split is not None:
        _validate_split(split)
    for item in result["targets"]:
        counts = item["counters"]
        require(all(type(v) is int and v >= 0 for v in counts.values()), "invalid request counters")
        expected_arrivals = math.ceil(duration * qps / (len(targets) if scope == "total" else 1))
        require(counts.get("scheduled") == expected_arrivals, "offered arrivals differ from frozen target")
        target = next(t for t in targets if t["id"] == item["id"])
        require(
            item.get("pod_uid") == target.get("pod_uid") and item.get("url") == target["url"],
            "driver endpoint identity mismatch",
        )
        completed = counts.get("success", 0) + counts.get("errors", 0)
        require(
            counts.get("scheduled", 0) == counts.get("dropped", 0) + counts.get("started", 0),
            "driver silently lost scheduled requests",
        )
        require(
            counts.get("started", 0)
            == completed + counts.get("after_window_success", 0) + counts.get("after_window_errors", 0),
            "incomplete request accounting",
        )
        for key, count in (
            ("latency_histogram", counts.get("success", 0) + counts.get("after_window_success", 0)),
            ("failed_histogram", counts.get("errors", 0) + counts.get("after_window_errors", 0)),
        ):
            histogram = item[key]
            _validate_histogram(histogram, canonical=split is not None)
            require(sum(histogram.values()) == count, "histogram count mismatch")
        if split is not None:
            split_bins = item.get("latency_histograms_by_class")
            require(
                isinstance(split_bins, dict) and set(split_bins) == set(_split_labels(split)),
                "latency split classes differ from frozen plan",
            )
            combined = Counter()
            for bins in split_bins.values():
                _validate_histogram(bins, canonical=True)
                combined.update(bins)
            require(
                +combined == +Counter(item["latency_histogram"]), "latency split bins do not match overall successes"
            )
        require(
            finite(item["success_qps"]) and abs(item["success_qps"] - counts.get("success", 0) / duration) < 1e-6,
            "incorrect successful QPS",
        )
    return result


def _command_load(targets, driver, output, **settings):
    input_path = output.with_name("driver-input.json").resolve()
    write(
        input_path,
        {"schema_version": 1, "targets": targets, "settings": settings, "request": driver.get("request", {})},
    )
    argv = [
        part.replace("{input}", str(input_path)).replace("{output}", str(output.resolve())) for part in driver["argv"]
    ]
    execute(argv, timeout=settings["duration"] + settings.get("warmup", 0) + driver.get("timeout_seconds", 60))
    return load(output)


def _validate_split(split):
    require(
        isinstance(split, dict) and set(split) == {"pointer", "true_label", "false_label"},
        "invalid latency_split fields",
    )
    path = split["pointer"]
    require(
        isinstance(path, str) and (not path or path.startswith("/")) and not re.search(r"~(?![01])", path),
        "invalid latency_split JSON pointer",
    )
    labels = _split_labels(split)
    require(
        all(isinstance(label, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,31}", label) for label in labels)
        and len(set(labels)) == 3,
        "invalid or duplicate latency_split labels",
    )


def _validate_sequence_query(request):
    name = request["sequence_query"]
    require(
        isinstance(name, str) and bool(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,31}", name)), "invalid sequence_query name"
    )
    require(
        isinstance(request.get("query", {}), dict)
        and name not in request.get("query", {})
        and "?" not in request["path"],
        "sequence_query requires a path without query and a unique query key",
    )


def _validate_http(driver):
    request = driver["request"]
    require(request["method"] in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"), "invalid HTTP method")
    require(request["path"].startswith("/"), "HTTP path must start with /")
    require(bool(driver.get("success", {}).get("status_codes")), "explicit HTTP success criteria required")
    require(isinstance(driver.get("concurrency", 8), int) and driver.get("concurrency", 8) > 0, "invalid concurrency")
    guard = driver.get("arrival_guard_seconds", 0)
    require(finite(guard) and guard >= 0, "invalid HTTP arrival guard")

    if "latency_split" in driver:
        _validate_split(driver["latency_split"])
    if "sequence_query" in request:
        _validate_sequence_query(request)


def _validate_command(driver):
    require(bool(driver.get("argv")) and bool(driver.get("version")), "command driver needs argv and version")


class Driver:
    """A load driver. warmup "separate" runs warmup before measurement via the same
    driver; "inline" passes warmup seconds to the driver itself."""

    def __init__(self, load, validate, warmup):
        require(warmup in ("separate", "inline"), "driver warmup must be separate or inline")
        self.load, self.validate, self.warmup = load, validate, warmup


DRIVERS = {
    "http": Driver(
        lambda targets, driver, output, **settings: http_load(targets, driver, **settings), _validate_http, "separate"
    ),
    "command": Driver(_command_load, _validate_command, "inline"),
}


def register_driver(kind, driver):
    require(kind not in DRIVERS, f"driver already registered: {kind}")
    DRIVERS[kind] = driver


def driver_type(driver):
    require(driver["kind"] in DRIVERS, "unsupported driver; use command adapter for custom protocols")
    return DRIVERS[driver["kind"]]


def run_driver(targets, driver, output, **settings):
    output = Path(output)
    result = driver_type(driver).load(targets, driver, output, **settings)
    validate_result(
        result, targets, qps=settings["qps"], scope=settings["scope"], duration=settings["duration"], driver=driver
    )
    write(output, result)
    return result
