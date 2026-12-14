"""Reconciliation tests. All writes are confined to temporary directories."""

import argparse
import json
import unittest
from contextlib import contextmanager
from pathlib import Path
from subprocess import CompletedProcess, check_output
from tempfile import TemporaryDirectory
from unittest.mock import patch

import ha_config as ha
from ha_config_files import safe_name


class ReconciliationTest(unittest.TestCase):
    """Verify safety guards and the private transaction lifecycle."""

    def test_change_classes(self):
        """Differentiate live, source, concurrent and missing changes."""
        for base, source, live, expected in (
            (b"a", b"a", b"a", "unchanged"),
            (b"a", b"b", b"a", "source-only"),
            (b"a", b"a", b"b", "live-only"),
            (b"a", b"b", b"c", "concurrent"),
            (b"a", b"b", b"b", "identical-changes"),
            (None, b"a", b"a", "unbased-identical"),
            (None, b"a", b"b", "unbased-different"),
            (b"a", None, b"a", "missing"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(ha.reconcile(base, source, live), expected)

    def test_reject_runtime_paths(self):
        """Reject runtime or traversal paths in the manifest."""
        for value in (
            "../secrets.yaml",
            ".storage/core.config",
            "secrets.yaml",
            "credentials/secrets.yaml",
            "/tmp/file.yaml",
            "a.db",
            "backups/recovery.yaml",
            "a/../configuration.yaml",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ha.members(json.dumps([value]).encode())

    def test_refuses_concurrent_and_stale_validation(self):
        """Refuse ambiguous drift or a changed image."""
        src = {"scripts.yaml": b"source"}
        target = {"path": "/test/live", "device": 1, "inode": 2, "image": "image"}
        base = {
            "revision": "old",
            "files": ha.encode({"scripts.yaml": b"base"}),
            "live": ha.live_identity(target),
        }
        rc = ha.validation_record("new", src, target, {}, {})
        with self.assertRaises(ValueError):
            ha.prepared(rc, src, {"scripts.yaml": b"GUI"}, base, rc)
        with self.assertRaises(ValueError):
            ha.prepared(
                dict(rc, target=dict(target, image="other")),
                src,
                {"scripts.yaml": b"base"},
                base,
                rc,
            )
        self.assertIn(
            "source",
            ha.prepared(rc, src, {"scripts.yaml": b"base"}, base, rc),
        )

    def test_refuses_symlink(self):
        """Keep managed paths inside their declared root."""
        with TemporaryDirectory() as work:
            root = Path(work)
            (root / "scripts.yaml").symlink_to(root / "configuration.yaml")
            with self.assertRaises(ValueError):
                ha.view(root, ["scripts.yaml"])

    @contextmanager
    def transaction_fixture(self):
        """Create a small reviewed Git bundle and a separate writable config."""
        with TemporaryDirectory() as work:
            root = Path(work)
            state, live, source = root / "state", root / "live", root / "source"
            live.mkdir()
            source.mkdir()
            original = {
                "scripts.yaml": b"old script\n",
                "automations.yaml": b"old automation\n",
            }
            updated = {
                "scripts.yaml": b"new script\n",
                "automations.yaml": b"new automation\n",
            }
            ha.snapshot(live, original)
            ha.snapshot(source / "files", updated)
            ha.write_json(source / "allowlist.json", list(updated))
            fixtures = {name: b"fixture\n" for name in ha.VALIDATION_FILES.values()}
            fixtures["directories.json"] = b"[]"
            ha.snapshot(source / "validation", fixtures)
            check_output(["git", "init", "-q"], cwd=source)
            check_output(["git", "add", "."], cwd=source)
            check_output(
                [
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.test",
                    "commit",
                    "-qm",
                    "Synthetic validation fixture",
                ],
                cwd=source,
            )
            revision = (
                check_output(["git", "rev-parse", "HEAD"], cwd=source).decode().strip()
            )
            target = {
                "container": "container",
                "image": "image",
                "path": str(live.resolve()),
                "device": live.stat().st_dev,
                "inode": live.stat().st_ino,
            }
            revised = {
                "revision": "original",
                "files": ha.encode(original),
                "live": ha.live_identity(target),
            }
            args = argparse.Namespace(
                operation="validate",
                state=state,
                source=source,
                live=live,
                ref=revision,
                container="fixture",
                approval=None,
                dry_run=False,
                dependency=[],
                **dict.fromkeys(ha.VALIDATION_FILES),
            )
            with patch.object(
                ha, "inspect_target", return_value=(target, "exited")
            ) as inspect:
                with patch.object(ha, "isolated"):
                    ha.run(args)
                ha.write_json(state / "baseline.json", revised)
                yield args, target, inspect, original, updated, revised

    def approved_plan(self, args):
        """Capture a plan and put its approval on the test invocation."""
        args.operation = "plan"
        with patch("builtins.print") as output:
            ha.run(args)
        plan = json.loads(output.call_args.args[0])
        self.assertEqual(plan["source_revision"], args.ref)
        args.approval = plan["approval_fingerprint"]
        return plan

    def test_apply_finalize_and_partial_rollback(self):
        """Restore approved bytes after a simulated partial rollback."""
        with self.transaction_fixture() as (args, _, _, original, updated, revised):
            self.approved_plan(args)
            approval = args.approval
            args.operation = "apply"
            args.approval = "wrong"
            with self.assertRaisesRegex(ValueError, "Approval does not match"):
                ha.run(args)
            self.assertEqual(ha.view(args.live, original), original)
            args.approval = approval
            ha.run(args)
            self.assertEqual(ha.view(args.live, updated), updated)
            self.assertEqual(ha.read_json(args.state / "baseline.json"), revised)
            args.operation = "finalize"
            ha.run(args)
            self.assertEqual(
                ha.read_json(args.state / "baseline.json")["revision"], args.ref
            )
            args.operation = "rollback"
            ha.snapshot(args.live, {"scripts.yaml": original["scripts.yaml"]})
            ha.run(args)
            self.assertEqual(ha.view(args.live, original), original)
            self.assertEqual(ha.read_json(args.state / "baseline.json"), revised)

    def test_docker_bind_mount_must_match_live_directory(self):
        """Reject a different directory even when it contains identical bytes."""
        with TemporaryDirectory() as work:
            root = Path(work)
            live, other = root / "live", root / "other"
            ha.snapshot(live, {"scripts.yaml": b"same"})
            ha.snapshot(other, {"scripts.yaml": b"same"})
            detail = {
                "Id": "id",
                "Image": "image",
                "State": {"Status": "running"},
                "Mounts": [
                    {
                        "Source": str(live),
                        "Destination": "/config",
                        "Type": "bind",
                        "RW": True,
                    }
                ],
            }
            response = CompletedProcess([], 0, ha.canonical([detail]), b"")
            args = argparse.Namespace(live=live, container="hass")
            with patch.object(ha, "command", return_value=response):
                target, _ = ha.inspect_target(args)
                self.assertEqual(target["path"], str(live.resolve()))
                args.live = other
                with self.assertRaisesRegex(ValueError, "writable /config bind mount"):
                    ha.inspect_target(args)

    def test_wrong_container_cannot_apply_or_finish(self):
        """Reject approvals and pending records from a different target."""
        with self.transaction_fixture() as (
            args,
            target,
            inspect,
            original,
            updated,
            _,
        ):
            self.approved_plan(args)
            args.operation = "apply"
            inspect.return_value = (dict(target, container="replacement"), "exited")
            with self.assertRaisesRegex(ValueError, "Validate the exact source"):
                ha.run(args)
            self.assertEqual(ha.view(args.live, original), original)
            inspect.return_value = (target, "exited")
            ha.run(args)
            inspect.return_value = (dict(target, container="replacement"), "exited")
            for operation in ("finalize", "rollback"):
                with self.subTest(operation=operation):
                    args.operation = operation
                    with self.assertRaisesRegex(ValueError, "Live target changed"):
                        ha.run(args)
            self.assertEqual(ha.view(args.live, updated), updated)

    def test_failed_validation_invalidates_previous_receipt(self):
        """An older pass cannot authorize a plan after failed revalidation."""
        with self.transaction_fixture() as (args, _, _, _, _, _):
            self.assertTrue((args.state / "validation.json").exists())
            with patch.object(
                ha, "isolated", side_effect=ValueError("failed regression")
            ), self.assertRaisesRegex(ValueError, "failed regression"):
                ha.run(args)
            self.assertFalse((args.state / "validation.json").exists())
            args.operation = "plan"
            with self.assertRaisesRegex(ValueError, "Validate the exact source"):
                ha.run(args)

    def test_working_tree_checker_and_dependency_changes(self):
        """Use committed checker inputs and refuse stale dependency evidence."""
        with self.transaction_fixture() as (args, _, _, _, _, _):
            checker = args.source / "validation" / ha.VALIDATION_FILES["regression"]
            checker.write_bytes(b"modified checker")
            self.approved_plan(args)
            args.regression = checker
            with self.assertRaisesRegex(
                ValueError, "differs from the reviewed revision"
            ):
                ha.run(args)
            args.regression = None
            ha.snapshot(args.live / "custom_components", {"example.py": b"changed"})
            with self.assertRaisesRegex(ValueError, "Validate the exact source"):
                ha.run(args)

    def test_isolated_validation_runs_all_required_checks(self):
        """A successful receipt requires all four isolated commands and the scan."""
        with TemporaryDirectory() as work:
            root = Path(work)
            args = argparse.Namespace(state=root, scanner="gitleaks")
            assets = {name: name.encode() for name in ha.VALIDATION_FILES}
            assets["fixture_dirs"] = b"[]"
            success = CompletedProcess([], 0, b"", b"")
            with patch.object(ha, "command", return_value=success) as command:
                receipt = {"target": {"image": "image"}, "dependencies": {}}
                ha.isolated(args, {"scripts.yaml": b"example"}, assets, {}, receipt)
            calls = command.call_args_list
            self.assertEqual(len(calls), 5)
            self.assertEqual(calls[0].args[0], "gitleaks")
            self.assertTrue(
                all(call.args[:2] == ("docker", "run") for call in calls[1:])
            )
            self.assertIn("check_config", calls[2].args)
            self.assertEqual(
                [calls[i].kwargs["stdin"] for i in (1, 3, 4)],
                [assets["prepare_fixtures"], assets["editor"], assets["regression"]],
            )

    def test_spook_link_is_preserved_in_read_only_dependency_snapshot(self):
        """Resolve absolute /config links in the container's mount namespace."""
        with TemporaryDirectory() as work:
            root = Path(work)
            installed = root / "installed" / "custom_components"
            integration = "spook/integrations/spook_calibration"
            ha.snapshot(installed, {integration + "/__init__.py": b"fixture code"})
            ha.snapshot(installed, {"spook/other/__init__.py": b"fixture code"})
            link = installed / "spook_calibration"
            target = Path("/config/custom_components") / integration
            link.symlink_to(target)
            dependencies = {"custom_components": installed}
            receipt = ha.dependency_hashes(dependencies)

            stage = root / "stage"
            stage.mkdir()
            mounts = ha.dependency_mounts(stage, dependencies, receipt)
            staged = stage / "custom_components"
            self.assertEqual(mounts, ["-v", f"{staged}:/config/custom_components:ro"])
            self.assertEqual((staged / link.name).readlink(), target)
            self.assertEqual(
                ha.dependency_hashes({"custom_components": staged}), receipt
            )

            link.unlink()
            link.symlink_to("/config/custom_components/spook/other")
            self.assertNotEqual(ha.dependency_hashes(dependencies), receipt)

    def test_dependency_links_cannot_leave_their_mount(self):
        """Keep host and other container paths outside dependency snapshots."""
        with TemporaryDirectory() as work:
            root = Path(work)
            installed = root / "custom_components"
            installed.mkdir()
            link = installed / "integration"
            for target in ("/config/secrets.yaml", "/config/custom_components/../deps"):
                with self.subTest(target=target):
                    link.symlink_to(target)
                    with self.assertRaisesRegex(ValueError, "Dependency link"):
                        ha.dependency_hashes({"custom_components": installed})
                    link.unlink()

    def test_additive_migration_can_apply_finalize_and_rollback(self):
        """Keep the former allowlist and missing-file evidence in the rollback journal."""
        with self.transaction_fixture() as (
            args,
            target,
            inspect,
            original,
            updated,
            prior,
        ):
            added = "package/feature.yaml"
            updated = dict(updated, **{added: b"feature: enabled\n"})
            ha.write_json(args.source / "allowlist.json", list(updated))
            ha.snapshot(args.source / "files", updated)
            check_output(["git", "add", "."], cwd=args.source)
            check_output(
                [
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.test",
                    "commit",
                    "-qm",
                    "Synthetic additive migration",
                ],
                cwd=args.source,
            )
            args.ref = (
                check_output(["git", "rev-parse", "HEAD"], cwd=args.source)
                .decode()
                .strip()
            )
            with patch.object(ha, "isolated"):
                ha.run(args)

            with self.assertRaisesRegex(ValueError, "Allowlist changes"):
                self.approved_plan(args)
            args.allow_additions = True
            ha.snapshot(args.live, {added: b"unreviewed data\n"})
            with self.assertRaisesRegex(ValueError, "requires review"):
                self.approved_plan(args)
            (args.live / added).unlink()
            plan = self.approved_plan(args)
            self.assertEqual(plan["allowlist_additions"], [added])
            self.assertIn(added, plan["paths"])
            args.operation = "apply"
            inspect.return_value = (target, "running")
            with self.assertRaisesRegex(ValueError, "Stop Home Assistant"):
                ha.run(args)
            inspect.return_value = (target, "exited")
            ha.run(args)
            self.assertEqual(ha.view(args.live, updated), updated)
            args.operation = "finalize"
            ha.run(args)
            self.assertEqual(
                ha.decode(ha.read_json(args.state / "baseline.json")["files"]), updated
            )
            args.operation = "rollback"
            ha.run(args)
            self.assertEqual(ha.view(args.live, original), original)
            self.assertFalse((args.live / added).exists())
            self.assertEqual(ha.read_json(args.state / "baseline.json"), prior)

    def test_running_container_blocks_writes_but_allows_zero_copy_adoption(self):
        """Require a stopped container only if an operation changes files."""
        with self.transaction_fixture() as (
            args,
            target,
            inspect,
            original,
            updated,
            _,
        ):
            inspect.return_value = (target, "running")
            plan = self.approved_plan(args)
            self.assertTrue(plan["requires_stopped_container"])
            args.operation = "apply"
            with self.assertRaisesRegex(ValueError, "Stop Home Assistant"):
                ha.run(args)
            self.assertFalse((args.state / "pending.json").exists())
            self.assertEqual(ha.view(args.live, original), original)
            (args.state / "baseline.json").unlink()
            ha.snapshot(args.live, updated)
            plan = self.approved_plan(args)
            self.assertFalse(plan["requires_stopped_container"])
            args.operation = "apply"
            ha.run(args)
            args.operation = "finalize"
            ha.run(args)
            self.assertEqual(ha.view(args.live, updated), updated)

    def test_interrupted_apply_can_roll_back_while_stopped(self):
        """Retain the journal and recover after the first real replacement."""
        with self.transaction_fixture() as (
            args,
            target,
            inspect,
            original,
            updated,
            revised,
        ):
            self.approved_plan(args)
            args.operation = "apply"
            write = ha.write

            def interrupted(path, content, preserve=False, before_replace=None):
                if preserve and path.name == "scripts.yaml":
                    raise OSError("simulated interruption")
                write(path, content, preserve, before_replace)

            with patch.object(
                ha, "write", side_effect=interrupted
            ), self.assertRaisesRegex(OSError, "simulated interruption"):
                ha.run(args)
            self.assertEqual(
                ha.view(args.live, original),
                {
                    "automations.yaml": updated["automations.yaml"],
                    "scripts.yaml": original["scripts.yaml"],
                },
            )
            self.assertTrue((args.state / "pending.json").exists())
            args.operation = "finalize"
            with self.assertRaisesRegex(ValueError, "changed after apply"):
                ha.run(args)
            args.operation = "rollback"
            inspect.return_value = (target, "running")
            with self.assertRaisesRegex(ValueError, "Stop Home Assistant"):
                ha.run(args)
            inspect.return_value = (target, "exited")
            ha.run(args)
            self.assertEqual(ha.view(args.live, original), original)
            self.assertEqual(ha.read_json(args.state / "baseline.json"), revised)
            self.assertFalse((args.state / "pending.json").exists())

    def test_container_started_during_apply_blocks_replace(self):
        """Check writer exclusion immediately before replacing a live file."""
        with self.transaction_fixture() as (args, target, inspect, original, _, _):
            self.approved_plan(args)
            args.operation = "apply"
            inspect.side_effect = [
                (target, "exited"),
                (target, "exited"),
                (target, "running"),
            ]
            with self.assertRaisesRegex(ValueError, "Stop Home Assistant"):
                ha.run(args)
            self.assertEqual(ha.view(args.live, original), original)
            self.assertTrue((args.state / "pending.json").exists())

    def test_stage_gui_change_with_no_upload(self):
        """Export GUI-originated bytes only after a successful private scan."""
        original = {"scripts.yaml": b"title: original\n"}
        edited = {"scripts.yaml": b"title: GUI edit\n"}
        base = {"revision": "previous", "files": ha.encode(original)}
        with TemporaryDirectory() as work:
            root = Path(work)
            args = argparse.Namespace(
                output=root / "export", state=root, dry_run=False, scanner="fixture"
            )
            with patch.object(ha, "scan") as scan:
                ha.export(args, edited, original, base)
            scan.assert_called_once()
            self.assertEqual(ha.view(args.output, edited), edited)

    def test_conflict_preview_stays_private(self):
        """Write conflict markers to a review tree and keep original inputs."""
        original = {"scripts.yaml": b"title: original\n"}
        source = {"scripts.yaml": b"title: source\n"}
        live = {"scripts.yaml": b"title: live\n"}
        with TemporaryDirectory() as work:
            root = Path(work)
            args = argparse.Namespace(output=root / "review", state=root)
            ha.display_merge(args, {"files": ha.encode(original)}, source, live)
            self.assertIn(b"<<<<<<< live", (args.output / "scripts.yaml").read_bytes())
            self.assertEqual(live["scripts.yaml"], b"title: live\n")


class ComponentFilesTest(unittest.TestCase):
    """Check executable ownership and the isolated dependency overlay."""

    def test_only_named_component_code_is_admitted(self):
        """Keep the executable scope narrower than other configuration paths."""
        root = "custom_components/local_example/"
        for name in (
            "script.py",
            root + "__pycache__/source.py",
            root + "tokens.json",
            root + "secrets.yaml",
            "custom_components/manifest.json",
        ):
            with self.subTest(name=name):
                self.assertFalse(safe_name(name))
        files = {
            root + "__init__.py": b"PASS = True\n",
            root + "manifest.json": b'{"domain":"local_example","version":"1.0"}',
        }
        self.assertTrue(all(safe_name(name) for name in files))
        ha.validate_components(files)
        with self.assertRaisesRegex(ValueError, "matching versioned manifest"):
            ha.validate_components({root + "__init__.py": b"PASS = True\n"})
        with self.assertRaisesRegex(ValueError, "did not compile"):
            ha.validate_components(files | {root + "invalid.py": b"not valid ="})

    def test_validation_overlay_retains_unmanaged_dependencies(self):
        """Validate candidate bytes, with exact obsolete paths excluded in the snapshot."""
        with TemporaryDirectory() as work:
            root = Path(work)
            installed, staging = root / "installed", root / "staging"
            staging.mkdir()
            dependencies = {"custom_components": installed / "custom_components"}
            owned = "custom_components/local_example/__init__.py"
            obsolete = "custom_components/local_example/obsolete.py"
            other = "custom_components/another/__init__.py"
            ha.snapshot(
                installed, {owned: b"previous", obsolete: b"old", other: b"keep"}
            )
            ha.dependency_mounts(
                staging,
                dependencies,
                ha.dependency_hashes(dependencies),
                {owned: b"candidate", obsolete: None},
            )
            self.assertEqual(
                ha.view(staging, (owned, obsolete, other)),
                {owned: b"candidate", obsolete: None, other: b"keep"},
            )
            self.assertEqual(
                ha.view(installed, (owned, obsolete, other)),
                {owned: b"previous", obsolete: b"old", other: b"keep"},
            )


if __name__ == "__main__":
    unittest.main()
