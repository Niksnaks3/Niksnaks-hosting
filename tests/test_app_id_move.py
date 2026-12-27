"""Run with:  python -m unittest"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from niksnaks_hosting.shared.utils.constants import APP_ID, LEGACY_APP_ID
from niksnaks_hosting.shared.utils.migration import rewrite_paths_of_old_app_id


class MovedDataFolderTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        apps = Path(temp.name) / ".var" / "app"
        self.new = apps / APP_ID / "data" / "niksnaks-hosting"
        self.old = apps / LEGACY_APP_ID / "data" / "niksnaks-hosting"
        self.new.mkdir(parents=True)

    def rewrite(self, name: str, data):
        (self.new / name).write_text(json.dumps(data))
        rewrite_paths_of_old_app_id(self.new, LEGACY_APP_ID, APP_ID)
        self.assertEqual([p.name for p in self.new.iterdir()], [name])
        return json.loads((self.new / name).read_text())

    def test_a_local_server_points_at_the_new_folder(self):
        server = {"id": "a", "host_id": "", "path": f"{self.old}/servers/a", "icon_path": f"{self.old}/a.png"}
        [moved] = self.rewrite("servers.json", {"servers": [server]})["servers"]
        self.assertEqual(moved["path"], f"{self.new}/servers/a")
        self.assertEqual(moved["icon_path"], f"{self.new}/a.png")

    def test_a_server_on_another_computer_keeps_its_path(self):
        data = {"servers": [{"id": "a", "host_id": "h", "path": f"{self.old}/servers/a"}]}
        self.assertEqual(self.rewrite("servers.json", data), data)

    def test_paths_outside_the_data_folder_stay(self):
        data = {"servers": [{"id": "a", "path": "/mnt/games/a"}, {"id": "b", "path": f"{self.old}-copy/b"}]}
        self.assertEqual(self.rewrite("servers.json", data), data)

    def test_the_login_key_of_a_host_moves(self):
        hosts = {"hosts": [{"id": "h", "key_path": f"{self.old}/ssh/id_ed25519"}]}
        [moved] = self.rewrite("hosts.json", hosts)["hosts"]
        self.assertEqual(moved["key_path"], f"{self.new}/ssh/id_ed25519")

    def test_an_unfinished_deletion_moves(self):
        self.assertEqual(self.rewrite("pending-deletions.json", [f"{self.old}/servers/a"]), [f"{self.new}/servers/a"])

    def test_a_damaged_file_is_left_alone(self):
        (self.new / "servers.json").write_text(f'{{"servers": ["{self.old}')
        rewrite_paths_of_old_app_id(self.new, LEGACY_APP_ID, APP_ID)
        self.assertEqual((self.new / "servers.json").read_text(), f'{{"servers": ["{self.old}')


class FlatpakUpdateCheckTest(unittest.TestCase):
    def check(self, **env: str) -> bool:
        from niksnaks_hosting.shared.backend import update_manager

        with mock.patch.dict("os.environ", env, clear=True):
            return update_manager.checks_flatpak_updates()

    def test_only_a_build_for_our_own_repo_looks_for_updates(self):
        self.assertTrue(self.check(FLATPAK_ID=APP_ID, NIKSNAKS_HOSTING_UPDATE_CHECK="1"))
        self.assertFalse(self.check(FLATPAK_ID=APP_ID, NIKSNAKS_HOSTING_UPDATE_CHECK="0"))
        self.assertFalse(self.check(FLATPAK_ID=APP_ID))
