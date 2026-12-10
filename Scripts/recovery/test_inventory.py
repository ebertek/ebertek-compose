"""Exercise recovery inventory secrecy, completeness and private output handling."""

import copy
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest import mock

import inventory

IMAGE_ID = "sha256:" + "a" * 64
IMAGE_DIGEST = "registry.example/app@sha256:" + "b" * 64
SECRET = "NEVER-EXPORT-THIS-CREDENTIAL"


@contextmanager
def temporary_root():
    """Keep test filesystem lifetime tied to unittest's context cleanup."""
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


def container_fixture(identifier="1" * 64, running=True, project="example"):
    """Include deliberately sensitive unselected fields in raw Docker data."""
    return {
        "Id": identifier,
        "Name": "/running" if running else "/stopped",
        "Image": IMAGE_ID,
        "Path": SECRET,
        "Args": [SECRET],
        "Config": {
            "Image": "registry.example/app:1",
            "Env": [f"PASSWORD={SECRET}"],
            "Cmd": [SECRET],
            "Entrypoint": [SECRET],
            "Labels": {
                "com.docker.compose.project": project,
                "com.docker.compose.service": "app" if project else "",
                "com.docker.compose.project.working_dir": "/srv/compose/example",
                "com.docker.compose.project.config_files": "/srv/compose/example/compose.yaml",
                "webhook": SECRET,
            },
        },
        "HostConfig": {
            "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0}
        },
        "State": {
            "Running": running,
            "Status": "running" if running else "exited",
            "Error": SECRET,
        },
        "Mounts": [
            {
                "Type": "bind",
                "Source": "/volume2/docker/app",
                "Destination": "/data",
                "RW": True,
                "Propagation": "rprivate",
            },
            {
                "Type": "bind",
                "Source": "/etc/private-config",
                "Destination": "/config",
                "RW": False,
            },
            {
                "Type": "volume",
                "Name": "example_data",
                "Source": "/var/lib/docker/volumes/example_data/_data",
                "Destination": "/volume",
                "RW": True,
            },
            {
                "Type": "volume",
                "Name": "c" * 64,
                "Source": "/var/lib/docker/volumes/anonymous/_data",
                "Destination": "/anonymous",
                "RW": True,
            },
            {"Type": "tmpfs", "Source": "", "Destination": "/tmp", "RW": True},
        ],
        "NetworkSettings": {
            "Networks": {
                "macvlan1": {
                    "IPAddress": "192.0.2.10",
                    "GlobalIPv6Address": "2001:db8::10",
                    "MacAddress": "02:00:00:00:00:10",
                    "IPAMConfig": {
                        "IPv4Address": "192.0.2.10",
                        "IPv6Address": "2001:db8::10",
                    },
                    "DriverOpts": {"token": SECRET},
                }
            }
        },
    }


