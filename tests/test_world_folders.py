"""Which folders a world reset, import, backup and restore read and delete.

Run with:  python -m unittest
"""

from __future__ import annotations

import os
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path

# Every module below reads DATA_DIR at import, so the folder has to be chosen first.
_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("NIKSNAKS_HOSTING_DATA_DIR", _TMP.name)

import niksnaks_hosting.i18n  # noqa: E402,F401  installs the _() builtin
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager  # noqa: E402
from niksnaks_hosting.shared.utils.migration import BACKUPS_DIR  # noqa: E402
from niksnaks_hosting.shared.utils.worlds import is_world_dir, level_folder_name  # noqa: E402

# A modpack server's folders next to its world. kubejs/ and openloader/ both have a
# data/ folder, the same as a world has.
MODPACK = {
    "kubejs/data/pack/recipes/r.json": "{}",
    "kubejs/server_scripts/recipes.js": "// the pack's own logic",
    "openloader/data/pack/pack.mcmeta": "{}",
    "mods/create.jar": "jar",
    "config/create-common.toml": "x",
}


def make_world(parent: Path, name: str, marker: str) -> Path:
    """A world folder whose level.dat holds *marker*, to tell one copy from another."""
    folder = parent / name
    (folder / "region").mkdir(parents=True, exist_ok=True)
    (folder / "level.dat").write_text(marker)
    (folder / "region" / "r.0.0.mca").write_text(marker)
    return folder


def register_server(manager: ServerManager, root: Path) -> ServerInfo:
    """A server in *root*, known to *manager* only: servers.json is shared with other tests."""
    root.mkdir(parents=True, exist_ok=True)
    info = ServerInfo({"id": str(uuid.uuid4()), "name": root.name, "loader_type": "neoforge", "path": str(root)})
    manager._servers[info.id] = info
    return info


class WorldFolderCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manager = ServerManager()

    def setUp(self):
        self.servers = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.info = register_server(self.manager, self.servers / "pack")
        self.root = self.info.server_dir
        for rel, text in MODPACK.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def set_level_name(self, name: str) -> None:
        (self.root / "server.properties").write_text(f"level-name={name}\n")

    def level_dat(self, name: str) -> str:
        return (self.root / name / "level.dat").read_text()

    def assert_modpack_intact(self) -> None:
        for rel, text in MODPACK.items():
            path = self.root / rel
            self.assertTrue(path.is_file(), f"{rel} was deleted")
            self.assertEqual(path.read_text(), text, rel)

    def back_up(self) -> Path:
        ok, name = self.manager.create_world_backup(self.info.id)
        self.assertTrue(ok, name)
        return self.root / BACKUPS_DIR / name


class WhatIsAWorldTests(unittest.TestCase):
    def test_a_folder_with_a_data_folder_is_not_a_world(self):
        root = Path(tempfile.mkdtemp(dir=_TMP.name))
        (root / "kubejs" / "data").mkdir(parents=True)
        (root / "world").mkdir()
        make_world(root, "old_copy", "x")

        self.assertFalse(is_world_dir(root / "kubejs", "world"))
        # The folder server.properties names, before the server has saved into it.
        self.assertTrue(is_world_dir(root / "world", "world"))
        self.assertTrue(is_world_dir(root / "old_copy", "world"))

    def test_level_name_is_one_folder_in_the_server_or_world(self):
        cases = {
            "survival": "survival",
            " survival ": "survival",
            "": "world",
            None: "world",
            ".": "world",
            "..": "world",
            "../another-server": "world",
            "worlds/survival": "world",
            "worlds\\survival": "world",
        }
        for given, expected in cases.items():
            with self.subTest(level_name=given):
                self.assertEqual(level_folder_name(given), expected)


