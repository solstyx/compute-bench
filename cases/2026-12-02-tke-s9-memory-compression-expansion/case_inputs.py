"""Case-only input sealing. Current templates are read only during prepare."""

from copy import deepcopy
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile

from compute_bench.common import digest, file_hash, load, require
from compute_bench.plans import read_plan, validate

PLAN_ID = "s9-java"
SCOPES = ("density-only", "full")
SOURCE_CASE = Path(__file__).resolve().parent
SOURCE_ROOT = SOURCE_CASE.parents[1]


def selection(inputs):
    return {"plan_id": PLAN_ID, "execution_scope": inputs["execution_scope"], "inputs_sha256": digest(inputs)}


def scenario(inputs, identifier):
    matches = [s for s in inputs["template"]["scenarios"] if s["id"] == identifier]
    require(len(matches) == 1, "expected one frozen " + identifier + " scenario")
    return deepcopy(matches[0])


def bound_plan(inputs, identifier):
    plan = deepcopy(inputs["template"])
    deployment = plan["workload"]["deployment"]
    require(deployment.pop("image_binding") is True, "expected an immutable image binding")
    deployment["image"] = inputs["workload_lock"]["image"]
    plan["scenarios"] = [scenario(inputs, identifier)]
    validate(plan, frozen=True)
    return plan


def runner_sources():
    paths = list((SOURCE_ROOT / "compute_bench").glob("*.py"))
    paths += [p for p in SOURCE_CASE.glob("*.py") if not p.name.startswith("test_")]
    return {str(p.relative_to(SOURCE_ROOT)): file_hash(p) for p in sorted(paths)}


def capture(case_dir, scope, compression_reference=None):
    require(scope in SCOPES, "unknown Java execution scope")
    require(scope == "density-only" or compression_reference is None, "full scope cannot import a prior reference")
    require(scope != "density-only" or compression_reference is not None,
            "density-only preparation requires an explicit private --compression-reference input")
    lock = load(case_dir / "workload-lock.json")
    require(set(lock) == {"schema_version", "image", "platform", "source", "source_sha256", "class_sha256"},
            "workload lock must contain only workload artifact identity")
    source = (case_dir / lock["source"]).resolve()
    require(source.is_relative_to(case_dir.resolve()) and source.is_file(), "invalid workload source")
    require("sha256:" + file_hash(source) == lock["source_sha256"], "Java source differs from the workload lock")
    inputs = {
        "schema_version": 1, "plan_id": PLAN_ID, "execution_scope": scope,
        "template": read_plan(case_dir / "plans/java.json"),
        "workload_lock": lock,
        "environment_contract": load(case_dir / "environment-contract.json"),
        "release": load(case_dir / "release.json"),
        "runner_sources": runner_sources(),
    }
    if scope == "density-only":
        reference = load(Path(compression_reference))
        require(reference.get("schema_version") == 1 and reference.get("attempt")
                and reference.get("archive_sha256") and reference.get("bundle_root_ref")
                and reference.get("replay_script_sha256") and reference.get("source_archive_sha256"),
                "incomplete private compression reference")
        inputs["compression_reference"] = reference
    require({s["id"] for s in inputs["template"]["scenarios"]} == {"equal-qps", "density"}, "unexpected Java scenarios")
    for identifier in ("equal-qps", "density"):
        bound_plan(inputs, identifier)
    return inputs


def seal_runner(inputs, output, case_dir):
    """Archive executable sources, case inputs and workload source, never private identities."""
    with output.open("xb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as zipped:
            with tarfile.open(fileobj=zipped, mode="w") as archive:
                for name, checksum in inputs["runner_sources"].items():
                    data = (SOURCE_ROOT / name).read_bytes()
                    require(hashlib.sha256(data).hexdigest() == checksum, "runner source changed during preparation")
                    member = tarfile.TarInfo(name)
                    member.size, member.mode, member.mtime = len(data), 0o644, 0
                    archive.addfile(member, io.BytesIO(data))
                prefix = str(SOURCE_CASE.relative_to(SOURCE_ROOT)) + "/"
                documents = {"plans/java.json": inputs["template"], "workload-lock.json": inputs["workload_lock"],
                             "environment-contract.json": inputs["environment_contract"], "release.json": inputs["release"]}
                payloads = {name: (json.dumps(value, indent=2) + "\n").encode() for name, value in documents.items()}
                source_name = inputs["workload_lock"]["source"]
                payloads[source_name] = (case_dir / source_name).read_bytes()
                require("sha256:" + hashlib.sha256(payloads[source_name]).hexdigest() == inputs["workload_lock"]["source_sha256"], "workload changed during preparation")
                for name, data in payloads.items():
                    member = tarfile.TarInfo(prefix + name)
                    member.size, member.mode, member.mtime = len(data), 0o644, 0
                    archive.addfile(member, io.BytesIO(data))
    inputs["runner_archive_sha256"] = file_hash(output)


def read_inputs(attempt):
    path = attempt / "frozen/case-inputs.json"
    require(path.is_file(), "missing sealed case inputs; use the batch's sealed runner, never current defaults")
    frozen = load(path)
    require(frozen.get("kind") == "FrozenCaseInputs" and frozen.get("schema_version") == 1, "unsupported sealed case inputs")
    inputs = frozen["inputs"]
    require(inputs.get("schema_version") == 1 and inputs.get("plan_id") == PLAN_ID
            and inputs.get("execution_scope") in SCOPES, "invalid sealed case identity")
    require(frozen["sha256"] == digest(inputs) and load(attempt / "selection.json") == selection(inputs),
            "sealed case input or selection hash mismatch")
    require(inputs["runner_sources"] == runner_sources(), "runner source drift; use the batch's sealed runner")
    require(file_hash(attempt / "artifacts/source.tar.gz") == inputs["runner_archive_sha256"], "sealed runner archive changed")
    return inputs