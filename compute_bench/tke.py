"""TKE provisioning and explicitly scoped native-node policy configuration."""

from pathlib import Path
import json
import os
import time

from .common import digest, execute, load, require, write
from .environments import KubernetesEnvironment, declares_features


def policies(spec):
    objects = []
    for group in spec["node_groups"]:
        if group.get("kind") != "native":
            continue
        name = "cb-" + spec["id"] + "-" + group["id"]
        selector = {"compute-bench/environment": spec["id"], "compute-bench/group": group["id"]}
        compression = group.get("compression", False)
        objects.extend(
            [
                {
                    "apiVersion": "ensurance.crane.io/v1alpha1",
                    "kind": "NodeQOS",
                    "metadata": {"name": name},
                    "spec": {"selector": {"matchLabels": selector}, "memoryCompression": {"enable": compression}},
                },
                {
                    "apiVersion": "ensurance.crane.io/v1alpha1",
                    "kind": "PodQOS",
                    "metadata": {"name": name},
                    "spec": {
                        "labelSelector": {"matchLabels": selector},
                        "resourceQOS": {
                            "memoryQOS": {
                                "memoryCompression": {
                                    "enable": compression,
                                    "compressionLevel": group.get("compression_level", 1),
                                },
                                **(
                                    {
                                        "memAsyncReclaim": {
                                            "asyncRatio": group["reclaim_ratio"],
                                            "asyncDistanceFactor": 200,
                                        }
                                    }
                                    if group.get("reclaim_ratio")
                                    else {}
                                ),
                            }
                        },
                    },
                },
                {
                    "apiVersion": "scheduling.crane.io/v1alpha1",
                    "kind": "ClusterNodeResourcePolicy",
                    "metadata": {"name": name},
                    "spec": {
                        "applyMode": "annotation",
                        "nodeSelector": {"matchLabels": selector},
                        "template": {
                            "spec": {
                                "resourceExpansionStrategyType": "static",
                                "staticResourceExpansion": {
                                    "ratios": {
                                        "cpu": str(group.get("cpu_ratio", 1)),
                                        "memory": str(group.get("memory_ratio", 1)),
                                    }
                                },
                                "targetLoadThreshold": {
                                    "percents": group.get("target_load", {"cpu": 75, "memory": 80})
                                },
                                "evictLoadThreshold": {"percents": group.get("evict_load", {"cpu": 85, "memory": 90})},
                            }
                        },
                    },
                },
            ]
        )
    for obj in objects:
        obj["metadata"]["labels"] = {
            "app.kubernetes.io/managed-by": "compute-bench",
            "compute-bench/environment": spec["id"],
        }
    return objects


def observed_native_node(node):
    return bool(node["labels"].get("node.tke.cloud.tencent.com/machineset"))


def selector_matches(selector, labels):
    if any(labels.get(k) != v for k, v in selector.get("matchLabels", {}).items()):
        return False
    for expression in selector.get("matchExpressions", []):
        key, operator = expression["key"], expression["operator"]
        values = expression.get("values", [])
        if operator == "In" and labels.get(key) not in values:
            return False
        if operator == "NotIn" and key in labels and labels[key] in values:
            return False
        if operator == "Exists" and key not in labels:
            return False
        if operator == "DoesNotExist" and key in labels:
            return False
        require(operator in ("In", "NotIn", "Exists", "DoesNotExist"), "unsupported policy selector")
    return True


