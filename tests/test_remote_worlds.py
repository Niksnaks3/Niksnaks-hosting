"""World reset, import and restore for a server on another computer.

Run with:  python -m unittest
"""

from __future__ import annotations

import os
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("NIKSNAKS_HOSTING_DATA_DIR", _TMP.name)

import niksnaks_hosting.i18n  # noqa: E402,F401  installs the _() builtin
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager  # noqa: E402
from niksnaks_hosting.shared.utils.deletion import robust_rmtree  # noqa: E402
from niksnaks_hosting.shared.utils.migration import BACKUPS_DIR  # noqa: E402
from tests.fake_host import FakeHost  # noqa: E402
from tests.test_world_folders import MODPACK, make_world  # noqa: E402


class RemoteServerInfo(ServerInfo):
    fake_host: FakeHost | None = None

    @property
    def host(self):
        return self.fake_host


class RemoteWorldCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manager = ServerManager()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.host = FakeHost(self.tmp / "disk")
        self.root = self.tmp / "disk" / "srv" / "pack"
        self.info = RemoteServerInfo(
            {"id": str(uuid.uuid4()), "name": "pack", "loader_type": "neoforge", "path": "/srv/pack", "host_id": "h"}
        )
        self.info.fake_host = self.host
        self.manager._servers[self.info.id] = self.info
        for rel, text in MODPACK.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        make_world(self.root, "world", "OLD")

    def tearDown(self):
        self.manager._servers.pop(self.info.id, None)

    def level_dat(self) -> str:
        return (self.root / "world" / "level.dat").read_text()

    def assert_modpack_intact(self) -> None:
        for rel, text in MODPACK.items():
            self.assertEqual((self.root / rel).read_text(), text, rel)

    def assert_no_leftovers(self) -> None:
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".niksnaks")], [])

    def put_backup(self, name: str, entries: dict[str, str]):
        backups = self.root / BACKUPS_DIR
        backups.mkdir(exist_ok=True)
        with zipfile.ZipFile(backups / name, "w") as zf:
            for arc, text in entries.items():
                zf.writestr(arc, text)
        return self.info.server_dir / BACKUPS_DIR / name


class RemoteResetTests(RemoteWorldCase):
    def test_reset_deletes_the_world_on_the_host(self):
        ok, msg = self.manager.create_world_folder(self.info.id, "world")
        self.assertTrue(ok, msg)
        self.assertTrue((self.root / "world").is_dir())
        self.assertFalse((self.root / "world" / "level.dat").exists())
        self.assert_modpack_intact()


class RemoteImportTests(RemoteWorldCase):
    def test_import_puts_the_world_on_the_host(self):
        make_world(self.tmp / "here", "picked", "NEW")
        ok, msg = self.manager.import_world_folder(self.info.id, self.tmp / "here" / "picked")
        self.assertTrue(ok, msg)
        self.assertEqual(self.level_dat(), "NEW")
        self.assertEqual((self.root / "world" / "region" / "r.0.0.mca").read_text(), "NEW")
        self.assert_modpack_intact()
        self.assert_no_leftovers()

    def test_an_unpack_that_fails_keeps_the_old_world(self):
        make_world(self.tmp / "here", "picked", "NEW")
        self.host.ops.unpack_fails = True
        ok, msg = self.manager.import_world_folder(self.info.id, self.tmp / "here" / "picked")
        self.assertFalse(ok)
        self.assertIn("testhost", msg)
        self.assertEqual(self.level_dat(), "OLD")
        self.assert_no_leftovers()


class RemoteRestoreTests(RemoteWorldCase):
    def test_world_restore_replaces_only_the_world(self):
        zp = self.put_backup(
            "niksnaks-hosting-backup-1.zip", {"world/level.dat": "BACKUP", "world/region/r.0.0.mca": "BACKUP"}
        )
        ok, msg = self.manager.restore_world_backup(self.info.id, zp)
        self.assertTrue(ok, msg)
        self.assertEqual(self.level_dat(), "BACKUP")
        self.assert_modpack_intact()
        self.assert_no_leftovers()

    def test_a_backup_holding_no_world_changes_nothing(self):
        zp = self.put_backup("niksnaks-hosting-backup-2.zip", {"notes.txt": "x"})
        ok, _msg = self.manager.restore_world_backup(self.info.id, zp)
        self.assertFalse(ok)
        self.assertEqual(self.level_dat(), "OLD")
        self.assert_no_leftovers()

    def test_full_restore_replaces_the_server_and_keeps_the_backups(self):
        zp = self.put_backup(
            "niksnaks-hosting-full-backup-1.21-1.zip",
            {"world/level.dat": "FULL", "server.properties": "level-name=world\n", "mods/only-in-backup.jar": "j"},
        )
        ok, msg = self.manager.restore_world_backup(self.info.id, zp)
        self.assertTrue(ok, msg)
        self.assertEqual(self.level_dat(), "FULL")
        self.assertTrue((self.root / "mods" / "only-in-backup.jar").is_file())
        self.assertFalse((self.root / "kubejs").exists())
        self.assertTrue((self.root / BACKUPS_DIR / zp.name).is_file())
        self.assert_no_leftovers()


class LocalDeleteTests(unittest.TestCase):
    def test_a_remote_path_is_never_deleted_on_this_computer(self):
        tmp = Path(tempfile.mkdtemp(dir=_TMP.name))
        host = FakeHost(tmp / "disk")
        local_twin = Path(tmp / "same")
        local_twin.mkdir()
        self.assertFalse(robust_rmtree(host.path(str(local_twin))))
        self.assertTrue(local_twin.is_dir())


if __name__ == "__main__":
    unittest.main()
