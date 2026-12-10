"""Exercise fail-closed recovery coverage and sanitized reporting."""

import copy
import io
import json
import shutil
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import coverage as recovery_coverage
import inventory as recovery_inventory
from test_inventory import FixtureRunner

NOW = datetime.now(UTC)
IMAGE = "registry.example/app:1"
IMAGE_ID = "sha256:" + "a" * 64
SECRET = "NEVER-LOG-PRIVATE-RECOVERY-DETAILS"


def evidence():
    """Return a synthetic independently recorded verification."""
    return {
        "status": "verified",
        "verified_at": (NOW - timedelta(seconds=60)).isoformat(),
        "reference": "test-record:synthetic-isolated-restore",
    }


def backup(kind, source):
    """Declare complete recovery evidence for one exact synthetic source."""
    return {
        "type": kind,
        "source": source,
        "classification": "backup",
        "method": "application-native",
        "consistency_ref": "recipe:online-snapshot",
        "offhost_ref": "backup-location:independent-store",
        "restore_ref": "recipe:isolated-restore",
        "backup_evidence": evidence(),
        "restore_evidence": evidence(),
    }


def fixtures():
    """Provide inventory including read-only state and a named volume."""
    inventory = {
        "schema_version": 1,
        "host": "pleiades",
        "captured_at": (NOW - timedelta(seconds=30)).isoformat(),
        "complete": True,
        "errors": [],
        "sensitivity": "private",
        "system": {},
        "docker": {
            "containers": [
                {
                    "id": "1" * 64,
                    "name": "example-app",
                    "state": "running",
                    "running": True,
                    "image": IMAGE,
                    "image_id": IMAGE_ID,
                    "compose": {"project": "example", "service": "app"},
                    "mounts": [
                        {
                            "type": "bind",
                            "source": "/data/app",
                            "target": "/data",
                            "read_only": False,
                        },
                        {
                            "type": "bind",
                            "source": "/etc/app/config",
                            "target": "/config",
                            "read_only": True,
                        },
                        {
                            "type": "volume",
                            "source": "/var/lib/docker/volumes/example_data/_data",
                            "volume_name": "example_data",
                            "target": "/volume",
                            "read_only": False,
                        },
                        {
                            "type": "tmpfs",
                            "source": "",
                            "target": "/tmp",
                            "read_only": False,
                        },
                    ],
                }
            ],
            "volumes": [{"name": "example_data"}],
            "images": [
                {
                    "id": IMAGE_ID,
                    "repo_digests": ["registry.example/app@sha256:" + "b" * 64],
                    "registry_digest_available": True,
                }
            ],
            "networks": [],
        },
        "filesystems": [
            {
                "path": "/data/app",
                "mount_source": "/dev/example",
                "fstype": "ext4",
                "uuid": "synthetic-volume",
                "mapped": True,
            }
        ],
        "systemd": {},
        "packages": {},
    }
    policy = {
        "schema_version": 1,
        "host": "pleiades",
        "inventory_max_age_seconds": 3600,
        "evidence_max_age_seconds": 3600,
        "services": [{"project": "example", "service": "app", "images": [IMAGE]}],
        "sources": [
            backup("bind", "/data/app"),
            {
                "type": "bind",
                "source": "/etc/app/config",
                "classification": "git",
                "repository": "owner/private-source",
                "path": "app/config",
                "revision": "c" * 40,
                "materialize_ref": "recipe:install-config",
            },
            backup("volume", "example_data"),
        ],
        "bootstrap": {"recipe_ref": "recipe:bootstrap", "evidence": evidence()},
        "independent_credentials": {
            "location_ref": "escrow:independent-recovery-kit",
            "survives_loss_of_both_hosts": True,
            "evidence": evidence(),
        },
    }
    return inventory, policy


class CoverageFixture(unittest.TestCase):
    """Shared complete inventory and policy for coverage scenarios."""

    def setUp(self):
        self.inventory, self.policy = fixtures()

    def report(self):
        """Evaluate fixtures with an explicit stable clock."""
        return recovery_coverage.evaluate(self.inventory, self.policy, now=NOW)

    def codes(self):
        """Return issue codes without relying on private report details."""
        return {blocker["code"] for blocker in self.report()["blockers"]}


