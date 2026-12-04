"""Case-only, read-only access to the single authoritative private environment.

Paths are relative to the case root, not the ownership file's directory. No
provisioning, state copy, initialization, or cloud call is performed here.
"""

from contextlib import contextmanager
import os
from pathlib import Path

from compute_bench.common import digest, file_hash, load, require

INDEX = ".environment/ownership.json"
PATH_FIELDS = ("main_state", "main_variables", "driver_state", "kubeconfig", "ssh_key")


def private_path(case_dir, value):
    root, relative = Path(case_dir).resolve(), Path(value)
    require(not relative.is_absolute() and ".." not in relative.parts
            and relative.parts and relative.parts[0] in (".artifacts", ".environment"),
            "environment path must be relative to the case root and private")
    path = root / relative
    require(not any(p.is_symlink() for p in (path, *path.parents) if p.is_relative_to(root))
            and path.resolve().is_relative_to(root) and path.is_file() and path.stat().st_size > 0,
            "missing or unsafe authoritative environment file: " + str(relative))
    return path


def state_identity(path):
    state = load(path)
    require(isinstance(state.get("lineage"), str) and state["lineage"]
            and type(state.get("serial")) is int and state["serial"] >= 0,
            "missing authoritative state lineage or serial; never initialize empty state")
    resources = []
    for resource in state.get("resources", []):
        if resource.get("mode", "managed") != "managed":
            continue
        for instance in resource.get("instances", []):
            attributes = instance.get("attributes", {})
            require(attributes.get("id") and not instance.get("deposed"), "invalid or deposed managed resource")
            resources.append({"module": resource.get("module"), "type": resource["type"],
                              "name": resource["name"], "index": instance.get("index_key"),
                              "id": attributes["id"], "cluster_id": attributes.get("cluster_id")})
    require(resources, "empty authoritative state; never initialize or rebuild")
    return {"lineage": state["lineage"], "serial": state["serial"], "resources": resources}


def capture_binding(case_dir):
    """Validate and fingerprint private management inputs without exposing credentials."""
    case_dir = Path(case_dir).resolve()
    index_path = private_path(case_dir, INDEX)
    index = load(index_path)
    require(all(index.get(k) for k in (*PATH_FIELDS, "cluster_id", "cluster_uid", "driver_instance_id")),
            "incomplete authoritative ownership index")
    paths = {key: private_path(case_dir, index[key]) for key in PATH_FIELDS}
    require(paths["main_state"] != paths["driver_state"], "main and driver state must be distinct")
    paths["ssh_public_key"] = private_path(case_dir, index["ssh_key"] + ".pub")
    paths["inspected_environment"] = private_path(case_dir, ".environment/inspected-environment.json")
    for role in ("main", "driver"):
        workdir = paths[role + "_state"].parent
        paths[role + "_iac"] = private_path(case_dir, str((workdir / "main.tf.json").relative_to(case_dir)))
        # Include the complete live IaC file set: additions, removals and lock drift
        # must change the binding, not just edits to main.tf.json.
        for candidate in sorted(workdir.iterdir()):
            if candidate.name != "main.tf.json" and (candidate.name.endswith((".tf", ".tf.json"))
                                                       or candidate.name == ".terraform.lock.hcl"):
                paths[role + "_iac:" + candidate.name] = private_path(case_dir, str(candidate.relative_to(case_dir)))
    paths["main_environment"] = private_path(case_dir, str((paths["main_state"].parent.parent / "environment.json").relative_to(case_dir)))
    identities = {key: state_identity(paths[key]) for key in ("main_state", "driver_state")}
    main = identities["main_state"]["resources"]
    driver = identities["driver_state"]["resources"]
    clusters = [r["id"] for r in main if r["type"] == "tencentcloud_kubernetes_cluster"]
    drivers = [r["id"] for r in driver if r["type"] == "tencentcloud_instance"]
    require(clusters == [index["cluster_id"]] and drivers == [index["driver_instance_id"]],
            "ownership identity differs from authoritative state")
    require(all(not r["cluster_id"] or r["cluster_id"] == index["cluster_id"] for r in main),
            "managed resource belongs to another cluster")
    for key, output, expected in (("main_state", "cluster_id", index["cluster_id"]),
                                  ("driver_state", "driver_id", index["driver_instance_id"])):
        require(load(paths[key]).get("outputs", {}).get(output, {}).get("value") == expected,
                "state output differs from ownership identity")
    environment = load(case_dir / "environment.json")
    inspected = load(paths["inspected_environment"])
    require(environment["source"] == "existing" and environment.get("connection_ref")
            and inspected["id"] == environment["id"] and inspected["cluster_uid"] == index["cluster_uid"],
            "management snapshot differs from the existing environment")
    expected_pools = {"tencentcloud_kubernetes_native_node_pool": sum(g["kind"] == "native" for g in environment["node_groups"]),
                      "tencentcloud_kubernetes_node_pool": sum(g["kind"] == "ordinary" for g in environment["node_groups"])}
    require(all(sum(r["type"] == kind for r in main) == count for kind, count in expected_pools.items())
            and all({r["name"] for r in main if r["type"] == kind}
                    == {g["id"].replace("-", "_") for g in environment["node_groups"]
                        if (g["kind"] == "native") == (kind == "tencentcloud_kubernetes_native_node_pool")}
                    for kind in expected_pools),
            "managed node pools differ from the full environment resource set")
    files = {key: {"path": str(path.relative_to(case_dir)), "sha256": file_hash(path)} for key, path in paths.items()}
    files["ownership"] = {"path": INDEX, "sha256": file_hash(index_path)}
    return {"schema_version": 1, "path_base": "case-root", "cluster_id": index["cluster_id"],
            "cluster_uid": index["cluster_uid"], "driver_instance_id": index["driver_instance_id"],
            "connection_ref": environment["connection_ref"], "context": inspected["context"], "environment_sha256": digest(environment),
            "states": identities, "files": files}


