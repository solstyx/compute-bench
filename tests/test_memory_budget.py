import unittest

from compute_bench.metrics import summarize
from compute_bench.scenarios import density_budget_check


class MemoryBudgetTests(unittest.TestCase):
    def samples(self, available):
        return [
            {
                "time": t,
                "errors": [],
                "nodes": {
                    "n": {
                        "physical_used_bytes": 14e9,
                        "memory_total_bytes": 16e9,
                        "memory_available_bytes": available,
                        "cpu_seconds": t,
                        "boot_id": "stable",
                    }
                },
                "pods": {"p": {"memory_bytes": 4e9, "memory_limit_bytes": 8e9, "cpu_seconds": t, "oom_kills": 0}},
            }
            for t in [100, 105, 110]
        ]

    def test_reclaimable_cache_is_not_unavailable_memory(self):
        result = summarize(self.samples(10e9), 100, 110, 6, ["p"], ["n"])
        self.assertEqual(result["incomplete_reasons"], [])
        item = result["nodes"]["n"]
        self.assertEqual(item["physical_memory"]["sampled_peak"], 14e9)
        self.assertEqual(item["unavailable_memory"]["sampled_peak"], 6e9)
        case = {"memory_budget": "12Gi"}
        self.assertEqual(density_budget_check(item, case, {})[0], "failed")
        self.assertEqual(density_budget_check(item, case, {"density_memory_metric": "unavailable_memory"})[0], "passed")

    def test_actual_unavailable_pressure_still_fails_same_budget(self):
        result = summarize(self.samples(1e9), 100, 110, 6, ["p"], ["n"])
        self.assertEqual(
            density_budget_check(
                result["nodes"]["n"], {"memory_budget": "12Gi"}, {"density_memory_metric": "unavailable_memory"}
            )[0],
            "failed",
        )
        self.assertLess(result["nodes"]["n"]["min_headroom"], 0.1)

    def test_available_greater_than_total_is_invalid_not_clamped(self):
        result = summarize(self.samples(17e9), 100, 110, 6, ["p"], ["n"])
        self.assertIsNone(result["nodes"]["n"]["unavailable_memory"])
        self.assertTrue(result["incomplete_reasons"])

    def test_missing_middle_available_sample_cannot_qualify(self):
        samples = self.samples(10e9)
        samples[1]["nodes"]["n"].pop("memory_available_bytes")
        result = summarize(samples, 100, 110, 6, ["p"], ["n"])
        self.assertIsNone(result["nodes"]["n"]["unavailable_memory"])
        self.assertTrue(result["incomplete_reasons"])

    def test_duplicate_source_timestamps_cannot_qualify(self):
        samples = self.samples(10e9)
        for sample in samples:
            sample["nodes"]["n"]["source_time"] = 105
        result = summarize(samples, 100, 110, 6, ["p"], ["n"])
        self.assertIsNone(result["nodes"]["n"]["unavailable_memory"])
        self.assertTrue(result["incomplete_reasons"])

    def test_invalid_budget_value_cannot_pass(self):
        for value in (float("nan"), -1, None):
            self.assertEqual(
                density_budget_check(
                    {"unavailable_memory": {"sampled_peak": value}},
                    {"memory_budget": "12Gi"},
                    {"density_memory_metric": "unavailable_memory"},
                )[0],
                "inconclusive",
            )

    def test_missing_budget_metric_cannot_pass(self):
        self.assertEqual(
            density_budget_check({}, {"memory_budget": "12Gi"}, {"density_memory_metric": "unavailable_memory"})[0],
            "inconclusive",
        )
