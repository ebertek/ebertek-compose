"""Offline production maintenance planning and no-op regression tests."""

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import maintain
from bootstrap import Blocked, sha256


class MaintenanceTests(unittest.TestCase):
    """Use a fixture root and fake host probes for all write-path tests."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        relative = "recovery/host-evidence/pleiades/files/example.conf"
        source = self.root / relative
        source.parent.mkdir(parents=True)
        source.write_bytes(b"approved configuration")
        self.target = self.root / "example.conf"
        self.target.write_bytes(source.read_bytes())
        self.target.chmod(0o644)
        self.profile = {
            "schema_version": 1,
            "scope": "production",
            "role": "pleiades",
            "identity": {
                "hostname": "fixture",
                "machine_id_sha256": "a" * 64,
                "os_id": "ubuntu",
                "os_version": "test-version",
            },
            "packages": [{"name": "docker-ce"}],
            "accounts": [],
            "files": [
                {
                    "path": str(self.target),
                    "source": relative,
                    "sha256": sha256(source.read_bytes()),
                    "mode": "0644",
                    "uid": os.getuid(),
                    "gid": os.getgid(),
                }
            ],
            "mounts": [
                {
                    "target": "/",
                    "source": "/dev/test",
                    "fstype": "xfs",
                    "uuid": "fixture",
                }
            ],
            "nics": [{"name": "enp1s0", "mac": "02:00:00:12:34:56"}],
            "networks": [{"name": "fixture-net", "driver": "macvlan"}],
            "units": [
                {"name": "docker.service", "active": "active", "enabled": "enabled"}
            ],
        }
        replacements = {
            "MANAGED": self.root,
            "HOST_LOCK_DIRECTORY": self.root,
        }
        self.enterContext(patch.object(maintain, "MANAGED", (replacements["MANAGED"],)))
        self.enterContext(
            patch.object(
                maintain, "HOST_LOCK_DIRECTORY", replacements["HOST_LOCK_DIRECTORY"]
            )
        )
        self.enterContext(patch.object(maintain.os, "geteuid", return_value=0))
        self.enterContext(
            patch.object(
                maintain,
                "observed_identity",
                return_value=self.profile["identity"].copy(),
            )
        )
        self.enterContext(
            patch.object(
                maintain, "installed_packages", return_value={"docker-ce": {"1.0"}}
            )
        )
        self.enterContext(
            patch.object(maintain, "mount_table", return_value=self.profile["mounts"])
        )
        self.enterContext(
            patch.object(maintain, "physical_nics", return_value=self.profile["nics"])
        )
        self.enterContext(
            patch.object(
                maintain,
                "docker_networks",
                return_value={"fixture-net": {"driver": "macvlan"}},
            )
        )
        self.enterContext(
            patch.object(
                maintain,
                "run",
                return_value="LoadState=loaded\nUnitFileState=enabled\nActiveState=active\n",
            )
        )

    def production_plan(self):
        """Collect the full fixture through the production plan entrypoint."""
        return maintain.plan(self.profile, self.root, "pleiades")

    def apply_plan(self, report):
        """Apply the exact reviewed fixture token through the real reconciliation."""
        return maintain.reconcile(
            self.profile, self.root, "pleiades", report["plan_id"]
        )

    def test_compliant_check_and_apply_are_true_noops(self):
        """Check is the default and an approved NOOP does not touch files."""
        before = self.target.stat()
        protected = self.root / "profile.json"
        protected.write_text(json.dumps(self.profile))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = maintain.main(
                [
                    "--role",
                    "pleiades",
                    "--profile",
                    str(protected),
                    "--source-root",
                    str(self.root),
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "NOOP")
        baseline = self.production_plan()
        with patch.object(maintain, "reconcile_file") as write:
            result, count = self.apply_plan(baseline)
            write.assert_not_called()
        self.assertEqual(count, 0)
        self.assertEqual(maintain.summary(result)["status"], "NOOP")
        after = self.target.stat()
        self.assertEqual(
            (before.st_ino, before.st_mtime_ns, before.st_ctime_ns),
            (after.st_ino, after.st_mtime_ns, after.st_ctime_ns),
        )

    def test_repair_preserves_inode_and_contents_and_replays_cleanly(self):
        """Permission drift repairs metadata only and replay makes no changes."""
        self.target.chmod(0o600)
        before = self.target.stat()
        report = self.production_plan()
        self.assertEqual(maintain.summary(report)["planned_actions"], 1)
        self.assertIn(
            "repair-file-metadata", {row["action"] for row in report["items"]}
        )
        result, count = self.apply_plan(report)
        self.assertEqual(count, 1)
        self.assertEqual(maintain.summary(result)["status"], "NOOP")
        after = self.target.stat()
        self.assertEqual(
            (before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns)
        )
        self.assertEqual(after.st_mode & 0o777, 0o644)
        self.assertEqual(self.apply_plan(report)[1], 0)
        self.assertEqual(after.st_ctime_ns, self.target.stat().st_ctime_ns)

    def test_atomic_replacement_and_stale_plan_refusal(self):
        """A changed observation needs fresh approval; replacing retains xattrs."""
        self.target.write_bytes(b"drift")
        original_plan = self.production_plan()
        self.target.write_bytes(b"later operator change")
        with self.assertRaisesRegex(Blocked, "PLAN_CHANGED"):
            self.apply_plan(original_plan)
        self.assertEqual(self.target.read_bytes(), b"later operator change")
        os.setxattr(self.target, "user.fixture", b"preserve")
        report = self.production_plan()
        self.assertIn("replace-file", {row["action"] for row in report["items"]})
        result, count = self.apply_plan(report)
        self.assertEqual(count, 1)
        self.assertEqual(maintain.summary(result)["status"], "NOOP")
        self.assertEqual(self.target.read_bytes(), b"approved configuration")
        self.assertEqual(os.getxattr(self.target, "user.fixture"), b"preserve")
        self.assertEqual(self.apply_plan(report)[1], 0)

    def test_missing_managed_file_can_be_created(self):
        """Create only the explicit file, and then report NOOP on a second run."""
        self.target.unlink()
        report = self.production_plan()
        self.assertEqual(maintain.summary(report)["counts"]["missing"], 1)
        self.assertIn("create-file", {row["action"] for row in report["items"]})
        result, count = self.apply_plan(report)
        self.assertEqual(count, 1)
        self.assertEqual(maintain.summary(result)["status"], "NOOP")
        self.assertEqual(self.apply_plan(report)[1], 0)

    def test_failed_network_probe_blocks_other_planned_changes(self):
        """An incomplete result never becomes NOOP or permission to write."""
        self.target.write_bytes(b"drift")
        with patch.object(maintain, "docker_networks", side_effect=OSError):
            report = self.production_plan()
            result = maintain.summary(report)
            self.assertEqual(result["status"], "INCOMPLETE")
            self.assertEqual(result["counts"]["unverifiable"], 1)
            with self.assertRaisesRegex(Blocked, "PLAN_REQUIRES_REVIEW"):
                self.apply_plan(report)
        self.assertEqual(self.target.read_bytes(), b"drift")

    def test_missing_package_and_service_drift_remain_owner_managed(self):
        """Report known runtime drift without enabling or starting anything."""
        with (
            patch.object(maintain, "installed_packages", return_value={}),
            patch.object(
                maintain,
                "run",
                return_value="LoadState=loaded\nUnitFileState=enabled\nActiveState=inactive\n",
            ),
        ):
            report = self.production_plan()
            result = maintain.summary(report)
            self.assertEqual(result["status"], "CHANGES")
            self.assertEqual(result["counts"]["missing"], 1)
            self.assertEqual(result["counts"]["different"], 1)
            self.assertEqual(result["planned_actions"], 0)
            with self.assertRaisesRegex(Blocked, "PLAN_REQUIRES_REVIEW"):
                self.apply_plan(report)

    def test_mismatched_host_precedes_probes_and_protects_generated_paths(self):
        """A different machine or a generated checkout is never a write target."""
        wrong = {**self.profile["identity"], "machine_id_sha256": "b" * 64}
        with (
            patch.object(maintain, "observed_identity", return_value=wrong),
            patch.object(maintain, "installed_packages") as probe,
            self.assertRaisesRegex(Blocked, "PRODUCTION_IDENTITY_MISMATCH"),
        ):
            self.production_plan()
        probe.assert_not_called()
        self.profile["files"][0]["path"] = str(
            self.root / "ygg-compose" / "compose.yaml"
        )
        with self.assertRaisesRegex(Blocked, "MANAGED_FILE_OUTSIDE_SCOPE"):
            self.production_plan()


class ObservationTests(unittest.TestCase):
    """Exercise layered mount identities without using a live mount."""

    def test_automount_only_is_unverifiable_and_nfs_can_match(self):
        """Use the effective backing mount and keep unmounted autofs distinct."""
        rule = {"target": "/mnt/shared", "source": "fixture:/export", "fstype": "nfs4"}
        auto = {"target": rule["target"], "source": "systemd-1", "fstype": "autofs"}
        self.assertEqual(maintain.mount_status(rule, [auto])["status"], "unverifiable")
        self.assertEqual(maintain.mount_status(rule, [auto, rule])["status"], "matched")
        self.assertEqual(maintain.mount_status(rule, [])["status"], "missing")