def verify_binding(case_dir, binding, admission=None):
    require(binding.get("schema_version") == 1 and binding.get("path_base") == "case-root",
            "missing sealed authoritative environment binding")
    require(capture_binding(case_dir) == binding, "authoritative environment binding drift; prepare a new approved batch")
    if admission is not None:
        require(admission["cluster_uid"] == binding["cluster_uid"], "admission cluster differs from management ownership")
    return {key: private_path(case_dir, value["path"]) for key, value in binding["files"].items()}


@contextmanager
def bound_connection(case_dir, binding, admission):
    """Bind only this run's process environment; never silently use another kubeconfig."""
    paths = verify_binding(case_dir, binding, admission)
    reference = binding["connection_ref"]
    if reference in os.environ:
        require(Path(os.environ[reference]).resolve() == paths["kubeconfig"],
                "connection environment variable differs from authoritative kubeconfig")
    previous = {key: os.environ.get(key) for key in (reference, "KUBECONFIG")}
    try:
        os.environ[reference] = os.environ["KUBECONFIG"] = str(paths["kubeconfig"])
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def management_view(case_dir):
    """Read-only CLI view. Working directories retain their one existing state."""
    binding = capture_binding(case_dir)
    paths = {key: private_path(case_dir, value["path"]) for key, value in binding["files"].items()}
    main_dir, driver_dir = paths["main_state"].parent, paths["driver_state"].parent
    require((main_dir / "main.tf.json").is_file() and (main_dir.parent / "environment.json").is_file()
            and (driver_dir / "main.tf.json").is_file(), "missing authoritative IaC working directory")
    return {"path_base": "case-root", "cluster_id": binding["cluster_id"], "cluster_uid": binding["cluster_uid"],
            "driver_instance_id": binding["driver_instance_id"], "connection_ref": binding["connection_ref"],
            "kubeconfig": str(paths["kubeconfig"]), "ssh_key": str(paths["ssh_key"]),
            "terraform": {"main": {"working_directory": str(main_dir), "state": str(paths["main_state"]),
                                    "variables": str(paths["main_variables"]),
                                    "variable_overrides": {"ssh_public_key_path": str(paths["ssh_public_key"])},
                                    **binding["states"]["main_state"]},
                          "driver": {"working_directory": str(driver_dir), "state": str(paths["driver_state"]),
                                      **binding["states"]["driver_state"]}},
            "provisioning_enabled": False, "cloud_calls": False}
