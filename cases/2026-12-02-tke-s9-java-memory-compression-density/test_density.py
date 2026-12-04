"""Case-specific density bindings and framework delegation; no generic boundary math here."""

from pathlib import Path
import unittest
from unittest.mock import patch

import density
from compute_bench.common import BenchError
from compute_bench.plans import read_plan, selected_cases


class DensityTests(unittest.TestCase):
    def test_each_spec_binds_java_arm_and_exactly_one_frozen_step(self):
        for arm in density.ARMS:
            plan = read_plan(density.CASE / "plans/java.json")
            scenario = next(s for s in plan["scenarios"] if s["id"] == "density")
            plan["scenarios"] = [scenario]
            for replicas in scenario["replica_steps"]:
                spec = density.run_spec(arm, replicas)
                cases = selected_cases(plan, filters=spec["case_filters"])
                self.assertEqual([(c["id"], c["node_count"], c["replicas"]) for c in cases], [("density", 1, replicas)])
                self.assertEqual(spec["environment_refs"], [f"../environments/{arm}.json"])
                self.assertEqual(spec["plan_ref"], "../frozen/java-density.json")

    def test_case_cannot_bind_an_unselected_arm(self):
        with self.assertRaisesRegex(BenchError, "unknown Java density arm"):
            density.run_spec("unselected", 4)

    def test_progression_delegates_to_framework_with_case_review_callback(self):
        attempt, admission = Path("fixture"), {"fixture": True}
        with patch.object(density, "step_values", return_value=[4, 5]), patch.object(density.ladder, "progression", return_value=([], None, "next")) as progress, patch.object(density, "reviewed", return_value=("row", "passed")) as reviewed:
            self.assertEqual(density.progression(attempt, density.ARMS[0], admission), ([], None, "next"))
            args = progress.call_args.args
            self.assertEqual(args[:3], (attempt / "bundles", density.ARMS[0], [4, 5]))
            self.assertEqual(args[3](density.ARMS[0], 4), ("row", "passed"))
            reviewed.assert_called_once_with(attempt, density.ARMS[0], 4, admission)

    def test_capacity_wrapper_only_selects_arms_and_maps_report_labels(self):
        result = {"arms": {density.ARMS[0]: {"fixture": "base"}, density.ARMS[1]: {"fixture": "candidate"}}, "at_least_extra_pods": 1}
        with patch.object(density, "density_plan", return_value={"acceptance": {"qps_comparison_tolerance": 0.02}}), patch.object(density, "progression", return_value=([], None, None)), patch.object(density.ladder, "capacity_result", return_value=result) as compare:
            report = density.capacity_result(Path("fixture"), "java", {})
            self.assertEqual(report["language"], "java")
            self.assertEqual(set(report["arms"]), {"compressed", "amplified"})
            self.assertEqual(report["at_least_extra_pods"], 1)
            self.assertEqual(compare.call_args.args[1:], density.ARMS)
            self.assertEqual(compare.call_args.kwargs, {"qps_tolerance": 0.02})

    def test_compression_gate_blocks_before_generic_ladder_progression(self):
        with patch.object(density, "compression_gate", side_effect=BenchError("compression gate")), patch.object(density.ladder, "next_step") as next_step:
            with self.assertRaisesRegex(BenchError, "compression gate"):
                density.next_item(Path("fixture"), {})
            next_step.assert_not_called()

    def test_step_execution_delegates_with_platform_binding_check(self):
        attempt, admission = Path("fixture"), {}
        plan, inputs, environment = {"fixture": "plan"}, {"fixture": "inputs"}, {"fixture": "env"}
        with patch.object(density, "density_plan", return_value=plan), patch.object(density, "read_inputs", return_value=inputs), patch.object(density, "check_binding") as check, patch.object(density, "measured", return_value=({}, "passed", set())), patch.object(density.ladder, "execute_step") as execute:
            result = density.run_step(attempt, density.ARMS[0], 4, admission)
            self.assertEqual(result["outcome"], "passed")
            args = execute.call_args.args
            self.assertEqual(args[0], attempt / "specs/java-compressed-density-4.json")
            self.assertEqual(args[2], plan)
            args[3](environment)
            check.assert_called_once_with(environment, density.ARMS[0], admission, inputs)


if __name__ == "__main__":
    unittest.main()