class FixtureRunner(inventory.CommandRunner):
    """A deterministic local-command fixture that cannot touch Docker or systemd."""

    def __init__(self):
        super().__init__()
        self.calls = []
        self.failed_stages = set()
        self.overrides = {}
        self.invalid_stages = set()
        self.containers = [container_fixture(), container_fixture("2" * 64, False, "")]
        self.volumes = [
            {
                "Name": "example_data",
                "Driver": "local",
                "Mountpoint": "/var/lib/docker/volumes/example_data/_data",
                "Scope": "local",
                "Options": None,
            },
            {
                "Name": "c" * 64,
                "Driver": "local",
                "Mountpoint": "/var/lib/docker/volumes/anonymous/_data",
                "Scope": "local",
                "Options": None,
            },
            {
                "Name": "unused_data",
                "Driver": "local",
                "Mountpoint": "/var/lib/docker/volumes/unused_data/_data",
                "Scope": "local",
                "Options": {
                    "type": "nfs",
                    "device": ":/exports/data",
                    "o": f"password={SECRET}",
                },
            },
        ]
        self.networks = [
            {
                "Name": "macvlan1",
                "Id": "3" * 64,
                "Driver": "macvlan",
                "Scope": "local",
                "EnableIPv6": True,
                "Internal": False,
                "Labels": {"token": SECRET},
                "Options": {"parent": "eth0", "plugin-password": SECRET},
                "IPAM": {
                    "Driver": "default",
                    "Config": [{"Subnet": "192.0.2.0/24", "Gateway": "192.0.2.1"}],
                    "Options": {"token": SECRET},
                },
            }
        ]

    def text(self, command, stage):
        """Return only deterministic fixture data, recording every attempted call."""
        self.calls.append(command)
        if stage in self.failed_stages:
            self.error(stage, "command_exit_1")
            return None
        if stage in self.invalid_stages:
            return SECRET
        if stage in self.overrides:
            return json.dumps(self.overrides[stage])
        return self.fixture_output(command, stage)

    def fixture_output(self, command, stage):
        """Map known read commands to Docker, systemd and filesystem fixtures."""
        collections = {
            "container": self.containers,
            "volume": self.volumes,
            "network": self.networks,
        }
        fixed = {
            "docker.info": {
                "server_version": "test",
                "cgroup_driver": "systemd",
                "cgroup_version": "2",
            },
            "docker.images": [IMAGE_DIGEST],
            "filesystems": {
                "filesystems": [
                    {
                        "target": "/",
                        "source": "/dev/root",
                        "fstype": "ext4",
                        "uuid": "root-uuid",
                    },
                    {
                        "target": "/volume2",
                        "source": "/dev/nvme0n1p2",
                        "fstype": "xfs",
                        "uuid": "data-uuid",
                    },
                ]
            },
            "systemd.unit_files": (
                "example.timer enabled enabled\n" "manual.service disabled disabled\n"
            ),
            "systemd.runtime_units": f"manual.service loaded active running {SECRET}\n",
            "packages": "example\t1.2.3\tii \nremoved\t1.0\trc \n",
        }
        if stage in fixed:
            value = fixed[stage]
        elif command[0] == "docker" and command[1] in collections:
            values = collections[command[1]]
            field = "Id" if command[1] == "container" else "Name"
            if command[2] == "ls":
                value = "\n".join(item[field] for item in values)
            else:
                value = [next(item for item in values if item[field] == command[-1])]
        else:
            raise AssertionError(f"Unexpected fixture stage: {stage}")
        return value if isinstance(value, str) else json.dumps(value)


