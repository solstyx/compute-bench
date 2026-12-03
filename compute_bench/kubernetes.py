"""Small context-pinned Kubernetes transport. No implicit cloud operations."""

import json
import time

from .common import BenchError, connected_env, execute, require


def transport_timeout(error):
    text = str(error).lower()
    return any(
        token in text
        for token in (
            "client.timeout",
            "connection refused",
            "connection reset by peer",
            "i/o timeout",
            "tls handshake timeout",
            "context deadline exceeded",
            "timed out after",
        )
    )


class Kubernetes:
    def __init__(self, connection_ref=None, context=None):
        self.env = connected_env(connection_ref)
        self.context = context or execute(["kubectl", "config", "current-context"], env=self.env).strip()
        require(bool(self.context), "Kubernetes context is required")

    def call(self, *args, data=None, json_output=True):
        for attempt in range(3):
            try:
                output = execute(
                    ["kubectl", "--context", self.context, "--request-timeout=30s", *args],
                    env=self.env,
                    data=json.dumps(data) if data is not None else None,
                    timeout=120,
                )
                return json.loads(output) if json_output and output.strip() else output
            except BenchError as error:
                if args[0] not in ("get", "logs", "wait", "config") or not transport_timeout(error) or attempt == 2:
                    raise
                time.sleep(attempt + 1)

    def get(self, kind, name=None, namespace=None, selector=None, optional=False):
        args = ["get", kind]
        if name:
            args.append(name)
        if namespace:
            args += ["--namespace", namespace]
        if selector:
            args += ["--selector", selector]
        if optional:
            args.append("--ignore-not-found")
        value = self.call(*args, "-o", "json")
        return value or None

    def create(self, obj):
        return self.call("create", "-f", "-", "-o", "json", data=obj)

    def wait_default_service_account(self, namespace, timeout=120):
        """Namespace creation returns before the service-account controller converges."""
        deadline = time.monotonic() + timeout
        while True:
            value = self.get("serviceaccount", "default", namespace=namespace, optional=True)
            if value:
                return value
            require(time.monotonic() < deadline, "default service account readiness timeout")
            time.sleep(0.5)

    def apply(self, obj):
        return self.call("apply", "-f", "-", "-o", "json", data=obj)

    def delete_owned(self, obj):
        # API delete precondition prevents a get/delete race against replacements.
        resources = {
            "Namespace": ("/api/v1/", "namespaces"),
            "Pod": ("/api/v1/", "pods"),
            "Service": ("/api/v1/", "services"),
            "ConfigMap": ("/api/v1/", "configmaps"),
            "ServiceAccount": ("/api/v1/", "serviceaccounts"),
            "PersistentVolumeClaim": ("/api/v1/", "persistentvolumeclaims"),
            "Deployment": ("/apis/apps/v1/", "deployments"),
            "StatefulSet": ("/apis/apps/v1/", "statefulsets"),
            "NetworkPolicy": ("/apis/networking.k8s.io/v1/", "networkpolicies"),
        }
        require(obj["kind"] in resources, "unsupported owned resource kind")
        prefix, resource = resources[obj["kind"]]
        metadata = obj["metadata"]
        path = (
            prefix
            + (f"namespaces/{metadata['namespace']}/" if resource != "namespaces" else "")
            + resource
            + "/"
            + metadata["name"]
        )
        options = json.dumps(
            {
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "preconditions": {"uid": metadata["uid"]},
                "propagationPolicy": "Foreground",
            }
        )
        args = ["wait", "--for=delete", resource + "/" + metadata["name"], "--timeout=90s"]
        if resource != "namespaces":
            args += ["--namespace", metadata["namespace"]]
        for attempt in range(3):
            try:
                result = execute(
                    ["kubectl", "--context", self.context, "--request-timeout=30s", "delete", "--raw", path, "-f", "-"],
                    data=options,
                    env=self.env,
                )
                self.call(*args, json_output=False)
                return result
            except BenchError as error:
                if not transport_timeout(error):
                    raise
                # A timed-out request may already have committed. Read back before retrying;
                # never act on a replacement with the same name, nor on admission denials.
                current = self.get(
                    resource,
                    metadata["name"],
                    namespace=metadata.get("namespace"),
                    optional=True,
                )
                if current is None:
                    return "Owned resource absence verified after transport timeout"
                require(current["metadata"]["uid"] == metadata["uid"], "owned resource identity changed after timeout")
                if attempt == 2:
                    raise
                time.sleep(attempt + 1)
