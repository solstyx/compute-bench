"""Replay pinned prior evidence in an isolated process with its own sealed rules."""

import inspect
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tarfile

from compute_bench.common import file_hash, require


def archived_case_name(archive):
    """Discover the original case identity from the pinned archive, never a current alias."""
    with tarfile.open(archive) as source:
        members = source.getmembers()
    require(all(not Path(m.name).is_absolute() and ".." not in Path(m.name).parts
                and (m.isdir() or m.isfile()) for m in members), "unsafe sealed source archive")
    names = {Path(m.name).parts[1] for m in members
             if m.isfile() and len(Path(m.name).parts) == 3
             and Path(m.name).parts[0] == "cases" and Path(m.name).parts[2] == "qualification.py"}
    require(len(names) == 1, "sealed source must identify exactly one original case")
    return names.pop()


def reference_view(attempt, scratch, case_name):
    """Copy, do not link, old inputs into a disposable original-layout view."""
    from pathlib import Path
    import shutil

    attempt, scratch = Path(attempt).resolve(), Path(scratch).resolve()
    if not case_name or Path(case_name).name != case_name or case_name in (".", ".."):
        raise ValueError("unsafe archived case name")
    if scratch.is_relative_to(attempt) or not attempt.is_dir() or any(p.is_symlink() for p in attempt.rglob("*")):
        raise ValueError("reference inputs must be ordinary archived files")
    view = scratch / "workspace/cases" / case_name / ".artifacts/attempts" / attempt.name
    view.parent.mkdir(parents=True, exist_ok=True)
    # copy2 creates separate inodes: even a scratch write cannot change an original.
    shutil.copytree(attempt, view, copy_function=shutil.copy2)
    return view


# The wrapper calls a pinned replay function, never its report-writing CLI. Its
# disposable view preserves the old CASE.name without a second permanent case.
REPLAY = r'''
import json, os, runpy, sys, tempfile
from pathlib import Path
batch, script_name, function, scratch, case_name = sys.argv[1:]
batch = Path(batch).resolve()
allowed = Path(scratch).resolve()
tempfile.tempdir = str(allowed)
def audit(event, args):
    if event.startswith("socket.") or event in ("subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "pty.spawn"):
        raise RuntimeError("sealed reference replay is offline: " + event)
    if event == "open":
        path, mode, flags = args
        writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)))
        if writing and not isinstance(path, int) and not Path(os.fsdecode(path)).resolve().is_relative_to(allowed):
            raise RuntimeError("sealed reference replay forbids writing outside scratch")
    if event in ("os.rename", "os.remove", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.utime", "os.truncate", "os.setxattr", "os.removexattr", "shutil.rmtree"):
        for path in (args[:2] if event == "os.rename" else args[:1]):
            if isinstance(path, (str, bytes)) and not Path(os.fsdecode(path)).resolve().is_relative_to(allowed):
                raise RuntimeError("sealed reference replay forbids mutation outside scratch")
    if event in ("os.link", "os.symlink"):
        raise RuntimeError("sealed reference replay forbids linked views")
os.chdir(allowed)
sys.addaudithook(audit)
batch = reference_view(batch, allowed, case_name)
sys.argv = [str(batch / script_name)]
module = runpy.run_path(sys.argv[0], run_name="sealed_reference")
result = module[function]()
origins = [getattr(sys.modules[name], "__file__", None) for name in ("qualification", "compute_bench.results") if name in sys.modules]
assert len(origins) == 2 and all(p and Path(p).resolve().is_relative_to(allowed) for p in origins), "reference loaded current rules"
print(json.dumps(result))
'''


def replay_reference(attempt, reference):
    attempt = Path(attempt).resolve()
    for field in ("replay_script", "source_archive"):
        path = (attempt / reference[field]).resolve()
        require(path.is_relative_to(attempt) and path.is_file(), "reference path must stay inside its batch")
        require(file_hash(path) == reference[field + "_sha256"], "pinned reference " + field + " changed")
    case_name = archived_case_name(attempt / reference["source_archive"])
    # The parent owns scratch: timeout/child termination still cleans the view.
    with tempfile.TemporaryDirectory(prefix="compute-bench-sealed-reference-") as scratch:
        try:
            completed = subprocess.run(
                [sys.executable, "-B", "-c", inspect.getsource(reference_view) + "\n" + REPLAY,
                 str(attempt), reference["replay_script"], reference["replay_function"], scratch, case_name],
                capture_output=True, text=True, timeout=300,
            )
        except subprocess.TimeoutExpired:
            require(False, "sealed reference replay timed out; temporary view cleaned, original evidence unchanged")
    require(completed.returncode == 0, "sealed reference replay failed: " + completed.stderr.strip())
    result = json.loads(completed.stdout)
    for key in reference["result_path"]:
        result = result[key]
    require(isinstance(result, dict) and result.get("pod_target_met"), "reference compression pair did not meet its frozen gate")
    return result
