"""Exercise adopted jobs with temporary files and no Restic or network access."""

import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import restic_job


@contextlib.contextmanager
def root_identity():
    """Model root ownership while exercising the real temporary file operations."""
    checked_file = restic_job.checked_file
    fstat = os.fstat

    def root_stat(descriptor):
        metadata = fstat(descriptor)
        return SimpleNamespace(
            st_mode=metadata.st_mode, st_uid=0, st_nlink=metadata.st_nlink
        )

    with (
        patch.object(restic_job.os, "geteuid", return_value=0),
        patch.object(
            restic_job,
            "checked_file",
            side_effect=lambda value, protected=False: checked_file(value),
        ),
        patch.object(restic_job.os, "fstat", side_effect=root_stat),
    ):
        yield


class JobTests(unittest.TestCase):
    """Keep job execution and failure propagation independent of host preparation."""

    def test_fresh_log_directory_and_repeat_execution(self):
        """Every job creates its missing private log directory and can run again."""
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            inputs = {}
            for name in ("binary", "password", "excludes"):
                path = directory / name
                path.write_text("synthetic fixture\n", encoding="utf-8")
                path.chmod(0o600)
                inputs[name] = str(path)
            profile = {
                **inputs,
                "repository": "sftp:example.invalid:/synthetic",
                "password_file": inputs["password"],
                "exclude_file": inputs["excludes"],
                "sources": [str(directory / "data")],
                "retention": {"daily": 7, "weekly": 3, "monthly": 2},
                "logs": {
                    action: str(directory / action / "job.log")
                    for action in ("backup", "check", "prune")
                },
            }
            source = directory / "profile.json"
            source.write_text(json.dumps(profile), encoding="utf-8")
            source.chmod(0o600)
            for action, logfile in profile["logs"].items():
                with self.subTest(action=action), root_identity():
                    with patch.object(
                        restic_job.subprocess,
                        "run",
                        return_value=SimpleNamespace(returncode=0),
                    ) as process:
                        self.assertEqual(
                            restic_job.main([action, "--profile", str(source)]), 0
                        )
                        process.assert_called_once()
                    self.assertEqual(
                        stat.S_IMODE(Path(logfile).parent.stat().st_mode), 0o700
                    )
                    self.assertEqual(stat.S_IMODE(Path(logfile).stat().st_mode), 0o600)
                    self.assertIn("exit=0", Path(logfile).read_text(encoding="utf-8"))
                    with patch.object(
                        restic_job.subprocess,
                        "run",
                        return_value=SimpleNamespace(returncode=3),
                    ):
                        self.assertEqual(
                            restic_job.main([action, "--profile", str(source)]), 3
                        )
                    self.assertIn("exit=3", Path(logfile).read_text(encoding="utf-8"))

    def test_unsafe_directory_blocks_execution(self):
        """An existing shared log directory blocks the job before the subprocess."""
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            logs = directory / "logs"
            logs.mkdir(mode=0o755)
            source = directory / "profile.json"
            source.write_text(
                json.dumps(
                    {
                        "repository": "sftp:example.invalid:/synthetic",
                        "password_file": str(source),
                        "binary": str(source),
                        "logs": {"check": str(logs / "job.log")},
                    }
                ),
                encoding="utf-8",
            )
            source.chmod(0o600)
            with (
                root_identity(),
                patch.object(restic_job.subprocess, "run") as process,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(
                    restic_job.main(["check", "--profile", str(source)]), 2
                )
                process.assert_not_called()


class LogTests(unittest.TestCase):
    """Protect directory ownership, private modes and the final log target."""

    def test_symlink_directory_and_file_are_refused(self):
        """Neither a linked parent nor a linked log may redirect writes."""
        with tempfile.TemporaryDirectory() as root, root_identity():
            directory = Path(root)
            actual = directory / "actual"
            actual.mkdir(mode=0o700)
            linked = directory / "linked"
            linked.symlink_to(actual, target_is_directory=True)
            with self.assertRaises(ValueError), restic_job.open_log(linked / "job.log"):
                self.fail("Symlink directory accepted")
            target = actual / "target.log"
            target.write_text("preserved", encoding="utf-8")
            target.chmod(0o600)
            linked_log = actual / "linked.log"
            linked_log.symlink_to(target)
            with self.assertRaises(OSError), restic_job.open_log(linked_log):
                self.fail("Symlink file accepted")
            self.assertEqual(target.read_text(encoding="utf-8"), "preserved")

    def test_shared_modes_and_hardlinks_are_refused(self):
        """Do not silently reuse permissive directories, files or shared inodes."""
        with tempfile.TemporaryDirectory() as root, root_identity():
            directory = Path(root) / "logs"
            directory.mkdir(mode=0o755)
            logfile = directory / "job.log"
            with self.assertRaises(ValueError), restic_job.open_log(logfile):
                self.fail("Shared directory accepted")
            directory.chmod(0o700)
            logfile.write_text("preserved", encoding="utf-8")
            logfile.chmod(0o644)
            with self.assertRaises(ValueError), restic_job.open_log(logfile):
                self.fail("Shared file accepted")
            logfile.chmod(0o600)
            os.link(logfile, directory / "another.log")
            with self.assertRaises(ValueError), restic_job.open_log(logfile):
                self.fail("Hardlinked log accepted")
            self.assertEqual(logfile.read_text(encoding="utf-8"), "preserved")

    def test_foreign_directory_owner_is_refused(self):
        """A different owner's private directory is still not an approved log target."""
        with tempfile.TemporaryDirectory() as root:
            logfile = Path(root) / "logs" / "job.log"
            with (
                patch.object(
                    restic_job.os,
                    "fstat",
                    return_value=SimpleNamespace(
                        st_uid=42, st_mode=stat.S_IFDIR | 0o700
                    ),
                ),
                self.assertRaises(ValueError),
                restic_job.open_log(logfile),
            ):
                self.fail("Foreign directory accepted")
            self.assertFalse(logfile.exists())


if __name__ == "__main__":
    unittest.main()
