"""Environment discovery/configuration and an extensible provider registry."""

from copy import deepcopy
from pathlib import Path
import re

from .common import digest, load, positive, require, utc, write
from .kubernetes import Kubernetes


def validate(spec):
    """Generic spec legality; platform rules live in the provider's validate_spec."""
    require(
        not ({"workload", "driver", "scenarios", "acceptance", "target_qps", "duration_seconds", "load"} & set(spec)),
        "business/test fields do not belong in an environment",
    )
    require(spec.get("schema_version") == 1, "unsupported environment schema")
    require(bool(spec.get("id")), "environment id required")
    require(
        bool(re.fullmatch(r"[a-z][a-z0-9-]{0,31}", spec["id"])),
        "environment id must be a DNS label of at most 32 characters",
    )
    require(spec.get("source") in ("existing", "managed"), "invalid environment source")
    require(bool(spec.get("node_groups")), "at least one explicit node group required")
    for entry in (spec, *spec["node_groups"]):
        if "network_path" in entry:
            require(
                isinstance(entry["network_path"], str) and bool(entry["network_path"].strip()),
                "network_path must be a nonempty path class label",
            )
    ids = set()
    for group in spec["node_groups"]:
        require(
            bool(re.fullmatch(r"[a-z][a-z0-9-]{0,23}", group["id"])),
            "group id must be a DNS label of at most 24 characters",
        )
        require(group["id"] not in ids, "duplicate node group")
        ids.add(group["id"])
        require(type(group.get("compression", False)) is bool, "compression must be a boolean")
        ratio = group.get("memory_ratio", 1)
        require(positive(ratio) and ratio >= 1, "invalid memory ratio")
        require(positive(group.get("cpu_ratio", 1)) and group.get("cpu_ratio", 1) >= 1, "invalid CPU ratio")
        if spec["source"] == "managed":
            require(type(group.get("count")) is int and group["count"] > 0, "node count must be a positive integer")
        else:
            require(bool(group.get("nodes")) or bool(group.get("selector")), "existing group needs nodes or selector")
    check = getattr(provider_type(spec), "validate_spec", None)
    if check:
        check(spec)
    return spec


def declares_features(group):
    return bool(group.get("compression")) or group.get("memory_ratio", 1) != 1 or group.get("cpu_ratio", 1) != 1


def node_record(node, group):
    addresses = node["status"].get("addresses", [])
    info = node["status"].get("nodeInfo", {})
    return {
        "name": node["metadata"]["name"],
        "uid": node["metadata"]["uid"],
        "group": group["id"],
        "internal_ip": next((a["address"] for a in addresses if a["type"] == "InternalIP"), ""),
        "capacity": node["status"].get("capacity", {}),
        "allocatable": node["status"].get("allocatable", {}),
        "node_info": info,
        "labels": node["metadata"].get("labels", {}),
        "annotations": node["metadata"].get("annotations", {}),
        "expected_features": {
            "compression": group.get("compression", False),
            "memory_ratio": group.get("memory_ratio", 1),
            "cpu_ratio": group.get("cpu_ratio", 1),
        },
    }