class InventoryFixture(unittest.TestCase):
    """Share an isolated filesystem and simulated host commands."""

    def setUp(self):
        self.root = self.enterContext(temporary_root())
        (self.root / "etc/systemd/system").mkdir(parents=True)
        (self.root / "etc/os-release").write_text(
            f'ID=ubuntu\nVERSION_ID="26.04"\nPRIVATE="{SECRET}"\n', encoding="utf-8"
        )
        self.unit = self.root / "etc/systemd/system/example.service"
        self.unit.write_text(
            f"[Service]\nEnvironment=PASSWORD={SECRET}\n", encoding="utf-8"
        )
        self.runner = FixtureRunner()
        patcher = mock.patch.object(
            inventory.shutil, "which", return_value="/usr/bin/dpkg-query"
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def collect(self):
        """Build a report without invoking any actual host command."""
        return inventory.collect_inventory("pleiades", self.runner, self.root)


class InventoryTests(InventoryFixture):
    """Test the complete inventory against metadata fixtures."""

    def test_complete_metadata_excludes_credentials_and_contents(self):
        """Complete metadata excludes credentials and contents."""
        report = self.collect()
        self.assertTrue(report["complete"])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["system"]["os_id"], "ubuntu")
        self.assertNotIn(SECRET, json.dumps(report))
        self.assertNotIn("Env", json.dumps(report))
        self.assertNotIn("Entrypoint", json.dumps(report))
        unit = report["systemd"]["local_unit_files"][0]
        self.assertEqual(unit["path"], "/etc/systemd/system/example.service")
        self.assertEqual(len(unit["sha256"]), 64)

    def test_stopped_and_unmanaged_containers_are_not_hidden(self):
        """Stopped and unmanaged containers are not hidden."""
        report = self.collect()
        containers = report["docker"]["containers"]
        self.assertEqual(len(containers), 2)
        stopped = next(item for item in containers if not item["running"])
        self.assertEqual(stopped["state"], "exited")
        self.assertEqual(stopped["compose"]["project"], "")
        listing = next(
            call
            for call in self.runner.calls
            if call[:3] == ["docker", "container", "ls"]
        )
        self.assertIn("--all", listing)
        self.assertIn("--no-trunc", listing)

    def test_read_only_and_anonymous_volume_mounts_are_recorded(self):
        """Read only and anonymous volume mounts are recorded."""
        mounts = self.collect()["docker"]["containers"][0]["mounts"]
        read_only = next(item for item in mounts if item["target"] == "/config")
        self.assertTrue(read_only["read_only"])
        anonymous = next(item for item in mounts if item["target"] == "/anonymous")
        self.assertEqual(anonymous["volume_name"], "c" * 64)
        self.assertEqual(len(mounts), 5)

    def test_unused_volumes_and_redacted_driver_options_remain_visible(self):
        """Unused volumes and redacted driver options remain visible."""
        volumes = self.collect()["docker"]["volumes"]
        unused = next(item for item in volumes if item["name"] == "unused_data")
        self.assertEqual(unused["options"], {"type": "nfs"})
        self.assertEqual(unused["redacted_option_keys"], ["device", "o"])
        self.assertNotIn(SECRET, json.dumps(volumes))

    def test_network_allowlist_preserves_recovery_topology(self):
        """Network allowlist preserves recovery topology."""
        network = self.collect()["docker"]["networks"][0]
        self.assertEqual(network["options"], {"parent": "eth0"})
        self.assertEqual(
            network["ipam_config"], [{"subnet": "192.0.2.0/24", "gateway": "192.0.2.1"}]
        )
        self.assertEqual(network["redacted_ipam_option_keys"], ["token"])
        self.assertNotIn(SECRET, json.dumps(network))

    def test_pullable_image_digest_is_collected_once_for_shared_image(self):
        """Pullable image digest is collected once for shared image."""
        images = self.collect()["docker"]["images"]
        self.assertEqual(
            images,
            [
                {
                    "id": IMAGE_ID,
                    "repo_digests": [IMAGE_DIGEST],
                    "registry_digest_available": True,
                }
            ],
        )
        calls = [
            call
            for call in self.runner.calls
            if call[:3] == ["docker", "image", "inspect"]
        ]
        self.assertEqual(len(calls), 1)
        self.assertIn("{{json .RepoDigests}}", calls[0])

    def test_missing_tool_produces_partial_report(self):
        """Missing tool produces partial report."""
        self.runner.failed_stages.add("docker.volume.list")
        report = self.collect()
        self.assertFalse(report["complete"])
        self.assertIn(
            {"stage": "docker.volume.list", "code": "command_exit_1"}, report["errors"]
        )
        self.assertEqual(len(report["docker"]["containers"]), 2)

    def test_invalid_tool_json_is_not_logged(self):
        """Invalid tool json is not logged."""
        self.runner.invalid_stages.add("docker.container.inspect")
        report = self.collect()
        self.assertFalse(report["complete"])
        self.assertNotIn(SECRET, json.dumps(report))
        self.assertEqual(report["docker"]["containers"], [])

    def test_filesystem_identity_uses_longest_mount_prefix(self):
        """Filesystem identity uses longest mount prefix."""
        records = self.collect()["filesystems"]
        application = next(
            item for item in records if item["path"] == "/volume2/docker/app"
        )
        self.assertEqual(application["mount_source"], "/dev/nvme0n1p2")
        self.assertEqual(application["fstype"], "xfs")
        self.assertEqual(application["uuid"], "data-uuid")

    def test_unit_symlinks_are_recorded_without_reading_targets(self):
        """Unit symlinks are recorded without reading targets."""
        target = self.root / "private-unit-content"
        target.write_text(SECRET, encoding="utf-8")
        link = self.root / "etc/systemd/system/linked.service"
        link.symlink_to(target)
        report = self.collect()
        unit = next(
            item
            for item in report["systemd"]["local_unit_files"]
            if item["path"].endswith("linked.service")
        )
        self.assertEqual(unit["symlink_target"], str(target))
        self.assertNotIn("sha256", unit)
        self.assertNotIn(SECRET, json.dumps(report))

    def test_packages_exclude_removed_packages(self):
        """Packages exclude removed packages."""
        packages = self.collect()["packages"]
        self.assertEqual(
            packages,
            {"manager": "dpkg", "items": [{"name": "example", "version": "1.2.3"}]},
        )

    def test_running_disabled_service_is_not_hidden(self):
        """Active services remain covered even when their unit files are disabled."""
        systemd = self.collect()["systemd"]
        self.assertEqual(
            systemd["runtime_units"],
            [
                {
                    "unit": "manual.service",
                    "load": "loaded",
                    "active": "active",
                    "sub": "running",
                }
            ],
        )
        self.assertIn(
            {"unit": "manual.service", "state": "disabled", "preset": "disabled"},
            systemd["unit_files"],
        )
        self.assertEqual(len(systemd["enabled_units"]), 1)
        self.assertNotIn(SECRET, json.dumps(systemd))

    def test_cron_hashes_do_not_export_commands_or_credentials(self):
        """Cron command contents are hashed and never copied into inventory."""
        directory = self.root / "var/spool/cron/crontabs"
        directory.mkdir(parents=True)
        crontab = directory / "root"
        crontab.write_text(
            f"0 0 * * * /example --password={SECRET}\n", encoding="utf-8"
        )
        report = self.collect()
        self.assertTrue(report["complete"])
        record = report["cron"]["files"][0]
        self.assertEqual(record["path"], "/var/spool/cron/crontabs/root")
        self.assertEqual(len(record["sha256"]), 64)
        self.assertNotIn(SECRET, json.dumps(report))

    def test_empty_docker_info_is_incomplete(self):
        """An empty object cannot be mistaken for successful Docker metadata."""
        self.runner.overrides["docker.info"] = {}
        report = self.collect()
        self.assertFalse(report["complete"])
        self.assertIn(
            {"stage": "docker.info", "code": "incomplete_metadata"}, report["errors"]
        )

    def test_null_container_inspection_is_incomplete(self):
        """JSON null cannot make discovered containers disappear silently."""
        self.runner.overrides["docker.container.inspect"] = None
        report = self.collect()
        self.assertFalse(report["complete"])
        self.assertEqual(report["docker"]["containers"], [])

    def test_missing_mount_table_blocks_completeness(self):
        """Missing filesystem provenance is an explicit capture failure."""
        self.runner.overrides["filesystems"] = {"filesystems": []}
        report = self.collect()
        self.assertFalse(report["complete"])
        self.assertTrue(all(not item["mapped"] for item in report["filesystems"]))

    def test_unknown_host_is_rejected(self):
        """Unknown host is rejected."""
        with self.assertRaisesRegex(inventory.InventoryError, "unknown_host"):
            inventory.collect_inventory("unapproved", self.runner, self.root)


