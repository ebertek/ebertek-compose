"""Offline tests for package preparation, rehearsal and Healthchecks readback."""

import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from argparse import Namespace
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import bootstrap
import prepare_hc
import readback_healthchecks
import rehearse_hc


class PackageTests(unittest.TestCase):
    """Check local RPM identity and fail before a package transaction."""

    def test_hash_and_permissions(self):
        """Refuse an altered or linked package before reading its header."""
        with tempfile.TemporaryDirectory() as work:
            media = Path(work)
            (media / "rpms").mkdir(mode=0o700)
            package = media / "rpms/test.rpm"
            package.write_bytes(b"fixture")
            package.chmod(0o600)
            digest = hashlib.sha256(b"fixture").hexdigest()
            self.assertEqual(
                prepare_hc.rpm_file(media, "rpms/test.rpm", digest), (package, digest)
            )
            with self.assertRaisesRegex(bootstrap.Blocked, "RPM_HASH_MISMATCH"):
                prepare_hc.rpm_file(media, "rpms/test.rpm", "wrong")
            symlink = package.with_name("link.rpm")
            symlink.symlink_to(package)
            with self.assertRaises(OSError):
                prepare_hc.rpm_file(media, "rpms/link.rpm", digest)

    def test_locked_packages_require_a_matching_signed_rpm(self):
        """Reject a wrong header identity and require a complete closure."""
        fixture = {
            "version_schema": 1,
            "role": "hc",
            "os_version": "test-version",
            "architecture": os.uname().machine,
            "packages": [
                {
                    "file": "rpms/fixture.rpm",
                    "sha256": "a" * 64,
                    "name": "fixture",
                    "evr": "0:1.0-1",
                    "arch": "noarch",
                }
            ],
        }
        profile = {"version": "test-version", "packages": ["fixture"]}
        with (
            patch.object(
                prepare_hc, "rpm_file", return_value=(Path("/fixture.rpm"), "a" * 64)
            ),
            patch.object(prepare_hc, "run", side_effect=["verified", "wrong"]),
            self.assertRaisesRegex(bootstrap.Blocked, "RPM_IDENTITY_MISMATCH"),
        ):
            prepare_hc.pending_packages(profile, fixture, Path("/media"))
        fixture["packages"].clear()
        with self.assertRaisesRegex(bootstrap.Blocked, "RPM_LOCK_INCOMPLETE"):
            prepare_hc.pending_packages(profile, fixture, Path("/media"))

    def test_catalog_seals_a_local_signed_cache(self):
        """Create a stable private package lock and refuse a different replacement."""
        with tempfile.TemporaryDirectory() as work:
            media = Path(work)
            (media / "rpms").mkdir(mode=0o700)
            package = media / "rpms/fixture.rpm"
            package.write_bytes(b"fixture")
            package.chmod(0o600)
            profile = {"version": "test-version", "packages": ["fixture"]}
            with patch.object(
                prepare_hc,
                "signed_identity",
                return_value=("fixture", "0:1.0-1", "noarch"),
            ):
                first = prepare_hc.catalog(profile, media, "x86_64")
                self.assertEqual(prepare_hc.catalog(profile, media, "x86_64"), first)
                package.write_bytes(b"different package")
                with self.assertRaisesRegex(
                    bootstrap.Blocked, "INSTALL_EXISTING_FILE_DIFFERS"
                ):
                    prepare_hc.catalog(profile, media, "x86_64")
            lock = media / "package-lock.json"
            self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                first["package_lock_sha256"], bootstrap.sha256(lock.read_bytes())
            )

    def test_installed_mismatch_and_disabled_repositories(self):
        """Do not perform an upgrade or open a remote DNF repository."""
        with (
            patch.object(prepare_hc, "run", return_value="fixture\t0:2.0-1\tnoarch\n"),
            self.assertRaisesRegex(bootstrap.Blocked, "INSTALLED_RPM_DIFFERS"),
        ):
            prepare_hc.installed_rpm("fixture", ("fixture", "0:1.0-1", "noarch"))
        with patch.object(prepare_hc, "run") as transaction:
            prepare_hc.install_packages([])
            transaction.assert_not_called()
            prepare_hc.install_packages(["/private/rpms/fixture.rpm"])
        arguments = transaction.call_args.args
        self.assertIn("--disablerepo=*", arguments)
        self.assertIn("--setopt=localpkg_gpgcheck=1", arguments)
        self.assertEqual(arguments[-2:], ("install", "/private/rpms/fixture.rpm"))


