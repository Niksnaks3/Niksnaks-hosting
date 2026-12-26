"""The Properties tab while a server's settings are still on their way.

Run with:  python -m unittest
"""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path
from tempfile import mkdtemp

from niksnaks_hosting.shared.backend.config_manager import ConfigManager
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from niksnaks_hosting.shared.utils.constants import CONFIG_FILE
from tests.fake_host import FakeHost
from tests.gtk_case import GtkCase
from tests.test_remote_worlds import RemoteServerInfo


class SlowConfig(ConfigManager):
    """server.properties on a host that answers when *answer* is set, or not at all."""

    def __init__(self, server_dir):
        super().__init__(server_dir)
        self.answer = threading.Event()
        self.reachable = True

    def load(self):
        self.answer.wait(5)
        if not self.reachable:
            raise OSError("no route to host")
        return super().load()


class SwitchToSlowServerTests(GtkCase):
    def setUp(self):
        from niksnaks_hosting.gtk_ui.views.properties_view import PropertiesView

        # The fake host is known to this test only, so its server must not stay listed.
        self.addCleanup(CONFIG_FILE.unlink, missing_ok=True)
        self.manager = ServerManager()
        self.view = PropertiesView()
        tmp = Path(mkdtemp())

        self.local = ServerInfo({"id": str(uuid.uuid4()), "name": "A", "path": str(tmp / "a"), "ram_mb": 3072})
        self.local.server_dir.mkdir()
        (self.local.server_dir / "server.properties").write_text("motd=from A\nserver-port=25001\npvp=false\n")

        self.remote = RemoteServerInfo(
            {
                "id": str(uuid.uuid4()),
                "name": "B",
                "path": "/srv/b",
                "host_id": "h",
                "ram_mb": 5120,
                "daily_restart": True,
                "daily_time": "05:30",
            }
        )
        self.remote.fake_host = FakeHost(tmp / "disk")
        self.properties = tmp / "disk" / "srv" / "b" / "server.properties"
        self.properties.parent.mkdir(parents=True)
        self.original = "motd=from B\nserver-port=25002\npvp=true\n"
        self.properties.write_text(self.original)

        for info in (self.local, self.remote):
            self.manager._servers[info.id] = info
        self.view.set_config(ConfigManager(self.local.server_dir), self.manager, self.local)
        self.config = SlowConfig(self.remote.server_dir)
        self.addCleanup(self.config.answer.set)

    def show_remote(self) -> None:
        self.view.set_config(self.config, self.manager, self.remote)

    def field(self, key: str):
        return self.view._widgets[key]

    def test_fields_wait_for_the_new_server(self):
        self.assertTrue(self.field("motd").get_sensitive())
        self.show_remote()
        self.assertFalse(self.field("motd").get_sensitive())

        self.config.answer.set()

        self.assertTrue(self.run_main_loop_until(self.field("motd").get_sensitive))
        self.assertEqual(self.field("motd").get_text(), "from B")

    def test_an_edit_before_the_answer_does_not_save_the_other_server(self):
        self.show_remote()
        self.config.reachable = True
        self.config.answer.set()  # the file can be read, but its values are not on screen yet

        self.view._ram_row.set_value(6144)

        self.assertEqual(self.properties.read_text(), self.original)
        self.assertEqual(self.remote.ram_mb, 6144)

    def test_what_this_computer_knows_is_shown_at_once(self):
        self.show_remote()

        self.assertEqual(self.view._ram_row.get_value(), 5120)
        self.assertTrue(self.view._daily_restart_row.get_active())

        self.view._daily_restart_row.set_active(False)

        self.assertEqual((self.remote.daily_restart, self.remote.daily_time), (False, "05:30"))

    def test_an_unreachable_host_leaves_the_fields_locked(self):
        self.config.reachable = False
        self.show_remote()
        self.config.answer.set()

        self.assertFalse(self.run_main_loop_until(self.field("motd").get_sensitive, seconds=0.5))
        self.assertEqual(self.properties.read_text(), self.original)

    def test_edits_are_saved_once_the_values_are_shown(self):
        self.show_remote()
        self.config.answer.set()
        self.assertTrue(self.run_main_loop_until(self.field("motd").get_sensitive))

        self.field("motd").set_text("changed")

        self.assertIn("motd=changed", self.properties.read_text())
        self.assertIn("server-port=25002", self.properties.read_text())


class MissingKeyTests(GtkCase):
    def test_a_missing_setting_shows_its_default_not_the_last_servers_value(self):
        from niksnaks_hosting.gtk_ui.views.properties_view import PropertiesView

        manager = ServerManager()
        view = PropertiesView()
        tmp = Path(mkdtemp())
        texts = {"a": "pvp=false\nmax-players=77\n", "b": "motd=only this\n"}
        for name, text in texts.items():
            info = ServerInfo({"id": str(uuid.uuid4()), "name": name, "path": str(tmp / name)})
            info.server_dir.mkdir()
            (info.server_dir / "server.properties").write_text(text)
            manager._servers[info.id] = info
            view.set_config(ConfigManager(info.server_dir), manager, info)

        self.assertTrue(view._widgets["pvp"].get_active())
        self.assertEqual(int(view._widgets["max-players"].get_value()), 20)


class JavaSettingsTests(GtkCase):
    def test_java_version_and_arguments_are_saved_and_announced(self):
        from niksnaks_hosting.gtk_ui.views.properties_view import COMMON_JAVA_VERSIONS, PropertiesView

        self.addCleanup(CONFIG_FILE.unlink, missing_ok=True)
        manager = ServerManager()
        info = ServerInfo({"id": str(uuid.uuid4()), "name": "a", "path": mkdtemp()})
        manager._servers[info.id] = info
        view = PropertiesView()
        view.set_config(ConfigManager(info.server_dir), manager, info)
        changes = []
        manager.connect("server-changed", lambda _m, server_id: changes.append(server_id))

        view._java_version_row.set_selected(COMMON_JAVA_VERSIONS.index(17))
        view._jvm_args_row.set_text(" -Dx=1 ")

        saved = json.loads(CONFIG_FILE.read_text())["servers"][0]
        self.assertEqual((saved["java_version"], saved["jvm_args"]), (17, "-Dx=1"))
        self.assertEqual(changes, [info.id, info.id])
