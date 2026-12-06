"""Regression tests for the pre-deploy credential staging hook."""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from stage_yggflare_credentials import CORE_SOURCES, SCRAPER_FILES, stage


class StageCredentialsTests(unittest.TestCase):
    """Use only a synthetic Git repository and scratch runtime directories."""

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.checkout = root / "repo"
        self.runtime = root / "runtime"
        self.checkout.mkdir()
        (self.checkout / "ygg-core").mkdir()
        self.git("init", "--quiet")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.test")
        self.fake_material = {
            name: b"fixture-token-" + b"x" * 36 + b"\n" for name in CORE_SOURCES
        }
        for name, source in CORE_SOURCES.items():
            (self.checkout / "ygg-core" / f"yggflare_{source}").write_bytes(
                self.fake_material[name]
            )
        self.git("add", "ygg-core")
        self.git("commit", "--quiet", "-m", "fixture")

    def git(self, *args):
        """Run Git inside the temporary repository."""
        return subprocess.check_output(
            ["git", "-C", self.checkout, *args], stderr=subprocess.DEVNULL
        )

    def stage(self):
        """Run staging with the test process's user identity."""
        return stage(
            self.checkout,
            self.runtime,
            scraper_uid=os.geteuid(),
            scraper_gid=os.getegid(),
        )

    def test_installs_exact_files_and_is_idempotent(self):
        """Install the intended mode and contents and verify the repeat is a no-op."""
        self.assertEqual(self.stage(), 10)
        self.assertEqual(self.stage(), 0)
        for directory, expected, mode in (
            ("credentials", CORE_SOURCES, 0o600),
            ("prometheus", SCRAPER_FILES, 0o400),
        ):
            paths = tuple((self.runtime / directory).iterdir())
            self.assertEqual({path.name for path in paths}, set(expected))
            for path in paths:
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
                self.assertEqual(path.read_bytes(), self.fake_material[path.name])

    def test_missing_tracked_file_refuses_before_creating_runtime(self):
        """Reject an incomplete approved revision before touching runtime files."""
        source = CORE_SOURCES["web_proxy_client_cert"]
        self.git("rm", "--quiet", f"ygg-core/yggflare_{source}")
        self.git("commit", "--quiet", "-m", "remove fixture input")
        with self.assertRaisesRegex(ValueError, "files are missing"):
            self.stage()
        self.assertFalse(self.runtime.exists())

    def test_refuses_different_credential_before_populating_missing_files(self):
        """Reject an existing credential mismatch before installing missing files."""
        self.stage()
        (self.runtime / "credentials/web_proxy_client_key").write_bytes(
            b"other material"
        )
        absent = self.runtime / "credentials/metrics_tls_key"
        absent.unlink()
        with self.assertRaisesRegex(ValueError, "differs or is unsafe"):
            self.stage()
        self.assertFalse(absent.exists())

    def test_rejects_even_a_symlink_to_the_expected_bytes(self):
        """Reject a destination symlink even when the target contents agree."""
        self.stage()
        path = self.runtime / "credentials/metrics_tls_cert"
        path.unlink()
        path.symlink_to(self.runtime / "prometheus/metrics_tls_cert")
        with self.assertRaisesRegex(ValueError, "differs or is unsafe"):
            self.stage()


if __name__ == "__main__":
    unittest.main()
