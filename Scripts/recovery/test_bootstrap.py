"""Offline recovery bootstrap and Restic adapter tests."""

import copy
import os
import tempfile
import unittest
from pathlib import Path
from string import Template
from unittest.mock import patch

import bootstrap
import restic_job


class IdentityTests(unittest.TestCase):
    """Refuse wrong identity, interfaces, mounts and ambiguous evidence."""

    def test_role_host_and_isolation(self):
        """Match all explicit target identifiers and require isolation."""
        target = {
            "role": "hc",
            "hostname": "recovery-test",
            "machine_id": "a" * 32,
            "isolated": True,
        }
        bootstrap.verify_target("hc", target, "recovery-test", "a" * 32)
        with self.assertRaisesRegex(bootstrap.Blocked, "ROLE_MISMATCH"):
            bootstrap.verify_target("pleiades", target, "recovery-test", "a" * 32)
        with self.assertRaisesRegex(bootstrap.Blocked, "TARGET_HOSTNAME_MISMATCH"):
            bootstrap.verify_target("hc", target, "hc", "a" * 32)
        with self.assertRaisesRegex(bootstrap.Blocked, "TARGET_MACHINE_MISMATCH"):
            bootstrap.verify_target("hc", target, "recovery-test", "b" * 32)
        with self.assertRaisesRegex(bootstrap.Blocked, "TARGET_ISOLATION_REQUIRED"):
            bootstrap.verify_target(
                "hc", {**target, "isolated": False}, "recovery-test", "a" * 32
            )

    def test_missing_ambiguous_and_renamed_nic(self):
        """Refuse a missing, duplicated, or renamed NIC."""
        nic = {"name": "eth1", "mac": "02:00:00:00:00:08"}
        bootstrap.verify_nics([nic], [nic])
        for actual in ([], [nic, {**nic, "name": "eth2"}], [{**nic, "name": "eth2"}]):
            with self.subTest(actual=actual), self.assertRaisesRegex(
                bootstrap.Blocked, "NIC_MISSING_OR_AMBIGUOUS"
            ):
                bootstrap.verify_nics([nic], actual)

    def test_nfs_uses_effective_identity(self):
        """Resolve the NFS mount when its automount shares the target."""
        expected = {"target": "/mnt/data", "fstype": "nfs4", "source": "nas:/export"}
        auto = {"target": "/mnt/data", "fstype": "autofs", "source": "systemd-1"}
        self.assertEqual(
            bootstrap.verify_mounts([expected], [auto, expected]), {"/mnt/data"}
        )
        for rows in ([auto], [auto, expected, expected]):
            with self.assertRaisesRegex(
                bootstrap.Blocked, "MOUNT_MISSING_OR_AMBIGUOUS"
            ):
                bootstrap.verify_mounts([expected], rows)
        with self.assertRaisesRegex(bootstrap.Blocked, "MOUNT_SOURCE_MISMATCH"):
            bootstrap.verify_mounts(
                [expected], [auto, {**expected, "source": "nas:/other"}]
            )
        with self.assertRaisesRegex(bootstrap.Blocked, "REQUIRED_MOUNT_UNMAPPED"):
            bootstrap.verify_required_mounts(["/mnt/other"], [expected])

    def test_wrong_local_uuid(self):
        """Reject a filesystem whose UUID differs from the target plan."""
        root = {"target": "/", "fstype": "ext4", "source": "/dev/vda", "uuid": "good"}
        with self.assertRaisesRegex(bootstrap.Blocked, "FILESYSTEM_UUID_MISMATCH"):
            bootstrap.verify_mounts([root], [{**root, "uuid": "different"}])

    def test_isolated_macvlan_parameters(self):
        """Check both address families and reject an existing wrong network."""
        variables = (
            b"YGG_RECOVERY_NETWORK=1\nYGG_PARENT=eth1\nYGG_HOST_IFACE=mac-host\n"
            b"YGG_DOCKER_NET=isolated\nYGG_DOCKER_SUBNET4=192.0.2.0/24\n"
            b"YGG_DOCKER_GATEWAY4=192.0.2.1\nYGG_DOCKER_RANGE4=192.0.2.128/25\n"
            b"YGG_HOST_ADDR4=192.0.2.129/32\nYGG_DOCKER_SUBNET6=2001:db8::/64\n"
            b"YGG_DOCKER_GATEWAY6=2001:db8::1\nYGG_DOCKER_RANGE6=2001:db8::8000/113\n"
            b"YGG_HOST_ADDR6=2001:db8::8001/128\n"
        )
        options = bootstrap.verify_macvlan(variables, [{"name": "eth1"}])
        self.assertEqual(options["YGG_DOCKER_NET"], "isolated")
        with self.assertRaisesRegex(bootstrap.Blocked, "MACVLAN_PARENT_MISMATCH"):
            bootstrap.verify_macvlan(variables, [{"name": "eth2"}])
        with self.assertRaisesRegex(bootstrap.Blocked, "MACVLAN_SUBNET_MISMATCH"):
            bootstrap.verify_macvlan(
                variables.replace(b"192.0.2.129", b"198.51.100.1"), [{"name": "eth1"}]
            )
        with patch.object(
            bootstrap, "run", side_effect=["isolated\n", '"bridge"\t"eth1"\t[]']
        ), self.assertRaisesRegex(
            bootstrap.Blocked, "DOCKER_NETWORK_IDENTITY_MISMATCH"
        ):
            bootstrap.verify_existing_macvlan(options)