class RehearsalTests(unittest.TestCase):
    """Prove the runner uses install-only stages and detects replacement."""

    def test_repeat_only_checks_same_artifacts(self):
        """Check exact stage order and refuse a changed file after the repeat."""
        args = Namespace(
            profile=Path("/profile"),
            source_revision="a" * 40,
            bundle=Path("/bundle"),
            target=Path("/target"),
        )
        evidence = {"stages": []}
        with (
            patch.object(rehearse_hc, "inactive_units", return_value={}),
            patch.object(rehearse_hc, "stage") as stage,
            patch.object(rehearse_hc, "fingerprints", side_effect=[[1], [1]]),
        ):
            rehearse_hc.run_install_only(args, [], evidence)
        self.assertTrue(evidence["install_only_verified"])
        self.assertEqual(
            [call.args[1] for call in stage.call_args_list],
            ["preflight", "install", "preflight", "install", "preflight"],
        )
        self.assertTrue(
            all("--activate" not in call.args for call in stage.call_args_list)
        )
        with (
            patch.object(rehearse_hc, "inactive_units", return_value={}),
            patch.object(rehearse_hc, "stage"),
            patch.object(rehearse_hc, "fingerprints", side_effect=[[1], [2]]),
            self.assertRaisesRegex(
                bootstrap.Blocked, "REPEAT_INSTALL_CHANGED_FILE_IDENTITIES"
            ),
        ):
            rehearse_hc.run_install_only(args, [], {"stages": []})

    def test_bad_preflight_cannot_record_a_pass(self):
        """Require the completed journal and zero pending inputs."""
        report = {"pending_inputs": 1, "install_only_journal_verified": True}
        evidence = []
        with (
            patch.object(rehearse_hc, "run", return_value=json.dumps(report)),
            self.assertRaisesRegex(
                bootstrap.Blocked, "INSTALL_ONLY_VERIFICATION_FAILED"
            ),
        ):
            rehearse_hc.stage([], "preflight", evidence, "--expect-installed")
        self.assertEqual(evidence[0]["status"], "blocked")

    def test_active_or_enabled_recovery_units_block(self):
        """Collect systemd state and refuse any unexpected running service."""
        for state, blocker in (
            ("ActiveState=active\nUnitFileState=disabled\n", "RECOVERY_UNIT_ACTIVE"),
            ("ActiveState=inactive\nUnitFileState=enabled\n", "RECOVERY_UNIT_ENABLED"),
        ):
            with (
                self.subTest(state=state),
                patch.object(
                    rehearse_hc, "run", return_value="LoadState=loaded\n" + state
                ),
                self.assertRaisesRegex(bootstrap.Blocked, blocker),
            ):
                rehearse_hc.inactive_units()


class ReadbackTests(unittest.TestCase):
    """Validate decrypted SQLite data without writing it to a plaintext file."""

    @staticmethod
    def fixture():
        """Create a small in-memory snapshot with Healthchecks model tables."""
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.executescript(
                "CREATE TABLE api_check(name TEXT);"
                "INSERT INTO api_check VALUES ('private.fixture');"
                "CREATE TABLE django_migrations(app TEXT);"
                "INSERT INTO django_migrations VALUES ('api');"
            )
            return connection.serialize()

    def test_aggregate_readback_and_count_mismatch(self):
        """Read the checks table and fail an incorrect independently expected count."""
        data = self.fixture()
        self.assertEqual(
            readback_healthchecks.check_snapshot(data, 1),
            {
                "sqlite_integrity": "ok",
                "sqlite_wal_header_normalized": False,
                "tables": 2,
                "checks": 1,
                "migration_records": 1,
            },
        )
        wal = data[:18] + b"\x02\x02" + data[20:]
        self.assertTrue(
            readback_healthchecks.check_snapshot(wal, 1)["sqlite_wal_header_normalized"]
        )
        with self.assertRaisesRegex(bootstrap.Blocked, "CHECK_COUNT_MISMATCH"):
            readback_healthchecks.check_snapshot(data, 2)

    def test_generic_sqlite_does_not_pass_for_healthchecks(self):
        """Require the observed application schema in a valid database."""
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("CREATE TABLE arbitrary(value TEXT)")
            data = connection.serialize()
        with self.assertRaisesRegex(bootstrap.Blocked, "HEALTHCHECKS_SCHEMA_MISSING"):
            readback_healthchecks.check_snapshot(data, None)

    def test_successful_decryption_requires_explicit_gpg_status(self):
        """Require GPG's decryption success and subkey record, not just output bytes."""
        args = Namespace(gpg=Path("/gpg"), keyring=Path("/private/keys"))
        result = subprocess.CompletedProcess(
            [],
            0,
            stdout=self.fixture(),
            stderr=b"[GNUPG:] DECRYPTION_OKAY\n[GNUPG:] DECRYPTION_KEY "
            + b"a" * 40
            + b"\n",
        )
        with tempfile.TemporaryFile() as ciphertext:
            with patch.object(
                readback_healthchecks.subprocess, "run", return_value=result
            ) as process:
                _, key = readback_healthchecks.decrypt(args, ciphertext)
            self.assertEqual(key, "A" * 40)
            self.assertIn("--max-output", process.call_args.args[0])
            result.stderr = b"private ciphertext diagnostic"
            with (
                patch.object(
                    readback_healthchecks.subprocess, "run", return_value=result
                ),
                self.assertRaisesRegex(bootstrap.Blocked, "DECRYPTION_FAILED"),
            ):
                readback_healthchecks.decrypt(args, ciphertext)
