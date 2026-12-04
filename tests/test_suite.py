"""Offline tests for boundary selection, config-driven stages, isolation and preserved evidence."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from compute_bench.environments import KubernetesEnvironment
from compute_bench.__main__ import main
from compute_bench.boundaries import select as select_boundary
from compute_bench.common import BenchError, check_bundle, digest, load, seal, write
from compute_bench.execution import run, trial
from compute_bench.plans import cases, freeze, read_frozen, read_plan, selected_cases, validate
from compute_bench.results import evaluate
from compute_bench.suite import check, execute_stage, prepare, run_all, select, verify_job
from compute_bench.workloads import scheduling_failure
from tests.fakes import FakeCluster

ROOT = Path(__file__).resolve().parents[1]
MARKERS = ("Exceed overload threshold",)


def fixture_image(name):
    return f"fixture.invalid/{name}@sha256:" + "a" * 64


def plan():
    value = read_plan(ROOT / "config/plans/go-heap-1g.json")
    deployment = value["workload"]["deployment"]
    deployment.pop("image_binding")
    deployment["image"] = fixture_image("go")
    return value


def observation(case, status):
    return {"case": case, "status": status}


def candidates(p, kind):
    return [c for c in cases(p) if c["kind"] == kind]


class BoundaryTests(unittest.TestCase):
    def test_current_plan_preserves_workload_slo_and_formal_windows(self):
        for language in ("java", "go"):
            old = load(ROOT / ("config/plans/" + language + "-heap-1g.json"))
            self.assertTrue(old["workload"]["deployment"]["image_binding"])
            validate(read_plan(ROOT / ("config/plans/" + language + "-heap-1g.json")))
            self.assertEqual(old["workload"]["deployment"]["env"]["DATA_BYTES"], "1073741824")
            self.assertEqual(
                old["workload"]["deployment"]["resources"],
                {"requests": {"cpu": "250m", "memory": "2Gi"}, "limits": {"cpu": "1", "memory": "2Gi"}},
            )
            self.assertEqual(old["acceptance"]["p99_max_ms"], 100)
            self.assertEqual(old["acceptance"]["qps_min_ratio"], 0.95)
            self.assertEqual(old["acceptance"]["error_rate_max"], 0.001)
            self.assertTrue(all(c["target_qps"] == 200 for c in old["scenarios"]))
            self.assertEqual(old["profiles"]["formal"], {"rounds": 3, "duration_seconds": 1800, "warmup_seconds": 120})
            self.assertEqual(old["profiles"]["long"]["duration_seconds"], 28800)
            self.assertEqual(old["profiles"]["explore"]["duration_seconds"], 180)

    def test_filters_only_select_existing_frozen_cases(self):
        p = plan()
        choice = [{"id": "density", "replicas": 6, "node_count": 1}]
        self.assertEqual(selected_cases(p, ["density"], choice)[0]["replicas"], 6)
        for invalid in (
            [],
            choice * 2,
            [{"id": "density", "replicas": 7, "node_count": 1}],
            [{"id": "density", "replicas": 6, "node_count": 1, "target_qps": 1}],
            [{"id": "density", "replicas": True, "node_count": 1}],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(BenchError):
                selected_cases(p, ["density"], invalid)
        with self.assertRaises(BenchError):
            selected_cases(p, ["equal-qps"], choice)

    def test_density_selects_last_pass_and_two_neighbors(self):
        steps = candidates(plan(), "density")
        rows = [observation(c, "passed" if c["replicas"] <= 6 else "failed") for c in steps]
        result = select_boundary(steps, rows)
        self.assertEqual([c["replicas"] for c in result["filters"]], [4, 6, 8])
        self.assertEqual(result["exploration_pivot"], 6)
        self.assertTrue(result["frontier_verified"])

    def test_capacity_selects_smallest_pass_and_preceding_fail(self):
        steps = candidates(plan(), "node_capacity")
        rows = [observation(c, "passed" if c["node_count"] >= 3 else "failed") for c in steps]
        self.assertEqual([c["node_count"] for c in select_boundary(steps, rows)["filters"]], [2, 3])

    def test_boundary_extremes_do_not_invent_untested_steps(self):
        p = plan()
        for kind in ("density", "node_capacity"):
            steps = candidates(p, kind)
            rows = [observation(c, "passed") for c in steps]
            result = select_boundary(steps, rows)
            self.assertEqual(len(result["filters"]), 2)
            self.assertFalse(result["frontier_verified"])
            rows[0]["status"] = "inconclusive"
            with self.assertRaisesRegex(BenchError, "diagnosis"):
                select_boundary(steps, rows)

    def test_nonmonotonic_missing_duplicate_or_all_failed_exploration_blocks(self):
        steps = candidates(plan(), "density")
        rows = [observation(c, "passed" if c["replicas"] <= 6 else "failed") for c in steps]
        for altered in (rows[1:], rows + [rows[0]], [observation(r["case"], "failed") for r in rows]):
            with self.assertRaises(BenchError):
                select_boundary(steps, altered)
        changed = deepcopy(rows)
        changed[1]["status"] = "failed"
        with self.assertRaisesRegex(BenchError, "non-monotonic"):
            select_boundary(steps, changed)

    def test_lenient_strategy_records_gaps_instead_of_guessing(self):
        steps = [c for c in candidates(plan(), "density") if c["replicas"] in (4, 6, 8, 10, 12)]

        def rows(statuses):
            return [observation(c, s) for c, s in zip(steps, statuses)]

        gap = select_boundary(steps, rows(["passed"] * 4 + ["inconclusive"]), "lenient")
        self.assertEqual([c["replicas"] for c in gap["filters"]], [8, 10, 12])
        self.assertFalse(gap["frontier_verified"])
        measured = select_boundary(steps, rows(["passed"] * 3 + ["failed"] * 2), "lenient")
        self.assertEqual([c["replicas"] for c in measured["filters"]], [6, 8, 10])
        self.assertTrue(measured["frontier_verified"])
        partial = select_boundary(steps, rows(["passed", "passed", "failed"]), "lenient")
        self.assertFalse(partial["coverage_complete"])
        self.assertFalse(partial["frontier_verified"])
        everything = select_boundary(steps, rows(["passed"] * 5), "lenient")
        self.assertTrue(everything["all_measured_points_passed"])
        self.assertFalse(everything["frontier_verified"])
        self.assertEqual(select_boundary(steps, rows(["failed"] * 5), "lenient")["status"], "blocked")

    def test_measurement_limits_reject_invalid_cooldown_or_grace(self):
        for updates in ({"cooldown_seconds": -1}, {"cooldown_seconds": True}, {"readiness_failure_grace_seconds": 600}):
            p = plan()
            p["measurement"].update(updates)
            with self.assertRaises(BenchError):
                validate(p)

    def test_policy_markers_come_from_the_usage_face_and_precede_capacity(self):
        pods = [{"metadata": {"uid": "current"}, "spec": {}}]
        event = {
            "reason": "FailedScheduling",
            "involvedObject": {"uid": "current"},
            "message": "Exceed overload threshold; Insufficient memory",
        }
        self.assertEqual(scheduling_failure(pods, [event], 1, MARKERS), "policy_blocked")
        self.assertEqual(scheduling_failure(pods, [event], 1), "capacity_failed")  # no adapter marker declared
        event["involvedObject"]["uid"] = "stale"
        self.assertIsNone(scheduling_failure(pods, [event], 1, MARKERS))
        event["involvedObject"]["uid"] = "current"
        event["message"] = "Insufficient memory"
        self.assertEqual(scheduling_failure(pods, [event], 1, MARKERS), "capacity_failed")
        event["message"] = "untolerated taint"
        self.assertIsNone(scheduling_failure(pods, [event], 1, MARKERS))

    def test_readiness_fast_fail_retains_evidence_without_running_measurement(self):
        for reason, expected in (
            ("Exceed overload threshold", "policy_blocked"),
            ("Insufficient memory", "capacity_failed"),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as temp:
                p = plan()
                p["measurement"].update(
                    cooldown_seconds=0, prepare_timeout_seconds=20, readiness_failure_grace_seconds=2
                )
                node = {
                    "name": "node",
                    "uid": "node-uid",
                    "group": "g",
                    "capacity": {"cpu": "8", "memory": "16Gi"},
                    "node_info": {"architecture": "amd64"},
                }
                env = {
                    "id": "e",
                    "platform": "kubernetes",
                    "context": "fixture",
                    "cluster_uid": "cluster-uid",
                    "nodes": [node],
                    "node_groups": [{"id": "g"}],
                    "workload_labels": {},
                    "usage": {**deepcopy(KubernetesEnvironment.USAGE), "policy_block_markers": list(MARKERS)},
                }
                ticks = iter(range(100))
                with (
                    patch("compute_bench.execution.time.monotonic", side_effect=lambda: next(ticks)),
                    patch("compute_bench.execution.time.sleep"),
                    patch("compute_bench.execution.sample", return_value={}),
                    patch("compute_bench.execution.run_driver") as driver,
                ):
                    case = {
                        "id": "density",
                        "kind": "density",
                        "replicas": 1,
                        "node_count": 1,
                        "memory_budget": "12Gi",
                        "target_qps": 200,
                        "qps_scope": "per_replica",
                    }
                    out = Path(temp) / "trial"
                    client = FakeCluster(capacity=node["capacity"], pending_reason=reason)
                    profile = {"name": "explore", **p["profiles"]["explore"]}
                    result = trial(p, env, "g", case, profile, out, client=client)
                self.assertEqual(result["execution_status"], expected)
                self.assertFalse(result["cleanup_incomplete"])
                self.assertTrue((out / "readiness-failure-events.json").exists())
                driver.assert_not_called()

    def test_incomplete_run_stops_immediately_and_seals_original_evidence(self):
        for status in ("incomplete", "policy_blocked"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                write(root / "plan.json", plan())
                freeze(root / "plan.json", root / "frozen.json")
                write(root / "env.json", {"cluster_uid": "c", "nodes": [{"uid": "n"}], "node_groups": [{"id": "g"}], "usage": deepcopy(KubernetesEnvironment.USAGE)})
                write(
                    root / "run.json",
                    {
                        "schema_version": 1,
                        "plan_ref": "frozen.json",
                        "environment_refs": ["env.json"],
                        "profile": "explore",
                        "case_selection": ["density"],
                        "stop_on_incomplete": True,
                        "output": "result",
                    },
                )

                def blocked_trial(plan, environment, group, case, profile, directory):
                    value = {"execution_status": status, "cleanup_incomplete": False}
                    write(Path(directory) / "trial.json", value)
                    return value

                with (
                    patch.dict("os.environ", {"COMPUTE_BENCH_LOCK_DIR": str(root / "locks")}),
                    patch("compute_bench.execution.trial", side_effect=blocked_trial) as call,
                ):
                    with self.assertRaisesRegex(BenchError, "diagnose"):
                        run(root / "run.json")
                self.assertEqual(call.call_count, 1)
                check_bundle(root / "result")
                self.assertTrue((root / "result/run-error.json").exists())

    def test_exploration_and_short_formal_windows_do_not_gain_formal_qualification(self):
        for profile, expected in (
            ({"name": "explore", "rounds": 1, "duration_seconds": 180}, "exploration_only"),
            ({"name": "formal", "rounds": 3, "duration_seconds": 60}, "smoke_only"),
        ):
            with tempfile.TemporaryDirectory() as temp:
                bundle = Path(temp)
                p = plan()
                c = next(c for c in cases(p) if c["kind"] == "density")
                p.setdefault("profiles", {})[profile["name"]] = {k: v for k, v in profile.items() if k != "name"}
                write(bundle / "frozen-plan.json", {"plan": p, "sha256": digest(p)})
                write(bundle / "trials/t1/plan.json", p)
                write(bundle / "execution.json", {"trials": [{"path": "trials/t1", "round": 1}]})
                seal(bundle)
                assessed = {
                    "id": "t1",
                    "environment": "e",
                    "group": "g",
                    "case": c,
                    "profile": profile,
                    "status": "passed",
                }
                with patch("compute_bench.results.assess", return_value=assessed):
                    result = evaluate(bundle)
                step = result["density_steps"][0]
                self.assertEqual(step["planned_qualification"], expected)
                self.assertEqual(
                    result["density_frontiers"][0]["qualification"],
                    expected if profile["rounds"] == 1 else "unverified",
                )


class SuiteHarness(unittest.TestCase):
    def environment(self, groups=("a",), nodes=4):
        env = {
            "id": "fixture",
            "platform": "kubernetes",
            "usage": deepcopy(KubernetesEnvironment.USAGE),
            "context": "fixture",
            "cluster_uid": "c",
            "workload_labels": {"compute-bench/environment": "fixture"},
            "node_groups": [{"id": g} for g in groups],
            "nodes": [],
        }
        for index, g in enumerate(groups):
            for number in range(nodes):
                env["nodes"].append(
                    {
                        "name": g + str(number),
                        "uid": g + str(number),
                        "group": g,
                        "internal_ip": f"10.0.{index}.{number + 1}",
                    }
                )
        return env

    def spec(self, source=ROOT / "config/suites/heap-1g.json", **changes):
        spec = load(source)
        spec["plans"] = {k: str((source.parent / v).resolve()) for k, v in spec["plans"].items()}
        spec.update(changes)
        return spec

    def prepare_bound(self, spec_path, output):
        return prepare(spec_path, output, binding_path=spec_path.parent / "binding.json")

    def setup_suite(self, temp, groups=("a",), spec=None, nodes=4):
        root = Path(temp)
        write(root / "env.json", self.environment(groups, nodes))
        spec = self.spec() if spec is None else spec
        write(root / "suite.json", spec)
        images = {name: fixture_image(name) for name in spec.get("plans", {})}
        write(root / "binding.json", {"environment_ref": "env.json", "images": images, "max_workers": 2})
        self.prepare_bound(root / "suite.json", root / "out")
        return root / "out"

    def fake_run(self, argv, **kwargs):
        spec = load(argv[-1])
        bundle = Path(spec["output"])
        frozen = read_frozen(spec["plan_ref"])
        env = load(spec["environment_refs"][0])
        profile = {"name": spec["profile"], **frozen["plan"]["profiles"][spec["profile"]]}
        index = []
        for round_number in range(1, profile["rounds"] + 1):
            for c in selected_cases(frozen["plan"], spec.get("case_selection"), spec.get("case_filters")):
                path = "trials/trial-" + str(len(index) + 1).zfill(4)
                write(bundle / path / "environment.json", env)
                write(bundle / path / "plan.json", frozen["plan"])
                write(
                    bundle / path / "trial.json",
                    {"id": path.split("/")[-1], "case": c, "group": env["node_groups"][0]["id"], "profile": profile},
                )
                index.append({"path": path, "round": round_number, "status": "completed"})
        write(bundle / "frozen-plan.json", frozen)
        write(bundle / "execution.json", {"trials": index})
        write(bundle / "run.json", spec)
        seal(bundle)

        class Result:
            returncode = 0

        return Result()

    def fake_evaluate(self, bundle):
        bundle = Path(bundle)
        rows = []
        for item in load(bundle / "execution.json")["trials"]:
            t = load(bundle / item["path"] / "trial.json")
            c = t["case"]
            failed = (
                c["kind"] == "density" and c["replicas"] > 6 or c["kind"] == "node_capacity" and c["node_count"] < 3
            )
            rows.append({**t, "status": "failed" if failed else "passed", "round": item["round"]})
        return {"status": "failed" if any(r["status"] == "failed" for r in rows) else "passed", "trials": rows}

    def patched(self, run=None, evaluate=None):
        return (
            patch("compute_bench.suite.subprocess.run", side_effect=run or self.fake_run),
            patch("compute_bench.suite.evaluate", side_effect=evaluate or self.fake_evaluate),
            patch("compute_bench.suite.report", return_value={}),
        )


class SuiteTests(SuiteHarness):
    def test_reusable_suite_binds_only_explicit_runtime_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec_path = root / "suite.json"
            spec = self.spec()
            write(spec_path, spec)
            self.assertEqual(check(spec_path)["plans"], ["go", "java"])
            with self.assertRaisesRegex(BenchError, "requires --binding"):
                prepare(spec_path, root / "no-binding")
            write(root / "inputs/env.json", self.environment(("any-provider",)))
            binding_path = root / "inputs/binding.json"
            images = {name: fixture_image(name) for name in spec["plans"]}
            images["go"] = {"amd64": fixture_image("go-amd64"), "arm64": fixture_image("go-arm64")}
            binding = {"environment_ref": "env.json", "images": images, "max_workers": 3}
            write(binding_path, binding)
            out = root / "out"
            with patch("subprocess.run") as process:
                definition = prepare(spec_path, out, binding_path=binding_path)
            process.assert_not_called()
            self.assertEqual(definition["spec"]["max_workers"], 3)
            self.assertEqual(definition["groups"], ["any-provider"])
            write(binding_path, {})  # A prepared workspace is independent of mutable input files.
            check_bundle(out / "setup")
            deployment = read_frozen(out / "setup/go-frozen.json")["plan"]["workload"]["deployment"]
            self.assertEqual(deployment["image"], images["go"])
            self.assertNotIn("image_binding", deployment)

    def test_runtime_inputs_reject_missing_mutable_unknown_or_conflicting_bindings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec_path, binding_path = root / "suite.json", root / "binding.json"
            spec = self.spec()
            write(spec_path, spec)
            write(root / "env.json", self.environment())
            images = {name: fixture_image(name) for name in spec["plans"]}
            for supplied, message in (
                ({"java": images["java"]}, "requires an image binding"),
                ({**images, "go": "fixture.invalid/go:latest"}, "immutable image digests"),
                ({**images, "unknown": fixture_image("unknown")}, "name declared plans"),
            ):
                write(binding_path, {"environment_ref": "env.json", "images": supplied})
                with self.subTest(message=message), self.assertRaisesRegex(BenchError, message):
                    prepare(spec_path, root / "out", binding_path=binding_path)
                self.assertFalse((root / "out").exists())
            write(spec_path, {**spec, "environment_ref": "env.json"})
            with self.assertRaisesRegex(BenchError, "conflicts with inline runtime settings"):
                prepare(spec_path, root / "out", binding_path=binding_path)

    def test_inline_suite_with_prebound_plan_remains_supported(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write(root / "plan.json", plan())
            write(root / "env.json", self.environment())
            spec = self.spec(plans={"demo": "plan.json"}, environment_ref="env.json", max_workers=2)
            write(root / "suite.json", spec)
            with patch("subprocess.run") as process:
                definition = prepare(root / "suite.json", root / "out")
            process.assert_not_called()
            self.assertEqual(definition["spec"]["max_workers"], 2)

    def test_prepare_gates_capability_conformance_and_seals_readiness(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = self.setup_suite(temp)
            definition = load(workspace / "setup/suite.json")
            self.assertEqual(definition["environment_readiness"]["feature_checks"], "not declared")

        for checks, outcome in (
            ({"compression": True, "memory_ratio": True}, "all passed"),
            ({"compression": False}, None),
        ):
            with tempfile.TemporaryDirectory() as temp:
                self.setup_suite(temp)
                env_path = Path(temp) / "env.json"
                description = load(env_path)
                for node in description["nodes"]:
                    node["feature_checks"] = checks
                write(env_path, description)
                if outcome:
                    self.prepare_bound(Path(temp) / "suite.json", Path(temp) / "converged")
                    readiness = load(Path(temp) / "converged/setup/suite.json")["environment_readiness"]
                    self.assertEqual(readiness["feature_checks"], outcome)
                else:
                    with self.assertRaisesRegex(BenchError, "did not converge at plan time"):
                        self.prepare_bound(Path(temp) / "suite.json", Path(temp) / "blocked")

    def test_prepare_is_offline_isolated_and_sealed(self):
        with tempfile.TemporaryDirectory() as temp, patch("subprocess.run") as process:
            root = self.setup_suite(temp)
            process.assert_not_called()
            check_bundle(root / "setup")
            java = load(root / "setup/env-a-java-dedicated.json")
            go = load(root / "setup/env-a-go-dedicated.json")
            self.assertNotEqual(java["nodes"][0]["uid"], go["nodes"][0]["uid"])
            self.assertEqual(len(load(root / "setup/env-a-all.json")["nodes"]), 4)
            with self.assertRaises(BenchError):
                self.prepare_bound(Path(temp) / "suite.json", root)
            with (root / "setup/go-plan.json").open("a") as stream:
                stream.write(" ")
            with self.assertRaises(BenchError):
                execute_stage(root, "smoke")

    def test_full_pipeline_keeps_exact_formal_coverage(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self.setup_suite(temp)
            a, b, c = self.patched()
            with a, b, c:
                for stage in ("smoke", "explore"):
                    self.assertEqual(execute_stage(root, stage)["status"], "completed")
                selection = select(root)
                self.assertEqual(selection["stage"], "formal")
                self.assertTrue(all(d["status"] == "ready" for d in selection["decisions"]))
                self.assertEqual(len(selection["jobs"]), 4)
                for job in selection["jobs"]:
                    spec = load(job["spec"])
                    self.assertEqual(len(spec["case_filters"]), 4 if job["template"] == "formal-single" else 2)
                    self.assertEqual(spec["profile"], "formal")
                formal = execute_stage(root, "formal")
                self.assertEqual(formal["status"], "completed")
                self.assertEqual(len(formal["reports"]), 2)
                self.assertTrue(all(j["points"] for j in formal["jobs"]))
                check_bundle(root / "bundles/formal-go")
                self.assertEqual(execute_stage(root, "long")["status"], "completed")
                with self.assertRaises(BenchError):
                    execute_stage(root, "formal")
                job = next(j for j in selection["jobs"] if j["template"] == "formal-single")
                self.assertEqual(len(verify_job(job, load(root / "setup/suite.json"))["trials"]), 12)

    def test_run_all_executes_declared_stages_in_order(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self.setup_suite(temp)
            a, b, c = self.patched()
            with a, b, c:
                summary = run_all(root)
            self.assertEqual([s["stage"] for s in summary["stages"]], ["smoke", "explore", "formal", "long"])
            self.assertEqual(load(root / "all-status.json")["status"], "completed")

    def test_blocked_pair_does_not_block_unrelated_groups(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self.setup_suite(temp, groups=("a", "b"))

            def evaluate_with_gap(bundle):
                result = self.fake_evaluate(bundle)
                if Path(bundle).name == "explore-single-a-go":
                    result["trials"][0]["status"] = "inconclusive"
                    result["status"] = "inconclusive"
                return result

            a, b, c = self.patched(evaluate=evaluate_with_gap)
            with a, b, c:
                execute_stage(root, "smoke")
                state = execute_stage(root, "explore")
                self.assertEqual(state["status"], "completed_with_blockers")
                self.assertTrue(
                    any(j["name"] == "explore-capacity-a-go" and j["status"] == "skipped" for j in state["jobs"])
                )
                decisions = select(root)["decisions"]
                self.assertEqual(
                    next(d["status"] for d in decisions if (d["group"], d["plan"]) == ("a", "go")), "partial"
                )
                self.assertTrue(all(d["status"] == "ready" for d in decisions if d["group"] == "b"))

    def test_capacity_gap_does_not_remove_clean_equal_qps_or_its_long_stability(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self.setup_suite(temp)

            def gap(bundle):
                result = self.fake_evaluate(bundle)
                if Path(bundle).name == "explore-single-a-go":
                    result["trials"][0]["status"] = "inconclusive"
                    result["status"] = "inconclusive"
                return result

            a, b, c = self.patched(evaluate=gap)
            with a, b, c:
                execute_stage(root, "smoke")
                execute_stage(root, "explore")
                selected = select(root)
                decision = next(d for d in selected["decisions"] if d["plan"] == "go")
                self.assertEqual(decision["status"], "partial")
                go_jobs = [j for j in selected["jobs"] if j["plan"] == "go"]
                self.assertEqual(len(go_jobs), 1)
                self.assertEqual(load(go_jobs[0]["spec"])["case_selection"], ["equal-qps"])
                formal = execute_stage(root, "formal")
                self.assertEqual(formal["status"], "completed_with_blockers")
                self.assertTrue(formal["scope_blockers"])
                self.assertTrue(all(j["status"] == "completed" for j in formal["jobs"]))
                self.assertEqual(execute_stage(root, "long")["status"], "completed")

    def test_unverified_cleanup_blocks_both_plans_only_in_affected_group(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self.setup_suite(temp, groups=("a", "b"))

            def unsafe_run(argv, **kwargs):
                if Path(load(argv[-1])["output"]).name == "explore-single-a-java":
                    raise OSError("unverified execution/cleanup")
                return self.fake_run(argv, **kwargs)

            a, b, c = self.patched(run=unsafe_run)
            with a, b, c:
                execute_stage(root, "smoke")
                result = execute_stage(root, "explore")
                self.assertEqual(set(map(tuple, result["blocked_pairs"])), {("a", "java"), ("a", "go")})
                self.assertTrue(
                    all(
                        j["status"] == "skipped"
                        for j in result["jobs"]
                        if j["group"] == "a" and "capacity" in j["phase"]
                    )
                )
                self.assertTrue(all(j["status"] == "completed" for j in result["jobs"] if j["group"] == "b"))

    def test_long_requires_all_equal_qps_rounds_to_pass(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self.setup_suite(temp)

            def one_failed_round(bundle):
                value = self.fake_evaluate(bundle)
                if Path(bundle).name == "formal-single-a-java":
                    next(t for t in value["trials"] if t["case"]["id"] == "equal-qps")["status"] = "failed"
                return value

            a, b, c = self.patched(evaluate=one_failed_round)
            with a, b, c:
                for stage in ("smoke", "explore", "formal"):
                    execute_stage(root, stage)
                result = execute_stage(root, "long")
                self.assertEqual(next(j["status"] for j in result["jobs"] if j["plan"] == "java"), "skipped")
                self.assertEqual(next(j["status"] for j in result["jobs"] if j["plan"] == "go"), "completed")

    def test_cli_prepare_never_runs_cloud_tests(self):
        with tempfile.TemporaryDirectory() as temp:
            self.setup_suite(temp)
            with patch("subprocess.run") as process, redirect_stdout(io.StringIO()):
                code = main(
                    [
                        "suite",
                        "prepare",
                        "--spec",
                        str(Path(temp) / "suite.json"),
                        "--binding",
                        str(Path(temp) / "binding.json"),
                        "--out",
                        str(Path(temp) / "other"),
                    ]
                )
            self.assertEqual(code, 0)
            process.assert_not_called()


class SuiteExtensionTests(SuiteHarness):
    def test_any_number_of_named_plans_get_isolated_nodes(self):
        go = str(ROOT / "config/plans/go-heap-1g.json")
        java = str(ROOT / "config/plans/java-heap-1g.json")
        with tempfile.TemporaryDirectory() as temp:
            root = self.setup_suite(temp, spec=self.spec(plans={"alpha": go, "beta": java, "gamma": go}))
            used = [
                load(root / f"setup/env-a-{p}-dedicated.json")["nodes"][0]["uid"] for p in ("alpha", "beta", "gamma")
            ]
            self.assertEqual(len(set(used)), 3)
            smoke = [j for j in load(root / "setup/suite.json")["jobs"] if j["stage"] == "smoke"]
            self.assertEqual(sorted(j["plan"] for j in smoke), ["alpha", "beta", "gamma"])
        with tempfile.TemporaryDirectory() as temp, self.assertRaisesRegex(BenchError, "too few nodes"):
            self.setup_suite(temp, spec=self.spec(plans={"alpha": go, "beta": java, "gamma": go}), nodes=2)

    def test_plan_requirements_and_schema_are_enforced(self):
        spec = self.spec()
        spec["plan_requirements"]["profiles.formal.rounds"] = {"min": 4}
        with tempfile.TemporaryDirectory() as temp, self.assertRaisesRegex(BenchError, "profiles.formal.rounds"):
            self.setup_suite(temp, spec=spec)
        legacy = {"schema_version": 1, "plan_refs": {}, "environment_ref": "env.json", "seed": 1, "max_workers": 1}
        with tempfile.TemporaryDirectory() as temp, self.assertRaisesRegex(BenchError, "schema_version must be 2"):
            self.setup_suite(temp, spec=legacy)

    def test_retired_v1_workspace_is_refused_instead_of_misread(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self.setup_suite(temp)
            definition = load(root / "setup/suite.json")
            definition["schema_version"] = 1
            write(root / "setup/suite.json", definition)
            (root / "setup/manifest.json").unlink()
            seal(root / "setup")
            with self.assertRaisesRegex(BenchError, "retired v1"):
                execute_stage(root, "smoke")

    def test_serial_templates_never_overlap_plans_on_the_same_pool(self):
        from compute_bench.suite import batches

        with tempfile.TemporaryDirectory() as temp:
            root = self.setup_suite(temp, groups=("a", "b"))
            definition = load(root / "setup/suite.json")
            stage = next(s for s in definition["spec"]["stages"] if s["name"] == "explore")
            jobs = [j for j in definition["jobs"] if j["stage"] == "explore"]
            ordered = batches(stage, jobs, definition["plans"])
            self.assertEqual(len(ordered), 3)  # single nodes together, then capacity per plan
            for batch in ordered[1:]:
                self.assertEqual(len({chain[0]["plan"] for chain in batch}), 1)

    def test_split_pick_values_and_lenient_confirmation_are_declarative(self):
        with tempfile.TemporaryDirectory() as temp:
            spec = self.spec(ROOT / "tests/fixtures/capacity-suite.json")
            spec["plan_requirements"] = {}
            root = self.setup_suite(temp, groups=("plain", "sample-enhanced"), spec=spec)
            definition = load(root / "setup/suite.json")
            density = [j for j in definition["jobs"] if j["template"] == "explore-density"]
            self.assertIn("explore-density-4-plain-java", {j["name"] for j in density})
            self.assertEqual(len([j for j in density if j["group"] == "plain"]), 6)  # 3 steps x 2 plans
            self.assertEqual(len([j for j in density if j["group"] == "sample-enhanced"]), 12)
            pick = load(root / "setup/env-plain-java-pick-2.json")["nodes"]
            self.assertEqual([n["name"] for n in pick], ["plain2"])
            capacity = [j for j in definition["jobs"] if j["template"] == "explore-capacity"]
            self.assertEqual({j["group"] for j in capacity}, {"sample-enhanced"})
            self.assertEqual(len(load(root / "setup/env-sample-enhanced-slice-2-4.json")["nodes"]), 2)
            a, b, c = self.patched()
            with a, b, c:
                execute_stage(root, "explore-density")
                selection = select(root, "formal-density")
                plain_java = [j for j in selection["jobs"] if (j["group"], j["plan"]) == ("plain", "java")]
                self.assertEqual([load(j["spec"])["case_filters"][0]["replicas"] for j in plain_java], [4, 6, 8])
                self.assertEqual(execute_stage(root, "formal-density")["status"], "completed")
                execute_stage(root, "explore-capacity")
                decisions = select(root, "formal-capacity")["decisions"]
                # Templates that do not apply to a group are not blockers there.
                self.assertTrue(all(d["status"] == "ready" for d in decisions if d["group"] == "plain"))
                # 1 and 2 nodes both fail in this fixture: no boundary is invented.
                both = [d for d in decisions if d["group"] == "sample-enhanced"]
                self.assertTrue(all(d["status"] == "partial" for d in both))
                self.assertTrue(
                    all("no measured passing point" in d["scope_blockers"]["formal-capacity"] for d in both)
                )

    def test_baseline_must_be_terminal_and_differ_only_in_allowed_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            parent = self.setup_suite(temp)
            spec = self.spec(ROOT / "tests/fixtures/capacity-suite.json")
            spec["plan_requirements"] = {}
            spec["baseline"] = {
                "workspace": str(parent),
                "stage": "formal",
                "allowed_plan_changes": ["measurement.cooldown_seconds"],
            }
            write(Path(temp) / "confirm.json", spec)
            with self.assertRaises((BenchError, OSError)):
                self.prepare_bound(Path(temp) / "confirm.json", Path(temp) / "c1")
            spec["baseline"].pop("stage")
            write(Path(temp) / "confirm.json", spec)
            self.prepare_bound(Path(temp) / "confirm.json", Path(temp) / "c2")
            changed = load(ROOT / "config/plans/go-heap-1g.json")
            changed["measurement"]["converge_seconds"] += 1
            write(Path(temp) / "go-changed.json", changed)
            spec["plans"]["go"] = str(Path(temp) / "go-changed.json")
            write(Path(temp) / "confirm.json", spec)
            with self.assertRaisesRegex(BenchError, "allowed fields"):
                self.prepare_bound(Path(temp) / "confirm.json", Path(temp) / "c3")
            changed["measurement"]["converge_seconds"] -= 1
            changed["measurement"]["cooldown_seconds"] = 999
            write(Path(temp) / "go-changed.json", changed)
            self.prepare_bound(Path(temp) / "confirm.json", Path(temp) / "c4")
            env = load(Path(temp) / "env.json")
            env["cluster_uid"] = "other"
            write(Path(temp) / "env.json", env)
            with self.assertRaisesRegex(BenchError, "environment differs"):
                self.prepare_bound(Path(temp) / "confirm.json", Path(temp) / "c5")


if __name__ == "__main__":
    unittest.main()