class FileTests(unittest.TestCase):
    """Verify all materialization inputs before any writes."""

    def test_account_creation_requires_explicit_request(self):
        """Plan exact numeric identities without changing a prepared account."""
        account = {
            "name": "recovery_user",
            "uid": 420,
            "group": "recovery_group",
            "gid": 421,
            "groups": {"recovery_group": 421},
            "memberships": [421],
            "home": "/srv/recovery",
            "shell": "/bin/false",
        }
        with patch.object(bootstrap, "lookup_account", return_value=None):
            commands = bootstrap.account_plan([account])
            self.assertEqual(
                commands[0], ("groupadd", "--gid", "421", "recovery_group")
            )
            self.assertIn("--no-create-home", commands[1])
            with self.assertRaisesRegex(bootstrap.Blocked, "ACCOUNT_MISSING"):
                bootstrap.check_accounts([account])

    def test_template_operands_and_core_order(self):
        """Render all unit templates and refuse multi-line operands."""
        for path in bootstrap.TEMPLATES.glob("*.in"):
            fields = Template(path.read_text()).get_identifiers()
            values = {key: "synthetic" for key in fields}
            item = {"template": path.name, "parameters": values}
            result = bootstrap.render_unit(item).decode()
            self.assertIn(
                "[Service]" if ".timer." not in path.name else "[Timer]", result
            )
            self.assertNotIn("${", result)
            if fields:
                item["parameters"][fields[0]] = "one\nExecStart=unsafe"
                with self.assertRaisesRegex(bootstrap.Blocked, "INVALID_UNIT_OPERAND"):
                    bootstrap.render_unit(item)
        core = bootstrap.render_unit(
            {"template": f"{bootstrap.CORE_UNIT}.in", "parameters": {}}
        ).decode()
        self.assertIn("Requires=docker.service", core)
        self.assertIn("up --detach --wait mongo komodo", core)

    def test_missing_secret_and_changed_capture(self):
        """Refuse missing and modified bundle artifacts."""
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            artifact = directory / "password"
            manifest = {
                "units": [],
                "files": [
                    {
                        "target": "/etc/recovery-password",
                        "input": "password",
                        "sha256": bootstrap.sha256(b"approved"),
                        "mode": "0600",
                        "uid": 0,
                        "gid": 0,
                    }
                ],
            }
            with self.assertRaisesRegex(bootstrap.Blocked, "REQUIRED_INPUT_MISSING"):
                bootstrap.install_plan(manifest, directory)
            artifact.write_bytes(b"changed")
            artifact.chmod(0o600)
            with self.assertRaisesRegex(bootstrap.Blocked, "CAPTURE_HASH_MISMATCH"):
                bootstrap.install_plan(manifest, directory)
            artifact.write_bytes(b"approved")
            self.assertEqual(len(bootstrap.install_plan(manifest, directory)), 1)

    def test_missing_and_mismatched_native_binary(self):
        """Use the expected executable hash as the native identity."""
        with tempfile.TemporaryDirectory() as root:
            binary = Path(root) / "periphery"
            manifest = {
                "binaries": [
                    {"path": str(binary), "sha256": bootstrap.sha256(b"binary")}
                ]
            }
            with self.assertRaisesRegex(bootstrap.Blocked, "NATIVE_BINARY_MISSING"):
                bootstrap.verify_binaries(manifest)
            binary.write_bytes(b"bad")
            binary.chmod(0o700)
            with self.assertRaisesRegex(bootstrap.Blocked, "NATIVE_BINARY_MISMATCH"):
                bootstrap.verify_binaries(manifest)
            binary.write_bytes(b"binary")
            bootstrap.verify_binaries(manifest)

    def test_idempotent_install_refuses_overwrite_and_link(self):
        """Keep identical files and reject changes or symlinks."""
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "config"
            args = (0o600, os.getuid(), os.getgid())
            bootstrap.materialize(target, b"one", *args)
            bootstrap.materialize(target, b"one", *args)
            with self.assertRaisesRegex(
                bootstrap.Blocked, "INSTALL_EXISTING_FILE_DIFFERS"
            ):
                bootstrap.materialize(target, b"two", *args)
            link = target.with_name("link")
            link.symlink_to(target)
            with self.assertRaisesRegex(bootstrap.Blocked, "INSTALL_SYMLINK"):
                bootstrap.materialize(link, b"one", *args)

    def test_unresolved_owner(self):
        """Require an existing owner before adopting Restic units."""
        manifest = {"role": "pleiades", "units": [{"target": "restic-backup.service"}]}
        with self.assertRaisesRegex(bootstrap.Blocked, "BACKUP_OWNERSHIP_UNRESOLVED"):
            bootstrap.verify_backup_owner(manifest)
        manifest["restic_owner"] = {
            "systemd_units": ["restic-backup.service"],
            "repository_id_evidence": "test-evidence",
            "credential_reference": "test-reference",
        }
        bootstrap.verify_backup_owner(manifest)


