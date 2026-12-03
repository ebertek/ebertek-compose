"""Exercise the cgroup collector against synthetic kernel files."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

COLLECTOR = Path(__file__).with_name("ygg-cgroup-memory.py")
SCOPE = "docker-" + "a" * 64 + ".scope"


class CollectorTest(unittest.TestCase):
    """Validate labels, units, optional counters and atomic failure handling."""

    def setUp(self):
        self.root = Path(
            self.enterContext(tempfile.TemporaryDirectory())
        )  # pylint: disable=consider-using-with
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

    def collect(self, check=True):
        """Invoke the same CLI used by the systemd unit."""
        return subprocess.run(
            [
                sys.executable,
                str(COLLECTOR),
                "--root",
                str(self.root),
                "--output",
                str(self.output),
            ],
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


if __name__ == "__main__":
    unittest.main()