class MountMetadataTests(InventoryFixture):
    """Preserve mount declarations and uncertainty without exposing raw options."""

    def test_configured_tmpfs_does_not_replace_a_volume_observation(self):
        """A potentially shadowed volume stays inventoried with safe tmpfs options."""
        self.runner.containers[0]["HostConfig"]["Tmpfs"] = {
            "/anonymous": f"rw,size=256m,mode=1777,password={SECRET},{SECRET}",
            "/scratch": "",
            "/app/xdg": "uid=1028,gid=100,exec,size=50M,mode=0755",
        }
        report = self.collect()
        container = report["docker"]["containers"][0]
        declarations = {item["target"]: item for item in container["configured_tmpfs"]}
        self.assertTrue(report["complete"])
        self.assertEqual(
            declarations["/anonymous"]["options"], ["rw", "size=256m", "mode=1777"]
        )
        self.assertEqual(declarations["/anonymous"]["redacted_option_count"], 2)
        self.assertEqual(declarations["/scratch"]["options"], [])
        self.assertIn("uid=1028", declarations["/app/xdg"]["options"])
        volume = next(
            item for item in container["mounts"] if item["target"] == "/anonymous"
        )
        self.assertEqual(volume["type"], "volume")
        self.assertEqual(volume["volume_name"], "c" * 64)
        self.assertNotIn(SECRET, json.dumps(report))

    def test_invalid_tmpfs_metadata_is_incomplete_without_disclosure(self):
        """Malformed declarations cannot silently turn into an empty success."""
        for value in (
            [SECRET],
            {"/tmp": [SECRET]},
            {"relative": "rw"},
            {"/tmp/../other": "rw"},
            {"/tmp\n" + SECRET: "rw"},
        ):
            with self.subTest(value_type=type(value).__name__):
                self.runner.containers[0]["HostConfig"]["Tmpfs"] = value
                report = self.collect()
                self.assertFalse(report["complete"])
                self.assertEqual(len(report["docker"]["containers"]), 1)
                self.assertIn(
                    {
                        "stage": "docker.container.inspect",
                        "code": "incomplete_metadata",
                    },
                    report["errors"],
                )
                self.assertNotIn(SECRET, json.dumps(report))

    def test_equal_target_mount_layers_are_ambiguous_in_either_order(self):
        """Findmnt ordering cannot choose between an automounter and its NFS layer."""
        mounts = [
            {"target": "/", "source": "/dev/root", "fstype": "ext4", "uuid": "root"},
            {"target": "/volume2", "source": "systemd-1", "fstype": "autofs"},
            {
                "target": "/volume2",
                "source": "nas:/export",
                "fstype": "nfs4",
                "options": SECRET,
            },
        ]
        results = []
        for ordered in (mounts, list(reversed(mounts))):
            self.runner.overrides["filesystems"] = {"filesystems": ordered}
            report = self.collect()
            self.assertTrue(report["complete"])
            results.append(report["filesystems"])
        self.assertEqual(results[0], results[1])
        mapped = next(
            item for item in results[0] if item["path"] == "/volume2/docker/app"
        )
        self.assertTrue(mapped["mapped"])
        self.assertTrue(mapped["ambiguous"])
        self.assertEqual(mapped["mount_target"], "/volume2")
        self.assertNotIn("mount_source", mapped)
        self.assertNotIn("fstype", mapped)
        self.assertNotIn("uuid", mapped)
        self.assertEqual(
            {item["fstype"] for item in mapped["mount_candidates"]}, {"autofs", "nfs4"}
        )
        self.assertNotIn(SECRET, json.dumps(results))

    def test_single_automounter_remains_observed_without_inventing_backing(self):
        """An autofs-only table entry is recorded without claiming an NFS export."""
        self.runner.overrides["filesystems"] = {
            "filesystems": [{"target": "/", "source": "systemd-1", "fstype": "autofs"}]
        }
        mapped = self.collect()["filesystems"][0]
        self.assertFalse(mapped["ambiguous"])
        self.assertEqual(mapped["fstype"], "autofs")
        self.assertEqual(mapped["mount_source"], "systemd-1")