class KubernetesEnvironment:
    """Plain Kubernetes: discovery, collector installation and the generic usage face.

    USAGE is the contract every adapter publishes into the environment description.
    Execution and analysis read only this block, never platform names:

    - virtual_resources: node capacity keys that vary at runtime (excluded from drift checks)
    - feature_keys: node-group fields that identify a node type for pairing
    - pod_feature_checks: feature -> Pod annotation that must match the node's expected value
    - effect_factors: feature -> rule for single-factor effect comparisons
    - policy_block_markers: scheduler messages meaning load protection, not physical capacity
    """

    USAGE = {
        "virtual_resources": [],
        "feature_keys": ["kind", "instance_type", "compression", "memory_ratio", "cpu_ratio"],
        "pod_feature_checks": {},
        "effect_factors": {},
        "policy_block_markers": [],
    }

    @classmethod
    def validate_spec(cls, spec):
        if spec.get("adapter"):
            return
        require(
            not any(declares_features(group) for group in spec["node_groups"]),
            "this node/adapter cannot verify native compression or expansion features",
        )

    def __init__(self, spec, client=None):
        self.spec = validate(spec)
        self.client = client or Kubernetes(spec.get("connection_ref"), spec.get("context"))

    def inspect(self):
        nodes = []
        for group in self.spec["node_groups"]:
            if group.get("nodes"):
                selected = [self.client.get("node", n) for n in group["nodes"]]
            else:
                require(group.get("selector"), "node group needs explicit nodes or selector")
                selected = self.client.get("nodes", selector=group["selector"])["items"]
            require(bool(selected), f"no nodes found for group {group['id']}")
            nodes.extend(node_record(node, group) for node in selected)
        require(len({n["uid"] for n in nodes}) == len(nodes), "node groups overlap")
        cluster_uid = self.client.get("namespace", "kube-system")["metadata"]["uid"]
        return {
            "schema_version": 1,
            "kind": "Environment",
            "id": self.spec["id"],
            "platform": self.spec["platform"],
            "source": self.spec["source"],
            "context": self.client.context,
            "connection_ref": self.spec.get("connection_ref"),
            "cluster_uid": cluster_uid,
            "nodes": nodes,
            "inspected_at": utc(),
            "metrics_source": self.spec.get("metrics_source", {"kind": "node_agent"}),
            "node_groups": deepcopy(self.spec["node_groups"]),
            **({"network_path": self.spec["network_path"]} if "network_path" in self.spec else {}),
            "workload_labels": {"compute-bench/environment": self.spec["id"]},
            "usage": deepcopy(type(self).USAGE),
        }

    def configure(self):
        if self.spec.get("metrics_source", {}).get("install", False):
            self.install_collector()
        return self.inspect()

    def install_collector(self):
        source = self.spec["metrics_source"]
        script = Path(__file__).with_name("agent.py").read_text()
        require("@sha256:" in source.get("image", ""), "collector image must be pinned to a digest")
        namespace = "compute-bench-system"
        existing = self.client.get("namespace", namespace, optional=True)
        require(
            not existing
            or existing["metadata"].get("labels", {}).get("app.kubernetes.io/managed-by") == "compute-bench",
            "collector namespace belongs to another owner",
        )
        self.client.apply(
            {
                "apiVersion": "v1",
                "kind": "Namespace",
                "metadata": {"name": namespace, "labels": {"app.kubernetes.io/managed-by": "compute-bench"}},
            }
        )
        self.client.apply(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "node-collector", "namespace": namespace},
                "data": {"agent.py": script},
            }
        )
        names = [n["name"] for n in self.inspect()["nodes"]]
        existing = self.client.get("daemonset", "node-collector", namespace=namespace, optional=True)
        if existing:
            require(
                existing["metadata"].get("labels", {}).get("app.kubernetes.io/managed-by") == "compute-bench",
                "collector daemonset belongs to another owner",
            )
            old_terms = existing["spec"]["template"]["spec"]["affinity"]["nodeAffinity"][
                "requiredDuringSchedulingIgnoredDuringExecution"
            ]["nodeSelectorTerms"]
            for term in old_terms:
                for item in term.get("matchFields", []):
                    if item["key"] == "metadata.name" and item["operator"] == "In":
                        names.extend(item["values"])
        names = sorted(set(names))
        self.client.apply(
            {
                "apiVersion": "apps/v1",
                "kind": "DaemonSet",
                "metadata": {
                    "name": "node-collector",
                    "namespace": namespace,
                    "labels": {"app.kubernetes.io/managed-by": "compute-bench"},
                },
                "spec": {
                    "selector": {"matchLabels": {"app": "compute-bench-node-collector"}},
                    "template": {
                        "metadata": {
                            "labels": {"app": "compute-bench-node-collector"},
                            "annotations": {"compute-bench/source-sha256": digest(script)},
                        },
                        "spec": {
                            "hostNetwork": True,
                            "automountServiceAccountToken": False,
                            "affinity": {
                                "nodeAffinity": {
                                    "requiredDuringSchedulingIgnoredDuringExecution": {
                                        "nodeSelectorTerms": [
                                            {
                                                "matchFields": [
                                                    {"key": "metadata.name", "operator": "In", "values": [name]}
                                                ]
                                            }
                                            for name in names
                                        ]
                                    }
                                }
                            },
                            "containers": [
                                {
                                    "name": "collector",
                                    "image": source["image"],
                                    "command": ["python3", "-B", "/app/agent.py"]
                                    + (["--bind", source["bind_address"]] if source.get("bind_address") else []),
                                    "securityContext": {
                                        "readOnlyRootFilesystem": True,
                                        "allowPrivilegeEscalation": False,
                                        "capabilities": {"drop": ["ALL"]},
                                    },
                                    "resources": {
                                        "requests": {"cpu": "50m", "memory": "32Mi"},
                                        "limits": {"cpu": "500m", "memory": "128Mi"},
                                    },
                                    "volumeMounts": [
                                        {"name": "proc", "mountPath": "/host/proc", "readOnly": True},
                                        {"name": "cgroup", "mountPath": "/host/cgroup", "readOnly": True},
                                        {"name": "app", "mountPath": "/app", "readOnly": True},
                                    ],
                                }
                            ],
                            "volumes": [
                                {"name": "proc", "hostPath": {"path": "/proc", "type": "Directory"}},
                                {"name": "cgroup", "hostPath": {"path": "/sys/fs/cgroup", "type": "Directory"}},
                                {"name": "app", "configMap": {"name": "node-collector"}},
                            ],
                        },
                    },
                },
            }
        )


