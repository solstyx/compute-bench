"""Single-factor feature effects come from general metrics plus adapter-declared rules only."""

import unittest

from compute_bench.comparisons import feature_effect, pairwise
from compute_bench.tke import TKEEnvironment

TOLERANCES = {"qps_comparison_tolerance": 0.02, "memory_comparison_tolerance": 0.02}
RULE = TKEEnvironment.USAGE["effect_factors"]["compression"]


def trial_result(
    *,
    group,
    compression,
    kind="native",
    memory_ratio=1,
    cpu_ratio=1,
    instance_type="fixture-sku-a",
    pod_memory_p95=4e9,
    qps=800.0,
    status="passed",
    replicas=4,
    target_qps=200,
):
    return {
        "id": group,
        "environment": "e",
        "group": group,
        "status": status,
        "round": 1,
        "observed_program_sha256": "same-observed-pods",
        "profile": {"name": "formal", "rounds": 3, "duration_seconds": 1800},
        "comparison_environment": {"cluster_uid": "c", "platform": "tke", "network_path": "direct-pod-ip"},
        "node_shapes": [
            {
                "cpu": "8",
                "physical_memory_bytes": 16 * 1024**3,
                "architecture": "amd64",
                "cpu_model": "test-cpu",
                "cpu_logical_count": 8,
                "os_image": "test-os",
                "kernel": "test-kernel",
                "container_runtime": "test-cri",
                "kubelet": "test-kubelet",
            }
        ],
        "case": {"id": "equal-qps", "kind": "fixed_qps", "replicas": replicas, "target_qps": target_qps},
        "success_qps": qps,
        "physical_memory_p95": None,
        "pod_memory_p95": pod_memory_p95,
        "node_type": {
            "kind": kind,
            "instance_type": instance_type,
            "compression": compression,
            "memory_ratio": memory_ratio,
            "cpu_ratio": cpu_ratio,
        },
    }


def effect(a, b):
    return feature_effect(a, b, TOLERANCES, "compression", RULE, same_program=True)