class TKEEnvironment(KubernetesEnvironment):
    USAGE = {
        **KubernetesEnvironment.USAGE,
        # Crane publishes time-varying virtual capacity; it is not physical CPU/RAM.
        "virtual_resources": ["gocrane.io/cpu", "gocrane.io/memory"],
        "pod_feature_checks": {
            "compression": {
                "annotation": "gocrane.io/memory-compression",
                "true_values": ["enable", "enabled", "true"],
            }
        },
        # Ordinary nodes (OS/kernel confound) and amplified groups (virtual-capacity
        # confound) cannot isolate compression; only plain native pairs qualify.
        "effect_factors": {
            "compression": {
                "require": {"kind": "native", "memory_ratio": 1, "cpu_ratio": 1},
                "metric": "pod_memory_p95",
                "scope": "paired general metrics; not whole-business memory saving",
            }
        },
        "policy_block_markers": ["Exceed overload threshold"],
    }

    @classmethod
    def validate_spec(cls, spec):
        for group in spec["node_groups"]:
            kind = group.get("kind", "ordinary")
            require(kind in ("ordinary", "native"), "invalid TKE node type")
            require(
                group.get("memory_ratio", 1) <= 2 and group.get("cpu_ratio", 1) <= 3,
                "TKE expansion ratio outside supported range",
            )
            require(
                kind == "native" or not declares_features(group),
                "this node/adapter cannot verify native compression or expansion features",
            )

    @staticmethod
    def provision(spec, workspace, action="plan"):
        return provision(spec, workspace, action)

    def inspect(self):
        result = super().inspect()
        if not any(g.get("kind") == "native" for g in self.spec["node_groups"]):
            return result
        # Discovery records observations; the runner refuses mismatched features.
        node_policies = self.client.get("nodeqoss.ensurance.crane.io")["items"]
        pod_policies = self.client.get("podqoss.ensurance.crane.io")["items"]
        components = self.client.get("daemonsets,deployments", namespace="kube-system")["items"]
        agent = [d for d in components if "qosagent" in d["metadata"]["name"].replace("-", "").lower()]
        scheduler = [d for d in components if "cranescheduler" in d["metadata"]["name"].replace("-", "").lower()]
        result["components"] = [
            {
                "name": d["metadata"]["name"],
                "containers": d["spec"]["template"]["spec"]["containers"],
                "status": d.get("status", {}),
            }
            for d in agent + scheduler
        ]
        system_pods = self.client.get("pods", namespace="kube-system")["items"]
        result["diagnostic_pods"] = [
            {
                "id": p["metadata"]["name"],
                "pod_uid": p["metadata"]["uid"],
                "namespace": "kube-system",
                "node": p.get("spec", {}).get("nodeName"),
                "role": "qos_agent",
            }
            for p in system_pods
            if "qosagent" in p["metadata"]["name"].replace("-", "").lower()
        ]
        enabled_agent_uids = {
            d["metadata"]["uid"]
            for d in agent
            if d["kind"] == "DaemonSet"
            and any(
                "--memory-compression-enable=true" in c.get("args", []) + c.get("command", [])
                for c in d["spec"]["template"]["spec"]["containers"]
            )
        }
        ready_agent_nodes = {
            p.get("spec", {}).get("nodeName")
            for p in system_pods
            if not p["metadata"].get("deletionTimestamp")
            and any(
                ref.get("controller") is True and ref.get("uid") in enabled_agent_uids
                for ref in p["metadata"].get("ownerReferences", [])
            )
            and any(
                c.get("type") == "Ready" and c.get("status") == "True"
                for c in p.get("status", {}).get("conditions", [])
            )
        }
        result["platform_policies"] = {"node": node_policies, "pod": pod_policies}
        groups = {g["id"]: g for g in self.spec["node_groups"]}
        for node in result["nodes"]:
            wants_native = groups[node["group"]].get("kind") == "native"
            expected = node["expected_features"]
            enabled = [
                p
                for p in node_policies
                if p.get("spec", {}).get("memoryCompression", {}).get("enable")
                and selector_matches(p["spec"].get("selector", {}), node["labels"])
            ]
            annotations = node["annotations"]
            node["feature_checks"] = {
                "native": observed_native_node(node) == wants_native,
                "compression": bool(enabled) == expected["compression"],
                "kernel_compression": (
                    annotations.get("gocrane.io/memory-compression", "").lower() in ("enable", "enabled", "true")
                )
                == expected["compression"],
                **(
                    {
                        "qos_agent": node["name"] in ready_agent_nodes,
                        "scheduler": expected["memory_ratio"] == 1 and expected["cpu_ratio"] == 1 or bool(scheduler),
                    }
                    if wants_native
                    else {}
                ),
                "memory_ratio": float(annotations.get("expansion.scheduling.crane.io/memory", 1))
                == expected["memory_ratio"],
                "cpu_ratio": float(annotations.get("expansion.scheduling.crane.io/cpu", 1)) == expected["cpu_ratio"],
            }
        return result

    def configure(self):
        if not any(g.get("kind") == "native" for g in self.spec["node_groups"]):
            return super().configure()
        base = super().inspect()
        groups = {g["id"]: g for g in self.spec["node_groups"]}
        for node in base["nodes"]:
            require(
                observed_native_node(node) == (groups[node["group"]].get("kind") == "native"),
                f"selected node does not match the declared TKE node type: {node['name']}",
            )
        existing = self.client.get("nodeqoss.ensurance.crane.io")["items"]
        expansion = self.client.get("clusternoderesourcepolicies.scheduling.crane.io")["items"]
        pod_policies = self.client.get("podqoss.ensurance.crane.io")["items"]
        resources = {
            "NodeQOS": "nodeqoss.ensurance.crane.io",
            "PodQOS": "podqoss.ensurance.crane.io",
            "ClusterNodeResourcePolicy": "clusternoderesourcepolicies.scheduling.crane.io",
        }
        for desired in policies(self.spec):
            current = self.client.get(resources[desired["kind"]], desired["metadata"]["name"], optional=True)
            require(
                not current
                or all(
                    current["metadata"].get("labels", {}).get(k) == v for k, v in desired["metadata"]["labels"].items()
                ),
                "platform policy name belongs to another owner",
            )
        owned_names = {p["metadata"]["name"] for p in policies(self.spec)}
        for node in base["nodes"]:
            for policy in existing:
                require(
                    policy["metadata"]["name"] in owned_names
                    or not selector_matches(policy["spec"].get("selector", {}), node["labels"]),
                    "pre-existing NodeQOS overlaps selected nodes; resolve conflict before configuration",
                )
            for policy in expansion:
                require(
                    policy["metadata"]["name"] in owned_names
                    or not selector_matches(policy.get("spec", {}).get("nodeSelector", {}), node["labels"]),
                    "pre-existing expansion policy overlaps selected nodes; resolve conflict before configuration",
                )
        for group in self.spec["node_groups"]:
            labels = {**base["workload_labels"], **group.get("pod_labels", {}), "compute-bench/group": group["id"]}
            for policy in pod_policies:
                require(
                    policy["metadata"]["name"] in owned_names
                    or not selector_matches(policy.get("spec", {}).get("labelSelector", {}), labels),
                    "pre-existing PodQOS overlaps workload labels; resolve conflict before configuration",
                )
        for node in base["nodes"]:
            self.client.call(
                "label",
                "node",
                node["name"],
                "compute-bench/environment=" + self.spec["id"],
                "compute-bench/group=" + node["group"],
                "--overwrite",
                json_output=False,
            )
        for policy in policies(self.spec):
            self.client.apply(policy)
        if self.spec.get("metrics_source", {}).get("install"):
            self.install_collector()
        deadline = time.monotonic() + self.spec.get("configure_timeout_seconds", 180)
        result = self.inspect()
        while not all(all(n.get("feature_checks", {}).values()) for n in result["nodes"]):
            require(
                time.monotonic() < deadline, "TKE features did not converge; inspect the actual components and policies"
            )
            time.sleep(2)
            result = self.inspect()
        return result


