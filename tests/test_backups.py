"""Run with:  python -m unittest"""

from __future__ import annotations

import os
import time
import unittest
import uuid
import zipfile
from pathlib import Path
from tempfile import mkdtemp
from unittest import mock

from niksnaks_hosting.shared.backend.backups import peek_backup_edition
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from niksnaks_hosting.shared.utils.constants import CONFIG_FILE
from niksnaks_hosting.shared.utils.migration import BACKUPS_DIR

DAY = 86400


class BackupCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(CONFIG_FILE.unlink, missing_ok=True)
        self.manager = ServerManager()
        self.info = self.add_server("Survival")
        self.root = self.info.server_dir
        self.backups = self.root / BACKUPS_DIR

    def add_server(self, name: str) -> ServerInfo:
        info = ServerInfo({"id": str(uuid.uuid4()), "name": name, "path": mkdtemp(), "mc_version": "1.21.1"})
        self.manager._servers[info.id] = info
        self.write(info.server_dir, {"server.properties": "level-name=world\nserver-port=25570\n"})
        self.write(info.server_dir, {"world/level.dat": "world", "world/region/r.mca": "chunks", "mods/a.jar": "jar"})
        return info

    def write(self, root: Path, files: dict[str, str]) -> None:
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)

    def tree(self, root: Path) -> set[str]:
        return {
            p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and BACKUPS_DIR not in p.parts
        }


class MakingBackupsTests(BackupCase):
    def test_a_world_backup_holds_the_world_and_a_full_one_everything(self):
        steps = []
        ok, name = self.manager.create_world_backup(
            self.info.id, progress_callback=lambda fraction, _text: steps.append(fraction)
        )
        self.assertTrue(ok, name)
        self.assertTrue(name.startswith("niksnaks-hosting-backup-"))
        with zipfile.ZipFile(self.backups / name) as zf:
            self.assertEqual(set(zf.namelist()), {"world/level.dat", "world/region/r.mca"})
        self.assertEqual(steps, [0.5, 1.0])

        ok, name = self.manager.create_full_backup(self.info.id)
        self.assertTrue(name.startswith("niksnaks-hosting-full-backup-1.21.1-"))
        with zipfile.ZipFile(self.backups / name) as zf:
            self.assertEqual(set(zf.namelist()), self.tree(self.root))

    def test_two_backups_in_one_second_both_stay(self):
        names = {self.manager.create_world_backup(self.info.id)[1] for _ in range(3)}

        self.assertEqual({p.name for p in self.backups.iterdir()}, names)
        self.assertEqual(len(names), 3)

    def test_old_backups_go_except_the_newest_three_of_each_kind(self):
        self.manager.preferences._settings["auto_delete_old_backups"] = True
        self.backups.mkdir()
        for kind in ("backup", "auto-backup", "full-backup-1.21.1"):
            for age in (40, 41, 42, 43):
                path = self.backups / f"niksnaks-hosting-{kind}-20250101-0000{age}.zip"
                path.write_text("z")
                os.utime(path, (time.time() - age * DAY,) * 2)
        (self.backups / "mine.zip").write_text("z")
        os.utime(self.backups / "mine.zip", (time.time() - 99 * DAY,) * 2)

        self.manager.create_world_backup(self.info.id)

        left = sorted(p.name for p in self.backups.iterdir() if "20250101" in p.name)
        gone_after = {kind: [n[-6:-4] for n in left if f"hosting-{kind}-2" in n] for kind in ("backup", "auto-backup")}
        self.assertEqual(gone_after, {"backup": ["40", "41"], "auto-backup": ["40", "41", "42"]})
        self.assertEqual(len([n for n in left if "full-backup" in n]), 3)
        self.assertTrue((self.backups / "mine.zip").exists())

    def test_full_backups_of_every_server_are_listed_newest_first(self):
        other = self.add_server("Creative")
        for age, info in ((3, self.info), (1, other), (2, self.info)):
            path = info.server_dir / BACKUPS_DIR / f"niksnaks-hosting-full-backup-1.20.{age}-20250101-000000.zip"
            path.parent.mkdir(exist_ok=True)
            path.write_text("z")
            os.utime(path, (time.time() - age * DAY,) * 2)
        self.manager.create_world_backup(self.info.id)

        found = [(option.server_name, option.mc_version) for option in self.manager.list_full_backups()]

        self.assertEqual(found, [("Creative", "1.20.1"), ("Survival", "1.20.2"), ("Survival", "1.20.3")])


