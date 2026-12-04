"""Generic reviewed-ladder regressions; no case imports, live workloads or cloud calls.

FRAMEWORK LIFT: continuity/limit/bounds tests belong here, not in a specific case.
"""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from compute_bench import ladder
from compute_bench.common import BenchError, digest, file_hash
from compute_bench.plans import selected_cases


class LadderTests(unittest.TestCase):
    def row(self, replicas):
        return {"replicas": replicas, "status": "passed", "reasons": [], "success_qps": 20 * replicas,
                "worst_pod_p99_ms": 10, "observed_program_sha256": "fixture-program",
                "case": {"id": "capacity", "kind": "density", "replicas": replicas, "node_count": 1,
                         "target_qps": 20, "qps_scope": "per_replica", "memory_budget": "1Gi"},
                "profile": {"name": "reviewed", "rounds": 1, "duration_seconds": 10, "warmup_seconds": 5},
                "round": 1, "comparison_environment": {"cluster_uid": "fixture", "platform": "fixture",
                                                      "network_path": "direct"},
                "node_type": {"kind": "fixture-worker"},
                "node_shapes": [{"architecture": "fixture-arch", "cpu_model": "fixture-cpu",
                                 "cpu_logical_count": 4, "physical_memory_bytes": 2**30,
                                 "os_image": "fixture-os", "kernel": "fixture-kernel",
                                 "container_runtime": "fixture-runtime", "kubelet": "fixture-kubelet"}]}

    def state(self, values, failure=None, pending=None):
        boundary = None if failure is None else {"replicas": failure, "outcome": "service_limit", "reasons": ["budget"]}
        return [self.row(n) for n in values], boundary, pending

    def compare(self, base, candidate):
        return ladder.capacity_result({"reference": base, "candidate": candidate}, "reference", "candidate", qps_tolerance=0.02)

    def create_steps(self, root, arm, values):
        for replicas in values:
            (root / ladder.step_name(arm, "capacity", replicas)).mkdir(parents=True)

    def review(self, arm, replicas):
        return self.row(replicas), "passed"

    def test_single_step_spec_selects_one_frozen_case_without_workload_identity(self):
        plan = {"scenarios": [{"id": "capacity", "kind": "density", "replica_steps": [2, 4, 6],
                              "node_count": 1, "target_qps": 20, "qps_scope": "per_replica", "memory_budget": "1Gi"}]}
        for n in (2, 4, 6):
            spec = ladder.single_step_spec(plan_ref="../plan.json", environment_ref="../env.json", profile="reviewed",
                                           scenario_id="capacity", replicas=n, node_count=1, output="../output")
            cases = selected_cases(plan, filters=spec["case_filters"])
            self.assertEqual([r["replicas"] for r in cases], [n])
            self.assertTrue(spec["stop_on_incomplete"])

    def test_missing_step_is_returned_without_skipping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.create_steps(root, "reference", [2])
            rows, boundary, pending = ladder.progression(root, "reference", [2, 4, 6], self.review, scenario_id="capacity")
            self.assertEqual([r["replicas"] for r in rows], [2])
            self.assertIsNone(boundary)
            self.assertEqual(pending, "reference-capacity-4")

    def test_non_contiguous_results_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.create_steps(root, "reference", [2, 6])
            with self.assertRaisesRegex(BenchError, "non-contiguous"):
                ladder.progression(root, "reference", [2, 4, 6], self.review, scenario_id="capacity")

    def test_result_outside_frozen_ladder_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.create_steps(root, "reference", [2, 8])
            with self.assertRaisesRegex(BenchError, "outside the frozen ladder"):
                ladder.progression(root, "reference", [2, 4, 6], self.review, scenario_id="capacity")

    def test_missing_review_is_not_a_capacity_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.create_steps(root, "reference", [2])
            with patch.object(self, "review", side_effect=BenchError("missing review")):
                with self.assertRaisesRegex(BenchError, "missing review"):
                    ladder.progression(root, "reference", [2, 4], self.review, scenario_id="capacity")

    def test_incomplete_and_unknown_outcomes_cannot_close_an_arm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.create_steps(root, "reference", [2])
            for outcome in ("failed", "inconclusive", "incomplete", "policy_blocked"):
                with self.subTest(outcome=outcome), self.assertRaisesRegex(BenchError, "cannot define"):
                    ladder.progression(root, "reference", [2, 4], lambda a, n: (self.row(n), outcome), scenario_id="capacity")

    def test_first_valid_limit_closes_arm_and_later_results_are_rejected(self):
        def review(a, n):
            return self.row(n), "passed" if n == 2 else "scheduling_limit"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.create_steps(root, "reference", [2, 4])
            rows, boundary, pending = ladder.progression(root, "reference", [2, 4, 6], review, scenario_id="capacity")
            self.assertEqual([r["replicas"] for r in rows], [2])
            self.assertEqual(boundary["replicas"], 4)
            self.assertIsNone(pending)
            self.create_steps(root, "reference", [6])
            with self.assertRaisesRegex(BenchError, "beyond first failed"):
                ladder.progression(root, "reference", [2, 4, 6], review, scenario_id="capacity")

    def test_arm_order_and_next_candidate_are_generic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arms = ("reference", "candidate")
            self.create_steps(root, "candidate", [2])
            with self.assertRaisesRegex(BenchError, "arms out of order"):
                ladder.next_step(root, arms, [2, 4], self.review, scenario_id="capacity")
            self.create_steps(root, "reference", [2, 4])
            self.assertEqual(ladder.next_step(root, arms, [2, 4], self.review, scenario_id="capacity"), "candidate-capacity-4")
            self.create_steps(root, "candidate", [4])
            self.assertIsNone(ladder.next_step(root, arms, [2, 4], self.review, scenario_id="capacity"))

    def test_duplicate_descending_and_empty_ladders_are_rejected(self):
        for steps in ([], [2, 2], [4, 2], [True, 2], [0, 2]):
            with self.subTest(steps=steps), self.assertRaises(BenchError):
                ladder.progression(Path("."), "reference", steps, self.review)

    def test_exact_capacity_gain_requires_both_boundaries(self):
        result = self.compare(self.state([2, 4], 6), self.state([2, 4, 6], 8))
        self.assertEqual(result["extra_pods"], 2)
        self.assertEqual(result["gain_ratio"], 0.5)

    def test_candidate_ceiling_produces_only_a_gain_lower_bound(self):
        result = self.compare(self.state([2, 4], 6), self.state([2, 4, 6]))
        self.assertEqual(result["at_least_extra_pods"], 2)
        self.assertEqual(result["at_least_gain_ratio"], 0.5)
        self.assertNotIn("gain_ratio", result)

    def test_baseline_ceiling_produces_only_an_extra_pod_upper_bound(self):
        result = self.compare(self.state([2, 4, 6]), self.state([2], 4))
        self.assertEqual(result["at_most_extra_pods"], -4)
        self.assertFalse(result["gain_demonstrated"])

    def test_both_ceilings_do_not_demonstrate_capacity_difference(self):
        result = self.compare(self.state([2, 4, 6]), self.state([2, 4, 6]))
        self.assertIn("unresolved", result["finding"])
        self.assertNotIn("gain_ratio", result)

    def test_no_passing_baseline_does_not_divide_by_zero(self):
        result = self.compare(self.state([], 2), self.state([2, 4]))
        self.assertIn("no passing", result["finding"])
        self.assertNotIn("gain_ratio", result)

    def test_missing_step_or_unknown_boundary_blocks_capacity_report(self):
        with self.assertRaisesRegex(BenchError, "missing density step"):
            self.compare(self.state([2], pending="reference-capacity-4"), self.state([2, 4]))
        rows, boundary, pending = self.state([2], 4)
        boundary["outcome"] = "inconclusive"
        with self.assertRaisesRegex(BenchError, "unproven"):
            self.compare((rows, boundary, pending), self.state([2, 4]))

    def test_common_point_controls_and_frozen_profile_must_match(self):
        for field, value in (("observed_program_sha256", "other"), ("success_qps", 1), ("profile", {"name": "other"}),
                             ("comparison_environment", {}), ("round", 2)):
            base, candidate = self.state([2, 4], 6), self.state([2, 4, 6], 8)
            candidate[0][0][field] = value
            with self.subTest(field=field), self.assertRaises(BenchError):
                self.compare(base, candidate)

    def test_different_step_prefixes_cannot_be_compared(self):
        with self.assertRaisesRegex(BenchError, "same frozen step prefix"):
            self.compare(self.state([2, 4], 6), self.state([2, 3, 4], 6))

    def verdict(self, status):
        row = self.row(2)
        row["case"]["kind"] = "density"
        row["status"] = status
        return {"status": status, "trials": [row]}

    def test_only_complete_scheduling_or_service_failure_is_a_limit(self):
        record = {"execution_status": "capacity_failed", "cleanup_incomplete": False}
        cleanup = [{"deleted": True}]
        self.assertEqual(ladder.classify_outcome(self.verdict("failed"), record, cleanup), "scheduling_limit")
        verdict = self.verdict("failed")
        verdict["trials"][0]["density_limit_reasons"] = ["memory budget exceeded"]
        record["execution_status"] = "completed"
        self.assertEqual(ladder.classify_outcome(verdict, record, cleanup), "service_limit")
        self.assertEqual(ladder.classify_outcome(self.verdict("passed"), record, cleanup), "passed")

    def test_safety_cleanup_and_inconclusive_evidence_cannot_define_capacity(self):
        for changed in ({"safety_stop": True}, {"capture_error": "gap"}, {"cleanup_incomplete": True}):
            record = {"execution_status": "capacity_failed", "cleanup_incomplete": False, **changed}
            with self.subTest(changed=changed), self.assertRaises(BenchError):
                ladder.classify_outcome(self.verdict("failed"), record, [{"deleted": True}])
        with self.assertRaises(BenchError):
            ladder.classify_outcome(self.verdict("failed"), {"execution_status": "capacity_failed", "cleanup_incomplete": False}, [])
        with self.assertRaisesRegex(BenchError, "retain evidence"):
            ladder.classify_outcome(self.verdict("inconclusive"), {"execution_status": "incomplete", "cleanup_incomplete": False}, [{"deleted": True}])

    def test_review_identity_binds_manifest_outcome_and_all_pod_uids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "manifest.json").write_text("fixture")
            review = {"bundle_sha256": file_hash(root / "manifest.json"), "pod_uids": ["a", "b"], "outcome": "passed"}
            ladder.check_review_identity(root, review, "passed", {"a", "b"})
            for key, value in (("pod_uids", ["a"]), ("outcome", "service_limit"), ("bundle_sha256", "other")):
                with self.subTest(key=key), self.assertRaises(BenchError):
                    ladder.check_review_identity(root, {**review, key: value}, "passed", {"a", "b"})

    def assess_fixture(self, root):
        row = self.row(2)
        row["case"]["replica_steps"] = [2, 4]
        row["group"] = "reference"
        plan = {"scenarios": [{k: v for k, v in row["case"].items() if k != "replicas"}],
                "profiles": {"reviewed": {k: v for k, v in row["profile"].items() if k != "name"}}}
        spec = ladder.single_step_spec(plan_ref="plan.json", environment_ref="env.json", profile="reviewed",
                                       scenario_id="capacity", replicas=2, node_count=1, output="output")
        trial = root / "trials/step-1"
        trial.mkdir(parents=True)
        records = {root / "run.json": spec, root / "execution.json": {"trials": [{"path": "trials/step-1"}]},
                   trial / "environment.json": {"nodes": [{"name": "worker"}]},
                   trial / "pods-after.json": [{"metadata": {"uid": str(n)}, "spec": {"nodeName": "worker"}} for n in (1, 2)],
                   trial / "trial.json": {"execution_status": "completed", "cleanup_incomplete": False},
                   trial / "cleanup.json": [{"deleted": True}]}
        for path, value in records.items():
            path.write_text(json.dumps(value))
        verdict = {"status": "passed", "trials": [row], "plan_sha256": digest(plan)}
        return spec, plan, verdict, trial

    def test_generic_assessment_binds_one_trial_pods_and_node_without_platform_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec, plan, verdict, trial = self.assess_fixture(root)
            with patch.object(ladder, "evaluate", return_value=verdict):
                assessed = ladder.assess_step(root, spec, plan, "reference")
                self.assertEqual(assessed["pod_uids"], {"1", "2"})
                self.assertEqual(assessed["outcome"], "passed")
                self.assertEqual(assessed["trial"], trial.resolve())
                pods = [{"metadata": {"uid": "1"}, "spec": {"nodeName": "other"}},
                        {"metadata": {"uid": "2"}, "spec": {"nodeName": "worker"}}]
                (trial / "pods-after.json").write_text(json.dumps(pods))
                with self.assertRaisesRegex(BenchError, "placement"):
                    ladder.assess_step(root, spec, plan, "reference")

    def test_generic_assessment_rejects_wrong_plan_profile_and_trial_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec, plan, verdict, trial = self.assess_fixture(root)
            with patch.object(ladder, "evaluate", return_value=verdict):
                with self.assertRaisesRegex(BenchError, "unexpected sealed"):
                    ladder.assess_step(root, spec, {**plan, "changed": True}, "reference")
                verdict["trials"][0]["round"] = 2
                with self.assertRaisesRegex(BenchError, "unexpected density trial"):
                    ladder.assess_step(root, spec, plan, "reference")
                verdict["trials"][0]["round"] = 1
                (root / "execution.json").write_text(json.dumps({"trials": [{"path": "../escaped"}]}))
                with self.assertRaisesRegex(BenchError, "stay inside"):
                    ladder.assess_step(root, spec, plan, "reference")

    def test_execute_step_uses_existing_engine_once_after_binding_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = ladder.single_step_spec(plan_ref="plan.json", environment_ref="environment.json", profile="reviewed",
                                           scenario_id="capacity", replicas=2, node_count=1, output="output")
            path = root / "spec.json"
            path.write_text(json.dumps(spec))
            (root / "environment.json").write_text(json.dumps({"fixture": True}))
            plan = {"fixture": "plan"}
            with patch.object(ladder, "read_frozen", return_value={"plan": plan}), patch.object(ladder, "run") as run:
                check = Mock()
                ladder.execute_step(path, spec, plan, check)
                check.assert_called_once_with({"fixture": True})
                run.assert_called_once_with(path)
                with self.assertRaisesRegex(BenchError, "binding differs"):
                    ladder.execute_step(path, {**spec, "profile": "changed"}, plan, check)
                self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