class ContainerCoverageTests(CoverageFixture):
    """Every observed runtime object requires explicit recovery coverage."""

    def test_complete_recorded_evidence_passes_without_claiming_rehearsal(self):
        """A positive gate remains distinct from executing a restore."""
        report = self.report()
        self.assertTrue(report["ready"])
        self.assertFalse(report["recovery_verified"])
        self.assertEqual(report["counts"]["mounts"], 4)

    def test_stopped_orphan_container_blocks(self):
        """Stopping an unmanaged container does not remove its recovery state."""
        orphan = copy.deepcopy(self.inventory["docker"]["containers"][0])
        orphan.update(id="2" * 64, state="exited", running=False, compose={})
        self.inventory["docker"]["containers"].append(orphan)
        self.assertIn("CONTAINER_UNDECLARED", self.codes())

    def test_unmatched_image_blocks(self):
        """A known service running an undeclared image is not accepted."""
        self.inventory["docker"]["containers"][0]["image"] = "registry.example/app:2"
        self.assertIn("IMAGE_UNDECLARED", self.codes())

    def test_image_id_is_required(self):
        """An image tag cannot conceal missing immutable runtime identity."""
        self.inventory["docker"]["containers"][0]["image_id"] = "not-an-image-id"
        self.assertIn("IMAGE_ID_MISSING", self.codes())

    def test_local_image_without_registry_digest_blocks(self):
        """A recorded local image ID does not make the image pullable after loss."""
        self.inventory["docker"]["images"][0].update(
            repo_digests=[], registry_digest_available=False
        )
        self.assertIn("IMAGE_RECOVERY_UNVERIFIED", self.codes())

    def test_policy_can_match_captured_registry_digest(self):
        """Immutable pull references are accepted as exact service image identities."""
        self.policy["services"][0]["images"] = self.inventory["docker"]["images"][0][
            "repo_digests"
        ]
        self.assertTrue(self.report()["ready"])

    def test_named_volume_needs_its_exact_docker_name(self):
        """A host path entry does not cover a Docker named volume."""
        self.policy["sources"][2] = backup(
            "bind", "/var/lib/docker/volumes/example_data/_data"
        )
        self.assertIn("MOUNT_UNDECLARED", self.codes())
        self.assertIn("VOLUME_UNDECLARED", self.codes())

    def test_unattached_volume_blocks(self):
        """Orphan volumes remain part of the host's recoverable state."""
        self.inventory["docker"]["volumes"].append({"name": "unattached_data"})
        self.assertIn("VOLUME_UNDECLARED", self.codes())

    def test_missing_volume_inventory_blocks(self):
        """A mount cannot be declared covered while volume capture is partial."""
        self.inventory["docker"]["volumes"] = []
        self.assertIn("VOLUME_INVENTORY_MISSING", self.codes())

    def test_read_only_data_requires_coverage(self):
        """Read-only application data still needs recovery provenance."""
        del self.policy["sources"][1]
        self.assertIn("MOUNT_UNDECLARED", self.codes())

    def test_parent_path_does_not_cover_descendants(self):
        """Exact path matching prevents broad directories hiding missing state."""
        self.policy["sources"][0]["source"] = "/data"
        self.assertIn("MOUNT_UNDECLARED", self.codes())

    def test_path_prefix_does_not_cover_another_directory(self):
        """A similarly named directory must have its own entry."""
        self.inventory["docker"]["containers"][0]["mounts"][0][
            "source"
        ] = "/data/app-other"
        self.assertIn("MOUNT_UNDECLARED", self.codes())

    def test_globs_are_rejected(self):
        """Policy entries cannot use implicit wildcard coverage."""
        self.policy["sources"][0]["source"] = "/data/*"
        self.assertIn("POLICY_INVALID", self.codes())

    def test_duplicate_source_blocks(self):
        """Conflicting entries never silently override one another."""
        self.policy["sources"].append(copy.deepcopy(self.policy["sources"][0]))
        self.assertIn("POLICY_INVALID", self.codes())

    def test_duplicate_service_blocks(self):
        """Service provenance must be unambiguous."""
        self.policy["services"].append(copy.deepcopy(self.policy["services"][0]))
        self.assertIn("POLICY_INVALID", self.codes())


