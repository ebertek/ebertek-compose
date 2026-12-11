"""Offline recovery bundle assembly and install-only verification tests."""

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import bootstrap
import bundle


class BundleTests(unittest.TestCase):
    """Assemble only declared, verified inputs into restricted output."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.repo = self.root / "private"
        self.kit = self.root / "kit"
        self.output = self.root / "assembled"
        self.repo.mkdir(mode=0o700)
        self.kit.mkdir(mode=0o700)
        self.profile = {
            "role": "hc",
            "version_schema": 1,
            "units": [],
            "files": [
                self.item("files/etc/fixture.conf", b"captured"),
                self.item("binaries/periphery", b"native"),
                self.item("credentials/fixture", None),
            ],
        }
        self.captured = self.put(
            self.repo / "recovery/host-evidence/hc/files/etc/fixture.conf", b"captured"
        )
        self.binary = self.put(self.kit / "binaries/periphery", b"native")
        self.put(self.kit / "credentials/fixture", b"synthetic secret")
        self.put(self.kit / "credentials/unrelated", b"must not copy")

    @staticmethod
    def item(relative, data):
        """Describe one file in a synthetic private profile."""
        return {
            "input": relative,
            "target": "/etc/recovery-fixture/" + Path(relative).name,
            "mode": "0600",
            "uid": os.getuid(),
            "gid": os.getgid(),
            "sha256": bootstrap.sha256(data) if data else None,
        }

    @staticmethod
    def put(path, data):
        """Write one restricted fixture file."""
        for parent in reversed(path.parents):
            if not parent.exists():
                parent.mkdir(mode=0o700)
        path.write_bytes(data)
        path.chmod(0o600)
        return path

    def test_exact_inputs_and_restricted_atomic_output(self):
        """Verify and publish only the declared artifacts with private modes."""
        payloads, summary = bundle.collect(self.profile, self.repo, self.kit)
        self.assertFalse(summary["blockers"])
        self.assertFalse(summary["recovery_verified"])
        bundle.publish(self.profile, self.output, payloads)
        self.assertEqual(len(bootstrap.install_plan(self.profile, self.output)), 3)
        self.assertFalse((self.output / "credentials/unrelated").exists())
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o700)
        for path in self.output.rglob("*"):
            self.assertEqual(
                stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600
            )
        with self.assertRaisesRegex(bootstrap.Blocked, "BUNDLE_ALREADY_EXISTS"):
            bundle.publish(self.profile, self.output, payloads)

    def test_missing_kit_is_reported_without_output(self):
        """Keep partial bundles out of the output even when captured data exists."""
        payloads, summary = bundle.collect(self.profile, self.repo, None)
        self.assertEqual(summary["blockers"], {"INDEPENDENT_KIT_INPUT_MISSING": 2})
        self.assertEqual(summary["available"], {"captured": 1})
        with self.assertRaisesRegex(bootstrap.Blocked, "BUNDLE_INPUTS_INCOMPLETE"):
            bundle.publish(self.profile, self.output, payloads)
        self.assertFalse(self.output.exists())

    def test_changed_hash_and_symlink_are_reported(self):
        """Reflect captured or binary drift without printing contents or names."""
        self.captured.write_bytes(b"edited")
        self.binary.unlink()
        self.binary.symlink_to(self.kit / "credentials/fixture")
        _, summary = bundle.collect(self.profile, self.repo, self.kit)
        self.assertEqual(
            summary["blockers"], {"CAPTURE_HASH_MISMATCH": 1, "INPUT_SYMLINK": 1}
        )
        self.assertNotIn("fixture", json.dumps(summary))

    def test_restic_profile_uses_pinned_private_input(self):
        """Resolve the existing Restic profile only for its declared owner."""
        restic = b"synthetic job configuration"
        self.put(self.repo / "recovery/bootstrap/pleiades-restic.json", restic)
        self.profile["role"] = "pleiades"
        self.profile["files"] = [self.item("restic.json", restic)]
        payloads, summary = bundle.collect(self.profile, self.repo, None)
        self.assertFalse(summary["blockers"])
        self.assertEqual(payloads, {Path("restic.json"): restic})
        self.profile["role"] = "hc"
        with self.assertRaisesRegex(bootstrap.Blocked, "BUNDLE_INPUT_ORIGIN_UNKNOWN"):
            bundle.collect(self.profile, self.repo, None)

    def test_source_checkout_is_not_a_bundle_or_kit(self):
        """Refuse credentials or output rooted in a Git working tree."""
        marker = self.repo / ".git"
        marker.mkdir()
        (marker / "HEAD").touch()
        payloads, _ = bundle.collect(self.profile, self.repo, self.kit)
        with self.assertRaisesRegex(bootstrap.Blocked, "OUTPUT_INSIDE_SOURCE_CHECKOUT"):
            bundle.publish(self.profile, self.repo / "assembled", payloads)
        with self.assertRaisesRegex(bootstrap.Blocked, "KIT_INSIDE_SOURCE_CHECKOUT"):
            bundle.collect(self.profile, self.repo, self.repo)

    def test_validation_failure_cleans_the_staging_bundle(self):
        """Never publish a bundle when the real installer rejects its inputs."""
        payloads, _ = bundle.collect(self.profile, self.repo, self.kit)
        self.profile["files"][0]["target"] = "/outside-allowed-roots"
        with self.assertRaisesRegex(bootstrap.Blocked, "INVALID_ARTIFACT_TARGET"):
            bundle.publish(self.profile, self.output, payloads)
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.root.glob(".assemble-*")), [])

    def test_cli_reports_missing_inputs_without_printing_private_names(self):
        """Use the bounded summary for an incomplete independent kit."""
        output = io.StringIO()
        with (
            patch.object(bundle, "load_profile", return_value=self.profile),
            contextlib.redirect_stdout(output),
        ):
            code = bundle.main(
                [
                    "assemble",
                    "--role",
                    "hc",
                    "--private-repo",
                    str(self.repo),
                    "--private-revision",
                    "a" * 40,
                    "--output",
                    str(self.output),
                ]
            )
        self.assertEqual(code, 2)
        self.assertEqual(
            json.loads(output.getvalue())["blockers"],
            {"INDEPENDENT_KIT_INPUT_MISSING": 2},
        )
        self.assertFalse(self.output.exists())

    def test_private_revision_and_uncommitted_inputs(self):
        """Require the exact clean private revision before reading the profile."""
        self.put(
            self.repo / "recovery/bootstrap/hc.json", json.dumps(self.profile).encode()
        )
        with (
            patch.object(bundle, "run", side_effect=[str(self.repo), "b" * 40]),
            self.assertRaisesRegex(bootstrap.Blocked, "PRIVATE_REVISION_MISMATCH"),
        ):
            bundle.load_profile(self.repo, "a" * 40, "hc")
        with (
            patch.object(
                bundle, "run", side_effect=[str(self.repo), "a" * 40, "dirty"]
            ),
            self.assertRaisesRegex(bootstrap.Blocked, "PRIVATE_INPUTS_DIRTY"),
        ):
            bundle.load_profile(self.repo, "a" * 40, "hc")
        with (
            patch.object(
                bundle,
                "run",
                side_effect=[
                    str(self.repo),
                    "a" * 40,
                    "",
                    subprocess.CalledProcessError(1, ["git"]),
                ],
            ),
            self.assertRaisesRegex(bootstrap.Blocked, "PRIVATE_PROFILE_UNTRACKED"),
        ):
            bundle.load_profile(self.repo, "a" * 40, "hc")
        with patch.object(
            bundle, "run", side_effect=[str(self.repo), "a" * 40, "", ""]
        ):
            self.assertEqual(
                bundle.load_profile(self.repo, "a" * 40, "hc"), self.profile
            )


class PreflightTests(unittest.TestCase):
    """Check that the fresh-host probe and rehearsal verification are read-only."""

    def setUp(self):
        self.target = {"role": "hc"}
        self.profile = {"role": "hc", "accounts": []}
        self.args = Namespace(
            target=Path("/fixture/target"),
            provision_accounts=False,
            expect_installed=False,
            source_revision="a" * 40,
        )

    def test_fresh_preflight_checks_destinations_without_materializing(self):
        """List pending inputs while using the same validators as installation."""
        with (
            patch.object(bootstrap, "load_target", return_value=self.target),
            patch.object(bootstrap, "platform_tools") as tools,
            patch.object(bootstrap, "platform_check") as platform,
            patch.object(bootstrap, "storage_check") as storage,
            patch.object(bootstrap, "verify_binaries") as binaries,
            patch.object(bootstrap, "installed_artifact", return_value=False),
            patch.object(bootstrap, "materialize") as write,
        ):
            files = [(Path("/etc/fixture"), b"synthetic", 0o600, 0, 0)]
            report = bootstrap.preflight(self.args, self.profile, files)
        self.assertEqual(report["pending_inputs"], 1)
        self.assertFalse(report["recovery_verified"])
        tools.assert_called_once_with("hc", [])
        platform.assert_called_once_with(self.profile)
        storage.assert_called_once_with(self.profile, self.target)
        binaries.assert_called_once_with(self.profile, files)
        write.assert_not_called()

    def test_install_only_journal_must_match_and_stop_before_activation(self):
        """Reject journals from another input set or an activated host."""
        with (
            tempfile.TemporaryDirectory() as work,
            patch.object(bootstrap, "INSTALL_STATE", Path(work)),
        ):
            journal = Path(work) / "stages.json"
            entry = {"identity": "fixture", "completed": list(bootstrap.STAGES[:-1])}
            bootstrap.record(journal, entry)
            bootstrap.verify_install_journal("fixture")
            with self.assertRaisesRegex(
                bootstrap.Blocked, "INSTALL_ONLY_JOURNAL_MISMATCH"
            ):
                bootstrap.verify_install_journal("other")
            entry["completed"].append("control-plane")
            bootstrap.record(journal, entry)
            with self.assertRaisesRegex(
                bootstrap.Blocked, "INSTALL_ONLY_JOURNAL_MISMATCH"
            ):
                bootstrap.verify_install_journal("fixture")

    def test_conflicting_base_file_stays_untouched(self):
        """Report a fresh OS config conflict without replacing it."""
        with tempfile.TemporaryDirectory() as work:
            target = Path(work) / "existing.conf"
            target.write_bytes(b"vendor defaults")
            target.chmod(0o600)
            with self.assertRaisesRegex(
                bootstrap.Blocked, "INSTALL_EXISTING_FILE_DIFFERS"
            ):
                bootstrap.installed_artifact(
                    target, b"private input", 0o600, os.getuid(), os.getgid()
                )
            self.assertEqual(target.read_bytes(), b"vendor defaults")
