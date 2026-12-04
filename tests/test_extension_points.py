"""Extension points: a new scenario, driver, hook, metric source or adapter needs no edits
to generic modules. Each test registers a throwaway extension and removes it afterwards."""

from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

from compute_bench import drivers, metrics, scenarios, workloads
from compute_bench.boundaries import select as select_boundary
from compute_bench.common import BenchError, load
from compute_bench.environments import KubernetesEnvironment, usage_face, validate as validate_env
from compute_bench.plans import cases, read_plan, validate
from compute_bench.suite import round_points

ROOT = Path(__file__).resolve().parents[1]


class ColdStart(scenarios.Scenario):
    """Example: find the largest replica burst that still becomes ready in time."""

    kind = "cold_start"
    axis = "replicas"
    direction = "max"

    def validate(self, case, plan):
        if "ready_budget_seconds" not in case:
            raise BenchError("cold_start needs ready_budget_seconds")


class ExtensionTests(unittest.TestCase):
    def plan(self):
        return read_plan(ROOT / "config/plans/go-heap-1g.json")

    def test_new_scenario_kind_is_validated_expanded_and_bounded_without_generic_edits(self):
        with patch.dict(scenarios.SCENARIOS):
            scenarios.register(ColdStart())
            plan = self.plan()
            scenario = {
                "id": "burst",
                "kind": "cold_start",
                "replica_steps": [2, 4, 8],
                "target_qps": 1,
                "qps_scope": "per_replica",
            }
            plan["scenarios"].append(dict(scenario))
            with self.assertRaisesRegex(BenchError, "ready_budget_seconds"):
                validate(plan)
            plan["scenarios"][-1]["ready_budget_seconds"] = 30
            validate(plan)
            steps = [c for c in cases(plan) if c["id"] == "burst"]
            rows = [{"case": c, "status": "passed" if c["replicas"] <= 4 else "failed"} for c in steps]
            self.assertEqual([c["replicas"] for c in select_boundary(steps, rows)["filters"]], [2, 4, 8])
        with self.assertRaisesRegex(BenchError, "unsupported scenario kind"):
            validate(plan)

    def test_registry_rejects_inconsistent_scenarios_and_duplicate_ids(self):
        class Broken(scenarios.Scenario):
            kind = "broken"
            axis = "replicas"

        with patch.dict(scenarios.SCENARIOS), self.assertRaises(BenchError):
            scenarios.register(Broken())
        plan = self.plan()
        plan["scenarios"].append(deepcopy(plan["scenarios"][0]))
        with self.assertRaisesRegex(BenchError, "unique"):
            validate(plan)

    def test_new_driver_hook_and_metric_source_are_registered_not_patched_in(self):
        plan = self.plan()
        with (
            patch.dict(drivers.DRIVERS),
            patch.dict(workloads.HOOKS),
            patch.dict(metrics.SOURCES),
        ):
            drivers.register_driver("grpc", drivers.Driver(lambda *a, **k: {}, lambda d: None, "inline"))
            workloads.register_hook("noop", lambda spec, base, **options: {"status": "passed"})
            metrics.register_source("static", lambda source, node, targets: {"schema_version": 1})
            plan["driver"] = {"kind": "grpc"}
            plan["workload"]["prepare"] = {"kind": "noop"}
            validate(plan)
            self.assertEqual(workloads.hook({"kind": "noop"}, "http://x")["status"], "passed")
            with self.assertRaises(BenchError):
                drivers.register_driver("grpc", drivers.DRIVERS["http"])
        with self.assertRaises(BenchError):
            validate(plan)

    def test_usage_face_uses_sealed_rules_and_rejects_legacy_defaults(self):
        class OtherCloud(KubernetesEnvironment):
            USAGE = {**KubernetesEnvironment.USAGE, "virtual_resources": ["vendor.io/burst-cpu"]}

            @classmethod
            def validate_spec(cls, spec):
                pass

        for platform in ("kubernetes", "tke"):
            with self.assertRaisesRegex(BenchError, "missing frozen environment usage"):
                usage_face({"platform": platform})
        with self.assertRaisesRegex(BenchError, "incomplete frozen environment usage"):
            usage_face({"usage": {"virtual_resources": []}})
        frozen = deepcopy(OtherCloud.USAGE)
        with patch.object(OtherCloud, "USAGE", {}):
            self.assertEqual(usage_face({"usage": frozen}), frozen)
        self.assertEqual(usage_face({"usage": OtherCloud.USAGE})["virtual_resources"], ["vendor.io/burst-cpu"])
        spec = load(ROOT / "config/environments/existing.json")
        spec["node_groups"][0]["compression"] = True
        with self.assertRaisesRegex(BenchError, "cannot verify"):
            validate_env(spec)
        with patch("compute_bench.environments._load", return_value=OtherCloud):
            validate_env({**spec, "adapter": "vendor.module:OtherCloud"})

    def test_round_points_need_every_round(self):
        case = {"id": "density", "replicas": 6, "node_count": 1}

        def rows(statuses, rounds=None):
            return [
                {"case": case, "round": r, "status": s} for r, s in zip(rounds or range(1, len(statuses) + 1), statuses)
            ]

        self.assertEqual(round_points(rows(["passed"] * 3), 3)[0]["status"], "verified_pass")
        self.assertEqual(round_points(rows(["failed"] * 3), 3)[0]["status"], "verified_fail")
        self.assertEqual(round_points(rows(["passed", "failed", "passed"]), 3)[0]["status"], "unresolved")
        self.assertEqual(round_points(rows(["passed"] * 2), 3)[0]["status"], "unresolved")
        self.assertEqual(round_points(rows(["passed"] * 3, [1, 1, 3]), 3)[0]["status"], "unresolved")


if __name__ == "__main__":
    unittest.main()
