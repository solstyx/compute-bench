"""Offline regression cases for the S9 capacity report and one-step run bindings."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import density
from compute_bench.common import BenchError
from compute_bench.plans import read_plan, selected_cases


class DensityTests(unittest.TestCase):
    def test_each_spec_selects_exactly_one_frozen_step(self):
        for arm in density.ARMS:
            plan = read_plan(density.CASE / "plans" / f"{arm.split('-')[0]}.json")
            plan["scenarios"] = [density.SCENARIO]
            for replicas in density.STEPS:
                spec = density.run_spec(arm, replicas)
                cases = selected_cases(plan, filters=spec["case_filters"])
                self.assertEqual([(c["id"], c["node_count"], c["replicas"]) for c in cases], [("density", 1, replicas)])
                self.assertEqual(spec["environment_refs"], [f"../environments/{arm}.json"])

    def test_missing_or_failed_step_cannot_be_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            attempt = Path(tmp)
            arm = "java-compressed"
            for n in (4, 6):
                (attempt / "bundles" / density.step_name(arm, n)).mkdir(parents=True)
            with self.assertRaisesRegex(BenchError, "non-contiguous"):
                density.progression(attempt, arm, {})
            (attempt / "bundles" / density.step_name(arm, 5)).mkdir()
            with patch.object(
                density, "reviewed", return_value=({"reasons": ["insufficient memory"]}, "scheduling_limit")
            ):
                with self.assertRaisesRegex(BenchError, "beyond first failed"):
                    density.progression(attempt, arm, {})

    def test_gain_is_bounded_when_the_amplified_arm_hits_the_ceiling(self):
        def arm_result(last, boundary):
            return (
                [
                    {"replicas": n, "success_qps": 200 * n, "worst_pod_p99_ms": 10, "observed_program_sha256": "same"}
                    for n in range(4, last + 1)
                ],
                boundary,
                None,
            )

        with (
            patch.object(density, "density_plan", return_value={"acceptance": {"qps_comparison_tolerance": 0.02}}),
            patch.object(
                density,
                "comparison_controls",
                return_value={"same_specification": True, "same_cluster": True, "same_platform": True},
            ),
            patch.object(density, "progression", side_effect=[arm_result(6, {"replicas": 7}), arm_result(13, None)]),
        ):
            result = density.capacity_result(Path("."), "java", {})
        self.assertEqual(result["at_least_extra_pods"], 7)
        self.assertAlmostEqual(result["at_least_gain_ratio"], 7 / 6)
        self.assertNotIn("gain_ratio", result)
