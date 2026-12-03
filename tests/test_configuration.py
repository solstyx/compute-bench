"""Configuration boundaries: environments, plans, TKE rendering and Kubernetes transport."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from compute_bench.common import BenchError, load, quantity, write
from compute_bench.environments import validate as validate_env
from compute_bench.plans import freeze, read_frozen, validate
from compute_bench.tke import cloud_resource_name, policies, terraform_config
from compute_bench.workloads import capacity_failure, hook, render_pod
from compute_bench.workloads import render_manifests

ROOT = Path(__file__).resolve().parents[1]


class ConfigurationTests(unittest.TestCase):
    def test_tke_creation_samples_use_requested_defaults(self):
        spec = load(ROOT / "config/environments/tke.json")
        validate_env(spec)
        self.assertEqual(spec["provisioning"]["network_type"], "VPC-CNI")
        self.assertEqual(spec["provisioning"]["cluster_version"], "1.36.2")
        self.assertEqual(spec["provisioning"]["native_machine_type"], "Native")
        resources = terraform_config(spec)["resource"]
        cluster = resources["tencentcloud_kubernetes_cluster"]["this"]
        self.assertEqual(cluster["network_type"], "VPC-CNI")
        self.assertEqual(cluster["cluster_version"], "1.36.2")
        self.assertEqual(cluster["eni_subnet_ids"], [spec["provisioning"]["subnet_id"]])
        self.assertEqual(cluster["service_cidr"], spec["provisioning"]["service_cidr"])
        self.assertNotIn("cluster_cidr", cluster)
        for pool in resources["tencentcloud_kubernetes_native_node_pool"].values():
            self.assertEqual(pool["native"][0]["machine_type"], "Native")

    def test_tke_renderer_defaults_do_not_depend_on_samples(self):
        spec = load(ROOT / "config/environments/tke.json")
        for key in ("network_type", "cluster_version", "native_machine_type"):
            del spec["provisioning"][key]
        resources = terraform_config(spec)["resource"]
        cluster = resources["tencentcloud_kubernetes_cluster"]["this"]
        self.assertEqual(cluster["network_type"], "VPC-CNI")
        self.assertEqual(cluster["cluster_version"], "1.36.2")
        for pool in resources["tencentcloud_kubernetes_native_node_pool"].values():
            self.assertEqual(pool["native"][0]["machine_type"], "Native")

    def test_tke_explicit_gr_version_and_native_mode_are_preserved(self):
        spec = load(ROOT / "config/environments/tke.json")
        spec["provisioning"].update(
            network_type="GR", pod_cidr="172.24.0.0/16", cluster_version="1.30.0", native_machine_type="NativeCVM"
        )
        resources = terraform_config(spec)["resource"]
        cluster = resources["tencentcloud_kubernetes_cluster"]["this"]
        self.assertEqual(cluster["network_type"], "GR")
        self.assertEqual(cluster["cluster_version"], "1.30.0")
        self.assertEqual(cluster["cluster_cidr"], "172.24.0.0/16")
        self.assertNotIn("eni_subnet_ids", cluster)
        self.assertNotIn("service_cidr", cluster)
        for pool in resources["tencentcloud_kubernetes_native_node_pool"].values():
            self.assertEqual(pool["native"][0]["machine_type"], "NativeCVM")

    def test_tke_vpc_cni_uses_explicit_container_subnets(self):
        spec = load(ROOT / "config/environments/tke.json")
        spec["provisioning"]["eni_subnet_ids"] = ["subnet-pods-a", "subnet-pods-b"]
        cluster = terraform_config(spec)["resource"]["tencentcloud_kubernetes_cluster"]["this"]
        self.assertEqual(cluster["eni_subnet_ids"], ["subnet-pods-a", "subnet-pods-b"])

    def test_tke_vpc_cni_rejects_missing_service_cidr_or_empty_subnets(self):
        for overrides in ({"service_cidr": ""}, {"eni_subnet_ids": []}, {"eni_subnet_ids": "subnet-pods"}):
            with self.subTest(overrides=overrides):
                spec = load(ROOT / "config/environments/tke.json")
                spec["provisioning"].update(overrides)
                with self.assertRaisesRegex(BenchError, "VPC-CNI requires"):
                    terraform_config(spec)

    def test_tke_gr_rejects_missing_pod_cidr(self):
        spec = load(ROOT / "config/environments/tke.json")
        spec["provisioning"]["network_type"] = "GR"
        with self.assertRaisesRegex(BenchError, "GR requires pod_cidr"):
            terraform_config(spec)

    def test_tke_renderer_rejects_unsupported_network_or_native_mode(self):
        for overrides in ({"network_type": "invalid"}, {"native_machine_type": "invalid"}):
            with self.subTest(overrides=overrides):
                spec = load(ROOT / "config/environments/tke.json")
                spec["provisioning"].update(overrides)
                with self.assertRaisesRegex(BenchError, "unsupported"):
                    terraform_config(spec)

    def test_preflight_ignores_only_adapter_declared_virtual_resources(self):
        from compute_bench.execution import preflight
        from compute_bench.kubernetes import Kubernetes

        def environment(**extra):
            return {
                "cluster_uid": "cluster-uid",
                "nodes": [
                    {
                        "name": "node-a",
                        "uid": "node-uid",
                        "capacity": {"cpu": "8", "memory": "16Gi", "gocrane.io/memory": "12Gi"},
                    }
                ],
                **extra,
            }

        actual = {
            "metadata": {"uid": "node-uid"},
            "status": {"capacity": {"cpu": "8", "memory": "16Gi", "gocrane.io/memory": "11Gi"}},
        }
        client = Kubernetes.__new__(Kubernetes)
        declared = environment(usage={"virtual_resources": ["gocrane.io/cpu", "gocrane.io/memory"]})
        legacy_tke = environment(platform="tke")  # sealed before the usage block: adapter defaults apply
        for env in (declared, legacy_tke):
            with patch.object(client, "get", side_effect=[{"metadata": {"uid": "cluster-uid"}}, actual]):
                preflight(env, client)
        with patch.object(client, "get", side_effect=[{"metadata": {"uid": "cluster-uid"}}, actual]):
            with self.assertRaisesRegex(BenchError, "physical capacity changed"):
                preflight(environment(platform="kubernetes"), client)
        actual["status"]["capacity"]["memory"] = "8Gi"
        with patch.object(client, "get", side_effect=[{"metadata": {"uid": "cluster-uid"}}, actual]):
            with self.assertRaisesRegex(BenchError, "physical capacity changed"):
                preflight(declared, client)

    def test_owned_pod_delete_preserves_uid_precondition(self):
        from compute_bench.kubernetes import Kubernetes

        client = Kubernetes.__new__(Kubernetes)
        client.context, client.env = "fixture", {}
        pod = {"kind": "Pod", "metadata": {"name": "worker", "namespace": "cb-test", "uid": "pod-uid"}}
        with patch("compute_bench.kubernetes.execute", return_value="{}") as execute, patch.object(client, "call"):
            client.delete_owned(pod)
            self.assertIn("/api/v1/namespaces/cb-test/pods/worker", execute.call_args.args[0])
            options = json.loads(execute.call_args.kwargs["data"])
            self.assertEqual(options["preconditions"], {"uid": "pod-uid"})

    def test_owned_controller_delete_uses_apps_endpoint(self):
        from compute_bench.kubernetes import Kubernetes

        client = Kubernetes.__new__(Kubernetes)
        client.context, client.env = "fixture", {}
        deployment = {
            "kind": "Deployment",
            "metadata": {"name": "worker", "namespace": "cb-test", "uid": "deployment-uid"},
        }
        with patch("compute_bench.kubernetes.execute", return_value="{}") as execute, patch.object(client, "call"):
            client.delete_owned(deployment)
            self.assertIn("/apis/apps/v1/namespaces/cb-test/deployments/worker", execute.call_args.args[0])

    def test_owned_delete_timeout_retries_only_same_uid(self):
        from compute_bench.kubernetes import Kubernetes

        client = Kubernetes.__new__(Kubernetes)
        client.context, client.env = "fixture", {}
        pod = {"kind": "Pod", "metadata": {"name": "worker", "namespace": "cb-test", "uid": "pod-uid"}}
        with (
            patch(
                "compute_bench.kubernetes.execute", side_effect=[BenchError("Client.Timeout exceeded"), "{}"]
            ) as execute,
            patch.object(client, "get", return_value=pod),
            patch.object(client, "call"),
            patch("compute_bench.kubernetes.time.sleep"),
        ):
            client.delete_owned(pod)
            self.assertEqual(execute.call_count, 2)
            for call in execute.call_args_list:
                self.assertEqual(json.loads(call.kwargs["data"])["preconditions"], {"uid": "pod-uid"})

    def test_owned_delete_timeout_accepts_verified_absence(self):
        from compute_bench.kubernetes import Kubernetes

        client = Kubernetes.__new__(Kubernetes)
        client.context, client.env = "fixture", {}
        pod = {"kind": "Pod", "metadata": {"name": "worker", "namespace": "cb-test", "uid": "pod-uid"}}
        with (
            patch("compute_bench.kubernetes.execute", side_effect=BenchError("Client.Timeout exceeded")) as execute,
            patch.object(client, "get", return_value=None),
        ):
            self.assertIn("absence verified", client.delete_owned(pod))
            self.assertEqual(execute.call_count, 1)

    def test_owned_delete_timeout_rejects_replacement(self):
        from compute_bench.kubernetes import Kubernetes

        client = Kubernetes.__new__(Kubernetes)
        client.context, client.env = "fixture", {}
        pod = {"kind": "Pod", "metadata": {"name": "worker", "namespace": "cb-test", "uid": "pod-uid"}}
        with (
            patch("compute_bench.kubernetes.execute", side_effect=BenchError("Client.Timeout exceeded")) as execute,
            patch.object(client, "get", return_value={"metadata": {"uid": "replacement-uid"}}),
        ):
            with self.assertRaisesRegex(BenchError, "identity changed"):
                client.delete_owned(pod)
            self.assertEqual(execute.call_count, 1)

    def test_owned_delete_does_not_retry_admission_denial(self):
        from compute_bench.kubernetes import Kubernetes

        client = Kubernetes.__new__(Kubernetes)
        client.context, client.env = "fixture", {}
        pod = {"kind": "Pod", "metadata": {"name": "worker", "namespace": "cb-test", "uid": "pod-uid"}}
        with patch("compute_bench.kubernetes.execute", side_effect=BenchError("admission webhook denied")) as execute:
            with self.assertRaisesRegex(BenchError, "admission"):
                client.delete_owned(pod)
            self.assertEqual(execute.call_count, 1)

    def test_read_only_timeout_retries_but_create_does_not(self):
        from compute_bench.kubernetes import Kubernetes

        client = Kubernetes.__new__(Kubernetes)
        client.context, client.env = "fixture", {}
        with (
            patch(
                "compute_bench.kubernetes.execute", side_effect=[BenchError("Client.Timeout exceeded"), '{"items": []}']
            ),
            patch("compute_bench.kubernetes.time.sleep"),
        ):
            self.assertEqual(client.get("pods"), {"items": []})
        with patch("compute_bench.kubernetes.execute", side_effect=BenchError("Client.Timeout exceeded")) as execute:
            with self.assertRaises(BenchError):
                client.create({"kind": "Pod"})
            self.assertEqual(execute.call_count, 1)

    def test_namespace_service_account_waits_for_controller(self):
        from compute_bench.kubernetes import Kubernetes

        client = Kubernetes.__new__(Kubernetes)
        account = {"kind": "ServiceAccount", "metadata": {"name": "default"}}
        with (
            patch.object(client, "get", side_effect=[None, account]) as get,
            patch("compute_bench.kubernetes.time.sleep") as sleep,
        ):
            self.assertEqual(client.wait_default_service_account("cb-test"), account)
            self.assertEqual(get.call_count, 2)
            sleep.assert_called_once_with(0.5)

    def test_namespace_service_account_timeout_is_explicit(self):
        from compute_bench.kubernetes import Kubernetes

        client = Kubernetes.__new__(Kubernetes)
        with patch.object(client, "get", return_value=None):
            with self.assertRaisesRegex(BenchError, "service account readiness timeout"):
                client.wait_default_service_account("cb-test", timeout=0)

    def test_cloud_resource_names_keep_retain_and_are_bounded(self):
        names = [
            cloud_resource_name("tke-comparison", group)
            for group in ("ordinary", "native-compressed", "native-amplified", "native-both")
        ]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(all(name.startswith("retain-") and len(name) <= 25 for name in names))
        self.assertEqual(cloud_resource_name("retain-cb"), "retain-cb")
        self.assertEqual(cloud_resource_name("tke-comparison", "native-compressed"), names[1])

    def test_tke_cloud_and_instance_names_have_retain(self):
        rendered = terraform_config(load(ROOT / "config/environments/tke.json"))["resource"]
        cluster = rendered["tencentcloud_kubernetes_cluster"]["this"]
        self.assertTrue(cluster["cluster_name"].startswith("retain-"))
        self.assertTrue(cluster["worker_config"][0]["instance_name"].startswith("retain-"))
        for pool in rendered["tencentcloud_kubernetes_node_pool"].values():
            self.assertTrue(pool["name"].startswith("retain-"))
            self.assertLessEqual(len(pool["name"]), 25)
            self.assertTrue(pool["auto_scaling_config"][0]["instance_name"].startswith("retain-"))
            self.assertEqual(pool["auto_scaling_config"][0]["instance_name_style"], "UNIQUE")
        for pool in rendered["tencentcloud_kubernetes_native_node_pool"].values():
            self.assertTrue(pool["name"].startswith("retain-"))
            self.assertLessEqual(len(pool["name"]), 25)
            # Default TKE clusters use IP node names and reject hostname patterns.
            self.assertNotIn("host_name_pattern", pool["native"][0])
            # Do not pass an unsupported instance_name to native-pool creation.
            self.assertNotIn("instance_name", pool["native"][0])

    def test_provider_provisioning_does_not_require_cluster_connection(self):
        from compute_bench.__main__ import main
        from compute_bench.environments import PROVIDERS

        calls = []

        class OtherCloud:
            def __init__(self, *args):
                raise AssertionError("provisioning must not connect to Kubernetes")

            @staticmethod
            def provision(spec, workspace, action):
                calls.append((spec["platform"], workspace.name, action))
                return {"provider": "other-cloud"}

        with tempfile.TemporaryDirectory() as tmp, patch.dict(PROVIDERS, {"other-cloud": OtherCloud}):
            source = Path(tmp) / "environment.json"
            spec = load(ROOT / "config/environments/existing.json")
            spec.update(
                platform="other-cloud", source="managed", node_groups=[{"id": "pool", "kind": "custom", "count": 1}]
            )
            write(source, spec)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    main(["env", "render", "--spec", str(source), "--workspace", str(Path(tmp) / "infra")]), 0
                )
        self.assertEqual(calls, [("other-cloud", "infra", "render")])

    def test_setup_hook_expands_namespace_and_context_with_connection(self):
        result = hook(
            {
                "kind": "command",
                "version": "v1",
                "argv": [
                    "python3",
                    "-c",
                    "import json,os,sys; print(json.dumps([*sys.argv[1:],os.environ['KUBECONFIG']]))",
                    "{namespace}",
                    "{context}",
                    "{output_dir}",
                ],
            },
            "",
            directory="/tmp/result",
            namespace="trial-one",
            context="selected-cluster",
            context_env={**os.environ, "KUBECONFIG": "/fixture/config"},
        )
        self.assertEqual(
            json.loads(result["output"]), ["trial-one", "selected-cluster", "/tmp/result", "/fixture/config"]
        )

    def test_relative_manifest_is_inlined_during_validation_and_freeze(self):
        from compute_bench.plans import read_plan

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "plan.json"
            plan = load(ROOT / "config/plans/java.json")
            plan["workload"]["deployment"].update(
                kind="pod_template", manifest="pod.json", image="example/app@sha256:" + "a" * 64
            )
            write(source, plan)
            write(
                Path(tmp) / "pod.json",
                {"apiVersion": "v1", "kind": "Pod", "spec": {"containers": [{"name": "app", "image": "replaced"}]}},
            )
            validate(read_plan(source))
            freeze(source, Path(tmp) / "frozen.json")
            self.assertNotIn("manifest", read_frozen(Path(tmp) / "frozen.json")["plan"]["workload"]["deployment"])

    def test_architecture_images_are_frozen_and_selected_explicitly(self):
        plan = load(ROOT / "config/plans/go.json")
        images = {"amd64": "example/amd@sha256:" + "a" * 64, "arm64": "example/arm@sha256:" + "b" * 64}
        plan["workload"]["deployment"]["image"] = images
        validate(plan, frozen=True)
        pod = render_pod(plan["workload"], "app", "test", ["arm-node"], {}, "arm64")
        self.assertEqual(pod["spec"]["containers"][0]["image"], images["arm64"])
        with self.assertRaises(BenchError):
            render_pod(plan["workload"], "app", "test", ["other"], {}, "unknown")

    def test_environment_and_plan_do_not_accept_each_others_fields(self):
        plan = load(ROOT / "config/plans/java.json")
        with self.assertRaises(BenchError):
            validate({**plan, "connection_ref": "wrong-layer"})
        environment = load(ROOT / "config/environments/existing.json")
        with self.assertRaises(BenchError):
            validate_env({**environment, "target_qps": 100})

    def test_manifest_workload_keeps_controller_and_auxiliary_resources(self):
        workload = load(ROOT / "config/plans/java.json")["workload"]
        workload["deployment"].update(
            kind="manifests",
            manifests=[
                {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "app-data"}, "data": {"key": "value"}},
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": {"name": "api"},
                    "spec": {
                        "selector": {"matchLabels": {"app": "api"}},
                        "template": {
                            "metadata": {"labels": {"app": "api"}},
                            "spec": {"containers": [{"name": "app", "image": "example"}]},
                        },
                    },
                },
            ],
        )
        objects = render_manifests(workload, "isolated", ["node-a"], {"trial": "one"}, 3)
        self.assertEqual(objects[1]["spec"]["replicas"], 3)
        self.assertEqual(objects[0]["metadata"]["namespace"], "isolated")
        self.assertEqual(objects[1]["spec"]["template"]["metadata"]["labels"]["app"], "api")
        self.assertEqual(objects[1]["spec"]["template"]["spec"]["restartPolicy"], "Always")

    def test_quantities_preserve_decimal_binary_and_cpu_semantics(self):
        self.assertEqual(quantity("1Gi"), 1073741824)
        self.assertEqual(quantity("1G"), 1000000000)
        self.assertEqual(quantity("250m"), 0.25)
        with self.assertRaises(BenchError):
            quantity("broken")

    def test_all_samples_validate_and_freeze_refuses_mutable_image(self):
        for path in (ROOT / "config/plans").glob("*.json"):
            plan = load(path)
            validate(plan)
            try:
                validate(plan, frozen=True)
            except BenchError:
                immutable = False
            else:
                immutable = True
            with tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "frozen.json"
                if immutable:
                    freeze(path, output)
                    read_frozen(output)
                else:
                    with self.assertRaises(BenchError):
                        freeze(path, output)

    def test_frozen_plan_cannot_be_silently_edited(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / "plan.json", Path(tmp) / "frozen.json"
            plan = load(ROOT / "config/plans/java.json")
            plan["workload"]["deployment"]["image"] = "example/app@sha256:" + "a" * 64
            write(source, plan)
            freeze(source, output)
            self.assertEqual(read_frozen(output)["plan"]["id"], plan["id"])
            changed = load(output)
            changed["plan"]["acceptance"]["p99_max_ms"] = 999
            write(output, changed)
            with self.assertRaises(BenchError):
                read_frozen(output)

    def test_density_cannot_use_service_only_or_total_qps(self):
        plan = load(ROOT / "config/plans/java.json")
        plan["scenarios"][1]["qps_scope"] = "total"
        with self.assertRaises(BenchError):
            validate(plan)

    def test_node_restriction_intersects_existing_affinity(self):
        workload = load(ROOT / "config/plans/java.json")["workload"]
        workload["deployment"]["template"] = {
            "apiVersion": "v1",
            "kind": "Pod",
            "spec": {
                "containers": [{"name": "app", "image": "example"}],
                "affinity": {
                    "nodeAffinity": {
                        "requiredDuringSchedulingIgnoredDuringExecution": {
                            "nodeSelectorTerms": [
                                {"matchExpressions": [{"key": "disk", "operator": "In", "values": ["ssd"]}]}
                            ]
                        }
                    }
                },
            },
        }
        pod = render_pod(workload, "x", "test", ["node-a"], {"trial": "one"})
        term = pod["spec"]["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][
            "nodeSelectorTerms"
        ][0]
        self.assertIn("matchExpressions", term)
        self.assertEqual(term["matchFields"][0]["values"], ["node-a"])
        self.assertNotIn("nodeName", pod["spec"])
        both = render_pod(workload, "x", "test", ["node-a", "node-b"], {"trial": "two"})
        terms = both["spec"]["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][
            "nodeSelectorTerms"
        ]
        self.assertEqual(len(terms), 2)
        self.assertTrue(all(len(t["matchFields"][-1]["values"]) == 1 for t in terms))

    def test_tke_five_combinations_render_real_resource_and_policy_types(self):
        spec = load(ROOT / "config/environments/tke.json")
        validate_env(spec)
        rendered = terraform_config(spec)
        self.assertEqual(len(rendered["resource"]["tencentcloud_kubernetes_native_node_pool"]), 4)
        self.assertEqual(len(rendered["resource"]["tencentcloud_kubernetes_node_pool"]), 1)
        generated = policies(spec)
        self.assertEqual(len(generated), 12)
        for obj in generated:
            self.assertIn("compute-bench", json.dumps(obj))
        both = next(
            p
            for p in generated
            if p["kind"] == "ClusterNodeResourcePolicy" and p["metadata"]["name"].endswith("native-both")
        )
        self.assertEqual(
            both["spec"]["template"]["spec"]["staticResourceExpansion"]["ratios"], {"cpu": "1", "memory": "2"}
        )
        with self.assertRaises(BenchError):
            validate_env({**spec, "node_groups": [{"id": "bad", "kind": "ordinary", "compression": True}]})

    def test_tke_mixed_group_configures_policies_only_for_native_nodes(self):
        spec = {
            "id": "mixed",
            "node_groups": [
                {"id": "plain", "kind": "ordinary", "compression": False},
                {"id": "compress", "kind": "native", "compression": True},
            ],
        }
        objects = policies(spec)
        self.assertEqual({p["kind"] for p in objects}, {"NodeQOS", "PodQOS", "ClusterNodeResourcePolicy"})
        self.assertEqual(len(objects), 3)
        self.assertTrue(all(p["metadata"]["name"] == "cb-mixed-compress" for p in objects))

    def test_tke_mixed_group_requires_ready_agent_on_the_compressed_node(self):
        from compute_bench.tke import TKEEnvironment

        class Client:
            context = "mixed-cluster"
            compression = True
            agent_pod = {
                "metadata": {
                    "name": "qosagent-native",
                    "uid": "agent-pod",
                    "ownerReferences": [{"uid": "agent-ds", "controller": True}],
                },
                "spec": {"nodeName": "native"},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            }

            def get(self, resource, name=None, namespace=None):
                if resource == "namespace":
                    return {"metadata": {"uid": "cluster-1"}}
                if resource == "node":
                    labels = {"node.tke.cloud.tencent.com/machineset": "ms-1"} if name == "native" else {}
                    annotations = (
                        {"gocrane.io/memory-compression": "enable"} if name == "native" and self.compression else {}
                    )
                    return {
                        "metadata": {"name": name, "uid": name, "labels": labels, "annotations": annotations},
                        "status": {},
                    }
                if resource.startswith("nodeqoss"):
                    return {
                        "items": [
                            {
                                "spec": {
                                    "selector": {"matchLabels": {"node.tke.cloud.tencent.com/machineset": "ms-1"}},
                                    "memoryCompression": {"enable": self.compression},
                                }
                            }
                        ]
                    }
                if resource.startswith("podqoss"):
                    return {"items": []}
                if resource == "daemonsets,deployments":
                    return {
                        "items": [
                            {
                                "kind": "DaemonSet",
                                "metadata": {"name": "qosagent", "uid": "agent-ds"},
                                "spec": {
                                    "template": {
                                        "spec": {"containers": [{"args": ["--memory-compression-enable=true"]}]}
                                    }
                                },
                            }
                        ]
                    }
                if resource == "pods":
                    return {"items": [self.agent_pod]}
                raise AssertionError(resource)

        spec = load(ROOT / "config/environments/existing.json")
        spec.update(
            platform="tke",
            node_groups=[
                {"id": "plain", "kind": "ordinary", "nodes": ["ordinary"]},
                {"id": "compress", "kind": "native", "nodes": ["native"], "compression": True},
            ],
        )
        client = Client()
        env = TKEEnvironment(spec, client)
        ordinary, native = env.inspect()["nodes"]
        self.assertNotIn("qos_agent", ordinary["feature_checks"])
        self.assertTrue(all(ordinary["feature_checks"].values()))
        self.assertTrue(all(native["feature_checks"].values()))
        client.agent_pod["status"]["conditions"][0]["status"] = "False"
        self.assertFalse(env.inspect()["nodes"][1]["feature_checks"]["qos_agent"])
        # A native no-compression control still needs the same healthy Agent.
        client.compression = False
        spec["node_groups"][1]["compression"] = False
        client.agent_pod["status"]["conditions"][0]["status"] = "True"
        self.assertTrue(all(env.inspect()["nodes"][1]["feature_checks"].values()))
        client.agent_pod["status"]["conditions"][0]["status"] = "False"
        self.assertFalse(env.inspect()["nodes"][1]["feature_checks"]["qos_agent"])

    def test_tke_ordinary_only_does_not_require_native_crds(self):
        from compute_bench.tke import TKEEnvironment

        class Client:
            context = "ordinary-cluster"

            def get(self, kind, name):
                if kind == "namespace":
                    return {"metadata": {"uid": "cluster-one"}}
                if kind == "node":
                    return {
                        "metadata": {"name": name, "uid": "node-one"},
                        "status": {"capacity": {"cpu": "2", "memory": "8Gi"}},
                    }
                raise AssertionError("ordinary cluster must not query native CRDs")

        spec = load(ROOT / "config/environments/existing.json")
        spec.update(platform="tke", node_groups=[{"id": "ordinary", "kind": "ordinary", "nodes": ["worker"]}])
        self.assertEqual(len(TKEEnvironment(spec, Client()).configure()["nodes"]), 1)

    def test_resource_events_are_required_to_establish_capacity_failure(self):
        pod = {"metadata": {"uid": "pod-a"}, "spec": {}, "status": {"phase": "Pending"}}
        self.assertFalse(
            capacity_failure(
                [pod],
                [{"reason": "FailedScheduling", "message": "network unavailable", "involvedObject": {"uid": "pod-a"}}],
                1,
            )
        )
        self.assertTrue(
            capacity_failure(
                [pod],
                [{"reason": "FailedScheduling", "message": "Insufficient memory", "involvedObject": {"uid": "pod-a"}}],
                1,
            )
        )


if __name__ == "__main__":
    unittest.main()