class MountAmbiguityTests(CoverageFixture):
    """Declarations and stacked mount rows never establish the effective layer."""

    def make_external(self):
        """Declare matching synthetic external provenance for the fixture bind."""
        identity = {"mount_source": "nas:/export", "fstype": "nfs4", "uuid": None}
        self.policy["sources"][0] = {
            "type": "bind",
            "source": "/data/app",
            "classification": "external",
            "identity": identity,
            "verify_ref": "recipe:check-nfs",
            "evidence": evidence(),
        }
        self.inventory["filesystems"][0].update(identity, uuid="")

    def add_ambiguous_layers(self):
        """Retain both candidate identities without selecting the NFS layer."""
        self.inventory["filesystems"][0].update(
            ambiguous=True,
            mount_target="/data",
            mount_candidates=[
                {
                    "mount_target": "/data",
                    "mount_source": "systemd-1",
                    "fstype": "autofs",
                    "uuid": "",
                },
                {
                    "mount_target": "/data",
                    "mount_source": "nas:/export",
                    "fstype": "nfs4",
                    "uuid": "",
                },
            ],
        )

    def test_old_snapshots_without_optional_metadata_remain_compatible(self):
        """Existing files are still accepted without inventing new observations."""
        self.make_external()
        self.assertNotIn("configured_tmpfs", self.inventory["docker"]["containers"][0])
        self.assertNotIn("ambiguous", self.inventory["filesystems"][0])
        self.assertTrue(self.report()["ready"])

    def test_configured_tmpfs_without_overlap_is_compatible(self):
        """Configured temporary mounts do not create imaginary persistent sources."""
        self.inventory["docker"]["containers"][0]["configured_tmpfs"] = [
            {
                "target": "/scratch",
                "options": ["rw", "size=256m"],
                "redacted_option_count": 0,
            }
        ]
        self.assertTrue(self.report()["ready"])

    def test_tmpfs_volume_overlap_remains_blocked_and_volume_requires_policy(self):
        """A tmpfs declaration cannot erase a potentially shadowed volume."""
        self.inventory["docker"]["containers"][0]["configured_tmpfs"] = [
            {"target": "/volume", "options": [], "redacted_option_count": 0}
        ]
        self.assertEqual(self.codes(), {"TMPFS_MOUNT_OVERLAP_UNVERIFIED"})
        self.policy["sources"].pop()
        self.assertEqual(
            self.codes(),
            {"TMPFS_MOUNT_OVERLAP_UNVERIFIED", "MOUNT_UNDECLARED", "VOLUME_UNDECLARED"},
        )
        self.assertEqual(self.report()["counts"]["mounts"], 4)

    def test_tmpfs_metadata_does_not_accept_unknown_options(self):
        """Unsupported option values are invalid input and stay out of public logs."""
        self.inventory["docker"]["containers"][0]["configured_tmpfs"] = [
            {
                "target": "/scratch",
                "options": ["password=" + SECRET],
                "redacted_option_count": 0,
            }
        ]
        self.assertEqual(self.codes(), {"INVENTORY_INVALID"})
        self.assertNotIn(
            SECRET, json.dumps(recovery_coverage.public_summary(self.report()))
        )

    def test_matching_candidate_cannot_prove_ambiguous_external_identity(self):
        """Even a policy-matching candidate cannot select the actual stacked mount."""
        self.make_external()
        self.add_ambiguous_layers()
        self.assertEqual(self.codes(), {"EXTERNAL_IDENTITY_AMBIGUOUS"})
        for key in ("mount_source", "fstype", "uuid"):
            del self.inventory["filesystems"][0][key]
        self.assertEqual(self.codes(), {"EXTERNAL_IDENTITY_AMBIGUOUS"})

    def test_named_volume_external_identity_also_rejects_ambiguity(self):
        """Volume-backed external dependencies use the same backing identity gate."""
        self.make_external()
        self.add_ambiguous_layers()
        self.inventory["docker"]["volumes"][0]["mountpoint"] = "/data/app"
        external = self.policy["sources"].pop(0)
        external.update(type="volume", source="example_data")
        self.policy["sources"][-1] = external
        self.policy["sources"].append(backup("bind", "/data/app"))
        self.assertEqual(self.codes(), {"EXTERNAL_IDENTITY_AMBIGUOUS"})

    def test_autofs_only_identity_is_unverified_even_when_policy_matches(self):
        """An automounter identity does not identify the intended external storage."""
        self.make_external()
        self.policy["sources"][0]["identity"].update(
            mount_source="systemd-1", fstype="autofs"
        )
        self.inventory["filesystems"][0].update(
            mount_source="systemd-1", fstype="autofs"
        )
        self.assertEqual(self.codes(), {"EXTERNAL_IDENTITY_UNVERIFIED"})

    def test_false_ambiguity_flag_cannot_hide_multiple_candidates(self):
        """Conflicting optional metadata is rejected rather than ignored."""
        self.make_external()
        self.add_ambiguous_layers()
        self.inventory["filesystems"][0]["ambiguous"] = False
        self.assertEqual(self.codes(), {"INVENTORY_INVALID"})


