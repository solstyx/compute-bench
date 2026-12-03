"""Language-independent deployment and lifecycle hooks."""

from copy import deepcopy
import time
from urllib.parse import urlsplit, urlunsplit

from .common import execute, require, url_ip_host
from .drivers import assertions, http_request


def render_pod(workload, name, namespace, nodes, labels, architecture=None):
    deployment = workload["deployment"]
    template = deepcopy(deployment.get("template", {}))
    require(
        not template or template.get("kind") == "Pod", "pod_template requires a Pod; controller resources use manifests"
    )
    spec = template.setdefault("spec", {})
    require(not spec.get("nodeName"), "nodeName bypasses the scheduler")
    metadata = template.setdefault("metadata", {})
    metadata.update(name=name, namespace=namespace)
    metadata.setdefault("labels", {}).update(labels)
    containers = spec.setdefault("containers", [{"name": "app", "image": deployment.get("image", "")}])
    app = containers[0]
    if deployment.get("image"):
        image = deployment["image"]
        if isinstance(image, dict):
            require(architecture in image, "no frozen image for selected node architecture")
            image = image[architecture]
        app["image"] = image
    if "command" in deployment:
        app["command"] = deployment["command"]
    if "args" in deployment:
        app["args"] = deployment["args"]
    if deployment.get("env"):
        environment = {item["name"]: item for item in app.get("env", [])}
        environment.update({k: {"name": k, "value": str(v)} for k, v in deployment["env"].items()})
        app["env"] = list(environment.values())
    app["resources"] = deepcopy(deployment["resources"])
    spec.setdefault("restartPolicy", "Never")
    spec.setdefault("automountServiceAccountToken", False)
    affinity = spec.setdefault("affinity", {}).setdefault("nodeAffinity", {})
    required = affinity.setdefault("requiredDuringSchedulingIgnoredDuringExecution", {})
    terms = required.setdefault("nodeSelectorTerms", [{}])
    constrained = []
    for term in terms:
        for node in nodes:
            item = deepcopy(term)
            item.setdefault("matchFields", []).append({"key": "metadata.name", "operator": "In", "values": [node]})
            constrained.append(item)
    required["nodeSelectorTerms"] = constrained
    return {"apiVersion": "v1", "kind": "Pod", "metadata": metadata, "spec": spec}


def ready(pod):
    return any(
        c.get("type") == "Ready" and c.get("status") == "True" for c in pod.get("status", {}).get("conditions", [])
    )


def target(pod, port):
    host = url_ip_host(pod["status"]["podIP"])
    return {
        "id": pod["metadata"]["name"],
        "pod_uid": pod["metadata"]["uid"],
        "node": pod["spec"].get("nodeName"),
        "namespace": pod["metadata"].get("namespace"),
        "url": f"http://{host}:{port}",
    }


def _none_hook(hook_spec, base, **options):
    return {"status": "not_required"}


def _command_hook(hook_spec, base, *, timeout, directory, context_env, namespace, context):
    started = time.time()
    argv = [
        s.replace("{url}", base)
        .replace("{output_dir}", str(directory or ""))
        .replace("{namespace}", namespace or "")
        .replace("{context}", context or "")
        for s in hook_spec["argv"]
    ]
    output = execute(argv, env=context_env, timeout=hook_spec.get("timeout_seconds", timeout))
    return {"status": "passed", "started": started, "ended": time.time(), "output": output}


def _http_hook(hook_spec, base, *, timeout, **options):
    started = time.time()
    attempts = []
    deadline = time.monotonic() + hook_spec.get("timeout_seconds", timeout)
    request = hook_spec.get(
        "request",
        {k: v for k, v in hook_spec.items() if k in ("method", "path", "query", "headers", "body", "secret_headers")},
    )
    while time.monotonic() < deadline:
        connection = None
        try:
            status, body, connection = http_request(base, request, min(10, max(0.1, deadline - time.monotonic())))
            successful = assertions(status, body, hook_spec.get("expect", {"status_codes": [200]}))
            attempts.append(
                {
                    "time": time.time(),
                    "http_status": status,
                    "response": body.decode(errors="replace")[:8192],
                    "passed": successful,
                }
            )
            if successful:
                return {"status": "passed", "started": started, "ended": time.time(), "attempts": attempts}
        except Exception as error:
            attempts.append({"time": time.time(), "error": str(error)})
        finally:
            if connection:
                connection.close()
        if not hook_spec.get("poll", True):
            break
        time.sleep(min(hook_spec.get("interval_seconds", 1), max(0, deadline - time.monotonic())))
    return {"status": "failed", "started": started, "ended": time.time(), "attempts": attempts}


#: Lifecycle hook kinds. A hook returns {"status": passed|failed|not_required, ...}.
HOOKS = {"none": _none_hook, "http": _http_hook, "command": _command_hook}


def register_hook(kind, function):
    require(kind not in HOOKS, f"hook kind already registered: {kind}")
    HOOKS[kind] = function


def hook(hook_spec, base, *, timeout=240, directory=None, context_env=None, namespace=None, context=None):
    kind = hook_spec.get("kind", "none")
    require(kind in HOOKS, f"unsupported hook kind: {kind}")
    if kind != "none" and hook_spec.get("port"):
        parsed = urlsplit(base)
        base = urlunsplit((parsed.scheme, parsed.hostname + ":" + str(hook_spec["port"]), parsed.path, "", ""))
    return HOOKS[kind](
        hook_spec,
        base,
        timeout=timeout,
        directory=directory,
        context_env=context_env,
        namespace=namespace,
        context=context,
    )