class ResetTests(WorldFolderCase):
    def test_reset_keeps_the_modpack_and_other_worlds(self):
        self.set_level_name("world")
        make_world(self.root, "world", "old")
        make_world(self.root, "world_before_the_update", "somebody's copy")

        ok, msg = self.manager.create_world_folder(self.info.id, "world")

        self.assertTrue(ok, msg)
        self.assert_modpack_intact()
        self.assertEqual(self.level_dat("world_before_the_update"), "somebody's copy")
        # The world itself is gone, and an empty folder waits for the server to fill it.
        self.assertEqual(list((self.root / "world").iterdir()), [])

    def test_reset_replaces_the_world_server_properties_names(self):
        self.set_level_name("survival")
        make_world(self.root, "survival", "old")

        ok, msg = self.manager.create_world_folder(self.info.id, "world")

        self.assertTrue(ok, msg)
        self.assertFalse((self.root / "survival").exists())
        self.assertTrue((self.root / "world").is_dir())
        self.assert_modpack_intact()

    def test_a_level_name_pointing_out_of_the_server_is_not_followed(self):
        neighbour = register_server(self.manager, self.servers / "neighbour")
        make_world(neighbour.server_dir, "world", "the neighbour's world")
        self.set_level_name(f"../{neighbour.server_dir.name}")

        ok, msg = self.manager.create_world_folder(self.info.id, "world")

        self.assertTrue(ok, msg)
        self.assertEqual((neighbour.server_dir / "world" / "level.dat").read_text(), "the neighbour's world")


class ImportTests(WorldFolderCase):
    def test_import_keeps_the_modpack(self):
        self.set_level_name("world")
        make_world(self.root, "world", "old")
        source = make_world(Path(tempfile.mkdtemp(dir=_TMP.name)), "downloaded", "imported")

        ok, msg = self.manager.import_world_folder(self.info.id, source)

        self.assertTrue(ok, msg)
        self.assertEqual(self.level_dat("world"), "imported")
        self.assert_modpack_intact()

    def test_importing_the_servers_own_world_is_refused_and_keeps_it(self):
        self.set_level_name("world")
        make_world(self.root, "world", "the only copy")

        ok, _msg = self.manager.import_world_folder(self.info.id, self.root / "world")

        self.assertFalse(ok)
        self.assertEqual(self.level_dat("world"), "the only copy")

    def test_a_copy_kept_inside_the_server_folder_can_be_imported(self):
        self.set_level_name("world")
        make_world(self.root, "world", "current")
        make_world(self.root, "world_before_the_update", "kept copy")

        ok, msg = self.manager.import_world_folder(self.info.id, self.root / "world_before_the_update")

        self.assertTrue(ok, msg)
        self.assertEqual(self.level_dat("world"), "kept copy")
        self.assertEqual(self.level_dat("world_before_the_update"), "kept copy")


class BackupTests(WorldFolderCase):
    def top_folders(self, archive: Path) -> set[str]:
        with zipfile.ZipFile(archive) as zf:
            return {name.split("/", 1)[0] for name in zf.namelist()}

    def test_backup_takes_the_world_the_server_loads(self):
        self.set_level_name("survival")
        make_world(self.root, "survival", "live")
        make_world(self.root, "world", "stale")

        self.assertEqual(self.top_folders(self.back_up()), {"survival"})

    def test_backup_never_takes_a_modpack_folder_for_the_world(self):
        # "kubejs" sorts before "survival", and used to be what a backup like this held.
        self.set_level_name("survival")
        make_world(self.root, "survival", "live")

        self.assertEqual(self.top_folders(self.back_up()), {"survival"})


class RestoreTests(WorldFolderCase):
    def test_restore_keeps_the_modpack(self):
        self.set_level_name("world")
        make_world(self.root, "world", "backed up")
        archive = self.back_up()
        make_world(self.root, "world", "played on since")

        ok, msg = self.manager.restore_world_backup(self.info.id, archive)

        self.assertTrue(ok, msg)
        self.assertEqual(self.level_dat("world"), "backed up")
        self.assert_modpack_intact()

    def test_restore_puts_the_world_where_the_server_loads_it(self):
        self.set_level_name("survival")
        make_world(self.root, "survival", "backed up")
        archive = self.back_up()
        make_world(self.root, "survival", "played on since")

        ok, msg = self.manager.restore_world_backup(self.info.id, archive)

        self.assertTrue(ok, msg)
        self.assertEqual(self.level_dat("survival"), "backed up")
        self.assertFalse((self.root / "world").exists())

    def test_a_backup_holding_no_world_is_refused_and_changes_nothing(self):
        # What an older build put in a world backup when it took kubejs/ for the world.
        self.set_level_name("world")
        make_world(self.root, "world", "current")
        archive = self.root / BACKUPS_DIR / "niksnaks-hosting-backup-20250101-000000.zip"
        archive.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("kubejs/data/pack/recipes/r.json", "{}")

        ok, _msg = self.manager.restore_world_backup(self.info.id, archive)

        self.assertFalse(ok)
        self.assertEqual(self.level_dat("world"), "current")
        self.assert_modpack_intact()


if __name__ == "__main__":
    unittest.main()
