"""The dialogs that change a server's Minecraft or Bedrock version, clicked through.

Run with:  python -m unittest
"""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace
from unittest import mock

from niksnaks_hosting.shared.backend.config_manager import ConfigManager
from niksnaks_hosting.shared.backend.download_manager import LoaderVersionOption
from niksnaks_hosting.shared.backend.mod_installer import ModState
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from tests.gtk_case import GtkCase


def bedrock(version: str) -> SimpleNamespace:
    return SimpleNamespace(version=version, label=version)


class DialogCase(GtkCase):
    def setUp(self):
        from gi.repository import Adw

        from niksnaks_hosting.gtk_ui.views.properties_view import PropertiesView

        self.manager = ServerManager()
        self.view = PropertiesView()
        self.toasts: list[str] = []
        self.dialogs: list = []
        self.closed: list = []
        self.patch(self.view, "_show_toast", lambda text, **_kw: self.toasts.append(text))
        self.patch(Adw.Dialog, "present", lambda dialog, _parent: self.dialogs.append(dialog))
        self.patch(Adw.Dialog, "close", lambda dialog: self.closed.append(dialog) or True)
        # Looking for newer versions in the background is not what is tested here.
        self.patch(self.view, "_refresh_upgrade_button", lambda: None)

    def run_main_loop_until(self, condition, seconds: float = 2.0) -> bool:
        return super().run_main_loop_until(condition, seconds)

    def patch(self, target, name, new) -> None:
        patcher = mock.patch.object(target, name, new)
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_server(self, name: str, **data) -> ServerInfo:
        info = ServerInfo({"id": str(uuid.uuid4()), "name": name, "path": mkdtemp(), **data})
        self.manager._servers[info.id] = info
        return info

    def show(self, info: ServerInfo) -> None:
        self.view.set_config(ConfigManager(info.server_dir), self.manager, info)

    def widgets(self, kind) -> list:
        found, queue = [], [self.dialogs[-1].get_child()]
        while queue:
            widget = queue.pop(0)
            if isinstance(widget, kind):
                found.append(widget)
            child = widget.get_first_child()
            while child:
                queue.append(child)
                child = child.get_next_sibling()
        return found

    def button(self, label: str):
        from gi.repository import Gtk

        return next(b for b in self.widgets(Gtk.Button) if b.get_label() == label)

    def choices(self, title: str) -> list[str]:
        from gi.repository import Adw

        row = next(r for r in self.widgets(Adw.ComboRow) if r.get_title() == title)
        model = row.get_model()
        return [model.get_string(i) for i in range(model.get_n_items())]

    def titles(self) -> list[str]:
        from gi.repository import Adw

        return [row.get_title() for row in self.widgets(Adw.PreferencesRow)]

    def click_when_ready(self, label: str) -> None:
        def ready() -> bool:
            try:
                return self.button(label).get_sensitive()
            except StopIteration:
                return False

        self.assertTrue(self.run_main_loop_until(ready), f"{label} never became clickable")
        self.button(label).emit("clicked")


