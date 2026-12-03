"""Execute frozen plans on prepared environments; never change cloud policies.

The executor only reads the environment usage face (connection, node selection,
identities, capacities, metrics source and the adapter's usage block). Each trial
is a fixed pipeline of stages; every stage writes its evidence before the next one
starts, and capture/cleanup always run.
"""

from contextlib import ExitStack
from copy import deepcopy
import fcntl
import os
from pathlib import Path
import random
import threading
import time
import uuid

from .calibration import access_qualification, verify_warmup
from .common import BenchError, digest, load, require, seal, utc, write
from .drivers import driver_type, http_load, run_driver
from .environments import usage_face
from .kubernetes import Kubernetes
from .metrics import sample
from .plans import read_frozen, selected_cases
from . import scenarios
from .workloads import capacity_failure, hook, memory_evictions, owned, ready, render_owned, scheduling_failure, target


def preflight(environment, client):
    """Minimal drift check on the usage face only; capability conformance is sealed in the execution plan."""
    require(
        client.get("namespace", "kube-system")["metadata"]["uid"] == environment["cluster_uid"],
        "cluster identity changed",
    )
    virtual = set(usage_face(environment)["virtual_resources"])

    def physical_capacity(value):
        return {k: v for k, v in value.items() if k not in virtual}

    for expected in environment["nodes"]:
        node = client.get("node", expected["name"])
        require(node["metadata"]["uid"] == expected["uid"], "selected node identity changed")
        require(
            physical_capacity(node["status"].get("capacity", {})) == physical_capacity(expected["capacity"]),
            "node physical capacity changed",
        )


