"""Synthetic offline regressions for single-case management; no cloud access."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import case_environment as management
from compute_bench.common import BenchError, load


def management_fixture(root, environment):
    """Create only synthetic private inputs; never copy real states or credentials."""
    root = Path(root)
    main = ".artifacts/attempts/fixture-main/iac/infra/terraform.tfstate"
    driver = ".artifacts/attempts/fixture-driver/iac/infra/terraform.tfstate"
    index = {"cluster_id": "fixture-cluster", "cluster_uid": "fixture-cluster-uid",
             "driver_instance_id": "fixture-driver", "main_state": main, "driver_state": driver,
             "main_variables": ".environment/private.tfvars.json", "kubeconfig": ".environment/kubeconfig",
             "ssh_key": ".environment/ssh-key"}
    resources = [{"type": "tencentcloud_kubernetes_cluster", "name": "this",
                  "instances": [{"attributes": {"id": index["cluster_id"]}}]}]
    for group in environment["node_groups"]:
        kind = "tencentcloud_kubernetes_native_node_pool" if group["kind"] == "native" else "tencentcloud_kubernetes_node_pool"
        resources.append({"type": kind, "name": group["id"].replace("-", "_"),
                          "instances": [{"attributes": {"id": "fixture-pool-" + group["id"], "cluster_id": index["cluster_id"]}}]})
    documents = {management.INDEX: index,
                 main: {"lineage": "fixture-main-lineage", "serial": 1, "resources": resources,
                        "outputs": {"cluster_id": {"value": index["cluster_id"]}}},
                 driver: {"lineage": "fixture-driver-lineage", "serial": 2,
                          "resources": [{"type": "tencentcloud_instance", "name": "driver",
                                         "instances": [{"attributes": {"id": index["driver_instance_id"]}}]}],
                          "outputs": {"driver_id": {"value": index["driver_instance_id"]}}},
                 index["main_variables"]: {"ssh_public_key_path": "/fixture/previous/key.pub"},
                 ".environment/inspected-environment.json": {"id": environment["id"], "context": "fixture-context",
                                                             "cluster_uid": index["cluster_uid"]},
                 str(Path(main).parent / "main.tf.json"): {},
                 str(Path(main).parent.parent / "environment.json"): environment,
                 str(Path(driver).parent / "main.tf.json"): {}}
    for name, value in documents.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        path.chmod(0o600)
    for name in (index["kubeconfig"], index["ssh_key"], index["ssh_key"] + ".pub"):
        (root / name).write_text("synthetic fixture, not a credential")
        (root / name).chmod(0o600)
    for name in ("variables.tf", ".terraform.lock.hcl"):
        path = root / Path(main).parent / name
        path.write_text("# synthetic IaC fixture")
    return index


class EnvironmentTests(unittest.TestCase):
    def fixture(self, root):
        environment = {"source": "existing", "id": "fixture", "connection_ref": "CB_FIXTURE_KUBECONFIG",
                       "node_groups": [{"kind": "native", "id": "compressed"}, {"kind": "ordinary", "id": "plain"}]}
        (root / "environment.json").write_text(json.dumps(environment))
        return management_fixture(root, environment)

    def test_single_case_paths_and_state_identity_are_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            binding = management.capture_binding(root)
            self.assertEqual(binding["path_base"], "case-root")
            self.assertEqual(len(binding["states"]["main_state"]["resources"]), 3)
            self.assertEqual(management.verify_binding(root, binding)["kubeconfig"], root / ".environment/kubeconfig")
            self.assertNotIn("synthetic fixture", json.dumps(binding))
            with self.assertRaisesRegex(BenchError, "admission cluster"):
                management.verify_binding(root, binding, {"cluster_uid": "different"})

    def test_all_iac_files_and_provider_lock_are_frozen(self):
        for name in ("variables.tf", ".terraform.lock.hcl", "additional.tf"):
            with self.subTest(file=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                index = self.fixture(root)
                binding = management.capture_binding(root)
                path = (root / index["main_state"]).parent / name
                if name != "additional.tf":
                    self.assertIn("main_iac:" + name, binding["files"])
                path.write_text("# changed or newly introduced IaC")
                with self.assertRaisesRegex(BenchError, "binding drift"):
                    management.verify_binding(root, binding)

    def test_same_pool_count_with_different_pool_names_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = self.fixture(root)
            path = root / index["main_state"]
            state = load(path)
            state["resources"][1]["name"] = "unrelated_pool"
            path.write_text(json.dumps(state))
            with self.assertRaisesRegex(BenchError, "managed node pools differ"):
                management.capture_binding(root)

    def test_missing_and_empty_authoritative_state_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = self.fixture(root)
            state = root / index["main_state"]
            state.unlink()
            with self.assertRaisesRegex(BenchError, "missing or unsafe"):
                management.capture_binding(root)
            state.write_text(json.dumps({"lineage": "fixture", "serial": 0, "resources": []}))
            with self.assertRaisesRegex(BenchError, "empty authoritative state"):
                management.capture_binding(root)

    def test_wrong_owner_and_changed_inputs_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            binding = management.capture_binding(root)
            path = root / management.INDEX
            index = load(path)
            index["driver_instance_id"] = "another-driver"
            path.write_text(json.dumps(index))
            with self.assertRaisesRegex(BenchError, "ownership identity"):
                management.capture_binding(root)
            index["driver_instance_id"] = binding["driver_instance_id"]
            path.write_text(json.dumps(index))
            (root / binding["files"]["ssh_key"]["path"]).write_text("changed fixture")
            with self.assertRaisesRegex(BenchError, "binding drift"):
                management.verify_binding(root, binding)

    def test_escaping_and_linked_paths_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            for value in ("../another-case/.environment/kubeconfig", "/tmp/kubeconfig"):
                with self.assertRaisesRegex(BenchError, "relative to the case root"):
                    management.private_path(root, value)
            link = root / ".environment/linked"
            link.symlink_to(root / ".environment/kubeconfig")
            with self.assertRaisesRegex(BenchError, "missing or unsafe"):
                management.private_path(root, ".environment/linked")

    def test_run_connection_is_scoped_and_wrong_override_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp)
            self.fixture(root)
            binding = management.capture_binding(root)
            admission = {"cluster_uid": binding["cluster_uid"]}
            os.environ["KUBECONFIG"] = "previous"
            with management.bound_connection(root, binding, admission):
                self.assertEqual(os.environ[binding["connection_ref"]], str(root / ".environment/kubeconfig"))
                self.assertEqual(os.environ["KUBECONFIG"], os.environ[binding["connection_ref"]])
            self.assertNotIn(binding["connection_ref"], os.environ)
            self.assertEqual(os.environ["KUBECONFIG"], "previous")
            os.environ[binding["connection_ref"]] = "/wrong/kubeconfig"
            with self.assertRaisesRegex(BenchError, "differs from authoritative kubeconfig"):
                with management.bound_connection(root, binding, admission):
                    self.fail("incorrect connection must not be used")

    def test_management_view_reuses_state_and_overrides_stale_key_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = self.fixture(root)
            before = (root / index["main_variables"]).read_bytes()
            view = management.management_view(root)
            self.assertFalse(view["provisioning_enabled"])
            self.assertFalse(view["cloud_calls"])
            self.assertEqual(view["terraform"]["main"]["state"], str(root / index["main_state"]))
            self.assertEqual(view["terraform"]["main"]["variable_overrides"]["ssh_public_key_path"], str(root / ".environment/ssh-key.pub"))
            self.assertEqual((root / index["main_variables"]).read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