class UsingBackupsTests(BackupCase):
    def test_a_full_restore_puts_everything_back_and_keeps_the_backups(self):
        before = self.tree(self.root)
        name = self.manager.create_full_backup(self.info.id)[1]
        (self.root / "world" / "level.dat").write_text("played on")
        self.write(self.root, {"mods/new.jar": "jar"})
        steps = []

        ok, message = self.manager.restore_world_backup(
            self.info.id, self.backups / name, progress_callback=lambda fraction, _text: steps.append(fraction)
        )

        self.assertTrue(ok, message)
        self.assertEqual(self.tree(self.root), before)
        self.assertEqual((self.root / "world" / "level.dat").read_text(), "world")
        self.assertTrue((self.backups / name).exists())
        self.assertEqual((steps, steps[-1]), (sorted(steps), 1.0))

    def test_a_new_server_from_a_full_backup(self):
        name = self.manager.create_full_backup(self.info.id)[1]
        self.write(self.root, {f"{BACKUPS_DIR}/other.zip": "z"})

        with mock.patch.object(self.manager.java_manager, "get_java_path", return_value="java"):
            ok, server_id, info = self.manager.create_server_from_backup(
                "Copy", self.backups / name, ram_mb=3072, source_server_id=self.info.id
            )

        self.assertTrue(ok, server_id)
        self.assertEqual((info.name, info.mc_version, info.ram_mb), ("Copy", "1.21.1", 3072))
        self.assertEqual(self.tree(info.server_dir), self.tree(self.root) | {"eula.txt"})
        self.assertFalse((info.server_dir / BACKUPS_DIR).exists())
        properties = (info.server_dir / "server.properties").read_text()
        self.assertIn("server-port=25565", properties)
        self.assertEqual((info.server_dir / "world" / "level.dat").read_text(), "world")

    def test_a_backup_that_cannot_be_used_leaves_no_server_behind(self):
        broken = Path(mkdtemp()) / "broken.zip"
        broken.write_text("not a zip")
        empty = broken.with_name("empty.zip")
        zipfile.ZipFile(empty, "w").close()
        escaping = broken.with_name("escaping.zip")
        with zipfile.ZipFile(escaping, "w") as zf:
            zf.writestr("../outside.txt", "x")

        for archive in (broken, empty, escaping, broken.with_name("missing.zip"), self.root / "server.properties"):
            with self.subTest(archive.name):
                ok, _message, info = self.manager.create_server_from_backup("Copy", archive)
                self.assertFalse(ok)
                self.assertIsNone(info)
        self.assertEqual(len(self.manager.servers), 1)

    def test_the_edition_is_read_from_the_archive(self):
        folder = Path(mkdtemp())
        for name, member in (("java.zip", "server.jar"), ("bedrock.zip", "bedrock_server")):
            with zipfile.ZipFile(folder / name, "w") as zf:
                zf.writestr(member, "x")

        self.assertEqual(peek_backup_edition(folder / "java.zip"), "java")
        self.assertEqual(peek_backup_edition(folder / "bedrock.zip"), "bedrock")

    def test_exporting_a_world(self):
        out = Path(mkdtemp())

        self.assertEqual(self.manager.export_world_zip(self.info.id, "world", out / "w"), (True, str(out / "w.zip")))
        self.assertTrue(self.manager.export_world_zip(self.info.id, "world", out / "w.mcworld")[0])

        with zipfile.ZipFile(out / "w.zip") as zf:
            self.assertEqual(set(zf.namelist()), {"world/level.dat", "world/region/r.mca"})
        with zipfile.ZipFile(out / "w.mcworld") as zf:
            self.assertEqual(set(zf.namelist()), {"level.dat", "region/r.mca"})
        self.assertFalse(self.manager.export_world_zip(self.info.id, "/etc", out / "x.zip")[0])