class PolicyCoverageTests(CoverageFixture):
    """Policy provenance and evidence keep incomplete recovery plans blocked."""

    def test_wrong_host_blocks(self):
        """A complete other-host inventory cannot satisfy this policy."""
        self.inventory["host"] = "hc"
        self.assertEqual(self.codes(), {"HOST_MISMATCH"})

    def test_partial_inventory_blocks(self):
        """A collector failure cannot yield a passing coverage gate."""
        self.inventory["complete"] = False
        self.assertIn("INVENTORY_INCOMPLETE", self.codes())

    def test_errors_override_complete_flag(self):
        """Contradictory capture metadata fails closed."""
        self.inventory["errors"] = [{"stage": "docker", "code": "capture_failed"}]
        self.assertIn("INVENTORY_INCOMPLETE", self.codes())

    def test_empty_runtime_inventory_blocks(self):
        """A policy alone cannot certify runtime coverage."""
        self.inventory["docker"]["containers"] = []
        self.assertIn("CONTAINERS_EMPTY", self.codes())

    def test_unknown_policy_fields_block(self):
        """Typos and unsupported future policy fields are not ignored."""
        self.policy["sources"][0]["offsite_ref"] = "typo"
        self.assertIn("POLICY_INVALID", self.codes())

    def test_git_requires_immutable_provenance(self):
        """A mutable branch alone is insufficient source provenance."""
        self.policy["sources"][1]["revision"] = "main"
        self.assertIn("POLICY_INVALID", self.codes())

    def test_unknown_source_blocks(self):
        """Unresolved state is never accepted just because it is listed."""
        self.policy["sources"][0] = {
            "type": "bind",
            "source": "/data/app",
            "classification": "unknown",
            "reason": "Recovery not established",
        }
        self.assertIn("SOURCE_UNKNOWN", self.codes())

    def test_backup_without_restore_evidence_blocks(self):
        """A successful upload cannot substitute for recovery evidence."""
        self.policy["sources"][0]["restore_evidence"] = None
        self.assertIn("EVIDENCE_UNVERIFIED", self.codes())

    def test_restore_without_backup_evidence_blocks(self):
        """A historical rehearsal does not prove a current recovery point."""
        self.policy["sources"][0]["backup_evidence"] = None
        self.assertIn("EVIDENCE_UNVERIFIED", self.codes())

    def test_stale_restore_evidence_blocks(self):
        """The operator's declared evidence age limit is enforced."""
        self.policy["sources"][0]["restore_evidence"]["verified_at"] = (
            NOW - timedelta(hours=2)
        ).isoformat()
        self.assertIn("STALE_EVIDENCE", self.codes())

    def test_stale_inventory_blocks(self):
        """Old runtime observations cannot certify current coverage."""
        self.inventory["captured_at"] = (NOW - timedelta(hours=2)).isoformat()
        self.assertIn("STALE_EVIDENCE", self.codes())

    def test_future_evidence_blocks(self):
        """Clock inconsistencies are not treated as fresh evidence."""
        self.policy["bootstrap"]["evidence"]["verified_at"] = (
            NOW + timedelta(hours=1)
        ).isoformat()
        self.assertIn("FUTURE_EVIDENCE", self.codes())

    def test_unset_freshness_policy_does_not_invent_rpo(self):
        """Missing operator limits remain explicit blockers."""
        self.policy["inventory_max_age_seconds"] = None
        self.policy["evidence_max_age_seconds"] = None
        self.assertIn("FRESHNESS_POLICY_UNSET", self.codes())


