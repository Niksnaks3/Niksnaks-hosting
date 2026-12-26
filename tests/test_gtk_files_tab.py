"""What the Files tab lists for a server.

Run with:  python -m unittest
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from tempfile import mkdtemp

from niksnaks_hosting.shared.backend.mod_installer import ModState
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from tests.gtk_case import GtkCase


class FilesTabListsTests(GtkCase):
    def setUp(self):
        from niksnaks_hosting.gtk_ui.views.files.main_view import FilesView

        self.manager = ServerManager()
        self.view = FilesView()
        self.info = ServerInfo({"id": str(uuid.uuid4()), "name": "a", "path": mkdtemp(), "mc_version": "1.21.1"})
        self.manager._servers[self.info.id] = self.info
        self.root = Path(self.info.server_dir)

    def show(self) -> None:
        self.view.set_server(self.info, self.manager)

    def titles(self, rows) -> list[str]:
        return [row.get_title() for row in rows]

    def summary(self) -> list[str]:
        view = self.view
        return [e.get_subtitle() for e in (view._mods_expander, view._datapacks_expander, view._disabled_expander)]

    def fill(self) -> None:
        for name in ("mods/zeta.jar", "mods/Alpha.jar", "mods/packed.jar", "mods/cf.jar"):
            self.write(name)
        for name in ("world/level.dat", "world/region/r.mca", "world/datapacks/known.zip", "world/datapacks/Loose.zip"):
            self.write(name)
        state = ModState(self.root)
        state.record_mod("Z", "Zeta mod", "v", "zeta.jar", "1.0")
        state.record_modpack("P", "v", "1", "The pack", ["packed.jar"])
        state.record_curseforge_pack("5", {"title": "Curse pack", "mods": ["cf.jar"]})
        state.record_datapack("K", "Known pack", "v", "known.zip", "1")
        state.write_incompatible(
            {
                "mods": [{"title": "Old mod", "filename": "old.jar", "project_id": "O", "reason": "No release"}],
                "modpacks": [{"filename": "a.jar, b.jar"}],
                "datapacks": [],
            }
        )

    def write(self, name: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 2048)

    def test_everything_is_listed_in_order(self):
        self.fill()
        self.show()

        self.assertEqual(self.titles(self.view._world_rows), ["World"])
        self.assertEqual(self.titles(self.view._mod_rows), ["The pack", "Curse pack", "Alpha.jar", "Zeta mod"])
        self.assertEqual(self.titles(self.view._datapack_rows), ["Known pack", "Loose.zip"])
        self.assertEqual(self.view._datapack_rows[1].get_subtitle(), "2.0 KB")
        self.assertEqual(self.titles(self.view._disabled_rows), ["a.jar, b.jar", "Old mod"])
        self.assertEqual(
            [row.get_subtitle() for row in self.view._disabled_rows],
            ["Modpack · a.jar, b.jar", "Mod · old.jar · No release"],
        )
        self.assertEqual(self.summary(), ["4 item(s)", "2 item(s)", "2 item(s)"])

    def test_rebuilding_replaces_the_rows(self):
        self.fill()
        self.show()
        (self.root / "mods" / "Alpha.jar").unlink()
        self.view._rebuild_lists()

        self.assertEqual(self.titles(self.view._mod_rows), ["The pack", "Curse pack", "Zeta mod"])
        self.assertEqual(self.titles(self.view._world_rows), ["World"])

    def test_an_empty_server_says_so(self):
        self.show()

        rows = [self.view._world_rows, self.view._mod_rows, self.view._datapack_rows, self.view._disabled_rows]
        self.assertEqual(
            [self.titles(r) for r in rows],
            [["No worlds yet"], ["No mods installed"], ["No datapacks installed"], ["No disabled items"]],
        )
        self.assertEqual(self.summary(), ["None installed", "None installed", "None disabled"])

    def test_a_missing_folder_says_so(self):
        self.show()
        # The backups row makes the folder when it is asked for, so it is not asked here.
        self.view._refresh_backups_row_subtitle = lambda: None
        shutil.rmtree(self.root)
        self.view._rebuild_lists()

        rows = [self.view._world_rows, self.view._mod_rows, self.view._datapack_rows, self.view._disabled_rows]
        self.assertEqual([self.titles(r) for r in rows], [["No server folder"]] * 4)

    def test_a_jar_that_cannot_be_read_leaves_the_ones_before_it(self):
        self.write("mods/a.jar")
        (self.root / "mods" / "b.jar").symlink_to("nowhere")
        self.show()

        self.assertEqual(self.titles(self.view._mod_rows), ["a.jar"])
