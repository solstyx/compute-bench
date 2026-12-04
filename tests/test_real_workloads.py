"""Real local Java/Go/custom HTTP workloads, drivers and a full sealed trial replay."""

from copy import deepcopy
import json
import os
import csv
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.request import urlopen
import zlib

from compute_bench.environments import KubernetesEnvironment
from compute_bench.common import BenchError, check_bundle, digest, load, seal, write
from compute_bench.drivers import http_load, validate_result, run_driver
from tests.fakes import FakeCluster
from compute_bench.execution import trial
from compute_bench.assessment import assess
from compute_bench.reporting import report
from compute_bench.results import evaluate
from compute_bench.workloads import hook

ROOT = Path(__file__).resolve().parents[1]


class RealWorkloadTests(unittest.TestCase):
    def test_zero_pattern_writes_private_pages_and_preserves_tail(self):
        expected = bytearray(65537)
        expected[::4096] = bytes([1]) * len(expected[::4096])
        for language, argv in {
            "java": ["java", "-Xmx128m", "-cp", str(ROOT / "build/java"), "ComputeWorkload"],
            "go": [str(ROOT / "build/compute-workload-go")],
        }.items():
            with self.subTest(language=language), socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            process = subprocess.Popen(
                argv,
                env={**os.environ, "PORT": str(port), "DATA_BYTES": "65537", "DATA_PATTERN": "zero"},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                url = f"http://127.0.0.1:{port}"
                ready_result = hook({"kind": "http", "path": "/health", "interval_seconds": 0.05}, url, timeout=5)
                self.assertEqual(ready_result["status"], "passed")
                self.assertEqual(
                    hook(
                        {"kind": "http", "method": "POST", "path": "/cold/allocate", "expect": {"status_codes": [202]}},
                        url,
                    )["status"],
                    "passed",
                )
                result = hook(
                    {
                        "kind": "http",
                        "path": "/stats",
                        "interval_seconds": 0.01,
                        "expect": {"status_codes": [200], "json_checks": [{"pointer": "/data_loaded", "equals": True}]},
                    },
                    url,
                    timeout=5,
                )
                self.assertEqual(result["status"], "passed")
                self.assertEqual(json.loads(result["attempts"][-1]["response"])["data_crc32"], zlib.crc32(expected))
            finally:
                process.terminate()
                process.wait(timeout=10)

    def test_fixed_arrivals_do_not_silently_slow_down_with_service(self):
        def slow(*args, **kwargs):
            time.sleep(0.08)
            return 200, b'{"code":0}', None

        driver = self.custom_driver()
        driver.update(concurrency=1, queue_size=1)
        with patch("compute_bench.drivers.http_request", slow):
            result = http_load([self.targets["custom"]], driver, qps=500, scope="total", duration=0.2)
        validate_result(result, [self.targets["custom"]], qps=500, scope="total", duration=0.2)
        counters = result["targets"][0]["counters"]
        self.assertEqual(counters["scheduled"], 100)
        self.assertGreater(counters["dropped"], 80)
        self.assertEqual(
            sum(result["targets"][0]["latency_histogram"].values()),
            counters.get("success", 0) + counters.get("after_window_success", 0),
        )

    @classmethod
    def setUpClass(cls):
        subprocess.run(["bash", str(ROOT / "scripts/build-workloads.sh")], cwd=ROOT, check=True, capture_output=True)
        cls.processes, cls.targets = [], {}
        for language, argv in {
            "java": ["java", "-Xmx128m", "-cp", str(ROOT / "build/java"), "ComputeWorkload"],
            "go": [str(ROOT / "build/compute-workload-go")],
            "custom": ["python3", "-B", str(ROOT / "workload/custom/app.py")],
            "catalog": [str(ROOT / "build/compute-workload-key-lookup")],
        }.items():
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = dict(os.environ, PORT=str(port), DATA_BYTES="65537", DATA_PATTERN="random", DATA_SEED="9")
            process = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            cls.processes.append(process)
            url = f"http://127.0.0.1:{port}"
            path = "/healthz" if language in ("custom", "catalog") else "/health"
            for _ in range(100):
                try:
                    with urlopen(url + path, timeout=0.5) as response:
                        response.read()
                    break
                except OSError:
                    time.sleep(0.05)
            else:
                raise RuntimeError(f"{language} failed to start")
            cls.targets[language] = {"id": language, "url": url}

    @classmethod
    def tearDownClass(cls):
        for process in cls.processes:
            process.terminate()
        for process in cls.processes:
            process.wait(timeout=10)

    def custom_driver(self):
        return load(ROOT / "config/plans/custom-http.json")["driver"]

    def test_java_and_go_fully_write_identical_seeded_data_including_tail(self):
        checksums = []
        for language in ("java", "go"):
            url = self.targets[language]["url"]
            self.assertEqual(
                hook(
                    {
                        "kind": "http",
                        "method": "POST",
                        "path": "/cold/allocate",
                        "expect": {"status_codes": [202, 409]},
                        "poll": False,
                    },
                    url,
                )["status"],
                "passed",
            )
            result = hook(
                {
                    "kind": "http",
                    "path": "/stats",
                    "interval_seconds": 0.01,
                    "expect": {
                        "status_codes": [200],
                        "json_checks": [
                            {"pointer": "/data_loaded", "equals": True},
                            {"pointer": "/data_bytes", "equals": 65537},
                        ],
                    },
                },
                url,
                timeout=5,
            )
            self.assertEqual(result["status"], "passed")
            checksums.append(json.loads(result["attempts"][-1]["response"])["data_crc32"])
        self.assertEqual(checksums[0], checksums[1])

    def test_custom_http_post_needs_no_java_routes_or_stats(self):
        driver = self.custom_driver()
        result = http_load([self.targets["custom"]], driver, qps=40, scope="total", duration=0.5)
        validate_result(result, [self.targets["custom"]], qps=40, scope="total", duration=0.5)
        self.assertGreater(result["targets"][0]["success_qps"], 35)
        self.assertEqual(result["targets"][0]["counters"].get("errors", 0), 0)

    def test_http_200_with_business_failure_has_zero_success(self):
        driver = self.custom_driver()
        driver["request"]["body"]["dataset"] = "wrong"
        result = http_load([self.targets["custom"]], driver, qps=20, scope="total", duration=0.3)
        self.assertEqual(result["targets"][0]["success_qps"], 0)
        self.assertGreater(result["targets"][0]["counters"]["errors"], 0)

    def test_executable_driver_uses_same_normalized_contract(self):
        driver = {
            "kind": "command",
            "version": "example-v1",
            "argv": ["python3", "-m", "workload.custom.driver", "--input", "{input}", "--output", "{output}"],
            "request": self.custom_driver(),
        }
        with tempfile.TemporaryDirectory() as tmp:
            result = run_driver(
                [self.targets["custom"]], driver, Path(tmp) / "result.json", qps=20, scope="total", duration=0.3
            )
            self.assertGreater(result["targets"][0]["success_qps"], 0)

    def test_driver_lost_requests_cannot_pass_validation(self):
        result = http_load([self.targets["custom"]], self.custom_driver(), qps=20, scope="total", duration=0.2)
        result["targets"][0]["counters"]["scheduled"] += 1
        with self.assertRaises(BenchError):
            validate_result(result, [self.targets["custom"]], qps=20, scope="total", duration=0.2)

    def test_driver_cannot_substitute_a_different_request_definition(self):
        driver = self.custom_driver()
        result = http_load([self.targets["custom"]], driver, qps=20, scope="total", duration=0.2)
        driver["request"]["body"]["dataset"] = "different"
        with self.assertRaises(BenchError):
            validate_result(result, [self.targets["custom"]], qps=20, scope="total", duration=0.2, driver=driver)

    def test_catalog_key_lookup_and_update_buckets_over_http(self):
        catalog = self.targets["catalog"]
        driver = load(ROOT / "config/plans/go-key-lookup.json")["driver"]
        with urlopen(catalog["url"] + "/api/items?key=sku-000000") as response:
            item = json.load(response)["item"]
            self.assertEqual(item["key"], "sku-000000")
        with tempfile.TemporaryDirectory() as tmp:
            raw = run_driver([catalog], driver, Path(tmp) / "requests.json", qps=40, scope="total", duration=1)
        classes = raw["targets"][0]["latency_histograms_by_class"]
        self.assertEqual(
            {key: sum(bins.values()) for key, bins in classes.items()}, {"lookup": 38, "update": 2, "unclassified": 0}
        )

    def test_full_trial_seals_and_replays_without_legacy_files(self):
        self._assert_sealed_trial("custom-http", "custom")

    def test_catalog_trial_seals_and_reports_per_class_percentiles(self):
        self._assert_sealed_trial("go-key-lookup", "catalog")

    def _assert_sealed_trial(self, plan_name, target_name):
        plan = load(ROOT / f"config/plans/{plan_name}.json")
        plan["workload"]["deployment"]["image"] = "example/app@sha256:" + "a" * 64
        plan["workload"]["deployment"]["port"] = int(self.targets[target_name]["url"].rsplit(":", 1)[1])
        plan["measurement"].update(sample_interval_seconds=0.05, max_sample_gap_seconds=0.3, converge_seconds=0)
        profile = {"name": "smoke", "rounds": 1, "duration_seconds": 1, "warmup_seconds": 0}
        case = {"id": "equal-qps", "kind": "fixed_qps", "replicas": 1, "target_qps": 20, "qps_scope": "total"}
        node = {
            "name": "node-a",
            "uid": "node-uid",
            "group": "baseline",
            "internal_ip": "127.0.0.1",
            "capacity": {"cpu": "8", "memory": "16Gi"},
            "allocatable": {},
            "node_info": {"architecture": "amd64"},
            "annotations": {},
        }
        environment = {
            "id": "local-fixture",
            "platform": "kubernetes",
            "usage": deepcopy(KubernetesEnvironment.USAGE),
            "cluster_uid": "cluster-uid",
            "context": "fixture",
            "nodes": [node],
            "node_groups": [
                {
                    "id": "baseline",
                    "kind": "native",
                    "compression": True,
                    "memory_ratio": 1,
                    "cpu_ratio": 1,
                    "instance_type": "fixture-sku",
                }
            ],
            "workload_labels": {"compute-bench/environment": "fixture"},
        }

        def sampler(env, targets, *, node_names=()):
            now = time.time()
            return {
                "time": now,
                "errors": [],
                "nodes": {
                    "node-a": {
                        "physical_used_bytes": 2e9,
                        "memory_available_bytes": 12e9,
                        "memory_total_bytes": 16e9,
                        "cpu_seconds": now * 0.1,
                        "boot_id": "fixture-boot",
                    }
                },
                "pods": {
                    t["id"]: {
                        "memory_bytes": 64e6,
                        "memory_limit_bytes": 1e9,
                        "cpu_seconds": now * 0.05,
                        "oom_kills": 0,
                    }
                    for t in targets
                },
            }

        with tempfile.TemporaryDirectory() as tmp, patch("compute_bench.execution.sample", sampler):
            bundle = Path(tmp) / "bundle"
            trial_path = bundle / "trials/trial-0001"
            client = FakeCluster(capacity=node["capacity"], schedule_to="node-a")
            outcome = trial(plan, environment, "baseline", case, profile, trial_path, client=client)
            self.assertEqual(outcome["execution_status"], "completed", outcome)
            self.assertIn("node-a", load(trial_path / "baseline.json")["nodes"])
            write(bundle / "frozen-plan.json", {"plan": plan, "sha256": digest(plan)})
            write(bundle / "execution.json", {"trials": [{"path": "trials/trial-0001", "round": 1}]})
            seal(bundle)
            verdict = evaluate(bundle)
            self.assertEqual(verdict["status"], "passed", verdict)
            saved_pods = load(trial_path / "pods-after.json")
            changed = deepcopy(saved_pods)
            changed[0]["spec"]["containers"][0]["resources"]["limits"]["memory"] = "2Gi"
            write(trial_path / "pods-after.json", changed)
            self.assertEqual(assess(trial_path)["status"], "inconclusive")
            write(trial_path / "pods-after.json", saved_pods)
            saved_samples = load(trial_path / "samples.json")
            changed = deepcopy(saved_samples)
            for point in changed:
                for pod in point["pods"].values():
                    pod["oom_kills"] = None
            write(trial_path / "samples.json", changed)
            self.assertEqual(assess(trial_path)["status"], "inconclusive")
            for point in changed:
                for pod in point["pods"].values():
                    pod["oom_kills"] = 1
            write(trial_path / "samples.json", changed)
            self.assertEqual(assess(trial_path)["status"], "failed")
            write(trial_path / "samples.json", saved_samples)
            self.assertEqual(report(bundle, Path(tmp) / "report"), verdict)
            self.assertTrue((Path(tmp) / "report/report.html").exists())
            # General metrics and node-type grouping are carried into the verdict.
            trial_row = verdict["trials"][0]
            self.assertEqual(trial_row["node_type"]["instance_type"], "fixture-sku")
            self.assertTrue(trial_row["node_type"]["compression"])
            self.assertIsNotNone(trial_row["pod_memory_p95"])
            self.assertIn("pod_memory_p95", (Path(tmp) / "report/summary.csv").read_text().splitlines()[0])
            with (Path(tmp) / "report/latency-by-class.csv").open(newline="") as stream:
                classes = {row["class"]: row for row in csv.DictReader(stream)}
            if target_name == "catalog":
                expected = {"lookup": 19, "update": 1, "unclassified": 0}
                self.assertEqual(
                    {label: stats["samples"] for label, stats in trial_row["latency_by_class"].items()}, expected
                )
                self.assertEqual({label: int(row["samples"]) for label, row in classes.items()}, expected)
                self.assertIsNone(trial_row["latency_by_class"]["unclassified"]["p99_ms"])
                self.assertIn("Successful request latency by class", (Path(tmp) / "report/report.html").read_text())
            else:
                self.assertFalse(classes)
                self.assertNotIn("latency_by_class", trial_row)
            self.assertGreater(len(check_bundle(bundle)), 5)
            with (trial_path / "samples.json").open("a") as stream:
                stream.write(" ")
            with self.assertRaises(BenchError):
                evaluate(bundle)


if __name__ == "__main__":
    unittest.main()
