"""Metric collectors and summaries; synthetic samples only."""

from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from compute_bench import agent
from compute_bench.common import BenchError
from compute_bench.metrics import summarize

ROOT = Path(__file__).resolve().parents[1]


class CollectorTests(unittest.TestCase):
    def test_snapshot_reports_os_visible_logical_cpu_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "stat").write_text("cpu  4 0 1 15\ncpu0 2 0 0 8\ncpu1 2 0 1 7\nintr 20\n")
            (root / "cpuinfo").write_text("processor : 0\nmodel name : Fixture CPU\n")
            node = agent.snapshot(proc=root)["node"]
            self.assertEqual(node["cpu_logical_count"], 2)
            self.assertEqual(node["cpu_model"], "Fixture CPU")

    def test_prometheus_requires_fresh_and_unambiguous_series(self):
        from compute_bench.metrics import prometheus_sample

        source = {
            "url": "http://fixture",
            "freshness_query": "age",
            "max_age_seconds": 15,
            "queries": {"node": {"cpu_seconds": "cpu"}, "pod": {}},
        }
        node = {"name": "worker", "internal_ip": "127.0.0.1"}

        def response(values):
            return {"status": "success", "data": {"result": [{"value": [time.time(), str(v)]} for v in values]}}

        with patch("compute_bench.metrics.fetch_json", side_effect=[response([1]), response([3])]):
            self.assertEqual(prometheus_sample(source, node, [])["node"]["cpu_seconds"], 3)
        with patch("compute_bench.metrics.fetch_json", return_value=response([30])):
            with self.assertRaises(BenchError):
                prometheus_sample(source, node, [])
        with patch("compute_bench.metrics.fetch_json", side_effect=[response([1]), response([3, 4])]):
            with self.assertRaises(BenchError):
                prometheus_sample(source, node, [])

    def test_monitoring_gaps_and_counter_resets_are_inconclusive(self):
        samples = []
        for timestamp, cpu in [(100, 4), (101, 3)]:
            samples.append(
                {
                    "time": timestamp,
                    "errors": [],
                    "nodes": {
                        "n": {
                            "physical_used_bytes": 100,
                            "memory_available_bytes": 900,
                            "memory_total_bytes": 1000,
                            "cpu_seconds": cpu,
                            "boot_id": "same",
                        }
                    },
                    "pods": {"p": {"memory_bytes": 10, "memory_limit_bytes": 100, "cpu_seconds": cpu, "oom_kills": 0}},
                }
            )
        result = summarize(samples, 100, 101, 2, ["p"], ["n"])
        self.assertIn("CPU counter reset", result["incomplete_reasons"])
        result = summarize(samples[:1], 100, 110, 2, ["p"], ["n"])
        self.assertIn("monitoring gap", result["incomplete_reasons"])

    def test_cgroup_discovery_recovers_when_pod_appears_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(agent.locate(root, "late-pod"))
            directory = root / "kubepods/podlate-pod"
            directory.mkdir(parents=True)
            self.assertEqual(agent.locate(root, "late-pod"), directory)

    def test_cgroup_v2_real_units_and_missing_oom_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cgroup.controllers").write_text("memory cpu")
            pod = root / "kubepods.slice/kubepods-podabc_def.slice"
            pod.mkdir(parents=True)
            for name, data in {
                "memory.current": "1024",
                "memory.max": "4096",
                "cpu.stat": "usage_usec 2500000\n",
                "memory.stat": "anon 800\npgmajfault 3\n",
            }.items():
                (pod / name).write_text(data)
            observed = agent.pod_metrics(root, "abc-def")
            self.assertEqual(observed["cpu_seconds"], 2.5)
            self.assertEqual(observed["memory_bytes"], 1024)
            self.assertIsNone(observed["oom_kills"])
            (pod / "memory.events").write_text("oom_kill 1\n")
            self.assertEqual(agent.pod_metrics(root, "abc-def")["oom_kills"], 1)

    def test_cgroup_v2_reads_native_zram_counters_without_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cgroup.controllers").write_text("memory cpu")
            pod = root / "kubepods.slice/kubepods-podzram_v2.slice"
            pod.mkdir(parents=True)
            (pod / "memory.zram.raw_in_bytes").write_text("9999")
            (pod / "memory.zram.usage_in_bytes").write_text("999")
            missing = agent.pod_metrics(root, "zram-v2")
            self.assertIsNone(missing["compression_raw_bytes"])
            self.assertIsNone(missing["compression_used_bytes"])
            (pod / "memory.zram.raw").write_text("8192")
            (pod / "memory.zram.current").write_text("125")
            observed = agent.pod_metrics(root, "zram-v2")
            self.assertEqual(observed["compression_raw_bytes"], 8192)
            self.assertEqual(observed["compression_used_bytes"], 125)
            (pod / "memory.zram.raw").write_text("0")
            (pod / "memory.zram.current").write_text("0")
            zero = agent.pod_metrics(root, "zram-v2")
            self.assertEqual(zero["compression_raw_bytes"], 0)
            self.assertEqual(zero["compression_used_bytes"], 0)

    def test_cgroup_v1_cpuacct_is_nanoseconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for subsystem in ("memory", "cpuacct"):
                (root / subsystem / "kubepods/podabc").mkdir(parents=True)
            memory = root / "memory/kubepods/podabc"
            (memory / "memory.usage_in_bytes").write_text("2000")
            (memory / "memory.limit_in_bytes").write_text("8000")
            (memory / "memory.stat").write_text("total_rss 1500\n")
            (memory / "memory.oom_control").write_text("oom_kill 0\n")
            (root / "cpuacct/kubepods/podabc/cpuacct.usage").write_text("1250000000")
            observed = agent.pod_metrics(root, "abc")
            self.assertEqual(observed["cpu_seconds"], 1.25)
            self.assertEqual(observed["rss_bytes"], 1500)

    def test_physical_used_includes_cache_available_is_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "meminfo").write_text(
                "MemTotal: 10000 kB\nMemFree: 2000 kB\nMemAvailable: 5000 kB\nCached: 3000 kB\n"
            )
            observed = agent.snapshot(root, root)
            self.assertEqual(observed["node"]["physical_used_bytes"], 8000 * 1024)
            self.assertEqual(observed["node"]["memory_available_bytes"], 5000 * 1024)


if __name__ == "__main__":
    unittest.main()