class FeatureEffectTests(unittest.TestCase):
    def test_aligned_native_pair_yields_effect_from_pod_cgroup_memory(self):
        plain = trial_result(group="sku-a-plain", compression=False, pod_memory_p95=4.6e9)
        compressed = trial_result(group="sku-a-compressed", compression=True, pod_memory_p95=4.0e9)
        value = effect(plain, compressed)
        self.assertEqual(
            (value["without"], value["with"], value["metric"]), ("sku-a-plain", "sku-a-compressed", "pod_memory_p95")
        )
        self.assertTrue(value["with_is_lower"])
        self.assertEqual(value["controls"]["instance_type"], "fixture-sku-a")
        self.assertEqual(effect(compressed, plain)["reduction_ratio"], value["reduction_ratio"])

    def test_confounded_pairs_are_excluded(self):
        plain = trial_result(group="sku-a-plain", compression=False)
        for other in (
            trial_result(group="sku-a-both", compression=True, memory_ratio=2),
            trial_result(group="sku-a-both", compression=True, cpu_ratio=3),
            trial_result(group="sku-b-compressed", compression=True, instance_type="fixture-sku-b"),
            trial_result(group="sku-a-compressed", compression=True, qps=700),
            trial_result(group="sku-a-compressed", compression=True, pod_memory_p95=None),
            trial_result(group="sku-a-plain-b", compression=False),
        ):
            with self.subTest(other=other["group"], node_type=other["node_type"]):
                self.assertIsNone(effect(plain, other))

    def test_rule_preconditions_exclude_ordinary_and_amplified_pairs(self):
        ordinary_plain = trial_result(group="o-plain", compression=False, kind="ordinary")
        ordinary_compressed = trial_result(group="o-compressed", compression=True, kind="ordinary")
        self.assertIsNone(effect(ordinary_plain, ordinary_compressed))
        amplified_plain = trial_result(group="a-plain", compression=False, memory_ratio=2)
        amplified_compressed = trial_result(group="a-compressed", compression=True, memory_ratio=2)
        self.assertIsNone(effect(amplified_plain, amplified_compressed))

    def test_non_passing_or_different_round_is_excluded(self):
        plain = trial_result(group="sku-a-plain", compression=False, status="inconclusive")
        compressed = trial_result(group="sku-a-compressed", compression=True)
        self.assertIsNone(effect(plain, compressed))
        plain["status"] = "passed"
        compressed["round"] = 2
        self.assertIsNone(effect(plain, compressed))

    def test_higher_with_feature_memory_reported_honestly(self):
        plain = trial_result(group="sku-a-plain", compression=False, pod_memory_p95=4.0e9)
        compressed = trial_result(group="sku-a-compressed", compression=True, pod_memory_p95=4.4e9)
        self.assertFalse(effect(plain, compressed)["with_is_lower"])

    def test_missing_or_different_controls_downgrade_an_equal_qps_pair(self):
        plain = trial_result(group="plain", compression=False)
        frozen = {"plan": {"acceptance": TOLERANCES, "workload": {"deployment": {"kind": "image"}}}}
        for field, value in (
            ("cpu_model", "other"),
            ("physical_memory_bytes", None),
            ("kernel", "other"),
            ("network_path", None),
        ):
            with self.subTest(field=field):
                compressed = trial_result(group="compressed", compression=True)
                if field == "network_path":
                    compressed["comparison_environment"][field] = value
                else:
                    compressed["node_shapes"][0][field] = value
                rules = {("e", group): {"compression": RULE} for group in ("plain", "compressed")}
                (comparison,) = pairwise([plain, compressed], frozen, rules)
                self.assertTrue(comparison["comparable"])
                self.assertEqual(comparison["comparison_level"], "descriptive")
                self.assertTrue(comparison["control_evidence"]["reasons"])

    def test_ordinary_to_native_is_only_a_descriptive_pair(self):
        plain = trial_result(group="plain", compression=False, kind="ordinary")
        compressed = trial_result(group="compressed", compression=True)
        frozen = {"plan": {"acceptance": TOLERANCES, "workload": {"deployment": {"kind": "image"}}}}
        rules = {("e", group): {"compression": RULE} for group in ("plain", "compressed")}
        (comparison,) = pairwise([plain, compressed], frozen, rules)
        self.assertTrue(comparison["comparable"])
        self.assertEqual(comparison["comparison_level"], "descriptive")
        self.assertFalse(comparison["control_evidence"]["same_node_kind"])

    def test_cross_cluster_and_unverified_program_cannot_isolate_compression(self):
        plain = trial_result(group="plain", compression=False)
        compressed = trial_result(group="compressed", compression=True)
        compressed["comparison_environment"]["cluster_uid"] = "different"
        self.assertIsNone(effect(plain, compressed))
        compressed["comparison_environment"]["cluster_uid"] = "c"
        self.assertIsNone(feature_effect(plain, compressed, TOLERANCES, "compression", RULE))

    def test_pairwise_emits_effects_only_for_declared_factors(self):
        plain = trial_result(group="sku-a-plain", compression=False, pod_memory_p95=4.6e9)
        compressed = trial_result(group="sku-a-compressed", compression=True, pod_memory_p95=4.0e9)
        frozen = {"plan": {"acceptance": TOLERANCES, "workload": {"deployment": {"kind": "image"}}}}
        rules = {(t["environment"], t["group"]): {"compression": RULE} for t in (plain, compressed)}
        comparisons = pairwise([plain, compressed], frozen, rules)
        self.assertEqual([c["comparison_level"] for c in comparisons], ["same_specification", "single_factor"])
        kinds = [c["kind"] for c in comparisons]
        self.assertEqual(len(pairwise([plain, compressed], frozen, {("e", plain["group"]): {"compression": RULE}})), 1)
        self.assertEqual(kinds, ["equal_qps", "feature_effect"])
        self.assertEqual([c["kind"] for c in pairwise([plain, compressed], frozen, {})], ["equal_qps"])


if __name__ == "__main__":
    unittest.main()
