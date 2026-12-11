"""Exercise the retirement boundary with synthetic files and mocked host calls."""

import hashlib
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import retire_cgroup_memory_timer as retirement


class RetirementTest(unittest.TestCase):
    """Unknown host files or incomplete replacement telemetry must block writes."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        known = {}
        for relative in retirement.LEGACY_FILES:
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            content = f"synthetic legacy file: {path.name}\n".encode()
            path.write_bytes(content)
            path.chmod(0o644)
            known[relative] = hashlib.sha256(content).hexdigest()
        self.output = self.root / retirement.LEGACY_OUTPUT
        self.output.parent.mkdir(parents=True)
        self.output.write_text(
            "# HELP ygg_cgroup_memory_collected_timestamp_seconds test\n"
            "# TYPE ygg_cgroup_memory_collected_timestamp_seconds gauge\n"
            "ygg_cgroup_memory_collected_timestamp_seconds 100\n",
            encoding="utf-8",
        )
        self.output.chmod(0o644)
        for patch in (
            mock.patch.object(retirement, "LEGACY_FILES", known),
            mock.patch.object(retirement, "EXPECTED_OWNER", os.getuid()),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_unknown_legacy_script_blocks_before_any_host_call(self):
        """Matching filenames do not authorize retiring different software."""
        path = self.root / "usr/local/libexec/ygg-cgroup-memory.py"
        path.write_text("unrelated software\n", encoding="utf-8")
        with mock.patch.object(retirement, "command") as command:
            with self.assertRaisesRegex(ValueError, "differs"):
                retirement.retire(self.root, "http://example.invalid", apply=True)
            command.assert_not_called()
        self.assertTrue(self.output.exists())

    def test_symlink_and_foreign_permissions_are_rejected(self):
        """The cleanup target must be an owned regular file."""
        target = self.root / "unrelated.prom"
        self.output.rename(target)
        self.output.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "symlinked"):
            retirement.inspect_legacy(self.root)
        self.output.unlink()
        target.rename(self.output)
        self.output.chmod(0o666)
        with self.assertRaisesRegex(ValueError, "permissions"):
            retirement.inspect_legacy(self.root)

    def test_foreign_metrics_cannot_be_deleted(self):
        """An output path alone is insufficient proof of file ownership."""
        with self.output.open("a", encoding="utf-8") as handle:
            handle.write("unrelated_metric 1\n")
        with self.assertRaisesRegex(ValueError, "foreign metrics"):
            retirement.inspect_legacy(self.root)

    def test_fresh_host_needs_no_migration_or_network(self):
        """The normal fresh-host deployment does not require legacy setup."""
        for relative in retirement.LEGACY_FILES:
            (self.root / relative).unlink()
        self.output.unlink()
        with mock.patch.object(retirement, "verify_telemetry") as verify:
            retirement.retire(self.root, "http://example.invalid", apply=True)
            verify.assert_not_called()

    def test_plan_is_read_only_and_apply_is_idempotent(self):
        """Only explicit apply disables the known units and removes their file."""
        with (
            mock.patch.object(retirement, "verify_units"),
            mock.patch.object(retirement, "verify_telemetry"),
            mock.patch.object(retirement.os, "geteuid", return_value=0),
            mock.patch.object(retirement, "command") as command,
        ):
            retirement.retire(self.root, "http://example.invalid")
            command.assert_not_called()
            self.assertTrue(self.output.exists())
            retirement.retire(self.root, "http://example.invalid", apply=True)
            command.assert_has_calls(
                [
                    mock.call(
                        ["systemctl", "disable", "--now", "ygg-cgroup-memory.timer"]
                    ),
                    mock.call(["systemctl", "stop", "ygg-cgroup-memory.service"]),
                ]
            )
            self.assertFalse(self.output.exists())
            retirement.retire(self.root, "http://example.invalid", apply=True)
        for relative in retirement.LEGACY_FILES:
            self.assertTrue((self.root / relative).exists())

    def test_failed_telemetry_verification_never_stops_units(self):
        """An unhealthy replacement keeps the current host collector running."""
        with (
            mock.patch.object(retirement, "verify_units"),
            mock.patch.object(
                retirement, "verify_telemetry", side_effect=ValueError("stale")
            ),
            mock.patch.object(retirement, "command") as command,
        ):
            with self.assertRaisesRegex(ValueError, "stale"):
                retirement.retire(self.root, "http://example.invalid", apply=True)
            command.assert_not_called()
        self.assertTrue(self.output.exists())

    def test_dropins_block_unit_retirement(self):
        """Unreviewed overrides can change what the service actually runs."""
        output = (
            "FragmentPath=/etc/systemd/system/ygg-cgroup-memory.service\n"
            "DropInPaths=/etc/systemd/system/ygg-cgroup-memory.service.d/other.conf\n"
        )
        with (
            mock.patch.object(retirement, "command", return_value=output),
            self.assertRaisesRegex(ValueError, "drop-ins"),
        ):
            retirement.verify_units()

    def test_telemetry_requires_fresh_new_job_and_full_container_coverage(self):
        """A collector heartbeat cannot mask missing per-container metrics."""
        value = [{"value": [100, "10"]}]
        with mock.patch.object(
            retirement, "query_vector", side_effect=[value, value, value, []]
        ):
            retirement.verify_telemetry("http://example.invalid")
        with (
            mock.patch.object(
                retirement, "query_vector", side_effect=[value, value, value, value]
            ),
            self.assertRaisesRegex(ValueError, "lack"),
        ):
            retirement.verify_telemetry("http://example.invalid")
        for age in ("181", "NaN", "-60"):
            with (
                self.subTest(age=age),
                mock.patch.object(
                    retirement, "query_vector", return_value=[{"value": [100, age]}]
                ),
                self.assertRaisesRegex(ValueError, "stale"),
            ):
                retirement.verify_telemetry("http://example.invalid")


if __name__ == "__main__":
    unittest.main()