def cloud_resource_name(environment_id, suffix="", max_length=25):
    """Retain marker survives provider length limits; long names remain unique."""
    base = environment_id if environment_id.startswith("retain-") else "retain-" + environment_id
    name = base + ("-" + suffix if suffix else "")
    if len(name) > max_length:
        name = name[: max_length - 9].rstrip("-") + "-" + digest(name)[:8]
    return name


def terraform_config(spec):
    """Render only cloud resources. Workload/test definitions never enter IaC."""
    cloud = spec["provisioning"]
    network_type = cloud.get("network_type", "VPC-CNI")
    require(network_type in ("VPC-CNI", "GR"), "unsupported TKE network type")
    native_machine_type = cloud.get("native_machine_type", "Native")
    require(native_machine_type in ("Native", "NativeCVM"), "unsupported native machine type")
    cluster = "${tencentcloud_kubernetes_cluster.this.id}"
    resources = {
        "tencentcloud_kubernetes_cluster": {
            "this": {
                "cluster_name": cloud_resource_name(spec["id"]),
                "cluster_version": cloud.get("cluster_version", "1.36.2"),
                "cluster_os": cloud["worker_os"],
                "network_type": network_type,
                "vpc_id": cloud["vpc_id"],
                "cluster_intranet": True,
                "cluster_intranet_subnet_id": cloud["subnet_id"],
                "cluster_internet": False,
                "worker_config": [
                    {
                        "availability_zone": cloud["zone"],
                        "count": 1,
                        "instance_type": cloud["bootstrap_instance_type"],
                        "instance_name": cloud_resource_name(spec["id"], "bootstrap"),
                        "subnet_id": cloud["subnet_id"],
                        "security_group_ids": cloud["security_group_ids"],
                        "key_ids": cloud["key_ids"],
                    }
                ],
                "tags": cloud.get("tags", {"cm_project": "compute-bench"}),
            }
        }
    }
    cluster_config = resources["tencentcloud_kubernetes_cluster"]["this"]
    if network_type == "VPC-CNI":
        eni_subnet_ids = cloud.get("eni_subnet_ids", [cloud["subnet_id"]])
        require(
            isinstance(eni_subnet_ids, list) and bool(eni_subnet_ids) and all(eni_subnet_ids),
            "VPC-CNI requires non-empty eni_subnet_ids",
        )
        require(bool(cloud.get("service_cidr")), "VPC-CNI requires service_cidr")
        cluster_config["eni_subnet_ids"] = eni_subnet_ids
        cluster_config["service_cidr"] = cloud["service_cidr"]
    else:
        require(bool(cloud.get("pod_cidr")), "GR requires pod_cidr")
        cluster_config["cluster_cidr"] = cloud["pod_cidr"]
    for group in spec["node_groups"]:
        labels = {"compute-bench/environment": spec["id"], "compute-bench/group": group["id"]}
        count = group["count"]
        if group["kind"] == "native":
            config = {
                "cluster_id": cluster,
                "name": cloud_resource_name(spec["id"], group["id"]),
                "type": "Native",
                "deletion_protection": group.get("deletion_protection", False),
                "unschedulable": False,
                "labels": [{"name": k, "value": v} for k, v in labels.items()],
                "native": [
                    {
                        "scaling": [{"min_replicas": count, "max_replicas": count, "create_policy": "ZoneEquality"}],
                        "subnet_ids": [cloud["subnet_id"]],
                        "instance_charge_type": "POSTPAID_BY_HOUR",
                        "system_disk": [{"disk_type": "CLOUD_PREMIUM", "disk_size": 50}],
                        "instance_types": [group["instance_type"]],
                        "machine_type": native_machine_type,
                        # IP-named clusters reject host_name_pattern. Cloud Machine DisplayName
                        # and NativeCVM InstanceName must be verified/renamed after creation.
                        "key_ids": cloud["key_ids"],
                        "security_group_ids": cloud["security_group_ids"],
                        "auto_repair": False,
                        "enable_autoscaling": False,
                        "replicas": count,
                    }
                ],
            }
            resources.setdefault("tencentcloud_kubernetes_native_node_pool", {})[group["id"]] = config
        else:
            config = {
                "cluster_id": cluster,
                "name": cloud_resource_name(spec["id"], group["id"]),
                "vpc_id": cloud["vpc_id"],
                "subnet_ids": [cloud["subnet_id"]],
                "min_size": count,
                "max_size": count,
                "desired_capacity": count,
                "enable_auto_scale": False,
                "labels": labels,
                "delete_keep_instance": False,
                "deletion_protection": group.get("deletion_protection", False),
                "auto_scaling_config": [
                    {
                        "instance_type": group["instance_type"],
                        "instance_name": cloud_resource_name(spec["id"], group["id"]),
                        "instance_name_style": "UNIQUE",
                        "key_ids": cloud["key_ids"],
                        "orderly_security_group_ids": cloud["security_group_ids"],
                        "system_disk_type": "CLOUD_PREMIUM",
                        "system_disk_size": 50,
                    }
                ],
            }
            resources.setdefault("tencentcloud_kubernetes_node_pool", {})[group["id"]] = config
    addons = resources.setdefault("tencentcloud_kubernetes_addon", {})
    if any(g.get("kind") == "native" for g in spec["node_groups"]):
        addons["qosagent"] = {
            "cluster_id": cluster,
            "addon_name": "qosagent",
            "raw_values": json.dumps({"mem": {"memoryCompressionEnable": True, "memQosEnable": True}}),
        }
        addons["scheduler"] = {"cluster_id": cluster, "addon_name": "cranescheduler", "raw_values": "{}"}
    if not addons:
        resources.pop("tencentcloud_kubernetes_addon")
    return {
        "terraform": {
            "required_version": ">=1.5.0",
            "required_providers": {"tencentcloud": {"source": "tencentcloudstack/tencentcloud", "version": "=1.83.46"}},
        },
        "provider": {"tencentcloud": {"region": cloud["region"]}},
        "resource": resources,
        "output": {
            "cluster_id": {"value": cluster},
            "kubeconfig": {"value": "${tencentcloud_kubernetes_cluster.this.kube_config_intranet}", "sensitive": True},
        },
    }


