from collections import Counter
from copy import deepcopy
import json
import time
import unittest
from unittest.mock import patch

from compute_bench.common import BenchError, digest
from compute_bench.drivers import driver_type, http_load, validate_result


DRIVER = {
    "kind": "http",
    "concurrency": 2,
    "request": {"method": "GET", "path": "/work", "sequence_query": "seq", "query": {"coldRate": 0.01}},
    "success": {"status_codes": [200], "json_checks": [{"pointer": "/ok", "equals": True}]},
    "latency_split": {"pointer": "/touched_cold", "true_label": "cold", "false_label": "non_cold"},
}
TARGETS = [{"id": "p", "url": "http://127.0.0.1:8080"}]


class LatencySplitTests(unittest.TestCase):
    def test_split_classifies_actual_markers_but_not_failed_responses(self):
        sent = []
        replies = [
            {"ok": True, "touched_cold": True},
            {"ok": True, "touched_cold": False},
            {"ok": True, "touched_cold": 1},
            {"ok": True},
            {"ok": False, "touched_cold": True},
        ]

        def request(_url, spec, *_args):
            self.assertEqual(spec["query"]["coldRate"], 0.01)
            seq = spec["query"]["seq"]
            sent.append(seq)
            return 200, json.dumps(replies[seq]).encode(), None

        with patch("compute_bench.drivers.http_request", request):
            raw = http_load(TARGETS, DRIVER, qps=10, scope="total", duration=0.5)
        validate_result(raw, TARGETS, qps=10, scope="total", duration=0.5, driver=DRIVER)
        self.assertEqual(sorted(sent), list(range(5)))
        self.assertEqual(DRIVER["request"]["query"], {"coldRate": 0.01})
        item = raw["targets"][0]
        classes = item["latency_histograms_by_class"]
        self.assertEqual(
            {label: sum(bins.values()) for label, bins in classes.items()},
            {"cold": 1, "non_cold": 1, "unclassified": 2},
        )
        self.assertEqual(sum(item["failed_histogram"].values()), 1)

        changed = deepcopy(raw)
        changed_item = changed["targets"][0]
        changed_item["latency_histograms_by_class"]["cold"] = {"50000": 1}
        with self.assertRaisesRegex(BenchError, "bins do not match"):
            validate_result(changed, TARGETS, qps=10, scope="total", duration=0.5, driver=DRIVER)
        del changed_item["latency_histograms_by_class"]
        with self.assertRaisesRegex(BenchError, "classes differ"):
            validate_result(changed, TARGETS, qps=10, scope="total", duration=0.5, driver=DRIVER)

    def test_drain_counts_in_latency_but_not_success_qps(self):
        def slow(*_args):
            time.sleep(0.35)
            return 200, b'{"ok":true,"touched_cold":true}', None

        with patch("compute_bench.drivers.http_request", slow):
            raw = http_load(TARGETS, DRIVER, qps=1, scope="total", duration=0.25)
        validate_result(raw, TARGETS, qps=1, scope="total", duration=0.25, driver=DRIVER)
        item = raw["targets"][0]
        self.assertEqual(item["success_qps"], 0)
        self.assertEqual(item["counters"]["after_window_success"], 1)
        self.assertEqual(Counter(item["latency_histogram"]), Counter(item["latency_histograms_by_class"]["cold"]))

    def test_old_driver_keeps_original_evidence_contract(self):
        driver = deepcopy(DRIVER)
        del driver["latency_split"], driver["request"]["sequence_query"]
        with patch("compute_bench.drivers.http_request", return_value=(200, b'{"ok":true}', None)):
            raw = http_load(TARGETS, driver, qps=5, scope="total", duration=0.25)
        self.assertEqual(raw["request_sha256"], digest(driver))
        self.assertNotIn("latency_histograms_by_class", raw["targets"][0])
        validate_result(raw, TARGETS, qps=5, scope="total", duration=0.25, driver=driver)

    def test_invalid_split_fields_and_conflicting_sequence_are_rejected(self):
        for mutation in (
            {"latency_split": None},
            {"latency_split": {"pointer": "/bad~2", "true_label": "cold", "false_label": "non_cold"}},
            {"latency_split": {"pointer": "/ok", "true_label": "unclassified", "false_label": "non_cold"}},
            {"request": {"method": "GET", "path": "/work?seq=100", "sequence_query": "seq"}},
            {"request": {"method": "GET", "path": "/work", "sequence_query": "seq", "query": {"seq": 100}}},
        ):
            with self.subTest(mutation=mutation), self.assertRaises(BenchError):
                driver = {**DRIVER, **mutation}
                driver_type(driver).validate(driver)
