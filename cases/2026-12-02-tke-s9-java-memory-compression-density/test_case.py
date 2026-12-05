"""Offline regression for sealed Java inputs, environment contracts and explicit scopes."""

from base64 import b64encode
from copy import deepcopy
from hashlib import sha256
import io
import json
import os
import tarfile
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import case
import case_inputs
import density
import qualification
import sealed_reference
from test_environment import management_fixture
from compute_bench.common import BenchError, digest, file_hash, load


class JavaCaseTests(unittest.TestCase):
    def fixture(self, root):
        original = qualification.CASE
        for name in ("environment.json", "workload-lock.json", "environment-contract.json", "release.json",
                     "plans/java.json", "workload/ComputeWorkload.java"):
            destination = root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original / name, destination)
        management_fixture(root, load(root / "environment.json"))

    def private_reference(self, root):
        path = root / ".artifacts/private-reference.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schema_version": 1, "attempt": "fixture-prior", "archive_sha256": "a" * 64,
            "bundle_root_ref": "returned/run", "replay_script": "reports/replay.py",
            "replay_script_sha256": "b" * 64, "source_archive": "artifacts/source.tar.gz",
            "source_archive_sha256": "c" * 64, "replay_function": "main",
            "result_path": ["result", "equal_qps", "java"],
        }))
        return path

    def prepared(self, root, scope="density-only"):
        self.fixture(root)
        attempt = root / ".artifacts/attempts" / scope
        with patch.object(qualification, "CASE", root):
            reference = self.private_reference(root) if scope == "density-only" else None
            result = case.prepare(attempt, scope, reference)
        return attempt, result

    def test_only_java_items_and_arms_are_selected(self):
        self.assertEqual(qualification.ORDER, ("java-native-plain", "java-compressed"))
        self.assertEqual(density.ARMS, ("java-compressed", "java-amplified"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            inputs = case_inputs.capture(root, "full")
            self.assertEqual(len(case.density_items(inputs)), 20)
            self.assertTrue(all(item.startswith("java-") for item in case.density_items(inputs)))

    def test_non_java_item_is_rejected_before_reading_inputs(self):
        with self.assertRaisesRegex(BenchError, "only Java"):
            qualification.expected_plan(Path("."), "unsupported-compressed", {})

    def test_prepare_seals_twenty_or_twenty_two_steps_without_running(self):
        for scope, count in (("density-only", 20), ("full", 22)):
            with tempfile.TemporaryDirectory() as tmp, patch.object(qualification, "run") as run, patch.object(density.ladder, "run") as density_run:
                attempt, result = self.prepared(Path(tmp), scope)
                self.assertEqual(result["prepared_steps"], count)
                self.assertFalse(result["tests_started"])
                self.assertFalse(result["cloud_resources_created"])
                run.assert_not_called()
                density_run.assert_not_called()
                inputs = case_inputs.read_inputs(attempt)
                self.assertEqual(load(attempt / "selection.json"), case_inputs.selection(inputs))
                self.assertEqual(len(list((attempt / "specs").glob("*.json"))), count)
                self.assertEqual("compression_reference" in inputs, scope == "density-only")
                self.assertTrue((attempt / "artifacts/source.tar.gz").is_file())

    def test_environment_cli_is_read_only_and_needs_no_attempt(self):
        with patch("sys.argv", ["case.py", "environment"]), patch.object(case, "management_view", return_value={"cloud_calls": False}) as view, patch.object(qualification, "read_admission") as admission:
            self.assertEqual(case.main(), {"cloud_calls": False})
            view.assert_called_once_with(qualification.CASE)
            admission.assert_not_called()

    def test_run_wrapper_binds_authoritative_connection_before_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp)
            attempt, _ = self.prepared(root, "full")
            inputs = case_inputs.read_inputs(attempt)
            binding = inputs["environment_binding"]
            def dispatch(*args):
                self.assertEqual(os.environ[binding["connection_ref"]], str(root / binding["files"]["kubeconfig"]["path"]))
                return {"fixture": True}
            admission = {"cluster_uid": binding["cluster_uid"]}
            with patch.object(qualification, "CASE", root), patch.object(qualification, "read_admission", return_value=admission) as review, patch.object(case, "_run_one", side_effect=dispatch):
                self.assertEqual(case.run_one(attempt, "java-native-plain", admission), {"fixture": True})
                review.assert_called_once_with(attempt)
            self.assertNotIn(binding["connection_ref"], os.environ)

    def test_run_entry_rejects_unreviewed_admission_and_unknown_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attempt, _ = self.prepared(root, "full")
            binding = case_inputs.read_inputs(attempt)["environment_binding"]
            admission = {"cluster_uid": binding["cluster_uid"]}
            with patch.object(qualification, "read_admission", return_value=admission), patch.object(case, "_run_one") as dispatch:
                with self.assertRaisesRegex(BenchError, "admission differs"):
                    case.run_one(attempt, "java-native-plain", {**admission, "not_reviewed": True})
                with self.assertRaisesRegex(BenchError, "unknown or out-of-scope"):
                    case.run_one(attempt, "unknown-step", admission)
                dispatch.assert_not_called()

    def test_invalid_cli_step_arguments_fail_before_reading_admission(self):
        for action, extra in (("prepare", ["unexpected"]), ("next", ["unexpected"]),
                              ("compare", ["unexpected"]), ("run-one", []), ("verify-item", [])):
            with self.subTest(action=action), patch("sys.argv", ["case.py", action, "/fixture/batch", *extra]), patch.object(qualification, "read_admission") as admission, patch.object(case, "prepare") as prepare:
                with self.assertRaisesRegex(BenchError, "selection"):
                    case.main()
                admission.assert_not_called()
                prepare.assert_not_called()

    def test_incomplete_or_unsafe_private_reference_is_refused_before_preparation(self):
        for key, value in (("replay_function", None), ("replay_script", "../escape.py"),
                           ("source_archive", "/outside.tar.gz"), ("result_path", []),
                           ("archive_sha256", "not-a-digest")):
            with self.subTest(field=key), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.fixture(root)
                path = self.private_reference(root)
                reference = load(path)
                if value is None:
                    reference.pop(key)
                else:
                    reference[key] = value
                path.write_text(json.dumps(reference))
                attempt = root / ".artifacts/attempts/invalid-reference"
                with patch.object(qualification, "CASE", root), self.assertRaises(BenchError):
                    case.prepare(attempt, "density-only", path)
                self.assertFalse(attempt.exists())

    def test_density_only_requires_explicit_private_reference_before_preparation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            attempt = root / ".artifacts/attempts/missing-reference"
            with patch.object(qualification, "CASE", root), self.assertRaisesRegex(BenchError, "explicit private"):
                case.prepare(attempt, "density-only")
            self.assertFalse(attempt.exists())

    def test_full_scope_rejects_private_reference_without_importing_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            attempt = root / ".artifacts/attempts/full"
            with patch.object(qualification, "CASE", root), self.assertRaisesRegex(BenchError, "cannot import"):
                case.prepare(attempt, "full", self.private_reference(root))
            self.assertFalse(attempt.exists())

    def test_prepare_refuses_existing_attempt_without_modifying_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attempt, _ = self.prepared(root)
            before = file_hash(attempt / "selection.json")
            with patch.object(qualification, "CASE", root), self.assertRaisesRegex(BenchError, "already exists"):
                case.prepare(attempt, "full")
            self.assertEqual(file_hash(attempt / "selection.json"), before)

    def test_current_templates_and_contracts_do_not_change_frozen_assessment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attempt, _ = self.prepared(root)
            original = case_inputs.read_inputs(attempt)
            for name in ("plans/java.json", "environment-contract.json", "release.json", "workload-lock.json"):
                (root / name).write_text("{}")
            (root / ".artifacts/private-reference.json").write_text("{}")
            self.assertEqual(case_inputs.read_inputs(attempt), original)
            admission = {"images": {"java": original["workload_lock"]["image"]}}
            self.assertEqual(qualification.expected_plan(attempt, "java-compressed", admission)[1], case_inputs.bound_plan(original, "equal-qps"))
            self.assertEqual(density.step_values(attempt), list(range(4, 14)))

    def test_sealed_input_tampering_and_current_runner_drift_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            attempt, _ = self.prepared(Path(tmp))
            with patch.object(case_inputs, "runner_sources", return_value={}):
                with self.assertRaisesRegex(BenchError, "runner source drift"):
                    case_inputs.read_inputs(attempt)
            path = attempt / "frozen/case-inputs.json"
            value = load(path)
            value["inputs"]["execution_scope"] = "full"
            path.write_text(json.dumps(value))
            with self.assertRaisesRegex(BenchError, "hash mismatch"):
                case_inputs.read_inputs(attempt)

    def test_legacy_batch_requires_its_own_runner(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(BenchError, "missing sealed case inputs"):
            case_inputs.read_inputs(Path(tmp))

    def test_negative_same_batch_compression_is_reported_without_density(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bundles").mkdir()
            pair = {"language": "java", "pod_target_met": False, "metrics": {"pod_memory_p95": {"saved_ratio": 0.2}}}
            with patch.object(case, "read_inputs", return_value={"execution_scope": "full"}), patch.object(qualification, "compare", return_value=pair), patch.object(qualification, "compression_gate") as gate, patch.object(density, "capacity_result") as capacity:
                report = case.comparison_report(root, {})
                self.assertEqual(report["compression"], pair)
                self.assertEqual(report["density"]["status"], "not_started")
                gate.assert_not_called()
                capacity.assert_not_called()
                (root / "bundles/java-compressed-density-4").mkdir()
                with self.assertRaisesRegex(BenchError, "density ran before"):
                    case.comparison_report(root, {})

    def test_full_same_batch_testing_cannot_borrow_a_prior_pair(self):
        with patch.object(qualification, "read_inputs", return_value={"execution_scope": "full"}):
            with self.assertRaisesRegex(BenchError, "cannot borrow"):
                qualification.compression_gate(Path("."), {"execution_scope": "full", "compression_reference": {"status": "passed"}})

    def test_density_continuation_requires_a_reviewed_reference(self):
        with patch.object(qualification, "read_inputs", return_value={"execution_scope": "density-only"}), self.assertRaises(KeyError):
            qualification.compression_gate(Path("."), {"execution_scope": "density-only"})

    def test_workload_change_blocks_preparation_before_creating_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fixture(root)
            (root / "workload/ComputeWorkload.java").write_text("changed")
            attempt = root / ".artifacts/attempts/changed"
            with patch.object(qualification, "CASE", root), self.assertRaisesRegex(BenchError, "source differs"):
                case.prepare(attempt, "full")
            self.assertFalse(attempt.exists())

    def contract_fixture(self, root):
        self.fixture(root)
        inputs = case_inputs.capture(root, "full")
        contract = inputs["environment_contract"]
        components = {k: v["manifest"] for k, v in inputs["release"]["components"].items()}
        components.update(contract["component_overrides"])
        admission = {"component_digests": components, "addon_version": inputs["release"]["addon_version"],
                     "support_level": contract["support_level"], "node_uids": {}}
        raw_nodes = {}
        for index, name in enumerate(contract["test_nodes"].values()):
            uid = "fixture-uid-" + str(index)
            admission["node_uids"][name] = uid
            facts = {"node": {"metadata": {"name": name, "uid": uid}, "status": {"nodeInfo": {
                "kubeletVersion": "v1.34.1", "osImage": "TencentOS Server 3.1", "kernelVersion": "5.4.fixture",
                "operatingSystem": "linux", "architecture": "amd64"}}},
                "component_pod": {"metadata": {"uid": "component-" + uid}, "spec": {"nodeName": name},
                                  "status": {"containerStatuses": [{"name": k, "ready": True, "imageID": "containerd://" + v}
                                                                  for k, v in components.items()]}},
                "cgroup_version": 1, "cgroup_driver": "cgroupfs", "native_mode": "CXM", "runtime_compression": True}
            path = root / ("node-" + str(index) + ".json")
            path.write_text(json.dumps(facts))
            raw_nodes[name] = {"status": "passed", "evidence": path.name, "sha256": file_hash(path)}
        path = root / "contract.json"
        path.write_text(json.dumps({"nodes": raw_nodes}))
        admission["contract_evidence"] = {"status": "passed", "evidence": path.name, "sha256": file_hash(path)}
        return inputs, admission

    def test_environment_contract_is_consumed_not_just_declared(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs, admission = self.contract_fixture(root)
            qualification.check_contract(root, admission, inputs)
            for key, value in (("cgroup_version", 2), ("kernel_prefix", "6.1."), ("kubernetes_minor", "1.35")):
                changed = deepcopy(inputs)
                changed["environment_contract"][key] = value
                with self.assertRaises(BenchError):
                    qualification.check_contract(root, admission, changed)
            changed = deepcopy(inputs)
            changed["environment_contract"]["component_overrides"]["qos-agent"] = "sha256:" + "a" * 64
            with self.assertRaisesRegex(BenchError, "components differ"):
                qualification.check_contract(root, admission, changed)
            admission.pop("contract_evidence")
            with self.assertRaises(KeyError):
                qualification.check_contract(root, admission, inputs)

    def test_actual_component_image_drift_is_rejected_even_if_admission_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs, admission = self.contract_fixture(root)
            index_path = root / admission["contract_evidence"]["evidence"]
            index = load(index_path)
            record = next(iter(index["nodes"].values()))
            raw_path = root / record["evidence"]
            facts = load(raw_path)
            facts["component_pod"]["status"]["containerStatuses"][0]["imageID"] = "containerd://sha256:" + "b" * 64
            raw_path.write_text(json.dumps(facts))
            record["sha256"] = file_hash(raw_path)
            index_path.write_text(json.dumps(index))
            admission["contract_evidence"]["sha256"] = file_hash(index_path)
            with self.assertRaisesRegex(BenchError, "observed component containers"):
                qualification.check_contract(root, admission, inputs)

    def test_official_image_index_requires_digest_and_live_container_evidence(self):
        config = "sha256:" + "a" * 64
        manifest_bytes = json.dumps({"config": {"digest": config}}).encode()
        manifest = "sha256:" + sha256(manifest_bytes).hexdigest()
        index_bytes = json.dumps({"manifests": [
            {"platform": {"os": "linux", "architecture": "amd64"}, "digest": manifest}
        ]}).encode()
        official = {"index": "sha256:" + sha256(index_bytes).hexdigest()}
        ref = "registry.example/test@" + official["index"]
        status = {"ready": True, "imageID": ref, "containerID": "containerd://approved"}
        runtime = {"index_bytes_base64": b64encode(index_bytes).decode(),
                   "manifest_bytes_base64": b64encode(manifest_bytes).decode(),
                   "container_inspect": {"status": {"id": "approved", "state": "CONTAINER_RUNNING", "imageRef": ref}},
                   "image_inspect": {"status": {"id": config, "repoDigests": [ref]}}}
        qualification.check_component_image(status, manifest, "linux/amd64", official, runtime)
        with self.assertRaisesRegex(BenchError, "observed component containers"):
            qualification.check_component_image(status, manifest, "linux/amd64", official, None)
        with self.assertRaisesRegex(BenchError, "observed component containers"):
            qualification.check_component_image(status, manifest, "linux/amd64", None, runtime)
        runtime["container_inspect"]["status"]["id"] = "other-container"
        with self.assertRaisesRegex(BenchError, "observed component containers"):
            qualification.check_component_image(status, manifest, "linux/amd64", official, runtime)

    def test_private_reference_stays_inside_the_single_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            current_case = Path(tmp) / "cases/current-case"
            current = current_case / ".artifacts/attempts/current"
            prior = current_case / ".artifacts/attempts/prior"
            prior.mkdir(parents=True)
            with patch.object(qualification, "CASE", current_case):
                self.assertEqual(qualification.reference_attempt(".artifacts/attempts/prior", "prior", current), prior)
                for ref, name in ((".artifacts/attempts/current", "current"),
                                  ("../another-case/.artifacts/attempts/prior", "prior"),
                                  ("../../outside/.artifacts/attempts/prior", "prior"),
                                  ("raw/prior", "prior"), (".artifacts/attempts/prior", "different")):
                    with self.subTest(ref=ref), self.assertRaisesRegex(BenchError, "invalid reference attempt"):
                        qualification.reference_attempt(ref, name, current)

    def test_historical_view_uses_original_name_without_links_or_original_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attempt = root / "current-case/.artifacts/attempts/prior"
            attempt.mkdir(parents=True)
            original = attempt / "evidence.json"
            original.write_text("frozen original")
            scratch = root / "scratch"
            scratch.mkdir()
            view = sealed_reference.reference_view(attempt, scratch, "archived-fixture")
            self.assertEqual(view.parents[2].name, "archived-fixture")
            copied = view / original.name
            self.assertNotEqual(copied.stat().st_ino, original.stat().st_ino)
            copied.write_text("scratch mutation")
            self.assertEqual(original.read_text(), "frozen original")
            for name in ("../escape", ".", ".."):
                with self.assertRaisesRegex(ValueError, "unsafe archived case name"):
                    sealed_reference.reference_view(attempt, scratch, name)

    def test_replay_timeout_cleans_parent_owned_scratch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "replay.py").write_text("fixture")
            with tarfile.open(root / "source.tar.gz", "w:gz") as archive:
                payload = b"# synthetic archived source"
                member = tarfile.TarInfo("cases/archived-fixture/qualification.py")
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
            reference = {"replay_script": "replay.py", "replay_script_sha256": file_hash(root / "replay.py"),
                         "source_archive": "source.tar.gz", "source_archive_sha256": file_hash(root / "source.tar.gz"),
                         "replay_function": "main", "result_path": ["pair"]}
            before = file_hash(root / "replay.py")
            with patch.object(sealed_reference.subprocess, "run", side_effect=sealed_reference.subprocess.TimeoutExpired("fixture", 300)) as run:
                with self.assertRaisesRegex(BenchError, "timed out"):
                    sealed_reference.replay_reference(root, reference)
                self.assertFalse(Path(run.call_args.args[0][-2]).exists())
            self.assertEqual(file_hash(root / "replay.py"), before)

    def test_reference_script_is_pinned_before_starting_isolated_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "replay.py").write_text("fixture")
            with tarfile.open(root / "source.tar.gz", "w:gz") as archive:
                payload = b"# synthetic archived source"
                member = tarfile.TarInfo("cases/archived-fixture/qualification.py")
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
            reference = {"replay_script": "replay.py", "replay_script_sha256": file_hash(root / "replay.py"),
                         "source_archive": "source.tar.gz", "source_archive_sha256": file_hash(root / "source.tar.gz"),
                         "replay_function": "main", "result_path": ["pair"]}
            result = {"pod_target_met": True}
            with patch.object(sealed_reference.subprocess, "run") as run:
                run.return_value.returncode = 0
                run.return_value.stdout = json.dumps({"pair": result})
                self.assertEqual(sealed_reference.replay_reference(root, reference), result)
                self.assertIn("-B", run.call_args.args[0])
                self.assertEqual(run.call_args.args[0][-1], "archived-fixture")
                self.assertFalse(Path(run.call_args.args[0][-2]).exists())
                (root / "replay.py").write_text("drift")
                with self.assertRaisesRegex(BenchError, "changed"):
                    sealed_reference.replay_reference(root, reference)
                self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
