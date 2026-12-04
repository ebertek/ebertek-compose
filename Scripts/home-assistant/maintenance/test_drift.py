"""Verify Phase 5 drift reporting with synthetic config and baseline records."""

import argparse
import base64
import hashlib
import json
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from subprocess import CompletedProcess, run
from tempfile import TemporaryDirectory
from unittest.mock import patch

import run as runner


@contextmanager
def temporary_root():
    """Keep the fixture directory alive for one test."""
    with TemporaryDirectory() as work:
        yield Path(work).resolve()


def fixture_command(*args, **_kwargs):
    """Run the actual fingerprint reader and simulate external checks."""
    if runner.RECONCILIATION_READER in args:
        script = args.index(runner.RECONCILIATION_READER)
        return run(
            (sys.executable, "-I", "-B", "-c", *args[script:]),
            capture_output=True,
            check=False,
        )
    if args[:2] == ("docker", "inspect"):
        return CompletedProcess(args, 0, b"sha256:fixture\n", b"")
    if args[:2] in (("docker", "logs"), ("docker", "stats")):
        return CompletedProcess(args, 0, b"", b"")
    raise AssertionError("Unexpected external command in fixture")


class DriftTest(unittest.TestCase):
    """Exercise the maintenance report against separate baseline authorities."""

    adopted_bytes = b"- alias: Adopted via GitOps\n"
    previous_bytes = b"- alias: Prior GUI state\n"
    component_bytes = b"example = 1\n"
    component_name = "custom_components/example/probe.py"
    revision = "a" * 40

    def setUp(self):
        self.root = self.enterContext(temporary_root())
        maintenance = self.root / "maintenance"
        config = self.root / "config"
        state = self.root / "reconciliation-state"
        maintenance.mkdir()
        config.mkdir()
        state.mkdir(mode=0o700)
        self.enterContext(
            patch.multiple(runner, PROJECT=self.root, HERE=maintenance, CONFIG=config)
        )
        self.enterContext(patch.object(runner, "run", side_effect=fixture_command))
        self.enterContext(
            patch.object(
                runner,
                "dry_command",
                side_effect=lambda command, *_args, **_kwargs: (
                    0,
                    ["{}"] if "-c" in command else [],
                    [],
                ),
            )
        )
        self.enterContext(patch.object(runner, "monitoring_snapshot", return_value={}))
        self.enterContext(patch("builtins.print"))
        for fixture in (
            self.root / "check-editor-compatibility.py",
            maintenance / "check-local-patches.py",
            maintenance / "inspect-config.py",
        ):
            fixture.write_text("# synthetic fixture\n")

        self.automation = config / "automations.yaml"
        self.automation.write_bytes(self.adopted_bytes)
        self.component = config / self.component_name
        self.component.parent.mkdir(parents=True)
        self.component.write_bytes(self.component_bytes)
        self.broader = maintenance / "approved-baseline.json"
        runner.save(
            self.broader,
            {
                "sha256": {
                    self.automation.name: hashlib.sha256(
                        self.previous_bytes
                    ).hexdigest(),
                    self.component_name: hashlib.sha256(
                        self.component_bytes
                    ).hexdigest(),
                }
            },
        )
        self.adopted = state / "baseline.json"
        info = config.stat()
        runner.save(
            self.adopted,
            {
                "revision": self.revision,
                "files": {
                    self.automation.name: base64.b64encode(self.adopted_bytes).decode()
                },
                "live": {
                    "path": str(config),
                    "device": info.st_dev,
                    "inode": info.st_ino,
                },
            },
        )

    def report(self, reference=None):
        """Return the isolated runner's exit code and report."""
        args = argparse.Namespace(
            log_since="24h", api_token_file=None, record_approved_baseline=reference
        )
        with TemporaryDirectory(dir=self.root) as work:
            reports = Path(work)
            code = runner.check(args, reports)
            (report,) = reports.glob("*.json")
            return code, json.loads(report.read_text())

    def test_adopted_baseline_overrides_stale_broader_hash(self):
        """Accept managed bytes that match the adopted baseline."""
        code, report = self.report()
        self.assertEqual(code, 0)
        self.assertEqual(report["reconciliation_baseline_revision"], self.revision)
        self.assertEqual(report["reconciliation_managed_paths"], 1)
        self.assertEqual(report["drift_since_approved_baseline"]["modified"], [])

    def test_gui_edit_matches_only_the_broader_baseline(self):
        """Report a GUI edit even if the older broader hash matches it."""
        self.automation.write_bytes(self.previous_bytes)
        code, report = self.report()
        self.assertEqual(code, 1)
        self.assertEqual(
            report["drift_since_approved_baseline"]["modified"], ["automations.yaml"]
        )

    def test_broader_component_change_is_detected(self):
        """Detect drift outside the reconciled files."""
        self.component.write_bytes(b"example = 2\n")
        code, report = self.report()
        self.assertEqual(code, 1)
        self.assertEqual(
            report["drift_since_approved_baseline"]["modified"], [self.component_name]
        )

    def test_broader_rebaseline_refuses_managed_drift(self):
        """Protect the broader baseline while a managed GUI edit is pending."""
        original = self.broader.read_bytes()
        self.automation.write_bytes(self.previous_bytes)
        with self.assertRaisesRegex(RuntimeError, "managed files drifted"):
            self.report("fixture change")
        self.assertEqual(self.broader.read_bytes(), original)

    def test_broader_rebaseline_records_only_broader_files(self):
        """Keep recording for files outside reconciliation management."""
        self.component.write_bytes(b"example = 2\n")
        code, report = self.report("fixture change")
        self.assertEqual(code, 0)
        self.assertTrue(report["baseline_recorded"])
        self.assertEqual(
            set(json.loads(self.broader.read_text())["sha256"]), {self.component_name}
        )

    def test_reconciliation_state_must_be_private(self):
        """Refuse an adopted baseline file with broadened permissions."""
        self.adopted.chmod(0o644)
        with self.assertRaisesRegex(
            RuntimeError, "authoritative reconciliation baseline"
        ):
            runner.reconciliation_baseline()


if __name__ == "__main__":
    unittest.main()
