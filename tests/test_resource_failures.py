"""Strict resource failure evidence and unchanged fixed-arrival diagnostics."""
from copy import deepcopy
from queue import Queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from compute_bench.common import BenchError
from compute_bench.drivers import http_load, validate_result
from compute_bench.execution import Trial
from compute_bench.kubernetes import Kubernetes
from compute_bench.workloads import memory_evictions


class ResourceFailureTests(unittest.TestCase):
    def evidence(self):
        before = [{"metadata": {"uid": "pod-1", "name": "worker-1", "namespace": "cb-test"}, "spec": {"nodeName": "node-1"}}]
        after = deepcopy(before)
        after[0]["status"] = {"phase": "Failed", "reason": "Evicted", "message": "The node was low on resource: memory. Threshold quantity: 100Mi"}
        events = [{"reason": "Evicted", "type": "Warning", "source": {"component": "kubelet"}, "involvedObject": deepcopy(before[0]["metadata"]), "message": after[0]["status"]["message"]}]
        return before, after, events

    def test_strict_same_identity_memory_eviction(self):
        self.assertEqual(len(memory_evictions(*self.evidence(), 1)), 1)

    def test_no_inference_from_exit137_or_stats_timeout(self):
        before, after, events = self.evidence()
        after[0]["status"] = {"phase": "Failed", "containerStatuses": [{"state": {"terminated": {"exitCode": 137, "reason": "ContainerStatusUnknown"}}}]}
        self.assertFalse(memory_evictions(before, after, events, 1))

    def test_foreign_uid_placement_and_event_source_rejected(self):
        for change in ("uid", "namespace", "source", "node", "missing", "count", "disk"):
            before, after, events = self.evidence()
            count = 1
            if change == "uid": events[0]["involvedObject"]["uid"] = "foreign"
            if change == "namespace": events[0]["involvedObject"]["namespace"] = "foreign"
            if change == "source": events[0]["source"]["component"] = "other"
            if change == "node": after[0]["spec"]["nodeName"] = "other"
            if change == "missing": events = []
            if change == "count": count = 2
            if change == "disk": after[0]["status"]["message"] = "The node was low on resource: ephemeral-storage."
            with self.subTest(change=change):
                self.assertFalse(memory_evictions(before, after, events, count))

    def test_capture_classifies_proven_eviction_but_not_unknown_exit(self):
        class Client:
            def get(self, kind, **kwargs):
                return {"items": events if kind == "events" else after}
        for proven in (True, False):
            before, after, events = self.evidence()
            if not proven: after[0]["status"]["reason"] = "ContainerStatusUnknown"
            with tempfile.TemporaryDirectory() as tmp:
                trial = Trial.__new__(Trial)
                trial.directory, trial.stop, trial.sampler = Path(tmp), threading.Event(), None
                trial.targets, trial.samples = [], []
                trial.plan, trial.environment = {"workload": {}}, {}
                trial.deployment = {"kind": "image"}
                trial.pods, trial.replicas, trial.namespace = before, 1, "cb-test"
                trial.owned_namespace, trial.client = {}, Client()
                trial.owned_namespace = {"metadata": {"uid": "namespace-uid"}}
                trial.record, trial.usage = {"execution_status": "incomplete"}, {"policy_block_markers": []}
                with patch("compute_bench.execution.preflight"):
                    trial.capture()
                self.assertEqual(trial.record["execution_status"], "resource_failed" if proven else "incomplete")

    def test_read_connection_refusal_retried_but_create_never_retried(self):
        client = Kubernetes.__new__(Kubernetes)
        client.context, client.env = "fixture", {}
        for command, expected in (("get", 2), ("create", 1)):
            with patch("compute_bench.kubernetes.execute", side_effect=[BenchError("connection refused"), "{}"]) as execute, patch("compute_bench.kubernetes.time.sleep"):
                if command == "get": client.call(command, "pods")
                else:
                    with self.assertRaises(BenchError): client.call(command, "-f", "-")
                self.assertEqual(execute.call_count, expected)

    def test_drop_diagnostics_preserve_arrivals_conservation_and_bounds(self):
        driver = {"kind": "http", "concurrency": 1, "queue_size": 1, "timeout_seconds": 1, "request": {"method": "GET", "path": "/"}, "success": {"status_codes": [200]}}
        targets = [{"id": "test", "url": "http://unused.invalid", "pod_uid": "uid"}]
        def slow(*args, **kwargs):
            time.sleep(0.08)
            return 200, b"{}", None
        with patch("compute_bench.drivers.http_request", slow):
            result = http_load(targets, driver, qps=500, scope="total", duration=0.2)
        validate_result(result, targets, qps=500, scope="total", duration=0.2, driver=driver)
        target = result["targets"][0]
        counts, diag = target["counters"], target["drop_diagnostics"]
        self.assertEqual(counts["scheduled"], 100)
        self.assertGreater(counts["dropped"], 80)
        self.assertEqual(sum(diag["reasons"].values()), counts["dropped"])
        self.assertLessEqual(len(diag["events"]), 64)
        self.assertTrue(set(diag["reasons"]) <= {"queue_full", "window_closed_before_start"})

    def test_arrival_guard_preserves_count_and_moves_last_arrival_before_cutoff(self):
        driver = {
            "kind": "http",
            "concurrency": 1,
            "arrival_guard_seconds": 0.1,
            "request": {"method": "GET", "path": "/"},
            "success": {"status_codes": [200]},
        }
        targets = [{"id": "test", "url": "http://unused.invalid", "pod_uid": "uid"}]
        pending = Queue(maxsize=8)
        with (
            patch("compute_bench.drivers.queue.Queue", return_value=pending),
            patch.object(pending, "put_nowait", wraps=pending.put_nowait) as submit,
            patch("compute_bench.drivers.http_request", return_value=(200, b"{}", None)),
        ):
            result = http_load(targets, driver, qps=20, scope="total", duration=0.25)
        arrivals = [call.args[0][0] for call in submit.call_args_list]
        self.assertEqual(len(arrivals), 5)
        self.assertAlmostEqual(arrivals[-1] - arrivals[0], 0.12)
        self.assertEqual(result["window"]["duration_seconds"], 0.25)
        self.assertEqual(result["window"]["arrival_guard_seconds"], 0.1)
        self.assertEqual(result["targets"][0]["counters"].get("dropped", 0), 0)
        validate_result(result, targets, qps=20, scope="total", duration=0.25, driver=driver)


if __name__ == "__main__":
    unittest.main()
