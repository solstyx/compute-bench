from copy import deepcopy
import json
import unittest

from compute_bench.calibration import access_qualification, verify_warmup
from compute_bench.common import BenchError, digest


class AccessQualificationTests(unittest.TestCase):
    def setUp(self):
        self.plan = {
            "workload": {"deployment": {"env": {"HOT_PAGES_PER_REQUEST": "16", "COLD_PAGES_PER_REQUEST": "32"}}},
            "driver": {"request": {"query": {"coldRate": 0.01}}},
        }
        self.before = {
            "data_crc32": 10,
            "data_bytes": 1073741824,
            "data_seed": 1,
            "data_pattern": "records",
            "version": "2",
            "page_count": 262144,
            "probability_algorithm": "splitmix64-counter-v1",
            "work_requests": 100,
            "cold_requests": 1,
            "hot_page_accesses": 1600,
            "cold_page_accesses": 32,
        }
        self.after = {
            **self.before,
            "work_requests": 100100,
            "cold_requests": 1001,
            "hot_page_accesses": 1601600,
            "cold_page_accesses": 32032,
            "cold_pages_120s": 80000,
            "cold_pages_300s": 70000,
        }

    def hooks(self, value):
        return {"pod": {"status": "passed", "attempts": [{"response": json.dumps(value)}]}}

    def test_valid_measurement(self):
        result = access_qualification(self.plan, self.hooks(self.before), self.hooks(self.after))
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["targets"]["pod"]["cold_request_rate"], 0.01)

    def test_original_all_cold_probability_rejected(self):
        after = {**self.after, "cold_requests": 100001, "cold_page_accesses": 3200032}
        with self.assertRaisesRegex(BenchError, "probability"):
            access_qualification(self.plan, self.hooks(self.before), self.hooks(after))

    def test_corrupted_data_or_access_counters_rejected(self):
        for key in ("data_crc32", "hot_page_accesses", "cold_page_accesses"):
            after = deepcopy(self.after)
            after[key] += 1
            with self.assertRaises(BenchError):
                access_qualification(self.plan, self.hooks(self.before), self.hooks(after))

    def test_failed_stats_not_qualified(self):
        end = self.hooks(self.after)
        end["pod"]["status"] = "failed"
        with self.assertRaises(BenchError):
            access_qualification(self.plan, self.hooks(self.before), end)

    def test_warmup_requires_original_uid_accounting_and_observer_coverage(self):
        self.plan["driver"]["kind"] = "http"
        self.plan["measurement"] = {"max_sample_gap_seconds": 5}
        self.plan["acceptance"] = {"error_rate_max": 0.001, "qps_min_ratio": 0.95}
        case = {"target_qps": 10000, "qps_scope": "per_replica", "replicas": 1}
        profile = {"warmup_seconds": 10}
        target = {"id": "pod", "url": "http://pod", "pod_uid": "uid", "node": "node"}
        raw = {
            "schema_version": 1,
            "target_qps": 10000,
            "qps_scope": "per_replica",
            "request_sha256": digest(self.plan["driver"]),
            "window": {"start": 10, "end": 20, "duration_seconds": 10},
            "targets": [
                {
                    **target,
                    "counters": {"started": 100000, "scheduled": 100000, "success": 100000},
                    "success_qps": 10000,
                    "failed_histogram": {},
                    "latency_histogram": {"1": 100000},
                }
            ],
        }
        before, after = self.hooks(self.before), self.hooks(self.after)
        before["pod"].update(started=8, ended=9)
        after["pod"].update(started=21, ended=22)
        samples = [
            {
                "time": t,
                "errors": [],
                "collection_seconds": 0.1,
                "nodes": {
                    "node": {
                        "source_time": t,
                        "physical_used_bytes": 5,
                        "memory_available_bytes": 2,
                        "memory_total_bytes": 10,
                        "cpu_seconds": t,
                        "boot_id": "boot",
                    }
                },
                "pods": {
                    "pod": {
                        "source_time": t,
                        "memory_bytes": 1,
                        "memory_limit_bytes": 2,
                        "cpu_seconds": t,
                        "oom_kills": 0,
                    }
                },
            }
            for t in (7, 10, 15, 19)
        ]
        handshake = {"sample": samples[0], "completed": 7.5, "pod_uids": {"pod": "uid"}}

        def check(points=samples):
            verify_warmup(self.plan, case, profile, [target], raw, before, after, handshake, points)

        check()
        with self.assertRaisesRegex(BenchError, "monitoring"):
            check([samples[0], samples[1], samples[-1]])
        raw["targets"][0]["pod_uid"] = "replacement"
        with self.assertRaisesRegex(BenchError, "identity"):
            check()
        raw["targets"][0]["pod_uid"] = "uid"
        after["pod"]["attempts"][0]["response"] = json.dumps(
            {
                **self.after,
                "work_requests": self.after["work_requests"] + 1,
                "hot_page_accesses": self.after["hot_page_accesses"] + 16,
            }
        )
        with self.assertRaisesRegex(BenchError, "business request count"):
            check()
