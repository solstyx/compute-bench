"""Shared in-memory stand-ins. They exercise control flow only, never performance."""

from copy import deepcopy


class FakeCluster:
    """Minimal Kubernetes client for trial tests.

    schedule_to: node name Pods are bound to (Ready immediately); None keeps them Pending.
    pending_reason: FailedScheduling message reported for the first Pod while Pending.
    """

    def __init__(
        self, *, capacity, cluster_uid="cluster-uid", node_uid="node-uid", schedule_to=None, pending_reason=None
    ):
        self.context = "fixture"
        self.capacity, self.cluster_uid, self.node_uid = capacity, cluster_uid, node_uid
        self.schedule_to, self.pending_reason = schedule_to, pending_reason
        self.pods = []

    def create(self, obj):
        value = deepcopy(obj)
        value["metadata"]["uid"] = value["metadata"]["name"] + "-uid"
        if value["kind"] == "Pod":
            if self.schedule_to:
                value["spec"]["nodeName"] = self.schedule_to
                value["status"] = {
                    "podIP": "127.0.0.1",
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "containerStatuses": [
                        {"name": "app", "restartCount": 0, "imageID": "containerd://sha256:" + "a" * 64}
                    ],
                }
            else:
                value["status"] = {"phase": "Pending"}
            self.pods.append(value)
        return value

    def get(self, kind, name=None, **kwargs):
        if kind == "namespace":
            return {"metadata": {"uid": self.cluster_uid}}
        if kind == "node":
            return {"metadata": {"uid": self.node_uid, "annotations": {}}, "status": {"capacity": self.capacity}}
        if kind == "events":
            if self.pending_reason and self.pods:
                return {
                    "items": [
                        {
                            "reason": "FailedScheduling",
                            "involvedObject": {"uid": self.pods[0]["metadata"]["uid"]},
                            "message": self.pending_reason,
                        }
                    ]
                }
            return {"items": []}
        return {"items": self.pods if kind == "pods" else []}

    def delete_owned(self, obj):
        if obj["kind"] == "Namespace":
            assert not self.pods, "namespace cannot be deleted before its Pods"
        else:
            self.pods = [p for p in self.pods if p["metadata"]["uid"] != obj["metadata"]["uid"]]
        return "deleted"
