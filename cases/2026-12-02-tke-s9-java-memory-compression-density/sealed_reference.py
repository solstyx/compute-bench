"""Replay pinned prior evidence in an isolated process with its own sealed rules."""

import json
from pathlib import Path
import subprocess
import sys

from compute_bench.common import file_hash, require

# This wrapper calls a pinned, reviewed replay function, never its report-writing CLI.
REPLAY = r'''
import json, os, runpy, sys, tempfile
from pathlib import Path
batch, script_name, function = sys.argv[1:]
batch = Path(batch).resolve()
with tempfile.TemporaryDirectory(prefix="compute-bench-sealed-reference-") as scratch:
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
        if event in ("os.rename", "os.remove", "os.rmdir", "os.mkdir", "shutil.rmtree"):
            for path in (args[:2] if event == "os.rename" else args[:1]):
                if isinstance(path, (str, bytes)) and Path(os.fsdecode(path)).is_absolute() and not Path(os.fsdecode(path)).resolve().is_relative_to(allowed):
                    raise RuntimeError("sealed reference replay forbids mutation outside scratch")
    sys.addaudithook(audit)
    sys.argv = [str(batch / script_name)]
    module = runpy.run_path(sys.argv[0], run_name="sealed_reference")
    result = module[function]()
    origins = [getattr(sys.modules[name], "__file__", None) for name in ("qualification", "compute_bench.results") if name in sys.modules]
    assert len(origins) == 2 and all(p and Path(p).resolve().is_relative_to(allowed) for p in origins), "reference loaded current rules"
    print(json.dumps(result))
'''


def replay_reference(attempt, reference):
    for field in ("replay_script", "source_archive"):
        path = (attempt / reference[field]).resolve()
        require(path.is_relative_to(attempt) and path.is_file(), "reference path must stay inside its batch")
        require(file_hash(path) == reference[field + "_sha256"], "pinned reference " + field + " changed")
    completed = subprocess.run(
        [sys.executable, "-B", "-c", REPLAY, str(attempt), reference["replay_script"], reference["replay_function"]],
        capture_output=True, text=True, timeout=300,
    )
    require(completed.returncode == 0, "sealed reference replay failed: " + completed.stderr.strip())
    result = json.loads(completed.stdout)
    for key in reference["result_path"]:
        result = result[key]
    require(isinstance(result, dict) and result.get("pod_target_met"), "reference compression pair did not meet its frozen gate")
    return result