class RecoveryEvidenceTests(CoverageFixture):
    """Independent host and application recovery must be evidenced."""

    def test_missing_independent_credentials_blocks(self):
        """Recovering hosts must not depend on credentials lost with them."""
        self.policy["independent_credentials"] = None
        self.assertIn("RECOVERY_CREDENTIALS_MISSING", self.codes())

    def test_credentials_on_target_hosts_do_not_qualify(self):
        """A credential location must survive losing both target hosts."""
        self.policy["independent_credentials"]["survives_loss_of_both_hosts"] = False
        self.assertIn("RECOVERY_CREDENTIALS_NOT_INDEPENDENT", self.codes())

    def test_unverified_bootstrap_blocks(self):
        """Data coverage does not replace independently bootstrapping a host."""
        self.policy["bootstrap"]["evidence"] = None
        self.assertIn("EVIDENCE_UNVERIFIED", self.codes())

    def test_external_mount_requires_matching_identity(self):
        """A path occupied by the wrong filesystem is not a valid external dependency."""
        self.policy["sources"][0] = {
            "type": "bind",
            "source": "/data/app",
            "classification": "external",
            "identity": {"mount_source": "nas:/export", "fstype": "nfs4", "uuid": None},
            "verify_ref": "recipe:check-nfs",
            "evidence": evidence(),
        }
        self.assertIn("EXTERNAL_IDENTITY_MISMATCH", self.codes())
        self.inventory["filesystems"][0].update(self.policy["sources"][0]["identity"])
        self.inventory["filesystems"][0]["uuid"] = ""
        self.assertTrue(self.report()["ready"])

    def test_explicit_host_and_rebuildable_recipes_are_supported(self):
        """Declared reproducible OS and disposable state have distinct recipes."""
        self.policy["sources"][0] = {
            "type": "bind",
            "source": "/data/app",
            "classification": "rebuildable",
            "recipe_ref": "recipe:rebuild-cache",
        }
        self.policy["sources"][1] = {
            "type": "bind",
            "source": "/etc/app/config",
            "classification": "host",
            "bootstrap_ref": "recipe:host-file",
        }
        self.assertTrue(self.report()["ready"])

    def test_invalid_container_metadata_does_not_raise(self):
        """Malformed inventory is reported, not used as a dictionary key."""
        self.inventory["docker"]["containers"][0]["compose"]["project"] = []
        self.assertIn("INVENTORY_INVALID", self.codes())

    def test_summary_never_prints_source_paths_or_references(self):
        """Private diagnostics stay out of default job output."""
        self.policy["sources"][0] = {
            "type": "bind",
            "source": "/data/" + SECRET,
            "classification": "unknown",
            "reason": SECRET,
        }
        report = self.report()
        rendered = json.dumps(recovery_coverage.public_summary(report))
        self.assertNotIn(SECRET, rendered)
        self.assertNotIn("/data/app", rendered)
        self.assertIn(SECRET, json.dumps(report))