class InventoryCommandTests(InventoryFixture):
    """Verify CLI status reporting remains sanitized and fail closed."""

    def test_main_prints_counts_only(self):
        """Main prints counts only."""
        report = self.collect()
        output = io.StringIO()
        with mock.patch.object(
            inventory, "collect_inventory", return_value=report
        ), redirect_stdout(output):
            code = inventory.main(["--host", "pleiades"])
        summary = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(summary["containers"], 2)
        self.assertFalse(summary["recovery_verified"])
        self.assertFalse(summary["report_saved"])
        self.assertNotIn("example", output.getvalue())
        self.assertNotIn("/volume2", output.getvalue())

    def test_main_partial_report_has_nonzero_exit(self):
        """Main partial report has nonzero exit."""
        report = self.collect()
        report["complete"] = False
        report["errors"] = [{"stage": "test", "code": "command_timeout"}]
        with mock.patch.object(
            inventory, "collect_inventory", return_value=report
        ), redirect_stdout(io.StringIO()):
            self.assertEqual(inventory.main(["--host", "hc"]), 2)

    def test_main_malformed_metadata_never_prints_exception_payload(self):
        """Unexpected metadata errors are sanitized at the command boundary."""
        output = io.StringIO()
        with mock.patch.object(
            inventory, "collect_inventory", side_effect=ValueError(SECRET)
        ), redirect_stdout(output):
            self.assertEqual(inventory.main(["--host", "hc"]), 2)
        self.assertNotIn(SECRET, output.getvalue())


