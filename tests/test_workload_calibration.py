import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import socket
import tempfile
import subprocess
import time
import threading
import unittest
import zlib

from compute_bench.common import load
from compute_bench.drivers import run_driver

ROOT = Path(__file__).resolve().parents[1]
MASK = (1 << 64) - 1


def mix(x):
    x = (x + 0x9E3779B97F4A7C15) & MASK
    x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & MASK
    x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & MASK
    return x ^ (x >> 31)


class WorkloadCalibrationTests(unittest.TestCase):
    def test_million_counter_probability_including_rare_events(self):
        values = [(mix(seq ^ 1) >> 11) / 9007199254740992.0 for seq in range(1, 1000001)]
        for rate in (0, 0.001, 0.01, 0.5, 1):
            count = sum(value < rate for value in values)
            self.assertLessEqual(abs(count / len(values) - rate), max(0.00015, rate * 0.03))

    def test_records_crc_and_real_http_access_counters(self):
        checksums = []
        size = 65537
        template = b"compute-bench-reference-data-0123456789abcdef"
        data = bytes(
            template[i % len(template)] if i % 256 < 128 else (mix(1 ^ (i // 8)) >> ((i % 8) * 8)) & 255
            for i in range(size)
        )
        for language, argv in (
            ("java", ["java", "-Xmx128m", "-cp", str(ROOT / "build/java"), "ComputeWorkload"]),
            ("go", [str(ROOT / "build/compute-workload-go")]),
        ):
            with self.subTest(language=language), socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = dict(
                os.environ,
                PORT=str(port),
                DATA_BYTES=str(size),
                DATA_PATTERN="records",
                DATA_SEED="1",
                HOT_PERCENT="65",
                HOT_PAGES_PER_REQUEST="16",
                COLD_PAGES_PER_REQUEST="32",
            )
            process = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            local = threading.local()
            connections = []

            def request(path, method="GET"):
                if not getattr(local, "connection", None):
                    local.connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    connections.append(local.connection)
                connection = local.connection
                try:
                    connection.request(method, path)
                    response = connection.getresponse()
                    self.assertIn(response.status, (200, 202))
                    return json.loads(response.read())
                except Exception:
                    connection.close()
                    local.connection = None
                    raise

            try:
                for _ in range(100):
                    try:
                        request("/health")
                        break
                    except OSError:
                        time.sleep(0.05)
                self.assertIs(request("/work?coldRate=1")["touched_cold"], False)
                request("/cold/allocate", "POST")
                for _ in range(100):
                    stats = request("/stats")
                    if stats["data_loaded"]:
                        break
                    time.sleep(0.02)
                self.assertTrue(stats["data_loaded"])
                checksums.append(stats["data_crc32"])
                self.assertEqual(stats["data_crc32"], zlib.crc32(data))
                self.assertEqual(request("/cold/reread", "POST"), {
                    "ok": True, "bytes_read": size, "initial_crc32": stats["data_crc32"], "reread_crc32": zlib.crc32(data)
                })
                self.assertEqual(stats["page_count"], (size + 4095) // 4096)
                for rate in (0, 0.001, 0.01, 0.5, 1):
                    before = request("/stats")
                    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
                        replies = list(pool.map(lambda _: request("/work?coldRate=" + str(rate)), range(2000)))
                    after = request("/stats")
                    expected = sum(
                        (mix(seq ^ 1) >> 11) / 9007199254740992.0 < rate
                        for seq in range(before["work_requests"] + 1, after["work_requests"] + 1)
                    )
                    self.assertEqual(after["work_requests"] - before["work_requests"], 2000)
                    self.assertEqual(after["cold_requests"] - before["cold_requests"], expected)
                    self.assertTrue(all(type(response["touched_cold"]) is bool for response in replies))
                    self.assertEqual(sum(response["touched_cold"] for response in replies), expected)
                    self.assertEqual(after["hot_page_accesses"] - before["hot_page_accesses"], 2000 * 16)
                    self.assertEqual(after["cold_page_accesses"] - before["cold_page_accesses"], expected * 32)
                    self.assertEqual(after["probability_algorithm"], "splitmix64-counter-v1")
                driver = load(ROOT / f"config/plans/{language}.json")["driver"]
                target = {"id": language, "url": f"http://127.0.0.1:{port}"}
                with tempfile.TemporaryDirectory() as tmp:
                    for rate, expected in ((0, "non_cold"), (1, "cold")):
                        driver["request"]["query"]["coldRate"] = rate
                        raw = run_driver(
                            [target], driver, Path(tmp) / f"{rate}.json", qps=10, scope="total", duration=0.5
                        )
                        classes = raw["targets"][0]["latency_histograms_by_class"]
                        self.assertEqual(sum(classes[expected].values()), 5)
                        self.assertTrue(all(not bins for label, bins in classes.items() if label != expected))
            finally:
                for connection in connections:
                    connection.close()
                process.terminate()
                process.wait(timeout=10)
        self.assertEqual(checksums[0], checksums[1])