class CoverageCommandTests(unittest.TestCase):
    """The CLI must keep private inputs out of its standard output."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.inventory_path = self.directory / "inventory.json"
        self.policy_path = self.directory / "policy.json"
        inventory, policy = fixtures()
        self.inventory_path.write_text(json.dumps(inventory), encoding="utf-8")
        self.policy_path.write_text(json.dumps(policy), encoding="utf-8")

    def run_cli(self, extra=()):
        """Run the command while capturing only its public output."""
        output = io.StringIO()
        with redirect_stdout(output):
            code = recovery_coverage.main(
                [
                    "--inventory",
                    str(self.inventory_path),
                    "--policy",
                    str(self.policy_path),
                    *extra,
                ]
            )
        return code, output.getvalue()

    def test_private_report_is_mode_0600(self):
        """Full diagnostics require an explicit private destination."""
        destination = self.directory / "report.json"
        code, output = self.run_cli(["--output", str(destination)])
        self.assertEqual(code, 0)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        self.assertTrue(json.loads(destination.read_text())["ready"])
        self.assertNotIn(str(destination), output)

    def test_real_inventory_producer_and_writer_are_compatible(self):
        """Saved capture metadata must reach actual coverage checks, not schema failure."""
        root = self.directory / "synthetic-root"
        (root / "etc/systemd/system").mkdir(parents=True)
        (root / "etc/os-release").write_text(
            'ID=ubuntu\nVERSION_ID="26.04"\n', encoding="utf-8"
        )
        with mock.patch.object(
            recovery_inventory.shutil, "which", return_value="/usr/bin/dpkg-query"
        ):
            captured = recovery_inventory.collect_inventory(
                "pleiades", FixtureRunner(), root
            )
        self.inventory_path.unlink()
        recovery_inventory.write_private_report(captured, self.inventory_path)
        code, output = self.run_cli()
        self.assertEqual(code, 1)
        codes = {blocker["code"] for blocker in json.loads(output)["blockers"]}
        self.assertNotIn("POLICY_INVALID", codes)
        self.assertNotIn("INVENTORY_INVALID", codes)
        self.assertIn("CONTAINER_UNDECLARED", codes)
        self.assertIn("MOUNT_UNDECLARED", codes)
        self.assertNotIn(SECRET, output)

    def test_output_cannot_replace_input(self):
        """A mistaken output argument never destroys the policy."""
        before = self.policy_path.read_bytes()
        code, output = self.run_cli(["--output", str(self.policy_path)])
        self.assertEqual(code, 2)
        self.assertEqual(before, self.policy_path.read_bytes())
        self.assertNotIn(str(self.policy_path), output)

    def test_symlink_output_is_rejected(self):
        """Private reports cannot overwrite a linked file."""
        destination = self.directory / "report.json"
        destination.symlink_to(self.policy_path)
        before = self.policy_path.read_bytes()
        code, _ = self.run_cli(["--output", str(destination)])
        self.assertEqual(code, 2)
        self.assertEqual(before, self.policy_path.read_bytes())

    def test_duplicate_json_keys_are_rejected(self):
        """JSON parsing must not silently overwrite conflicting declarations."""
        self.policy_path.write_text('{"host":"hc","host":"pleiades"}', encoding="utf-8")
        code, output = self.run_cli()
        self.assertEqual(code, 2)
        self.assertNotIn(str(self.policy_path), output)

    def test_blocked_audit_exits_nonzero(self):
        """Well-formed but unverified policies fail the readiness gate."""
        policy = json.loads(self.policy_path.read_text())
        policy["independent_credentials"] = None
        self.policy_path.write_text(json.dumps(policy), encoding="utf-8")
        code, output = self.run_cli()
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output)["ready"])

    def test_malformed_policy_exits_nonzero_without_content(self):
        """Parsing failures do not expose private JSON or path names."""
        self.policy_path.write_text(SECRET, encoding="utf-8")
        code, output = self.run_cli()
        self.assertEqual(code, 2)
        self.assertNotIn(SECRET, output)
        self.assertNotIn(str(self.policy_path), output)


if __name__ == "__main__":
    unittest.main()
