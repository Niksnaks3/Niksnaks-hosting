"""Removing this app's key from authorized_keys never empties the file by accident.

The script runs here under sh with a throwaway HOME, exactly as a host would run it.

Run with:  python -m unittest
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import niksnaks_hosting.i18n  # noqa: F401  installs the _() builtin
from niksnaks_hosting.shared.remote.key_auth import revoke_key_script

APP_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIApp niksnaks-hosting"
OTHER = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOther user@laptop"


@unittest.skipUnless(shutil.which("sh"), "needs a POSIX shell")
class RevokeKeyTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        self.ssh = self.home / ".ssh"
        self.ssh.mkdir()
        self.keys = self.ssh / "authorized_keys"
        self.addCleanup(os.chmod, self.ssh, 0o700)

    def run_script(self) -> int:
        env = {**os.environ, "HOME": str(self.home)}
        return subprocess.run(["sh", "-c", revoke_key_script(APP_KEY)], env=env, capture_output=True).returncode

    def test_only_the_app_key_is_removed(self):
        self.keys.write_text(f"{OTHER}\n{APP_KEY}\n")
        self.assertEqual(self.run_script(), 0)
        self.assertEqual(self.keys.read_text(), f"{OTHER}\n")

    def test_the_app_key_as_the_only_line_leaves_an_empty_file(self):
        self.keys.write_text(f"{APP_KEY}\n")
        self.assertEqual(self.run_script(), 0)
        self.assertEqual(self.keys.read_text(), "")

    def test_a_last_line_without_newline_is_handled(self):
        self.keys.write_text(f"{APP_KEY}\n{OTHER}")
        self.assertEqual(self.run_script(), 0)
        self.assertEqual(self.keys.read_text(), f"{OTHER}\n")

    def test_a_file_without_the_key_is_not_rewritten(self):
        self.keys.write_text(f"{OTHER}\n")
        before = self.keys.stat().st_ino
        self.assertEqual(self.run_script(), 0)
        self.assertEqual(self.keys.stat().st_ino, before)

    def test_no_file_is_fine(self):
        self.assertEqual(self.run_script(), 0)

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_a_copy_that_cannot_be_written_keeps_every_key(self):
        self.keys.write_text(f"{OTHER}\n{APP_KEY}\n")
        os.chmod(self.ssh, 0o500)
        self.assertNotEqual(self.run_script(), 0)
        os.chmod(self.ssh, 0o700)
        self.assertEqual(self.keys.read_text(), f"{OTHER}\n{APP_KEY}\n")

    @unittest.skipIf(os.geteuid() == 0, "root can read anything")
    def test_an_unreadable_file_is_left_alone(self):
        self.keys.write_text(f"{OTHER}\n{APP_KEY}\n")
        os.chmod(self.keys, 0o200)
        self.assertNotEqual(self.run_script(), 0)
        os.chmod(self.keys, 0o600)
        self.assertEqual(self.keys.read_text(), f"{OTHER}\n{APP_KEY}\n")

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_a_stale_copy_is_never_moved_into_place(self):
        self.keys.write_text(f"{OTHER}\n{APP_KEY}\n")
        stale = self.ssh / "authorized_keys.niksnaks-tmp"
        stale.write_text("garbage\n")
        os.chmod(stale, 0o400)
        os.chmod(self.ssh, 0o500)
        self.assertNotEqual(self.run_script(), 0)
        os.chmod(self.ssh, 0o700)
        self.assertEqual(self.keys.read_text(), f"{OTHER}\n{APP_KEY}\n")


if __name__ == "__main__":
    unittest.main()