class Trial:
    def __init__(self, plan, environment, group, case, profile, directory, client=None):
        self.plan, self.environment, self.group, self.case, self.profile = plan, environment, group, case, profile
        self.directory = Path(directory)
        self.client = client or Kubernetes(environment.get("connection_ref"), environment["context"])
        self.usage = usage_face(environment)
        self.deployment = plan["workload"]["deployment"]
        self.measurement = plan["measurement"]
        self.replicas = case["replicas"]
        self.namespace = "cb-" + uuid.uuid4().hex[:16]
        self.owned_namespace = None
        self.samples, self.stop, self.sampler = [], threading.Event(), None
        self.pods, self.targets, self.created, self.cleanup = [], [], [], []

    # -- helpers -----------------------------------------------------------------
    def write(self, name, value):
        write(self.directory / name, value)

    def run_hook(self, spec, base, **options):
        return hook(
            spec,
            base,
            directory=self.directory,
            context_env=getattr(self.client, "env", None),
            namespace=self.namespace,
            context=self.client.context,
            **options,
        )

    def selector(self):
        return ("compute-bench/trial=" + self.namespace) if self.owned_namespace else self.deployment.get("selector")

    # -- stages ------------------------------------------------------------------
    def admit(self):
        """Resolve eligible nodes and refuse cases the frozen parameters cannot satisfy."""
        eligible = [n["name"] for n in self.environment["nodes"] if n["group"] == self.group]
        require(self.case.get("node_count", len(eligible)) <= len(eligible), "node step exceeds available group size")
        self.eligible = eligible[: self.case.get("node_count", len(eligible))]
        require(bool(self.eligible), "empty eligible node set")
        nodes = [n for n in self.environment["nodes"] if n["name"] in self.eligible]
        architectures = {n["node_info"].get("architecture") for n in nodes}
        self.architecture = next(iter(architectures)) if len(architectures) == 1 else None
        if isinstance(self.deployment.get("image"), dict):
            require(
                self.architecture in self.deployment["image"],
                "split node groups by architecture and freeze each architecture image",
            )
        scenarios.get(self.case["kind"]).pre_trial(self.case, nodes)

    def deploy(self):
        """Create an isolated namespace, run setup and submit the owned workload."""
        self.write("baseline.json", sample(self.environment, [], node_names=self.eligible))
        self.owned_namespace = self.client.create(
            {
                "apiVersion": "v1",
                "kind": "Namespace",
                "metadata": {"name": self.namespace, "labels": {"app.kubernetes.io/managed-by": "compute-bench"}},
            }
        )
        if hasattr(self.client, "wait_default_service_account"):
            account = self.client.wait_default_service_account(
                self.namespace, self.measurement.get("prepare_timeout_seconds", 300)
            )
            self.write("service-account.json", account)
        bindings = next(g for g in self.environment["node_groups"] if g["id"] == self.group).get("pod_labels", {})
        labels = {
            **self.environment["workload_labels"],
            **bindings,
            "compute-bench/group": self.group,
            "compute-bench/trial": self.namespace,
        }
        setup = self.run_hook(self.plan["workload"].get("setup", {"kind": "none"}), "")
        self.write("setup.json", setup)
        require(setup["status"] in ("passed", "not_required"), "pre-deployment setup failed")
        objects = render_owned(
            self.plan["workload"], self.namespace, self.eligible, labels, self.replicas, self.architecture
        )
        for index, obj in enumerate(objects):
            self.write(f"submitted-{index + 1}.json", obj)
            self.created.append(self.client.create(obj))

    def await_ready(self):
        started = time.monotonic()
        deadline = started + self.measurement.get("prepare_timeout_seconds", 300)
        grace = self.measurement.get("readiness_failure_grace_seconds", 0)
        next_check = started + grace
        pods = []
        while time.monotonic() < deadline:
            pods = self.client.get("pods", namespace=self.namespace, selector=self.selector())["items"]
            if len(pods) == self.replicas and all(ready(p) for p in pods):
                break
            if grace and time.monotonic() >= next_check:
                next_check = time.monotonic() + 5
                events = self.client.get("events", namespace=self.namespace)["items"]
                failure = scheduling_failure(pods, events, self.replicas, self.usage["policy_block_markers"])
                if failure:
                    self.record["scheduling_failure"] = failure
                    self.write("readiness-failure-pods.json", pods)
                    self.write("readiness-failure-events.json", events)
                    raise BenchError(f"Pod readiness blocked: {failure}")
            if any(p.get("status", {}).get("phase") in ("Failed", "Succeeded") for p in pods):
                raise BenchError("workload terminated before readiness")
            time.sleep(0.5)
        require(len(pods) == self.replicas and all(ready(p) for p in pods), "Pod readiness timeout")
        self.pods = pods
        self.targets = [target(p, self.deployment.get("port", 8080)) for p in pods]

    def attach_existing(self):
        """Read-only attachment: never scale, mutate or delete an existing workload."""
        if self.deployment.get("selector"):
            self.namespace = self.deployment["namespace"]
            self.pods = self.client.get("pods", namespace=self.namespace, selector=self.deployment["selector"])["items"]
            require(
                len(self.pods) == self.replicas and all(ready(p) for p in self.pods),
                "existing workload replica mismatch or not ready",
            )
            self.targets = [target(p, self.deployment.get("port", 8080)) for p in self.pods]
        else:
            self.targets = deepcopy(self.deployment["targets"])
            require(len(self.targets) == self.replicas, "existing targets differ from planned replica count")

    def prepare(self):
        require(
            all(not t.get("node") or t["node"] in self.eligible for t in self.targets),
            "workload scheduled outside eligible nodes",
        )
        self.write("pods-before.json", self.pods)
        self.write("targets.json", self.targets)
        self.record["ready_seconds"] = time.time() - self.started
        self.samples.append(sample(self.environment, self.targets))
        preparation = {}
        for obj in self.targets:
            preparation[obj["id"]] = {}
            for key in ("readiness", "prepare", "verify"):
                result = self.run_hook(self.plan["workload"].get(key, {"kind": "none"}), obj["url"])
                preparation[obj["id"]][key] = result
                self.write("preparation.json", preparation)
                require(result["status"] in ("passed", "not_required"), f"{key} failed for {obj['id']}")
        self.record["prepared_seconds"] = time.time() - self.started
        self.record["data_preparation_seconds"] = self.record["prepared_seconds"] - self.record["ready_seconds"]

    def converge(self):
        seconds = self.measurement.get("converge_seconds", 0)
        if seconds:
            time.sleep(seconds)
        self.record["converge_seconds"] = seconds
        if self.pods:
            current = self.client.get("pods", namespace=self.namespace, selector=self.selector())["items"]
            require(
                {p["metadata"]["uid"] for p in current} == {p["metadata"]["uid"] for p in self.pods},
                "pod identities changed during preparation",
            )
            self.write("pods-measurement-start.json", current)

    def collect_sample(self):
        started = time.monotonic()
        value = sample(self.environment, self.targets)
        value["collection_seconds"] = time.monotonic() - started
        self.samples.append(value)
        return value

    def start_monitor(self, *, first_sample=False):
        interval = self.measurement["sample_interval_seconds"]
        if first_sample:
            first = self.collect_sample()
            handshake = {
                "completed": time.time(),
                "pod_uids": {t["id"]: t["pod_uid"] for t in self.targets},
                "sample": first,
            }
            self.write("observer-ready.json", handshake)
            require(not first["errors"] and set(first["pods"]) == set(handshake["pod_uids"])
                    and set(first["nodes"]) == {t["node"] for t in self.targets}, "observer first sample incomplete")

        def monitoring():
            if first_sample and self.stop.wait(interval):
                return
            while not self.stop.is_set():
                started = time.monotonic()
                self.collect_sample()
                delay = interval - (time.monotonic() - started) if first_sample else interval
                self.stop.wait(max(0, delay))

        self.sampler = threading.Thread(target=monitoring, daemon=True)
        self.sampler.start()

    def read_stats(self, filename):
        spec = self.plan["workload"]["runtime_stats"]
        stats = {t["id"]: self.run_hook(spec, t["url"], timeout=10) for t in self.targets}
        self.write(filename, stats)
        require(all(s["status"] == "passed" for s in stats.values()), f"{filename}: runtime stats unavailable")
        return stats

    def measure(self):
        driver = self.plan["driver"]
        mode = driver_type(driver).warmup
        warmup = self.profile.get("warmup_seconds", 0)
        settings = {
            "qps": self.case["target_qps"],
            "scope": self.case["qps_scope"],
            "duration": self.profile["duration_seconds"],
        }
        verified_warmup = self.measurement.get("verify_warmup", False)
        if verified_warmup:
            self.start_monitor(first_sample=True)
            before = self.read_stats("workload-stats-prewarm.json")
        if warmup and mode == "separate":
            raw = http_load(self.targets, driver, **{**settings, "duration": warmup})
            if verified_warmup:
                self.write("warmup-requests.json", raw)
        if self.plan["workload"].get("runtime_stats"):
            start = self.read_stats("workload-stats-start.json")
        if verified_warmup:
            verify_warmup(self.plan, self.case, self.profile, self.targets, raw, before, start,
                          load(self.directory / "observer-ready.json"), list(self.samples))
        else:
            self.start_monitor()
        run_driver(
            self.targets,
            driver,
            self.directory / "requests.json",
            **settings,
            start_at=time.time() + 0.5,
            warmup=warmup if mode == "inline" else 0,
        )
        self.record["execution_status"] = "completed"
        self.record["measurement_seconds"] = self.profile["duration_seconds"]

    def capture(self):
        """Terminal evidence: samples, runtime stats, pods, logs, events and drift."""
        self.stop.set()
        if self.sampler:
            self.sampler.join(30)
        if self.targets:
            self.samples.append(sample(self.environment, self.targets))
        self.write("samples.json", self.samples)
        stats = self.plan["workload"].get("runtime_stats")
        if self.targets and stats:
            try:
                end = {t["id"]: hook(stats, t["url"], timeout=10) for t in self.targets}
                self.write("workload-stats-end.json", end)
                require(all(s["status"] == "passed" for s in end.values()), "runtime stats end failed")
                if (self.directory / "workload-stats-start.json").exists():
                    self.write(
                        "workload-qualification.json",
                        access_qualification(self.plan, load(self.directory / "workload-stats-start.json"), end),
                    )
            except Exception as error:
                self.record["execution_status"] = "incomplete"
                self.record["runtime_stats_error"] = str(error)
        try:
            final = (
                self.client.get("pods", namespace=self.namespace, selector=self.selector())["items"]
                if self.selector()
                else []
            )
            self.write("pods-after.json", final)
            # A completed driver is not a safe continuation signal after a restart/OOM.
            # Preserve terminal evidence and let stop_on_incomplete block later trials.
            if owned(self.deployment):
                unsafe = [
                    {
                        "pod": pod["metadata"]["name"],
                        "container": container["name"],
                        "restart_count": container.get("restartCount", 0),
                        "last_state": container.get("lastState", {}),
                        "state": container.get("state", {}),
                    }
                    for pod in final
                    for container in pod.get("status", {}).get("containerStatuses", [])
                    if container.get("restartCount", 0) > 0
                    or any(
                        container.get(key, {}).get("terminated", {}).get("reason") == "OOMKilled"
                        for key in ("state", "lastState")
                    )
                ]
                if unsafe:
                    self.record["execution_status"] = "incomplete"
                    self.record["safety_stop"] = unsafe
                    self.write("safety-stop.json", unsafe)
            if hasattr(self.client, "call"):
                for pod in final:
                    name = pod["metadata"]["name"]
                    try:
                        text = self.client.call(
                            "logs",
                            name,
                            "--namespace",
                            self.namespace,
                            "--all-containers=true",
                            "--timestamps=true",
                            "--tail=2000",
                            json_output=False,
                        )
                        (self.directory / (name + ".log")).write_text(text)
                    except Exception as error:
                        self.write(name + "-log-error.json", {"error": str(error)})
            events = self.client.get("events", namespace=self.namespace)["items"] if self.owned_namespace else []
            self.write("events.json", events)
            preflight(self.environment, self.client)
            failure = scheduling_failure(final, events, self.replicas, self.usage["policy_block_markers"])
            if failure == "policy_blocked":
                self.record["execution_status"] = "policy_blocked"
            elif capacity_failure(final, events, self.replicas):
                self.record["execution_status"] = "capacity_failed"
            elif owned(self.deployment):
                evicted = memory_evictions(self.pods, final, events, self.replicas)
                if evicted:
                    self.record["execution_status"] = "resource_failed"
                    self.write("memory-evictions.json", evicted)
        except Exception as error:
            self.record["capture_error"] = str(error)

    def release(self):
        """Delete only what this trial created, with UID preconditions, controllers first."""
        if self.owned_namespace:
            try:
                # Managed clusters may forbid deleting a namespace that still contains Pods.
                for obj in reversed(self.created):
                    self.client.delete_owned(obj)
                    self.cleanup.append({"uid": obj["metadata"]["uid"], "kind": obj["kind"], "deleted": True})
                self.client.delete_owned(self.owned_namespace)
                self.cleanup.append({"uid": self.owned_namespace["metadata"]["uid"], "deleted": True})
            except Exception as error:
                self.cleanup.append(
                    {"uid": self.owned_namespace["metadata"]["uid"], "deleted": False, "error": str(error)}
                )
        self.write("cleanup.json", self.cleanup)
        self.record["cleanup_incomplete"] = any(not item.get("deleted") for item in self.cleanup)

    # -- pipeline ----------------------------------------------------------------
    def run(self):
        self.directory.mkdir(parents=True, exist_ok=False)
        self.started = time.time()
        self.admit()
        self.record = {
            "id": self.directory.name,
            "environment": self.environment["id"],
            "group": self.group,
            "case": self.case,
            "profile": self.profile,
            "started": self.started,
            "namespace": self.namespace,
            "eligible_nodes": self.eligible,
            "execution_status": "running",
        }
        self.write("trial.json", self.record)
        self.write("environment.json", self.environment)
        self.write("plan.json", self.plan)
        try:
            cooldown = self.measurement.get("cooldown_seconds", 0)
            if cooldown:
                time.sleep(cooldown)
            self.record["cooldown_seconds"] = cooldown
            preflight(self.environment, self.client)
            if owned(self.deployment):
                self.deploy()
                self.await_ready()
            else:
                self.attach_existing()
            self.prepare()
            self.converge()
            self.measure()
        except Exception as error:
            self.record["execution_status"] = "incomplete"
            self.record["error"] = str(error)
        finally:
            capture_started = time.time()
            self.capture()
            self.release()
            self.record["ended"] = time.time()
            self.record["total_seconds"] = self.record["ended"] - self.started
            self.record["capture_cleanup_seconds"] = self.record["ended"] - capture_started
            self.write("trial.json", self.record)
        return self.record


