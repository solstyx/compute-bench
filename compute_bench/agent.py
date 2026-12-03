"""Read-only Linux node/cgroup collector, also runnable as a standalone script."""

from __future__ import annotations

import argparse
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit


def pairs(path):
    try:
        result = {}
        for line in Path(path).read_text().splitlines():
            fields = line.replace(":", "").split()
            if len(fields) >= 2:
                try:
                    result[fields[0]] = float(fields[1]) * (1024 if len(fields) > 2 and fields[2] == "kB" else 1)
                except ValueError:
                    continue
        return result
    except (OSError, ValueError):
        return {}


def scalar(path):
    try:
        text = Path(path).read_text().strip()
        return None if text == "max" else float(text)
    except (OSError, ValueError):
        return None


def pressure(path):
    try:
        return {
            line.split()[0]: {key: float(value) for key, value in (field.split("=", 1) for field in line.split()[1:])}
            for line in Path(path).read_text().splitlines()
        }
    except (OSError, ValueError):
        return None


@lru_cache(maxsize=4096)
def _locate(root, uid):
    normalized = uid.replace("-", "_")
    for directory, names, _ in os.walk(root):
        for name in names:
            if name.endswith("pod" + uid) or name.endswith("pod" + normalized + ".slice"):
                return Path(directory) / name
    # A Pod may be discovered before its cgroup exists. Cache only successes.
    raise FileNotFoundError(uid)


def locate(root, uid):
    try:
        return _locate(root, uid)
    except FileNotFoundError:
        return None


def pod_metrics(cgroup, uid):
    root = Path(cgroup)
    v2 = (root / "cgroup.controllers").exists()
    memory_root = root if v2 else root / "memory"
    directory = locate(memory_root, uid)
    if directory is None:
        return {"error": "pod cgroup not found", "pod_uid": uid}
    stat = pairs(directory / "memory.stat")
    events = pairs(directory / ("memory.events" if v2 else "memory.oom_control"))
    cpu = pairs(directory / "cpu.stat") if v2 else {}
    cpu_dir = directory if v2 else locate(root / "cpuacct", uid)
    if not v2 and cpu_dir is None:
        cpu_dir = locate(root / "cpu,cpuacct", uid)
    usage = cpu.get("usage_usec")
    current = scalar(directory / ("memory.current" if v2 else "memory.usage_in_bytes"))
    inactive = stat.get("inactive_file" if v2 else "total_inactive_file")
    return {
        "pod_uid": uid,
        "cgroup_version": 2 if v2 else 1,
        "memory_bytes": current,
        "working_set_bytes": max(0, current - inactive) if current is not None and inactive is not None else None,
        "memory_limit_bytes": scalar(directory / ("memory.max" if v2 else "memory.limit_in_bytes")),
        "rss_bytes": stat.get("anon" if v2 else "total_rss", stat.get("rss")),
        "cpu_seconds": usage / 1e6
        if usage is not None
        else (
            scalar(cpu_dir / "cpuacct.usage") / 1e9
            if cpu_dir and scalar(cpu_dir / "cpuacct.usage") is not None
            else None
        ),
        "oom_kills": events.get("oom_kill"),
        "major_faults": stat.get("pgmajfault", stat.get("total_pgmajfault")),
        "swap_bytes": scalar(directory / "memory.swap.current") if v2 else stat.get("total_swap", stat.get("swap")),
        # TencentOS exposes distinct per-cgroup ZRAM counters on each ABI.
        "compression_raw_bytes": scalar(directory / ("memory.zram.raw" if v2 else "memory.zram.raw_in_bytes")),
        "compression_used_bytes": scalar(directory / ("memory.zram.current" if v2 else "memory.zram.usage_in_bytes")),
        "memory_pressure": pressure(directory / "memory.pressure"),
    }


def snapshot(proc="/host/proc", cgroup="/host/cgroup", uids=()):
    root = Path(proc)
    memory = pairs(root / "meminfo")
    try:
        cpu_model = next(
            (
                line.split(":", 1)[1].strip()
                for line in (root / "cpuinfo").read_text().splitlines()
                if line.startswith(("model name", "Hardware", "Processor"))
            ),
            None,
        )
    except OSError:
        cpu_model = None
    try:
        cpu_stats = (root / "stat").read_text().splitlines()
        cpu = list(map(float, cpu_stats[0].split()[1:]))
        cpu_logical_count = (
            sum(line.partition(" ")[0][3:].isdigit() for line in cpu_stats if line.startswith("cpu")) or None
        )
        # Linux /proc/stat counters are USER_HZ; guest is already included in user.
        cpu_seconds = sum(cpu[i] for i in (0, 1, 2, 5, 6) if i < len(cpu)) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        cpu_seconds = None
        cpu_logical_count = None
    try:
        boot_id = (root / "sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        boot_id = None
    return {
        "schema_version": 1,
        "time": time.time(),
        "boot_id": boot_id,
        "node": {
            "memory_total_bytes": memory.get("MemTotal"),
            "physical_used_bytes": memory["MemTotal"] - memory["MemFree"]
            if "MemTotal" in memory and "MemFree" in memory
            else None,
            "memory_available_bytes": memory.get("MemAvailable"),
            "cache_bytes": memory.get("Cached"),
            "slab_bytes": memory.get("Slab"),
            "cpu_seconds": cpu_seconds,
            "cpu_model": cpu_model,
            "cpu_logical_count": cpu_logical_count,
            "memory_pressure": pressure(root / "pressure/memory"),
            "major_faults": pairs(root / "vmstat").get("pgmajfault"),
        },
        "pods": {uid: pod_metrics(cgroup, uid) for uid in uids},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=9990)
    parser.add_argument("--bind", default="0.0.0.0", help="Bind address; use :: for IPv6")
    parser.add_argument("--proc", default="/host/proc")
    parser.add_argument("--cgroup", default="/host/cgroup")
    args = parser.parse_args(argv)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            request = urlsplit(self.path)
            if request.path not in ("/health", "/metrics"):
                self.send_error(404)
                return
            uids = parse_qs(request.query).get("pod_uid", [])
            result = snapshot(args.proc, args.cgroup, uids) if request.path == "/metrics" else {"ok": True}
            data = json.dumps(result, allow_nan=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    class CollectorServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in args.bind else socket.AF_INET

    with CollectorServer((args.bind, args.port), Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