class JavaUpdateTests(DialogCase):
    def setUp(self):
        super().setUp()
        self.info = self.add_server("a", mc_version="1.21.1", loader_type="fabric", loader_version="0.16.0")
        (self.info.server_dir / "mods").mkdir()
        ModState(self.info.server_dir).record_mod("GOOD", "Good mod", "v", "good.jar", "1")
        self.updates: list[tuple] = []
        self.result = (True, "Updated.")
        self.go = threading.Event()
        self.go.set()
        self.addCleanup(self.go.set)
        downloads = self.manager.download_manager
        self.patch(
            downloads, "fetch_game_versions_for_loader", lambda _loader: ["1.21.5", "1.21.4", "1.21.1", "1.20.4"]
        )
        self.patch(
            downloads,
            "fetch_compatible_loader_versions_async",
            lambda _loader, _mc, answer: answer([LoaderVersionOption(v) for v in ("0.17.0", "0.16.0", "0.15.0")]),
        )
        self.patch(self.manager, "update_server_runtime", self.update)
        plan = {
            "compatible": {"modpacks": [], "mods": [{"title": "Good mod", "version_number": "2"}], "datapacks": []},
            "incompatible": {"modpacks": [], "mods": [], "datapacks": []},
            "unknown": {"modpacks": [], "mods": [{"title": "Silent mod"}], "datapacks": []},
        }
        self.plan = plan
        self.patch_scan(plan)
        self.show(self.info)
        self.view._on_change_version_clicked(None)

    def patch_scan(self, plan) -> None:
        from niksnaks_hosting.shared.backend import component_updates

        self.scanned: list[tuple] = []
        self.patch(component_updates, "scan", lambda info, mc: self.scanned.append((info.id, mc)) or plan)

    def update(self, server_id, mc_version, loader_version, progress_callback, compatibility_plan, loader_type):
        self.updates.append((server_id, mc_version, loader_version, compatibility_plan, loader_type))
        self.assertTrue(self.manager.is_mod_operation_active(server_id))
        progress_callback(0.5, "Halfway")
        self.go.wait(5)
        if self.result[0]:
            info = self.manager.get_server(server_id)
            info.mc_version, info.loader_version = mc_version, loader_version
        return self.result

    def finish(self) -> None:
        self.assertTrue(self.run_main_loop_until(lambda: self.toasts))

    def test_only_newer_versions_are_offered(self):
        self.assertTrue(self.run_main_loop_until(lambda: self.button("Next").get_sensitive()))

        self.assertEqual(self.choices("Minecraft version"), ["1.21.5", "1.21.4"])
        loaders = [c for row in self.widgets_of_combo() for c in row if c.startswith("0.")]
        self.assertEqual(loaders, ["0.17.0", "0.16.0"])

    def widgets_of_combo(self) -> list[list[str]]:
        from gi.repository import Adw

        rows = [row.get_model() for row in self.widgets(Adw.ComboRow)]
        return [[model.get_string(i) for i in range(model.get_n_items())] for model in rows]

    def test_an_update_from_start_to_finish(self):
        self.click_when_ready("Next")
        self.assertTrue(self.run_main_loop_until(lambda: "Good mod" in self.titles()))
        self.assertIn("Compatible and Will Be Updated", self.titles())
        self.assertIn("No incompatible items found", self.titles())
        self.assertIn("Could Not Check", self.titles())
        self.assertEqual(self.scanned, [(self.info.id, "1.21.5")])

        self.click_when_ready("Update")
        self.finish()

        self.assertEqual(self.updates, [(self.info.id, "1.21.5", "0.17.0", self.plan, "fabric")])
        self.assertEqual(self.toasts, ["Updated."])
        self.assertEqual(self.closed, self.dialogs)
        self.assertEqual(self.view._version_row.get_subtitle(), "Fabric · 1.21.5 (0.17.0)")
        self.assertFalse(self.manager.is_mod_operation_active(self.info.id))

    def test_a_failed_update_can_be_tried_again(self):
        self.result = (False, "No network")
        self.click_when_ready("Next")
        self.click_when_ready("Update")
        self.finish()

        self.assertEqual((self.toasts, self.closed), (["No network"], []))
        self.assertEqual(self.info.mc_version, "1.21.1")
        self.assertFalse(self.manager.is_mod_operation_active(self.info.id))
        self.click_when_ready("Update")
        self.assertTrue(self.run_main_loop_until(lambda: len(self.toasts) == 2))
        self.assertEqual(len(self.updates), 2)

    def test_back_returns_to_the_version_choice(self):
        self.click_when_ready("Next")
        self.assertTrue(self.run_main_loop_until(lambda: "Good mod" in self.titles()))
        self.click_when_ready("Back")

        self.assertTrue(self.button("Next").get_sensitive())
        self.click_when_ready("Cancel")
        self.assertEqual(self.closed, self.dialogs)

    def test_a_busy_server_is_left_alone(self):
        self.click_when_ready("Next")
        self.assertTrue(self.run_main_loop_until(lambda: "Good mod" in self.titles()))
        self.manager.begin_mod_operation(self.info.id)
        self.click_when_ready("Update")

        self.assertEqual(self.updates, [])
        self.assertIn("Something else is running", self.toasts[0])

    def test_an_update_that_ends_after_a_switch_leaves_the_other_server_alone(self):
        # Escape closes the dialog, and the update goes on without it.
        other = self.add_server("b", mc_version="1.20.1", loader_type="fabric", loader_version="0.15.0")
        self.go.clear()
        self.click_when_ready("Next")
        self.click_when_ready("Update")
        self.assertTrue(self.run_main_loop_until(lambda: self.updates))

        self.show(other)
        self.go.set()
        self.finish()

        self.assertEqual((other.mc_version, other.loader_version), ("1.20.1", "0.15.0"))
        self.assertEqual(self.view._version_row.get_subtitle(), "Fabric · 1.20.1 (0.15.0)")
        self.assertEqual((self.info.mc_version, self.info.loader_version), ("1.21.5", "0.17.0"))


class BedrockUpdateTests(DialogCase):
    def open(self, installed: bool) -> None:
        self.info = self.add_server("rock", edition="bedrock", mc_version="1.21.0")
        if installed:
            (Path(self.info.server_dir) / "bedrock_server").write_text("x")
        self.calls: list[tuple] = []
        self.patch(self.manager, "bedrock_versions", lambda _info: [bedrock("1.21.90"), bedrock("1.21.80")])
        for name in ("update_bedrock_server", "repair_bedrock_runtime"):
            self.patch(self.manager, name, self.recorder(name))
        self.show(self.info)
        self.view._on_change_version_clicked(None)

    def recorder(self, name):
        def call(server_id, chosen, progress_callback):
            self.calls.append((name, server_id, chosen.version))
            return True, "Done."

        return call

    def test_updating(self):
        self.open(installed=True)
        self.assertTrue(self.run_main_loop_until(lambda: self.button("Update").get_sensitive()))
        self.assertEqual(self.choices("Bedrock version"), ["1.21.90", "1.21.80"])
        self.click_when_ready("Update")

        self.assertTrue(self.run_main_loop_until(lambda: self.toasts))
        self.assertEqual(self.calls, [("update_bedrock_server", self.info.id, "1.21.90")])
        self.assertEqual((self.toasts, self.closed), (["Done."], self.dialogs))
        self.assertTrue(self.view._version_row.get_subtitle().endswith("· 1.21.90"))

    def test_installing_missing_server_files(self):
        self.open(installed=False)
        self.click_when_ready("Install")

        self.assertTrue(self.run_main_loop_until(lambda: self.toasts))
        self.assertEqual(self.calls, [("repair_bedrock_runtime", self.info.id, "1.21.90")])