class CommandRunnerTests(unittest.TestCase):
    """Verify error handling never includes external program output."""

    def test_failure_does_not_expose_stdout_stderr(self):
        """Failure does not expose stdout stderr."""
        runner = inventory.CommandRunner()
        process = subprocess.CompletedProcess(["docker"], 1, SECRET, SECRET)
        with mock.patch.object(
            inventory.subprocess, "run", return_value=process
        ) as run:
            self.assertIsNone(runner.text(["docker", "info"], "docker.info"))
        self.assertEqual(
            runner.errors, [{"stage": "docker.info", "code": "command_exit_1"}]
        )
        self.assertFalse(run.call_args.kwargs.get("shell", False))
        self.assertEqual(run.call_args.kwargs["timeout"], 30)

    def test_unavailable_command_and_timeout_are_sanitized(self):
        """Unavailable command and timeout are sanitized."""
        for exception, expected in (
            (FileNotFoundError(SECRET), "command_unavailable"),
            (
                subprocess.TimeoutExpired([SECRET], 30, output=SECRET, stderr=SECRET),
                "command_timeout",
            ),
        ):
            with self.subTest(expected=expected):
                runner = inventory.CommandRunner()
                with mock.patch.object(
                    inventory.subprocess, "run", side_effect=exception
                ):
                    self.assertIsNone(runner.text(["docker"], "docker.info"))
                self.assertEqual(runner.errors[0]["code"], expected)
                self.assertNotIn(SECRET, json.dumps(runner.errors))


