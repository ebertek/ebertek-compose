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

import components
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
    if args[0] == "git":
        return run(args, capture_output=True, check=False)
    if args[:3] == ("docker", "exec", "-i"):
        result = components.observe(runner.CONFIG)
        return CompletedProcess(args, 0, json.dumps(result).encode(), b"")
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
    editor_code = b"# adopted editor check\n"
    regression_code = b"# adopted regression check\n"

    @property
    def source(self):
        """Locate the bundle source within the temporary fixture directory."""
        return self.root / "source"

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
        self.dry_run = self.enterContext(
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
        validation = self.source / "validation"
        validation.mkdir(parents=True)
        (validation / "check-editor-compatibility.py").write_bytes(self.editor_code)
        (validation / "check-local-patches.py").write_bytes(self.regression_code)
        for name in ("secrets.fixture.yaml", "directories.json", "prepare-fixtures.py"):
            (validation / name).write_text("# synthetic fixture\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "Initial fixture",
        )
        self.revision = self.git("rev-parse", "HEAD").decode().strip()

        self.automation = config / "automations.yaml"
        self.automation.write_bytes(self.adopted_bytes)
        self.component = config / self.component_name
        self.component.parent.mkdir(parents=True)
        self.component.write_bytes(self.component_bytes)
        self.component.parent.chmod(0o755)
        self.component.chmod(0o644)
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
            log_since="24h",
            api_token_file=None,
            record_approved_baseline=reference,
            source=self.source,
        )
        with TemporaryDirectory(dir=self.root) as work:
            reports = Path(work)
            code = runner.check(args, reports)
            (report,) = reports.glob("*.json")
            return code, json.loads(report.read_text())

    def git(self, *args):
        """Use Git to create an immutable fixture revision."""
        return run(
            ("git", "-C", str(self.source), *args),
            capture_output=True,
            check=True,
        ).stdout

    def test_adopted_baseline_overrides_stale_broader_hash(self):
        """Accept managed bytes that match the adopted baseline."""
        code, report = self.report()
        self.assertEqual(code, 0)
        self.assertEqual(report["reconciliation_baseline_revision"], self.revision)
        self.assertEqual(report["reconciliation_managed_paths"], 1)
        self.assertEqual(report["drift_since_approved_baseline"]["modified"], [])

    def test_validation_uses_the_adopted_commit(self):
        """Ignore a newer checkout and legacy host copies of the checkers."""
        current = self.source / "validation/check-local-patches.py"
        current.write_text("# newer regression check\n")
        self.git("add", str(current))
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "Update regression",
        )
        import_path = sys.path.copy()
        code, _ = self.report()
        self.assertEqual(code, 0)
        self.assertEqual(sys.path, import_path)
        executed = [
            call.args[1] for call in self.dry_run.call_args_list if len(call.args) > 1
        ]
        self.assertIn(self.editor_code, executed)
        self.assertIn(self.regression_code, executed)
        self.assertNotIn(current.read_bytes(), executed)
        self.assertNotIn(b"# synthetic fixture\n", executed)

    def test_missing_adopted_revision_fails_closed(self):
        """Keep reports and broader baselines from accepting stale validation."""
        baseline = json.loads(self.adopted.read_text())
        baseline["revision"] = "0" * 40
        runner.save(self.adopted, baseline)
        with self.assertRaisesRegex(
            RuntimeError, "Adopted validation files unavailable"
        ):
            self.report()
        self.dry_run.assert_not_called()

    def test_inaccessible_previous_report_omits_recorder_delta(self):
        """Preserve current diagnostics when the prior report has another owner."""
        reports = self.root / "reports"
        reports.mkdir()
        (reports / "20260101T000000Z.json").touch()
        with patch.object(Path, "read_text", side_effect=PermissionError):
            resources = runner.resource_snapshot(reports)
        self.assertIsNone(resources["recorder_change"])

    def test_inaccessible_managed_path_is_checked_in_container(self):
        """Distinguish a restricted directory from a genuinely missing file."""
        relative = "packages/example.yaml"
        path = runner.CONFIG / relative
        original_lstat = Path.lstat
        fingerprint = hashlib.sha256(self.adopted_bytes).hexdigest()

        def guarded_lstat(candidate):
            if candidate == path:
                raise PermissionError
            return original_lstat(candidate)

        for output, present in ((f"{fingerprint}\n".encode(), True), (b"", False)):
            with (
                patch.object(Path, "lstat", guarded_lstat),
                patch.object(
                    runner, "run", return_value=CompletedProcess([], 0, output, b"")
                ) as command,
            ):
                observed = runner.hashes([relative])
            command.assert_called_once_with(
                "docker",
                "exec",
                runner.CONTAINER,
                "python",
                "-c",
                runner.CONTAINER_FILE_HASH,
                relative,
            )
            self.assertEqual(observed.get(relative), fingerprint if present else None)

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

    def approve_component_inventory(self, ownership="community"):
        """Commit a minimal and separately owned component inventory."""
        data = components.observe(runner.CONFIG)
        observed = data["entries"]["example"]
        entry = {key: value for key, value in observed.items() if key != "paths"}
        entry.update(ownership=ownership)
        if "example" in data["stores"]:
            entry["store"] = data["stores"]["example"]
        path = self.source / runner.COMPONENT_INVENTORY
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"schema": 1, "entries": {"example": entry}}))
        self.git("add", str(path))
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "Approve fixture component",
        )

    def community_release(self, release):
        """Write matching local metadata and a fixture release manifest."""
        self.component.with_name("manifest.json").write_text(
            json.dumps({"domain": "example", "version": release.removeprefix("v")})
        )
        self.component.with_name("manifest.json").chmod(0o644)
        directory = runner.CONFIG / ".storage"
        directory.mkdir(exist_ok=True)
        (directory / "marketplace.repositories").write_text(
            json.dumps(
                {
                    "data": {
                        "123": {
                            "category": "integration",
                            "domain": "example",
                            "full_name": "demo/integration",
                            "installed": True,
                            "version_installed": release,
                            "installed_commit": (
                                "7654321" if release == "v1.1.0" else "1234567"
                            ),
                        }
                    }
                }
            )
        )

    def test_community_release_is_reported_without_config_drift(self):
        """Accept evidence of an ordinary versioned release from the same repo."""
        self.community_release("v1.0.0")
        self.approve_component_inventory()
        self.community_release("v1.1.0")
        self.component.write_bytes(b"example = 2\n")
        code, report = self.report()
        self.assertEqual(code, 0)
        lifecycle = report["custom_components"]["lifecycle_updates"]
        self.assertEqual(lifecycle["example"]["installed"]["release"], "v1.1.0")
        self.assertFalse(any(report["drift_since_approved_baseline"].values()))

    def test_same_release_changes_and_unknown_components_fail(self):
        """Flag code drift, owner/mode changes and unsolicited packages."""
        self.community_release("v1.0.0")
        self.approve_component_inventory()
        self.component.write_bytes(b"example = 2\n")
        self.component.chmod(0o600)
        (self.component.parent.parent / "unexpected").write_text("extra artifact")
        code, report = self.report()
        self.assertEqual(code, 1)
        issues = report["custom_components"]["unexpected"]
        self.assertEqual(set(issues), {"example", "unexpected"})
        self.assertIn("file permissions or ownership differ", issues["example"])
        with self.assertRaisesRegex(RuntimeError, "component drift is unexplained"):
            self.report("attempt broader adoption")

    def test_repository_tree_remains_strict(self):
        """Keep repository-owned path names, modes and content independently strict."""
        self.approve_component_inventory("repository")
        state = json.loads(self.adopted.read_text())
        state["files"][self.component_name] = base64.b64encode(
            self.component_bytes
        ).decode()
        runner.save(self.adopted, state)
        self.assertEqual(self.report()[0], 0)
        self.community_release("v1.0.0")
        code, report = self.report()
        self.assertEqual(code, 1)
        issues = report["custom_components"]["unexpected"]["example"]
        self.assertIn("repository ownership conflict", issues)
        self.assertIn("repository-managed paths or bytes differ", issues)

    def test_reconciliation_state_must_be_private(self):
        """Refuse an adopted baseline file with broadened permissions."""
        self.adopted.chmod(0o644)
        with self.assertRaisesRegex(
            RuntimeError, "authoritative reconciliation baseline"
        ):
            runner.reconciliation_baseline()


if __name__ == "__main__":
    unittest.main()