def render_manifests(workload, namespace, nodes, labels, replicas, architecture=None):
    """Isolated namespaced resources with one primary workload controller."""
    deployment = workload["deployment"]
    objects = deepcopy(deployment["manifests"])
    primary = [obj for obj in objects if obj["kind"] in ("Deployment", "StatefulSet")]
    require(len(primary) == 1, "manifests require exactly one Deployment or StatefulSet")
    controller = primary[0]
    for obj in objects:
        require(
            obj["kind"]
            in (
                "Deployment",
                "StatefulSet",
                "ConfigMap",
                "Service",
                "PersistentVolumeClaim",
                "ServiceAccount",
                "NetworkPolicy",
            ),
            "unsupported namespaced workload resource",
        )
        obj.setdefault("metadata", {})["namespace"] = namespace
    pod_template = controller["spec"]["template"]
    wrapper = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": pod_template.get("metadata", {}),
        "spec": pod_template["spec"],
    }
    pod_workload = {"deployment": {**deployment, "template": wrapper}}
    pod = render_pod(pod_workload, "unused", namespace, nodes, labels, architecture)
    controller["spec"]["template"] = {
        "metadata": {"labels": pod["metadata"]["labels"], "annotations": pod["metadata"].get("annotations", {})},
        "spec": pod["spec"],
    }
    controller["spec"]["template"]["spec"]["restartPolicy"] = "Always"
    controller["spec"]["replicas"] = replicas
    return objects


def scheduling_failure(pods, events, count, policy_markers=()):
    """Only current unbound Pod UIDs count; load protection is not physical capacity.

    policy_markers come from the environment usage face (the adapter knows which
    scheduler messages mean load protection on its platform).
    """
    pending = {p["metadata"]["uid"] for p in pods if not p.get("spec", {}).get("nodeName")}
    protected = {
        e.get("involvedObject", {}).get("uid")
        for e in events
        if e.get("reason") == "FailedScheduling" and any(m in e.get("message", "") for m in policy_markers)
    }
    if pending & protected:
        return "policy_blocked"
    if capacity_failure(pods, events, count):
        return "capacity_failed"
    return None


def capacity_failure(pods, events, count):
    if len(pods) != count:
        return False
    pending = {p["metadata"]["uid"] for p in pods if not p.get("spec", {}).get("nodeName")}
    proven = {
        e.get("involvedObject", {}).get("uid")
        for e in events
        if e.get("reason") == "FailedScheduling"
        and any(s in e.get("message", "") for s in ("Insufficient memory", "Insufficient cpu", "Too many pods"))
    }
    return bool(pending) and pending <= proven and all(not p.get("spec", {}).get("nodeName") or ready(p) for p in pods)


def memory_evictions(before, after, events, count):
    """Prove kubelet memory eviction of an unchanged owned Pod set, never infer OOM.

    A statistics timeout, exit code 137, or an unrelated event is not evidence.
    Require both terminal Pod status and a same-UID/name/namespace kubelet event.
    """
    if len(before) != count or len(after) != count:
        return []
    original = {p["metadata"]["uid"]: p for p in before}
    current = {p["metadata"]["uid"]: p for p in after}
    if len(original) != count or set(original) != set(current):
        return []
    result = []
    for uid, pod in current.items():
        meta, status = pod["metadata"], pod.get("status", {})
        previous = original[uid]
        if not pod.get("spec", {}).get("nodeName") or pod["spec"]["nodeName"] != previous.get("spec", {}).get("nodeName"):
            return []
        if status.get("phase") != "Failed" or status.get("reason") != "Evicted":
            if not ready(pod):
                return []
            continue
        if "The node was low on resource: memory." not in status.get("message", ""):
            return []
        evidence = [
            event for event in events
            if event.get("reason") == "Evicted"
            and event.get("type") == "Warning"
            and event.get("source", {}).get("component") == "kubelet"
            and event.get("involvedObject", {}).get("uid") == uid
            and event.get("involvedObject", {}).get("name") == meta["name"]
            and event.get("involvedObject", {}).get("namespace") == meta.get("namespace")
            and "The node was low on resource: memory." in event.get("message", "")
        ]
        if not evidence:
            return []
        result.append({"pod": meta["name"], "uid": uid, "node": pod["spec"]["nodeName"], "events": evidence})
    return result


def _render_pods(workload, namespace, nodes, labels, replicas, architecture=None):
    return [
        render_pod(workload, f"worker-{index + 1}", namespace, nodes, labels, architecture) for index in range(replicas)
    ]


#: Owned deployment kinds -> renderer returning the objects to submit. "existing" is
#: attach-only and therefore has no renderer.
RENDERERS = {"image": _render_pods, "pod_template": _render_pods, "manifests": render_manifests}
ATTACH_ONLY = ("existing",)


def register_renderer(kind, renderer):
    require(kind not in RENDERERS and kind not in ATTACH_ONLY, f"deployment kind already registered: {kind}")
    RENDERERS[kind] = renderer


def owned(deployment):
    return deployment["kind"] in RENDERERS


def render_owned(workload, namespace, nodes, labels, replicas, architecture=None):
    kind = workload["deployment"]["kind"]
    require(kind in RENDERERS, f"unsupported owned deployment kind: {kind}")
    return RENDERERS[kind](workload, namespace, nodes, labels, replicas, architecture)


def frozen_app_container(deployment):
    """The application container as frozen in the plan, for drift comparison."""
    if deployment["kind"] == "manifests":
        controller = next(o for o in deployment["manifests"] if o["kind"] in ("Deployment", "StatefulSet"))
        return controller["spec"]["template"]["spec"]["containers"][0]
    return deployment.get("template", {}).get("spec", {}).get("containers", [{}])[0]
