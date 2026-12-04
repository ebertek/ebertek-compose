"""Reconciliation tests. All writes are confined to temporary directories."""

import argparse
import json
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import patch

import ha_config as ha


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
        base = {"revision": "old", "files": ha.encode({"scripts.yaml": b"base"})}
        rc = {"revision": "new", "source": ha.fingerprints(src), "image": "image"}
        with self.assertRaises(ValueError):
            ha.prepared(rc, src, {"scripts.yaml": b"GUI"}, base, rc)
        with self.assertRaises(ValueError):
            ha.prepared(
                dict(rc, image="other"), src, {"scripts.yaml": b"base"}, base, rc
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

    def test_apply_finalize_and_partial_rollback(self):
        """Restore approved bytes after a simulated partial rollback."""
        with TemporaryDirectory() as work:
            root = Path(work)
            state, live = root / "state", root / "live"
            live.mkdir()
            state.mkdir(mode=0o700)
            original = {
                "scripts.yaml": b"old script\n",
                "automations.yaml": b"old automation\n",
            }
            updated = {
                "scripts.yaml": b"new script\n",
                "automations.yaml": b"new automation\n",
            }
            revised = {"revision": "original", "files": ha.encode(original)}
            ha.snapshot(live, original)
            ha.write_json(state / "baseline.json", revised)
            receipt = {
                "revision": "reviewed",
                "source": ha.fingerprints(updated),
                "image": "image",
            }
            ha.write_json(state / "validation.json", receipt)
            plan = ha.prepared(receipt, updated, original, revised, receipt)
            args = argparse.Namespace(
                operation="apply",
                state=state,
                source=root / "source",
                live=live,
                ref="reviewed",
                container="fixture",
                approval="wrong",
                dry_run=False,
            )
            with patch.object(
                ha, "bundle", return_value=("reviewed", updated, [])
            ), patch.object(
                ha, "command", return_value=CompletedProcess([], 0, b"image\n", b"")
            ):
                args.operation = "plan"
                with patch("builtins.print") as output:
                    ha.run(args)
                self.assertEqual(
                    json.loads(output.call_args.args[0])["source_revision"], "reviewed"
                )
                args.operation = "apply"
                with self.assertRaises(ValueError):
                    ha.run(args)
                self.assertEqual(ha.view(live, original), original)
                args.approval = ha.digest(ha.canonical(plan))
                ha.run(args)
                self.assertEqual(ha.view(live, updated), updated)
                self.assertEqual(ha.read_json(state / "baseline.json"), revised)
                args.operation = "finalize"
                ha.run(args)
                self.assertEqual(
                    ha.read_json(state / "baseline.json")["revision"], "reviewed"
                )
                args.operation = "rollback"
                # One path was already restored before a simulated interruption.
                ha.snapshot(live, {"scripts.yaml": original["scripts.yaml"]})
                ha.run(args)
                self.assertEqual(ha.view(live, original), original)
                self.assertEqual(ha.read_json(state / "baseline.json"), revised)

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


if __name__ == "__main__":
    unittest.main()
