"""Strict configuration, quantities, subprocesses and immutable evidence."""

from __future__ import annotations

import hashlib
from ipaddress import ip_address
import json
import math
import os
from pathlib import Path
import re
import subprocess
from datetime import datetime, timezone


class BenchError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise BenchError(message)


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def positive(value):
    return finite(value) and value > 0


def load(path):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, f"duplicate JSON key: {key}")
            result[key] = value
        return result

    def invalid(value):
        raise BenchError(f"invalid JSON number: {value}")

    return json.loads(Path(path).read_text(), object_pairs_hook=pairs, parse_constant=invalid)


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    temporary.replace(path)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def url_ip_host(value):
    address = ip_address(value)
    return f"[{address}]" if address.version == 6 else str(address)


def exact_round_coverage(round_ids, expected):
    observed = list(round_ids)
    return (
        type(expected) is int
        and expected > 0
        and len(observed) == expected
        and all(type(round_id) is int for round_id in observed)
        and set(observed) == set(range(1, expected + 1))
    )


def relative_difference(a, b):
    return abs(a - b) / max(a, b) if max(a, b) > 0 else 0.0


def file_hash(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def utc():
    return datetime.now(timezone.utc).isoformat()


def quantity(value):
    """Kubernetes quantities: decimal SI and binary IEC have distinct meanings."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGTPE]i|[kKMGTPE]|m)?", str(value))
    require(match is not None, f"invalid quantity: {value}")
    unit = match[2] or ""
    if unit == "m":
        return float(match[1]) / 1000
    power = "KMGTPE".find(unit[0].upper()) + 1 if unit else 0
    return float(match[1]) * (1024 if unit.endswith("i") else 1000) ** power


def execute(argv, *, data=None, env=None, timeout=120):
    require(isinstance(argv, list) and all(isinstance(x, str) for x in argv), "command must be an argv array")
    try:
        process = subprocess.run(argv, input=data, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise BenchError(f"command failed: {argv[0]}: {error}") from error
    require(process.returncode == 0, f"{argv[0]} failed ({process.returncode}): {process.stderr[-2000:]}")
    return process.stdout


def connected_env(reference=None):
    result = os.environ.copy()
    if reference:
        require(reference in os.environ, f"missing connection environment variable: {reference}")
        result["KUBECONFIG"] = os.environ[reference]
    return result


def pointer(value, path):
    if path == "":
        return value
    require(path.startswith("/"), "JSON pointer must start with /")
    for token in path.split("/")[1:]:
        token = token.replace("~1", "/").replace("~0", "~")
        value = value[int(token)] if isinstance(value, list) else value[token]
    return value


def seal(directory):
    directory = Path(directory)
    require(not (directory / "manifest.json").exists(), "bundle is already sealed")
    files = {}
    for p in sorted(directory.rglob("*")):
        require(not p.is_symlink(), "symlinks are not evidence")
        if p.is_file():
            files[str(p.relative_to(directory))] = file_hash(p)
    write(directory / "manifest.json", {"schema_version": 1, "files": files})


def check_bundle(directory):
    directory = Path(directory).resolve()
    files = load(directory / "manifest.json")["files"]
    require(all(not p.is_symlink() for p in directory.rglob("*")), "symlinks are not evidence")
    actual = {
        str(p.relative_to(directory)) for p in directory.rglob("*") if p.is_file() and p != directory / "manifest.json"
    }
    require(actual == set(files), "bundle file set differs from manifest")
    for name, expected in files.items():
        p = directory / name
        require(not p.is_symlink() and p.resolve().is_relative_to(directory), "unsafe evidence path")
        require(file_hash(p) == expected, f"evidence hash mismatch: {name}")
    return files