PROVIDERS = {"kubernetes": KubernetesEnvironment}
#: Built-in adapters imported on first use so that plain Kubernetes needs no cloud code.
BUILTIN = {"tke": ("compute_bench.tke", "TKEEnvironment")}


def register(name, provider):
    require(name not in PROVIDERS, f"provider already registered: {name}")
    PROVIDERS[name] = provider


def _load(reference):
    import importlib

    module, attribute = reference
    return getattr(importlib.import_module(module), attribute)


def platform_provider(platform):
    if platform not in PROVIDERS and platform in BUILTIN:
        register(platform, _load(BUILTIN[platform]))
    return PROVIDERS.get(platform)


def provider_type(spec):
    if spec.get("adapter"):
        return _load(tuple(spec["adapter"].split(":", 1)))
    factory = platform_provider(spec["platform"])
    require(factory is not None, "unknown platform; configure a provider adapter")
    return factory


def usage_face(environment):
    """Read only the rules sealed with an inspected environment; never infer legacy defaults."""
    face = environment.get("usage")
    require(isinstance(face, dict), "missing frozen environment usage; use the batch's sealed runner, never current adapter defaults")
    types = {"virtual_resources": list, "feature_keys": list, "pod_feature_checks": dict,
             "effect_factors": dict, "policy_block_markers": list}
    require(all(key in face and isinstance(face[key], expected) for key, expected in types.items()),
            "incomplete frozen environment usage; use its sealed runner, do not fill from current defaults")
    for key in ("virtual_resources", "feature_keys", "policy_block_markers"):
        require(all(isinstance(value, str) and value for value in face[key]), "invalid frozen usage " + key)
    return deepcopy(face)


def provider(spec, client=None):
    return provider_type(spec)(spec, client)


def attach(spec_path, output, configure=False):
    spec = load(spec_path)
    obj = provider(spec)
    description = obj.configure() if configure else obj.inspect()
    write(output, description)
    return description
