"""Selection rules use synthetic trials; they do not establish hardware performance."""

from copy import deepcopy
import csv
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from compute_bench.environments import KubernetesEnvironment
from compute_bench.common import BenchError, check_bundle, digest, load, seal, write
from compute_bench.plans import cases
from compute_bench.scoring import (
    _candidate,
    components,
    decision_checks,
    metric_score,
    report_scores,
    score,
    technical_comparisons,
    validate_policy,
)


ROOT = Path(__file__).resolve().parents[1]


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.policy = load(ROOT / "config/scoring/worker-selection.json")
        self.policy["calibrated"] = True
        self.plan = load(ROOT / "config/plans/go.json")
        self.plan["scenarios"] = [
            {
                "id": "equal-qps",
                "kind": "fixed_qps",
                "replicas": 1,
                "target_qps": 200,
                "qps_scope": "total",
                "node_count": 1,
            },
            {
                "id": "density",
                "kind": "density",
                "replica_steps": [1, 2, 4],
                "target_qps": 200,
                "qps_scope": "per_replica",
                "memory_budget": "16Gi",
            },
        ]
        self.candidate = {
            "id": "node-a",
            "environment": "test",
            "group": "a",
            "cost_per_node_hour": 1,
            "price_basis": "synthetic price; no cloud pricing assertion",
        }
        self.formal, self.long = {"trials": []}, {"trials": []}
        for case in cases(self.plan):
            for round_number in range(1, 4):
                self.formal["trials"].append(self.row(case, round_number))
        fixed = next(cases(self.plan))
        self.long["trials"].append(self.row(fixed, 1, long=True))

    def row(self, case, round_number, *, long=False):
        seconds = 28800 if long else 1800
        return {
            "id": f"{case['id']}-{case['replicas']}-{round_number}",
            "environment": "test",
            "group": "a",
            "case": deepcopy(case),
            "replicas": case["replicas"],
            "round": round_number,
            "profile": {"name": "long" if long else "formal", "rounds": 1 if long else 3, "duration_seconds": seconds},
            "measurement_seconds": seconds,
            "status": "passed",
            "reasons": [],
            "node_count": 1,
            "node_shapes": [
                {
                    "cpu": "8",
                    "memory": "16Gi",
                    "architecture": "amd64",
                    "cpu_model": "test-cpu",
                    "cpu_logical_count": 8,
                    "physical_memory_bytes": 16 * 1024**3,
                    "os_image": "test-os",
                    "kernel": "test-kernel",
                    "container_runtime": "test-cri",
                    "kubelet": "test-kubelet",
                }
            ],
            "comparison_environment": {"network_path": "direct-pod-ip"},
            "success_qps": 200 * case["replicas"],
            "worst_pod_p99_ms": 22 if long else 20,
            "physical_memory_p95": 4 * 1024**3,
            "node_cpu_seconds_per_1000_success": 1,
            "ready_seconds": 10,
            "metrics": {"nodes": {"worker": {}}},
            "scoring_node_sha256": "configuration",
            "scoring_node_uid": "worker-uid",
        }

    def assess(self):
        return _candidate(self.candidate, self.policy, self.plan, self.formal, self.long)

    def test_fixed_anchors_directions_and_geometric_weakness_penalty(self):
        for key in ("capacity_qps", "p99_ms"):
            anchors = self.policy["metrics"][key]
            self.assertEqual(metric_score(anchors["bad"], anchors), 0)
            self.assertEqual(metric_score(anchors["good"], anchors), 100)
            self.assertAlmostEqual(metric_score((anchors["bad"] + anchors["good"]) / 2, anchors), 50)
        values = {key: anchors["good"] for key, anchors in self.policy["metrics"].items()}
        self.assertAlmostEqual(components(values, self.policy)[2], 100)
        values["p99_ms"] = self.policy["metrics"]["p99_ms"]["bad"]
        self.assertEqual(components(values, self.policy)[2], 0)
        with self.assertRaises(BenchError):
            metric_score(float("nan"), self.policy["metrics"]["p99_ms"])

    def test_full_evidence_uses_conservative_measured_capacity_and_cost(self):
        row = self.formal["trials"][-1]
        row["success_qps"] = 790
        result = self.assess()
        self.assertEqual(result["status"], "passed", result["reasons"])
        self.assertEqual(result["max_verified_replicas"], 4)
        self.assertEqual(result["components"]["capacity_qps"]["value"], 790)
        self.assertAlmostEqual(result["components"]["cost_per_million"]["value"], 1e6 / (3600 * 790))
        self.assertGreater(result["score"], 0)
        self.assertEqual(result["coverage"], 1)
        self.candidate["cost_per_node_hour"] = 2
        self.assertLess(self.assess()["score"], result["score"])

    def test_missing_cost_or_long_evidence_never_reweights_remaining_metrics(self):
        self.candidate.pop("cost_per_node_hour")
        result = self.assess()
        self.assertEqual(result["coverage"], 0.85)
        self.assertIsNone(result["score"])
        self.long = None
        result = self.assess()
        self.assertEqual(result["coverage"], 0.75)
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["benchmark_status"], "passed")
        self.assertEqual(result["long_stability_status"], "not_provided")
        self.assertEqual(result["pricing_status"], "not_provided")

    def test_missing_price_and_long_data_preserve_unweighted_benefits_and_performance_costs(self):
        self.candidate.pop("cost_per_node_hour")
        self.long = None
        native_formal = deepcopy(self.formal)
        native_candidate = {**self.candidate, "id": "native", "group": "native"}
        for row in native_formal["trials"]:
            row.update(
                group="native",
                physical_memory_p95=3 * 1024**3,
                node_cpu_seconds_per_1000_success=1.2,
                worst_pod_p99_ms=22,
                scoring_node_uid="native-worker",
            )
        for row in self.formal["trials"][-3:]:
            row.update(status="failed", measurement_seconds=None, reasons=["scheduler resource capacity exhausted"])
        ordinary = self.assess()
        native = _candidate(native_candidate, self.policy, self.plan, native_formal, None)
        self.assertTrue(all(r["benchmark_status"] == "passed" and r["score"] is None for r in (ordinary, native)))
        comparison = technical_comparisons([ordinary, native], self.policy, self.plan)[0]
        self.assertEqual(comparison["status"], "comparable")
        self.assertEqual(comparison["comparison_level"], "same_specification")
        self.assertAlmostEqual(comparison["changes"]["memory"]["b_vs_a_change_ratio"], -0.25)
        self.assertAlmostEqual(comparison["changes"]["cpu"]["b_vs_a_change_ratio"], 0.2)
        self.assertAlmostEqual(comparison["changes"]["p99"]["b_vs_a_change_ratio"], 0.1)
        self.assertEqual(comparison["verified_density_change_ratio"], 1)
        self.assertEqual(len(comparison["changes"]["memory"]["round_changes"]), 3)
        self.assertTrue(comparison["frontier_censored_b"])
        # A real report must export the contrasts even though neither candidate has a total score.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_bundle(root / "ordinary", self.formal)
            self.make_bundle(root / "native", native_formal)
            write(root / "policy.json", self.policy)
            write(
                root / "spec.json",
                {
                    "schema_version": 1,
                    "policy": "policy.json",
                    "currency": "CNY",
                    "candidates": [
                        {**self.candidate, "formal_bundle": "ordinary"},
                        {**native_candidate, "formal_bundle": "native"},
                    ],
                },
            )

            def evaluator(path):
                check_bundle(path)
                return {
                    **deepcopy(native_formal if path.name == "native" else self.formal),
                    "plan_sha256": digest(self.plan),
                }

            with patch("compute_bench.scoring.evaluate", side_effect=evaluator):
                report = report_scores(root / "spec.json", root / "report")
            self.assertIsNone(report["candidates"][0]["score"])
            with (root / "report/comparisons.csv").open(newline="") as stream:
                comparison_row = next(csv.DictReader(stream))
            self.assertEqual(comparison_row["comparison_level"], "same_specification")
            self.assertAlmostEqual(float(comparison_row["memory_saving_ratio"]), 0.25)
            self.assertAlmostEqual(float(comparison_row["cpu_change_ratio"]), 0.2)
            with (root / "report/measurements.csv").open(newline="") as stream:
                observations = list(csv.DictReader(stream))
            self.assertEqual(len(observations), 24)
            self.assertEqual(sum(r["status"] == "failed" for r in observations), 3)

    def test_long_failure_is_visible_without_erasing_the_formal_measurements(self):
        self.long["trials"][0]["status"] = "failed"
        result = self.assess()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["long_stability_status"], "failed")
        self.assertEqual(result["benchmark_status"], "passed")
        self.assertIsNone(result["score"])
        self.assertEqual(len(result["measurements"]), 12)

    def test_technical_comparison_retains_negative_results_and_rejects_hardware_confounding(self):
        ordinary = self.assess()
        for row in self.formal["trials"]:
            row["physical_memory_p95"] *= 2
        other = self.assess()
        other["id"] = "other"
        comparison = technical_comparisons([ordinary, other], self.policy, self.plan)[0]
        self.assertEqual(comparison["changes"]["memory"]["b_vs_a_change_ratio"], 1)
        for row in other["measurements"]:
            row["node_shapes"] = [{**row["node_shapes"][0], "cpu_logical_count": 16}]
        comparison = technical_comparisons([ordinary, other], self.policy, self.plan)[0]
        self.assertEqual(comparison["status"], "comparable")
        self.assertEqual(comparison["comparison_level"], "descriptive")
        self.assertIn(
            "observed CPU model/count, architecture or OS-visible RAM missing or different", comparison["reasons"]
        )
        self.assertIn("changes", comparison)

    def test_short_smoke_duplicate_round_or_missing_ladder_cannot_publish_score(self):
        original = deepcopy(self.formal)
        for change in ("short", "smoke", "duplicate", "missing"):
            with self.subTest(change=change):
                self.formal = deepcopy(original)
                if change == "short":
                    self.formal["trials"][0]["measurement_seconds"] = 5
                elif change == "smoke":
                    self.formal["trials"][0]["profile"]["name"] = "smoke"
                elif change == "duplicate":
                    self.formal["trials"][0]["round"] = 2
                else:
                    self.formal["trials"].pop()
                self.assertEqual(self.assess()["status"], "inconclusive")
                self.assertIsNone(self.assess()["score"])

    def test_upper_density_failure_is_a_boundary_but_fixed_load_failure_disqualifies(self):
        for row in self.formal["trials"][-3:]:
            row.update(status="failed", measurement_seconds=None, reasons=["scheduler resource capacity exhausted"])
        result = self.assess()
        self.assertEqual(result["status"], "passed", result["reasons"])
        self.assertEqual(result["max_verified_replicas"], 2)
        self.formal["trials"][0]["status"] = "failed"
        result = self.assess()
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["score"])

    def test_nonmonotonic_density_or_worker_configuration_drift_requires_retest(self):
        self.formal["trials"][3]["status"] = "failed"
        self.assertIn("nonmonotonic density results require a retest", self.assess()["reasons"])
        self.formal["trials"][3]["status"] = "passed"
        self.long["trials"][0]["scoring_node_sha256"] = "other-configuration"
        self.assertEqual(self.assess()["status"], "inconclusive")

    def test_uncalibrated_policy_and_reversed_or_incomplete_weights(self):
        self.policy["calibrated"] = False
        self.assertIsNone(self.assess()["score"])
        self.policy["metrics"]["p99_ms"].update(good=200, bad=10)
        with self.assertRaises(BenchError):
            validate_policy(self.policy)
        self.policy = load(ROOT / "config/scoring/worker-selection.json")
        self.policy["metrics"]["p99_ms"]["weight"] = 14
        with self.assertRaises(BenchError):
            validate_policy(self.policy)

    def test_qps_mismatch_and_multinode_trials_do_not_receive_scores(self):
        self.long["trials"][0]["success_qps"] = 100
        self.assertEqual(self.assess()["status"], "inconclusive")
        self.long["trials"][0]["success_qps"] = 200
        self.formal["trials"][0]["node_count"] = 2
        self.assertIsNone(self.assess()["score"])

    def test_pareto_and_weight_sensitivity_expose_preference_dependent_ranking(self):
        for metric in self.policy["metrics"].values():
            metric["weight"] = 0
        self.policy["metrics"]["capacity_qps"]["weight"] = 50
        self.policy["metrics"]["p99_ms"]["weight"] = 50
        results = []
        for name, capacity, latency in (("a", 1600, 105), ("b", 900, 10), ("c", 200, 200)):
            detail, _, total = components({"capacity_qps": capacity, "p99_ms": latency}, self.policy)
            results.append({"id": name, "components": detail, "score": total, "rank": 1 if name != "c" else 3})
        originals = [r["score"] for r in results]
        checks = decision_checks(results, self.policy)
        self.assertEqual(checks["scenarios"], 4)
        self.assertEqual(results[2]["pareto_dominated_by"], ["a", "b"])
        for name in ("a", "b"):
            self.assertEqual(checks["ranges"][name]["rank_min"], 1)
            self.assertEqual(checks["ranges"][name]["rank_max"], 2)
        self.assertEqual(originals, [r["score"] for r in results])

    def make_bundle(self, path, verdict):
        write(path / "frozen-plan.json", {"plan": self.plan, "sha256": digest(self.plan)})
        index = []
        for number, row in enumerate(verdict["trials"]):
            name = f"trials/trial-{number}"
            write(path / name / "trial.json", {"eligible_nodes": ["worker"]})
            write(
                path / name / "environment.json",
                {
                    "cluster_uid": "cluster",
                    "platform": "kubernetes",
                    "usage": deepcopy(KubernetesEnvironment.USAGE),
                    "nodes": [{"name": "worker", "uid": "worker-uid"}],
                },
            )
            index.append({"path": name, "round": row["round"]})
        write(path / "execution.json", {"trials": index})
        seal(path)

    def test_report_snapshots_policy_and_checks_each_bundle_once_and_refuses_tampering(self):
        # Stub only the existing trial assessor. Real sealing/path/config/report logic runs here.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_bundle(root / "formal", self.formal)
            self.make_bundle(root / "long", self.long)
            write(root / "policy.json", self.policy)
            candidate = {**self.candidate, "formal_bundle": "formal", "long_bundle": "long"}
            spec = {"schema_version": 1, "policy": "policy.json", "currency": "CNY", "candidates": [candidate]}
            write(root / "spec.json", spec)

            def evaluator(path):
                check_bundle(path)
                return {
                    **deepcopy(self.formal if path.name == "formal" else self.long),
                    "plan_sha256": digest(self.plan),
                }

            with patch("compute_bench.scoring.evaluate", side_effect=evaluator) as mocked:
                value = report_scores(root / "spec.json", root / "report")
                self.assertEqual(mocked.call_count, 2)
                self.assertEqual(value["candidates"][0]["rank"], 1)
                self.assertEqual(value["policy_sha256"], digest(self.policy))
                self.assertTrue((root / "report/scores.html").exists())
                self.assertTrue((root / "report/scores.csv").exists())
                with (root / "report/scores.csv").open(newline="") as stream:
                    exported = list(csv.DictReader(stream))
                self.assertEqual(float(exported[0]["capacity_qps_value"]), 800)
                self.assertAlmostEqual(float(exported[0]["score"]), value["candidates"][0]["score"])
                # A weaker new candidate must not rescale the original candidate's score.
                spec["candidates"].append({**candidate, "id": "costly", "cost_per_node_hour": 10})
                write(root / "spec.json", spec)
                expanded = score(root / "spec.json")
                self.assertEqual(expanded["candidates"][0]["score"], value["candidates"][0]["score"])
                self.assertEqual(expanded["candidates"][0]["rank"], 1)
                self.assertEqual(expanded["candidates"][1]["pareto_dominated_by"], ["node-a"])
                with self.assertRaises(BenchError):
                    report_scores(root / "spec.json", root / "formal/output")
                with self.assertRaises(BenchError):
                    report_scores(root / "spec.json", root / "report")
                write(root / "formal/frozen-plan.json", {})
                with self.assertRaises(BenchError):
                    score(root / "spec.json")

    def test_cross_candidate_qps_plan_currency_and_scenario_mismatches_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundles = {}
            for name, verdict in (
                ("formal", self.formal),
                ("long", self.long),
                ("formal-b", self.formal),
                ("long-b", self.long),
            ):
                self.make_bundle(root / name, verdict)
                bundles[name] = {**deepcopy(verdict), "plan_sha256": digest(self.plan)}
            write(root / "policy.json", self.policy)
            first = {**self.candidate, "formal_bundle": "formal", "long_bundle": "long"}
            second = {**first, "id": "b", "formal_bundle": "formal-b", "long_bundle": "long-b"}
            spec = {"schema_version": 1, "policy": "policy.json", "currency": "CNY", "candidates": [first, second]}
            write(root / "spec.json", spec)

            def evaluator(path):
                check_bundle(path)
                return deepcopy(bundles[path.name])

            with patch("compute_bench.scoring.evaluate", side_effect=evaluator):
                for name in ("formal-b", "long-b"):
                    for row in bundles[name]["trials"]:
                        if row["case"]["kind"] == "fixed_qps":
                            row["success_qps"] = 190
                value = score(root / "spec.json")
                self.assertTrue(all(r["score"] is None for r in value["candidates"]))
                self.assertTrue(all("cross-candidate" in " ".join(r["reasons"]) for r in value["candidates"]))
                self.assertTrue(
                    all(r["status"] == "inconclusive" and "changes" not in r for r in value["technical_comparisons"])
                )
                bundles["long-b"]["plan_sha256"] = "different-plan"
                with self.assertRaises(BenchError):
                    score(root / "spec.json")
                bundles["long-b"]["plan_sha256"] = digest(self.plan)
                bundles["long-b"]["trials"][0]["case"]["target_qps"] = 999
                with self.assertRaises(BenchError):
                    score(root / "spec.json")
                spec["currency"] = "USD"
                write(root / "spec.json", spec)
                with self.assertRaises(BenchError):
                    score(root / "spec.json")


if __name__ == "__main__":
    unittest.main()