def provision(spec, workspace, action="plan"):
    require(spec["source"] == "managed", "existing clusters are not Terraform-managed")
    workspace = Path(workspace).resolve()
    workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
    ownership = workspace / "ownership.json"
    if ownership.exists():
        require(load(ownership)["environment_id"] == spec["id"], "workspace belongs to a different environment")
    else:
        require(
            not (workspace / "terraform.tfstate").exists(),
            "refusing to replace an unmanaged existing Terraform workspace",
        )
        require(action != "destroy", "destroy requires an owned workspace")
        write(ownership, {"environment_id": spec["id"], "platform": "tke"})
    config = terraform_config(spec)
    write(workspace / "main.tf.json", config)
    binary = os.environ.get("TF_BIN", "terraform")
    if action == "render":
        return config
    execute([binary, f"-chdir={workspace}", "init", "-input=false"], timeout=300)
    if action == "plan":
        execute([binary, f"-chdir={workspace}", "plan", "-input=false", "-out=environment.tfplan"], timeout=300)
    elif action == "apply":
        execute([binary, f"-chdir={workspace}", "apply", "-input=false", "-auto-approve"], timeout=3600)
        kubeconfig = execute([binary, f"-chdir={workspace}", "output", "-raw", "kubeconfig"])
        connection = workspace / "kubeconfig"
        connection.touch(mode=0o600)
        os.chmod(connection, 0o600)
        connection.write_text(kubeconfig)
    elif action == "destroy":
        execute([binary, f"-chdir={workspace}", "destroy", "-input=false", "-auto-approve"], timeout=3600)
    else:
        raise ValueError("invalid Terraform action")
    return config