class ResumeTests(unittest.TestCase):
    """Check recovery after an interrupted stage and reject changed input."""

    def test_interrupted_stage_can_resume_safely(self):
        """Resume the same journal after an interrupted stage."""
        calls = []

        def check():
            calls.append("platform")

        def broken():
            raise bootstrap.Blocked("INTERRUPTED")

        def retry():
            calls.append("storage")

        with tempfile.TemporaryDirectory() as root:
            journal = Path(root) / "stages.json"
            with self.assertRaisesRegex(bootstrap.Blocked, "INTERRUPTED"):
                bootstrap.resume(
                    journal,
                    "id",
                    [("platform", check), ("storage-and-network", broken)],
                )
            self.assertEqual(bootstrap.read_json(journal)["completed"], ["platform"])
            completed = bootstrap.resume(
                journal, "id", [("platform", check), ("storage-and-network", retry)]
            )
            self.assertEqual(completed, ["platform", "storage-and-network"])
            self.assertEqual(calls, ["platform", "platform", "storage"])
            with self.assertRaisesRegex(bootstrap.Blocked, "JOURNAL_MISMATCH"):
                bootstrap.resume(journal, "changed", [])


class InstallationIdentityTests(unittest.TestCase):
    """Resolving approval blockers must not invalidate an unchanged installation."""

    def setUp(self):
        self.source = "a" * 40
        self.manifest = {
            "role": "hc",
            "version": "10",
            "blocking_issues": ["Independent recovery evidence pending"],
            "control_plane": ["periphery.service"],
            "units": [],
            "files": [],
        }
        self.target = {"hostname": "recovery-test", "machine_id": "b" * 32}
        self.files = [(Path("/etc/recovery/config"), b"approved", 0o600, 0, 0)]

    def identity(self, **changes):
        """Use the production identity builder with optional changed inputs."""
        inputs = {
            "source_revision": self.source,
            "manifest": self.manifest,
            "target": self.target,
            "files": self.files,
        }
        return bootstrap.installation_identity(**(inputs | changes))

    def test_resolved_blockers_allow_the_installed_journal_to_activate(self):
        """The documented install, resolve evidence, activate transition can resume."""
        calls = []
        actions = [
            (stage, lambda name=stage: calls.append(name)) for stage in bootstrap.STAGES
        ]
        with tempfile.TemporaryDirectory() as root:
            journal = Path(root) / "stages.json"
            bootstrap.resume(journal, self.identity(), actions[:4])
            resolved = copy.deepcopy(self.manifest)
            resolved["blocking_issues"] = []
            completed = bootstrap.resume(
                journal, self.identity(manifest=resolved), actions
            )
            self.assertEqual(completed, list(bootstrap.STAGES))
            self.assertEqual(calls, list(bootstrap.STAGES[:4]) + list(bootstrap.STAGES))
            self.assertTrue(self.manifest["blocking_issues"])

    def test_other_installation_inputs_still_block_journal_reuse(self):
        """Source, target, file bytes/metadata and other profile settings stay pinned."""
        changes = [
            {"source_revision": "c" * 40},
            {"target": {**self.target, "machine_id": "d" * 32}},
            {"manifest": {**self.manifest, "version": "11"}},
            {"files": [(Path("/etc/recovery/other"), b"approved", 0o600, 0, 0)]},
            {"files": [(self.files[0][0], b"modified", 0o600, 0, 0)]},
            {"files": [(self.files[0][0], b"approved", 0o640, 0, 0)]},
            {"files": [(self.files[0][0], b"approved", 0o600, 1000, 0)]},
            {"files": [(self.files[0][0], b"approved", 0o600, 0, 1000)]},
        ]
        with tempfile.TemporaryDirectory() as root:
            journal = Path(root) / "stages.json"
            bootstrap.resume(journal, self.identity(), [("platform", lambda: None)])
            before = journal.read_bytes()
            for change in changes:
                with self.subTest(field=next(iter(change))), self.assertRaisesRegex(
                    bootstrap.Blocked, "JOURNAL_MISMATCH"
                ):
                    bootstrap.resume(journal, self.identity(**change), [])
                self.assertEqual(journal.read_bytes(), before)

    def test_activation_still_requires_resolved_blockers_and_passing_coverage(self):
        """Ignoring advisory text in the journal does not bypass either start gate."""
        with patch.object(bootstrap, "evaluate") as evaluate, self.assertRaisesRegex(
            bootstrap.Blocked, "RECOVERY_COVERAGE_REQUIRED"
        ):
            bootstrap.check_activation(
                self.manifest, self.target, "inventory", "policy"
            )
        evaluate.assert_not_called()
        resolved = {**self.manifest, "blocking_issues": []}
        with patch.object(bootstrap, "read_json", return_value={}), patch.object(
            bootstrap, "evaluate", return_value={"ready": False}
        ), self.assertRaisesRegex(bootstrap.Blocked, "RECOVERY_COVERAGE_BLOCKED"):
            bootstrap.check_activation(resolved, self.target, "inventory", "policy")


class ResticTests(unittest.TestCase):
    """Test argument construction without running a job."""

    def test_existing_job_shapes(self):
        """Preserve the backup, check and retention argument shapes."""
        with tempfile.TemporaryDirectory() as root:
            binary = Path(root) / "restic"
            binary.touch()
            exclude = Path(root) / "excludes"
            exclude.touch()
            config = {
                "binary": str(binary),
                "exclude_file": str(exclude),
                "sources": ["/srv/data"],
                "retention": {"daily": 7, "weekly": 3, "monthly": 2},
            }
            self.assertEqual(
                restic_job.command_for("backup", config),
                [
                    str(binary),
                    "backup",
                    "--exclude-file",
                    str(exclude),
                    "--",
                    "/srv/data",
                ],
            )
            self.assertEqual(
                restic_job.command_for("check", config), [str(binary), "check"]
            )
            self.assertEqual(restic_job.command_for("prune", config)[-1], "--prune")
            with self.assertRaisesRegex(ValueError, "Retention not approved"):
                restic_job.command_for("prune", {**config, "retention": {}})