class PrivateReportTests(unittest.TestCase):
    """Verify reports cannot be accidentally exposed through output permissions."""

    def setUp(self):
        self.root = self.enterContext(temporary_root())
        self.report = {
            "sensitivity": "private",
            "example": "metadata",
            "report_type": "recovery_report",
            "managed_by": "ygg-recovery",
        }

    def test_new_private_directory_and_report_permissions(self):
        """New private directory and report permissions."""
        target = self.root / "private" / "inventory.json"
        inventory.write_private_report(self.report, target)
        self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), self.report)
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_safe_report_can_be_replaced_atomically(self):
        """Safe report can be replaced atomically."""
        target = self.root / "private" / "inventory.json"
        inventory.write_private_report(self.report, target)
        replacement = copy.deepcopy(self.report)
        replacement["example"] = "updated"
        inventory.write_private_report(replacement, target)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), replacement)

    def test_public_parent_is_rejected_without_chmod(self):
        """Public parent is rejected without chmod."""
        parent = self.root / "public"
        parent.mkdir(mode=0o755)
        parent.chmod(0o755)
        with self.assertRaisesRegex(
            inventory.InventoryError, "output_directory_must_be_owned_and_0700"
        ):
            inventory.write_private_report(self.report, parent / "inventory.json")
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o755)
        self.assertFalse((parent / "inventory.json").exists())

    def test_output_symlink_is_rejected_and_target_preserved(self):
        """Output symlink is rejected and target preserved."""
        original = self.root / "original"
        original.write_text("preserve", encoding="utf-8")
        link = self.root / "inventory.json"
        link.symlink_to(original)
        with self.assertRaisesRegex(inventory.InventoryError, "unsafe_existing_output"):
            inventory.write_private_report(self.report, link)
        self.assertEqual(original.read_text(encoding="utf-8"), "preserve")

    def test_parent_symlink_is_rejected(self):
        """Parent symlink is rejected."""
        real = self.root / "real"
        real.mkdir(mode=0o700)
        link = self.root / "link"
        link.symlink_to(real, target_is_directory=True)
        with self.assertRaises(OSError):
            inventory.write_private_report(self.report, link / "inventory.json")
        self.assertEqual(list(real.iterdir()), [])

    def test_hardlinked_file_is_rejected(self):
        """Hardlinked file is rejected."""
        target = self.root / "inventory.json"
        target.write_text("preserve", encoding="utf-8")
        target.chmod(0o600)
        os.link(target, self.root / "other-link")
        with self.assertRaisesRegex(inventory.InventoryError, "unsafe_existing_output"):
            inventory.write_private_report(self.report, target)
        self.assertEqual(target.read_text(encoding="utf-8"), "preserve")

    def test_existing_world_readable_file_is_not_overwritten(self):
        """Existing world readable file is not overwritten."""
        target = self.root / "inventory.json"
        target.write_text("preserve", encoding="utf-8")
        target.chmod(0o644)
        with self.assertRaisesRegex(inventory.InventoryError, "unsafe_existing_output"):
            inventory.write_private_report(self.report, target)
        self.assertEqual(target.read_text(encoding="utf-8"), "preserve")

    def test_parent_traversal_is_rejected(self):
        """Parent traversal is rejected."""
        with self.assertRaisesRegex(inventory.InventoryError, "unsafe_output_path"):
            inventory.write_private_report(
                self.report, self.root / "private/../inventory.json"
            )

    def test_unrelated_private_file_is_not_overwritten(self):
        """A mode-0600 credential file is not a replaceable recovery report."""
        target = self.root / "inventory.json"
        target.write_text(SECRET, encoding="utf-8")
        target.chmod(0o600)
        with self.assertRaisesRegex(
            inventory.InventoryError, "existing_output_is_not_a_recovery_report"
        ):
            inventory.write_private_report(self.report, target)
        self.assertEqual(target.read_text(encoding="utf-8"), SECRET)

    def test_report_for_different_host_is_not_overwritten(self):
        """Reports for separate hosts cannot overwrite each other's evidence."""
        target = self.root / "inventory.json"
        first = {**self.report, "host": "pleiades"}
        inventory.write_private_report(first, target)
        with self.assertRaisesRegex(
            inventory.InventoryError,
            "existing_output_is_not_a_matching_recovery_report",
        ):
            inventory.write_private_report({**self.report, "host": "hc"}, target)
        self.assertEqual(
            json.loads(target.read_text(encoding="utf-8"))["host"], "pleiades"
        )

    def test_report_for_different_kind_is_not_overwritten(self):
        """An audit cannot replace the original host inventory at the same path."""
        target = self.root / "inventory.json"
        inventory.write_private_report(
            {**self.report, "report_type": "host_inventory"}, target
        )
        with self.assertRaisesRegex(
            inventory.InventoryError,
            "existing_output_is_not_a_matching_recovery_report",
        ):
            inventory.write_private_report(
                {**self.report, "report_type": "coverage_audit"}, target
            )


if __name__ == "__main__":
    unittest.main()
