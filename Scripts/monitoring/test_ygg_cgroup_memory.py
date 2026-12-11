"""Exercise the cgroup collector against synthetic kernel files."""

import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

COLLECTOR = Path(__file__).with_name("ygg-cgroup-memory.py")
SCOPE = "docker-" + "a" * 64 + ".scope"


class CollectorTest(unittest.TestCase):
    """Validate labels, units, optional counters and atomic failure handling."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.output = self.root / "sample.prom"
        (self.root / "cgroup.controllers").write_text("memory cpu\n", encoding="utf-8")
        self.scope = self.root / "system.slice" / SCOPE
        self.scope.mkdir(parents=True)
        (self.scope / "memory.events").write_text(
            "max 244473\noom 0\noom_kill 0\nsock_throttled 167626\n",
            encoding="utf-8",
        )
        (self.scope / "memory.stat").write_text(
            "anon 728145920\nslab_reclaimable 1360655155\nslab_unreclaimable 1918894\n",
            encoding="utf-8",
        )
        (self.scope / "memory.pressure").write_text(
            "some avg10=0.00 avg60=0.00 avg300=0.00 total=5846738\n"
            "full avg10=0.00 avg60=0.00 avg300=0.00 total=5843951\n",
            encoding="utf-8",
        )

    def command(self, *arguments):
        """Build the collector CLI against an isolated synthetic hierarchy."""
        return [
            sys.executable,
            str(COLLECTOR),
            "--root",
            str(self.root),
            "--output",
            str(self.output),
            *arguments,
        ]

    def collect(self, *arguments, check=True):
        """Invoke the same CLI used by the container."""
        return subprocess.run(
            self.command(*arguments),
            check=check,
            capture_output=True,
            text=True,
        )

    def test_metrics_and_optional_counters(self):
        """Preserve kernel units and omit unavailable optional events."""
        self.collect()
        data = self.output.read_text(encoding="utf-8")
        identity = f'id="/system.slice/{SCOPE}"'
        self.assertIn(
            f'ygg_cgroup_memory_events_total{{{identity},event="max"}} 244473',
            data,
        )
        self.assertIn(
            f'ygg_cgroup_memory_events_total{{{identity},event="sock_throttled"}} '
            "167626",
            data,
        )
        self.assertIn(
            f'ygg_cgroup_memory_slab_bytes{{{identity},kind="slab_reclaimable"}} '
            "1360655155",
            data,
        )
        self.assertIn(
            f'ygg_cgroup_memory_pressure_seconds_total{{{identity},scope="full"}} '
            "5.843951",
            data,
        )
        self.assertNotIn('event="high"', data)
        self.assertRegex(data, r"ygg_cgroup_memory_collected_timestamp_seconds \d+")
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o644)

    def test_failed_collection_preserves_previous_snapshot(self):
        """A persistent read failure must not refresh old samples."""
        self.collect()
        previous = self.output.read_bytes()
        (self.scope / "memory.stat").unlink()
        result = self.collect(check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.output.read_bytes(), previous)

    def test_no_docker_scopes(self):
        """An empty Docker host still publishes a collection timestamp."""
        for path in self.scope.iterdir():
            path.unlink()
        self.scope.rmdir()
        self.collect()
        self.assertNotIn('id="/system.slice/', self.output.read_text(encoding="utf-8"))

    def wait_for_snapshot(self):
        """Bound the wait for the real subprocess's first atomic publication."""
        deadline = time.monotonic() + 3
        while not self.output.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.output.exists(), "collector did not publish")

    def test_continuous_collection_stops_without_waiting_for_interval(self):
        """SIGTERM interrupts the long wait and leaves a complete snapshot."""
        with subprocess.Popen(self.command("--interval", "60")) as process:
            self.wait_for_snapshot()
            previous = self.output.read_bytes()
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=3), 0)
            self.assertEqual(self.output.read_bytes(), previous)

    def test_continuous_failure_preserves_snapshot_and_exits(self):
        """Docker can restart a failed loop; stale data cannot become fresh."""
        with subprocess.Popen(
            self.command("--interval", "0.1"), stderr=subprocess.PIPE
        ) as process:
            self.wait_for_snapshot()
            previous = self.output.read_bytes()
            (self.scope / "memory.stat").unlink()
            process.communicate(timeout=3)
            self.assertNotEqual(process.returncode, 0)
            self.assertEqual(self.output.read_bytes(), previous)

    def test_freshness_check_does_not_collect_or_modify(self):
        """Health checks only inspect the successful timestamp."""
        self.collect()
        previous = self.output.read_bytes()
        (self.scope / "memory.stat").unlink()
        self.collect("--check-fresh")
        self.assertEqual(self.output.read_bytes(), previous)

    def test_freshness_rejects_missing_stale_invalid_and_duplicate_timestamp(self):
        """A running process or existing file alone is insufficient health."""
        result = self.collect("--check-fresh", check=False)
        self.assertNotEqual(result.returncode, 0)
        for value in ("0", "NaN", "inf", str(time.time() + 60)):
            with self.subTest(value=value):
                self.output.write_text(
                    f"ygg_cgroup_memory_collected_timestamp_seconds {value}\n",
                    encoding="utf-8",
                )
                self.assertNotEqual(
                    self.collect("--check-fresh", check=False).returncode, 0
                )
        self.collect()
        self.output.write_bytes(self.output.read_bytes() * 2)
        self.assertNotEqual(self.collect("--check-fresh", check=False).returncode, 0)

    def test_invalid_intervals_fail_before_collection(self):
        """Reject values that would busy-loop or defeat health checks."""
        for value in ("-1", "NaN", "inf"):
            with self.subTest(value=value):
                self.assertNotEqual(
                    self.collect("--interval", value, check=False).returncode, 0
                )
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