def trial(plan, environment, group, case, profile, directory, *, client=None):
    return Trial(plan, environment, group, case, profile, directory, client).run()


def _node_locks(stack, environment):
    lock_root = (
        Path(os.environ["COMPUTE_BENCH_LOCK_DIR"])
        if os.environ.get("COMPUTE_BENCH_LOCK_DIR")
        else Path.home() / ".cache/compute-bench/locks"
    )
    for node in sorted(environment["nodes"], key=lambda n: n["uid"]):
        path = lock_root / (digest([environment["cluster_uid"], node["uid"]]) + ".lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = stack.enter_context(path.open("w"))
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BenchError("selected node is already under test") from error


RUN_FIELDS = {
    "schema_version",
    "plan_ref",
    "environment_refs",
    "profile",
    "case_selection",
    "case_filters",
    "stop_on_incomplete",
    "output",
    "seed",
}


def run(spec_path):
    spec_path = Path(spec_path).resolve()
    spec = load(spec_path)
    require(not set(spec) - RUN_FIELDS, "unknown run fields; freeze business parameters in the plan")
    require(
        not ({"workload", "driver", "scenarios", "acceptance", "measurement"} & set(spec)),
        "run configuration cannot override the frozen plan",
    )
    require(spec.get("schema_version") == 1, "unsupported run schema")
    frozen = read_frozen(spec_path.parent / spec["plan_ref"])
    plan = frozen["plan"]
    selected_cases(plan, spec.get("case_selection"), spec.get("case_filters"))
    require(type(spec.get("stop_on_incomplete", False)) is bool, "stop_on_incomplete must be a boolean")
    profile_name = spec.get("profile", "smoke")
    require(profile_name in plan["profiles"], "profile was not frozen in plan")
    profile = {**plan["profiles"][profile_name], "name": profile_name}
    output = (spec_path.parent / spec["output"]).resolve()
    output.mkdir(parents=True, exist_ok=False)
    write(output / "frozen-plan.json", frozen)
    write(output / "run.json", spec)
    index = []
    try:
        environments = [load(spec_path.parent / p) for p in spec["environment_refs"]]
        for environment in environments:
            with ExitStack() as locks:
                _node_locks(locks, environment)
                for group in environment["node_groups"]:
                    for round_number in range(1, profile["rounds"] + 1):
                        selected = selected_cases(plan, spec.get("case_selection"), spec.get("case_filters"))
                        if plan["measurement"].get("case_order", "random") == "ascending":
                            selected.sort(key=lambda c: (c["id"], c.get("node_count") or 0, c["replicas"]))
                        else:
                            random.Random(spec.get("seed", 0) + round_number).shuffle(selected)
                        for case in selected:
                            identity = f"trial-{len(index) + 1:04d}"
                            result = trial(plan, environment, group["id"], case, profile, output / "trials" / identity)
                            index.append(
                                {
                                    "path": "trials/" + identity,
                                    "round": round_number,
                                    "status": result["execution_status"],
                                }
                            )
                            write(output / "execution.json", {"schema_version": 1, "trials": index})
                            require(
                                not result.get("cleanup_incomplete"),
                                "owned resources were not released; stopping subsequent trials",
                            )
                            require(
                                not spec.get("stop_on_incomplete")
                                or result["execution_status"] in ("completed", "capacity_failed", "resource_failed"),
                                "trial is incomplete or policy-blocked; retain evidence and diagnose before continuing",
                            )
    except Exception as error:
        write(output / "run-error.json", {"error": str(error), "time": utc()})
        raise
    finally:
        write(output / "execution.json", {"schema_version": 1, "trials": index})
        seal(output)
    return output
