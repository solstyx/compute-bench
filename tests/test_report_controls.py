"""Local regressions for evidence qualification and direct IP URL construction."""

from copy import deepcopy
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from compute_bench.common import digest, seal, write
from compute_bench.comparisons import frontiers
from compute_bench.metrics import node_agent_sample
from compute_bench.results import evaluate
from compute_bench.workloads import target


FORMAL = {"name": "formal", "rounds": 3, "duration_seconds": 1800}
SMOKE = {"name": "smoke", "rounds": 1, "duration_seconds": 60}
PROFILES = {p["name"]: {k: v for k, v in p.items() if k != "name"} for p in (FORMAL, SMOKE)}


def density(round_id, *, profile=FORMAL, replicas=4, node_count=1):
    return {
        "id": f"trial-{round_id}",
        "environment": "e",
        "group": "worker",
        "case": {"id": "density", "kind": "density", "replicas": replicas, "node_count": node_count},
        "profile": deepcopy(profile),
        "round": round_id,
        "status": "passed",
        "reasons": [],
    }


class ReportControlTests(unittest.TestCase):
    def test_offline_verdict_rejects_duplicate_rounds_in_an_intact_bundle(self):
        plan = {"acceptance": {}, "profiles": PROFILES, "workload": {"deployment": {"kind": "image"}}}
        for rounds, expected in (((1, 1, 1), "inconclusive"), ((3, 1, 2), "passed")):
            with self.subTest(rounds=rounds), tempfile.TemporaryDirectory() as tmp:
                bundle = Path(tmp)
                items = [{"path": f"trials/t{i}", "round": number} for i, number in enumerate(rounds)]
                write(bundle / "frozen-plan.json", {"plan": plan, "sha256": digest(plan)})
                write(bundle / "execution.json", {"trials": items})
                for entry in items:
                    write(bundle / entry["path"] / "plan.json", plan)
                seal(bundle)
                with patch("compute_bench.results.assess", side_effect=[density(number) for number in rounds]):
                    verdict = evaluate(bundle)
                self.assertEqual(verdict["status"], expected)
                self.assertEqual(
                    verdict["density_frontiers"][0]["max_verified_replicas"], 4 if expected == "passed" else None
                )
                self.assertEqual(bool(verdict["evidence_issues"]), expected != "passed")

    def test_missing_out_of_range_and_non_integer_rounds_cannot_verify(self):
        for rounds in ((1, 2), (1, 2, 4), (True, 2, 3), (1, 2.0, 3)):
            with self.subTest(rounds=rounds):
                steps, verified = frontiers([density(n) for n in rounds], PROFILES)
                self.assertFalse(steps[0]["round_coverage_complete"])
                self.assertIsNone(verified[0]["max_verified_replicas"])

    def test_profiles_and_case_settings_are_not_pooled(self):
        rows = [density(1), density(2, node_count=2), density(3), density(1, profile=SMOKE, replicas=8)]
        _, verified = frontiers(rows, PROFILES)
        self.assertEqual(
            [(r["qualification"], r["max_verified_replicas"]) for r in verified if r["profile"] == "smoke"],
            [("smoke_only", 8)],
        )
        self.assertTrue(all(r["max_verified_replicas"] is None for r in verified if r["profile"] == "formal"))
        other = {**FORMAL, "duration_seconds": 3600}
        _, verified = frontiers([density(i, profile=other) for i in range(1, 4)], PROFILES)
        self.assertEqual(verified[0]["qualification"], "unverified")

    def test_pod_target_ipv4_and_ipv6(self):
        for ip, expected in (("192.0.2.3", "http://192.0.2.3:8080"), ("2001:db8::3", "http://[2001:db8::3]:8080")):
            with self.subTest(ip=ip):
                pod = {
                    "metadata": {"name": "pod", "uid": "uid"},
                    "spec": {"nodeName": "worker"},
                    "status": {"podIP": ip},
                }
                endpoint = target(pod, 8080)
                self.assertEqual(endpoint["url"], expected)
                self.assertEqual((urlsplit(endpoint["url"]).hostname, urlsplit(endpoint["url"]).port), (ip, 8080))

    def test_default_node_collector_brackets_ipv6_and_preserves_template_contract(self):
        node = {"name": "worker", "internal_ip": "2001:db8::2"}
        with patch("compute_bench.metrics.fetch_json") as fetch:
            node_agent_sample({}, node, [{"pod_uid": "pod"}])
            fetch.assert_called_once_with("http://[2001:db8::2]:9990/metrics?pod_uid=pod", 5)
            fetch.reset_mock()
            node_agent_sample({"url_template": "http://[{internal_ip}]:9990/metrics"}, node, [])
            fetch.assert_called_once_with("http://[2001:db8::2]:9990/metrics?", 5)
