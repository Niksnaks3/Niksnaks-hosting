"""Run with:  python -m unittest"""

from __future__ import annotations

import json
import shutil
import unittest
import uuid
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace
from unittest import mock

from niksnaks_hosting.shared.backend import component_updates, modrinth_client
from niksnaks_hosting.shared.backend.mod_installer import ModState
from niksnaks_hosting.shared.backend.modrinth_client import ModrinthVersion
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from tests.fake_host import FakeHost

NEW, OLD = "1.21.4", "1.21.1"


def release(project: str, game: str, filename: str, loaders=("fabric",)) -> ModrinthVersion:
    return ModrinthVersion(
        f"{project}-{game}",
        project,
        project,
        project,
        f"for {game}",
        [game],
        list(loaders),
        "",
        f"http://{filename}",
        filename,
    )


class VersionUpdateTests(unittest.TestCase):
    def setUp(self):
        self.manager = ServerManager()
        self.root = Path(mkdtemp())
        self.info = ServerInfo(
            {"id": str(uuid.uuid4()), "name": "s", "path": str(self.root), "mc_version": OLD, "loader_type": "fabric"}
        )
        self.manager._servers[self.info.id] = self.info
        self.addCleanup(self.manager._servers.clear)
        self.mods = self.root / "mods"
        self.datapacks = self.root / "world" / "datapacks"
        for folder, names in (
            (
                self.mods,
                ("good-old.jar", "Stuck.jar", "lib-old.jar", "pack-a.jar", "pack-b.jar", "bad-pack.jar", "own.jar"),
            ),
            (self.datapacks, ("dp-old.zip", "dp-stuck.zip")),
        ):
            folder.mkdir(parents=True)
            for name in names:
                (folder / name).write_text("old")
        state = ModState(self.root)
        state.record_mod("GOOD", "Good", "v1", "good-old.jar", "1")
        state.record_mod("STUCK", "Stuck", "v1", "Stuck.jar", "1")
        state.record_mod("SILENT", "Silent", "v1", "silent.jar", "1")
        state.record_dependencies(
            "good-old.jar",
            [
                SimpleNamespace(
                    filename="lib-old.jar",
                    project_id="LIB",
                    version_id="l1",
                    version_number="1",
                    title="Lib",
                    name="Lib",
                )
            ],
        )
        state.record_modpack("PACK", "p1", "1", "Pack", ["pack-a.jar", "pack-b.jar"])
        state.record_modpack("BADPACK", "b1", "1", "Bad pack", ["bad-pack.jar"])
        state.record_datapack("DP", "Datapack", "d1", "dp-old.zip", "1")
        state.record_datapack("DPSTUCK", "Stuck datapack", "d1", "dp-stuck.zip", "1")

        releases = {
            "GOOD": [release("GOOD", NEW, "good-new.jar")],
            "LIB": [release("LIB", NEW, "lib-new.jar")],
            "STUCK": [release("STUCK", OLD, "Stuck.jar")],
            "SILENT": [],
            "PACK": [release("PACK", NEW, "pack.mrpack")],
            "BADPACK": [release("BADPACK", OLD, "bad.mrpack")],
            "DP": [release("DP", NEW, "dp-new.zip", loaders=())],
            "DPSTUCK": [release("DPSTUCK", OLD, "dp-stuck.zip", loaders=())],
        }

        def install_modpack(_version_id, root):
            (root / "mods" / "pack-c.jar").write_text("new")
            return SimpleNamespace(managed_mod_files=["pack-a.jar", "Pack-C.jar"])

        for name, stand_in in (
            ("get_project_versions", lambda project: releases[project]),
            (
                "resolve_required_dependencies",
                lambda version, *_a: releases["LIB"] if version.startswith("GOOD") else [],
            ),
            ("install_modpack", install_modpack),
            ("download_to", lambda _url, dest, **_kw: dest.write_text("new")),
        ):
            patcher = mock.patch.object(modrinth_client, name, stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)

    def scan(self) -> dict:
        return component_updates.scan(self.info, NEW)

    def names(self, folder: Path) -> list[str]:
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def test_scan_sorts_everything_by_what_can_move_along(self):
        plan = self.scan()
        found = {
            answer: {kind: sorted(entry["project_id"] for entry in entries) for kind, entries in kinds.items()}
            for answer, kinds in plan.items()
        }

        self.assertEqual(
            found,
            {
                "compatible": {"mods": ["GOOD", "LIB"], "modpacks": ["PACK"], "datapacks": ["DP"]},
                "incompatible": {"mods": ["STUCK"], "modpacks": ["BADPACK"], "datapacks": ["DPSTUCK"]},
                "unknown": {"mods": ["SILENT"], "modpacks": [], "datapacks": []},
            },
        )
        good = next(entry for entry in plan["compatible"]["mods"] if entry["project_id"] == "GOOD")
        self.assertEqual(
            (good["title"], good["current_filename"], good["filename"]), ("Good", "good-old.jar", "good-new.jar")
        )
        bad = plan["incompatible"]["modpacks"][0]
        self.assertEqual((bad["title"], bad["filename"]), ("Bad pack", "bad-pack.jar"))
        self.assertIn(NEW, bad["reason"])

    def test_compatible_items_are_updated(self):
        plan = self.scan()
        applied, failed = component_updates.update_compatible(self.info, NEW, plan)

        self.assertEqual((applied, failed), (4, 0))
        self.assertEqual(
            self.names(self.mods),
            ["Stuck.jar", "bad-pack.jar", "good-new.jar", "lib-new.jar", "own.jar", "pack-a.jar", "pack-c.jar"],
        )
        self.assertEqual(self.names(self.datapacks), ["dp-new.zip", "dp-stuck.zip"])
        state = ModState(self.root)
        mods = state.read_mods()["mods"]
        self.assertEqual(
            {p: m["filename"] for p, m in mods.items()},
            {"GOOD": "good-new.jar", "STUCK": "Stuck.jar", "SILENT": "silent.jar", "LIB": "lib-new.jar"},
        )
        self.assertEqual(mods["GOOD"]["version_number"], f"for {NEW}")
        self.assertEqual(state.read_dependencies()["required_by"], {"lib-new.jar": ["good-new.jar"]})
        packs = state.read_modpacks()["installed_projects"]
        self.assertEqual(packs["PACK"]["mods"], ["pack-a.jar", "pack-c.jar"])
        self.assertEqual(packs["PACK"]["version_id"], f"PACK-{NEW}")
        self.assertEqual(packs["BADPACK"]["mods"], ["bad-pack.jar"])
        self.assertEqual(state.read_datapacks()["datapacks"]["DP"]["filename"], "dp-new.zip")

    def test_an_update_whose_record_cannot_be_written_counts_as_failed(self):
        plan = self.scan()
        record = self.root / ".niksnaks-hosting-datapack-installs.json"
        record.unlink()
        record.mkdir()

        applied, failed = component_updates.update_compatible(self.info, NEW, plan)

        self.assertEqual((applied, failed), (3, 1))

    def test_a_failed_download_counts_as_failed_and_the_rest_goes_on(self):
        plan = self.scan()

        def download_to(url, dest, **_kw):
            if "good" in url:
                raise OSError("no network")
            dest.write_text("new")

        with mock.patch.object(modrinth_client, "download_to", download_to):
            self.assertEqual(component_updates.update_compatible(self.info, NEW, plan), (3, 1))
        self.assertIn("good-old.jar", self.names(self.mods))
        self.assertEqual(ModState(self.root).read_mods()["mods"]["GOOD"]["filename"], "good-old.jar")

    def test_incompatible_items_are_moved_aside_and_can_be_deleted(self):
        (self.root / "mods_incompatible").mkdir()
        (self.root / "mods_incompatible" / "Stuck.jar").write_text("from an earlier update")
        record = component_updates.move_incompatible_aside(self.info, self.scan())

        self.assertEqual(
            {kind: [e["filename"] for e in entries] for kind, entries in record.items()},
            {"mods": ["Stuck-2.jar"], "modpacks": ["bad-pack.jar"], "datapacks": ["dp-stuck.zip"]},
        )
        self.assertEqual(self.names(self.root / "mods_incompatible"), ["Stuck-2.jar", "Stuck.jar", "bad-pack.jar"])
        self.assertEqual(self.names(self.root / "datapacks_incompatible"), ["dp-stuck.zip"])
        self.assertNotIn("Stuck.jar", self.names(self.mods))
        state = ModState(self.root)
        self.assertNotIn("STUCK", state.read_mods()["mods"])
        self.assertEqual(list(state.read_modpacks()["installed_projects"]), ["PACK"])
        self.assertEqual(list(state.read_datapacks()["datapacks"]), ["DP"])
        self.assertEqual(ModState(self.root).read_incompatible(), record)

        delete = self.manager.delete_incompatible_component
        self.assertEqual(delete(self.info.id, "mod", project_id="STUCK"), (True, "Deleted 1 disabled file(s)."))
        self.assertEqual(delete(self.info.id, "mod", project_id="STUCK"), (False, "Disabled item not found"))
        self.assertEqual(delete(self.info.id, "nonsense"), (False, "Unknown disabled item type"))
        self.assertEqual(self.names(self.root / "mods_incompatible"), ["Stuck.jar", "bad-pack.jar"])
        self.assertEqual(ModState(self.root).read_incompatible()["mods"], [])

    def test_a_mod_that_shares_its_file_name_with_an_updated_one_keeps_its_record(self):
        ModState(self.root).record_mod("STUCK", "Stuck", "v1", "good-old.jar", "1")

        component_updates.update_compatible(self.info, NEW, self.scan())

        self.assertIn("STUCK", ModState(self.root).read_mods()["mods"])

    def test_a_dependency_the_updated_modpack_brings_along_is_left_to_it(self):
        def install_modpack(_version_id, root):
            (root / "mods" / "lib-new.jar").write_text("from the pack")
            return SimpleNamespace(managed_mod_files=["lib-new.jar"])

        plan = self.scan()
        plan["compatible"]["mods"] = [e for e in plan["compatible"]["mods"] if e["project_id"] == "GOOD"]
        with mock.patch.object(modrinth_client, "install_modpack", install_modpack):
            component_updates.update_compatible(self.info, NEW, plan)

        self.assertEqual((self.mods / "lib-new.jar").read_text(), "from the pack")

    def test_mods_moved_aside_stay_on_record_when_a_later_file_cannot_be_moved(self):
        move = shutil.move

        def move_mods_only(source, target):
            if source.endswith(".zip"):
                raise OSError("in use")
            return move(source, target)

        with mock.patch.object(component_updates.shutil, "move", move_mods_only), self.assertRaises(OSError):
            component_updates.move_incompatible_aside(self.info, self.scan())

        state = ModState(self.root)
        self.assertNotIn("STUCK", state.read_mods()["mods"])
        self.assertNotIn("BADPACK", state.read_modpacks()["installed_projects"])
        self.assertIn("DPSTUCK", state.read_datapacks()["datapacks"])

    def test_a_second_update_adds_to_what_was_moved_aside(self):
        component_updates.move_incompatible_aside(self.info, self.scan())
        ModState(self.root).record_mod("STUCK", "Stuck", "v1", "own.jar", "1")
        component_updates.move_incompatible_aside(self.info, self.scan())

        kept = json.loads((self.root / ".niksnaks-hosting-incompatible-components.json").read_text())
        self.assertEqual([entry["filename"] for entry in kept["mods"]], ["Stuck.jar", "own.jar"])


class CurseForgeRecordTests(unittest.TestCase):
    ENTRY = {
        "title": "Pack",
        "file_id": "7",
        "file_name": "Pack 2",
        "mc_version": OLD,
        "loader": "fabric",
        "loader_version": "0.16",
        "website_url": "http://pack",
        "mods": ["B.jar", "a.jar"],
    }

    def check(self, root) -> None:
        state = ModState(root)
        self.assertEqual(state.read_curseforge_packs(), {})
        self.assertTrue(state.record_curseforge_pack("5", self.ENTRY))
        self.assertTrue(state.record_curseforge_pack("6", {**self.ENTRY, "title": "Other"}))
        self.assertEqual(state.read_curseforge_packs()["5"], {**self.ENTRY, "mods": ["a.jar", "b.jar"]})
        self.assertTrue(state.forget_curseforge_pack("5"))
        self.assertEqual(list(state.read_curseforge_packs()), ["6"])

    def test_packs_are_recorded(self):
        self.check(Path(mkdtemp()))

    def test_packs_are_recorded_for_a_server_on_another_computer(self):
        disk = Path(mkdtemp())
        (disk / "srv").mkdir()
        self.check(FakeHost(disk).path("/srv"))
