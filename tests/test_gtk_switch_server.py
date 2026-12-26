"""Run with:  python -m unittest"""

from __future__ import annotations

import builtins
import json
import threading
import uuid
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace
from unittest import mock

from niksnaks_hosting.shared.backend import curseforge_client, modrinth_client
from niksnaks_hosting.shared.backend.mod_installer import ModState
from niksnaks_hosting.shared.backend.modrinth_client import ModrinthVersion
from niksnaks_hosting.shared.backend.playit_config import load_playit_config, save_playit_config
from niksnaks_hosting.shared.backend.playit_manager import TunnelDeletion
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from tests.fake_host import FakeHost
from tests.gtk_case import AnsweringDialog, GtkCase
from tests.test_remote_worlds import RemoteServerInfo


def version(project_id: str, filename: str, number: str = "2.0") -> ModrinthVersion:
    return ModrinthVersion(
        f"{project_id}-v2", project_id, project_id, project_id, number, ["1.21.1"], ["fabric"], "", "http://x", filename
    )


class SwitchCase(GtkCase):
    def setUp(self):
        self.manager = ServerManager()
        self.tmp = Path(mkdtemp())
        self.a, self.b = (self.local_server(name) for name in ("a", "b"))
        self.go = threading.Event()
        self.addCleanup(self.go.set)

    def local_server(self, name: str) -> ServerInfo:
        info = ServerInfo(
            {"id": str(uuid.uuid4()), "name": name, "path": str(self.tmp / name), "mc_version": "1.21.1"}
        )
        (info.server_dir / "mods").mkdir(parents=True)
        self.manager._servers[info.id] = info
        return info

    def patch(self, target, name, new) -> None:
        patcher = mock.patch.object(target, name, new)
        patcher.start()
        self.addCleanup(patcher.stop)

    def after_switch(self, answer):
        def call(*_args, **_kwargs):
            self.go.wait(5)
            return answer

        return call

    def answer_dialogs(self, module, response: str) -> None:
        self.patch(module.Adw, "AlertDialog", type("Answer", (AnsweringDialog,), {"response": response}))

    def no_operation_left(self) -> bool:
        return not any(self.manager.is_mod_operation_active(info.id) for info in (self.a, self.b))


class FilesTabTests(SwitchCase):
    def setUp(self):
        super().setUp()
        from niksnaks_hosting.gtk_ui.views.files.main_view import FilesView

        self.view = FilesView()
        self.patch(modrinth_client, "download_to", lambda _url, dest, **_kw: Path(dest).write_text("jar"))
        self.view._show_install_progress = lambda *_a: SimpleNamespace(
            finish=lambda: None, update=lambda *_a, **_k: None
        )
        self.view._alert = lambda title, body: self.fail(f"{title}: {body}")
        self.view.set_server(self.a, self.manager)

    def switch(self) -> None:
        self.view.set_server(self.b, self.manager)
        self.go.set()

    def bookkeeping(self, info) -> list[str]:
        return sorted(p.name for p in info.server_dir.iterdir() if p.name.endswith(".json"))

    def test_looking_up_modpack_versions(self):
        ModState(self.a.server_dir).record_modpack("PACK", "v1", title="Pack", mod_files=["x.jar"])
        self.patch(modrinth_client, "get_version", self.after_switch({"version_number": "1.0"}))
        self.view._ensure_modpack_version_numbers_async()

        self.switch()

        self.assertTrue(self.run_main_loop_until(lambda: not self.view._modpack_version_enrich_busy))
        self.assertEqual(ModState(self.b.server_dir).read_modpacks()["installed_projects"], {})
        pack = ModState(self.a.server_dir).read_modpacks()["installed_projects"]["PACK"]
        self.assertEqual(pack["version_number"], "1.0")

    def install(self, chosen, **kind) -> None:
        hit = SimpleNamespace(project_id=chosen.project_id, title=chosen.project_id, slug="")
        token = self.view._begin_mod_operation()
        flags = {"is_modpack": False, "is_datapack": False, **kind}
        self.view._perform_install(hit, chosen, "1.21.1", [], "Install", op_token=token, **flags)

    def test_installing_a_mod(self):
        self.patch(modrinth_client, "resolve_required_dependencies", self.after_switch([]))
        self.install(version("SODIUM", "sodium.jar"))

        self.switch()

        self.assertTrue(self.run_main_loop_until(self.no_operation_left))
        self.assertTrue((self.a.server_dir / "mods" / "sodium.jar").exists())
        self.assertIn("SODIUM", ModState(self.a.server_dir).read_mods()["mods"])
        self.assertFalse((self.b.server_dir / "mods" / "sodium.jar").exists())
        self.assertEqual(self.bookkeeping(self.b), [])

    def test_installing_a_datapack(self):
        self.patch(modrinth_client, "resolve_required_dependencies", self.after_switch([]))
        self.install(version("TERRA", "terra.zip"), is_datapack=True)

        self.switch()

        self.assertTrue(self.run_main_loop_until(self.no_operation_left))
        self.assertTrue((self.a.server_dir / "world" / "datapacks" / "terra.zip").exists())
        self.assertIn("TERRA", ModState(self.a.server_dir).read_datapacks()["datapacks"])
        self.assertFalse((self.b.server_dir / "world").exists())
        self.assertEqual(self.bookkeeping(self.b), [])

    def test_installing_a_modpack(self):
        result = SimpleNamespace(downloaded_files=1, extracted_override_files=0, managed_mod_files=["x.jar"])
        roots = []

        def install_modpack(_version_id, root, **_kw):
            roots.append(root)
            self.go.wait(5)
            return result

        self.patch(modrinth_client, "install_modpack", install_modpack)
        self.install(version("PACK", "pack.mrpack"), is_modpack=True)
        self.assertTrue(self.run_main_loop_until(lambda: roots))

        self.switch()

        self.assertTrue(self.run_main_loop_until(self.no_operation_left))
        self.assertEqual(roots, [self.a.server_dir])
        self.assertIn("PACK", ModState(self.a.server_dir).read_modpacks()["installed_projects"])
        self.assertEqual(self.bookkeeping(self.b), [])

    def test_updating_mods(self):
        from niksnaks_hosting.gtk_ui.views.files.mixins import mods_mixin

        for info in (self.a, self.b):
            (info.server_dir / "mods" / "old.jar").write_text("old")
            ModState(info.server_dir).record_mod("SODIUM", "Sodium", "v1", "old.jar", "1.0")
        self.answer_dialogs(mods_mixin, "update")
        self.patch(modrinth_client, "find_compatible_version", lambda *_a, **_k: version("SODIUM", "new.jar"))
        self.patch(modrinth_client, "resolve_required_dependencies", lambda *_a, **_k: [])
        downloading = threading.Event()

        def download_to(_url, dest, **_kw):
            downloading.set()
            self.go.wait(5)
            Path(dest).write_text("jar")

        self.patch(modrinth_client, "download_to", download_to)
        self.view._on_check_mod_updates()
        self.assertTrue(self.run_main_loop_until(downloading.is_set))

        self.switch()

        self.assertTrue(self.run_main_loop_until(lambda: not self.view._mods_update_busy))
        jars = {info.name: sorted(p.name for p in (info.server_dir / "mods").iterdir()) for info in (self.a, self.b)}
        self.assertEqual(jars, {"a": ["new.jar"], "b": ["old.jar"]})
        self.assertEqual(ModState(self.a.server_dir).read_mods()["mods"]["SODIUM"]["filename"], "new.jar")
        self.assertEqual(ModState(self.b.server_dir).read_mods()["mods"]["SODIUM"]["filename"], "old.jar")

    def test_updates_found_for_a_server_no_longer_shown_are_not_offered(self):
        from niksnaks_hosting.gtk_ui.views.files.mixins import mods_mixin

        ModState(self.a.server_dir).record_mod("SODIUM", "Sodium", "v1", "old.jar", "1.0")
        self.answer_dialogs(mods_mixin, "update")
        self.patch(modrinth_client, "find_compatible_version", self.after_switch(version("SODIUM", "new.jar")))
        self.patch(modrinth_client, "resolve_required_dependencies", lambda *_a, **_k: [])
        self.view._on_check_mod_updates()

        self.switch()

        self.assertTrue(self.run_main_loop_until(lambda: not self.view._mods_update_busy))
        for info in (self.a, self.b):
            self.assertFalse((info.server_dir / "mods" / "new.jar").exists())

    def test_installing_a_curseforge_pack(self):
        from niksnaks_hosting.gtk_ui.views.files.mixins import curseforge_mixin

        self.answer_dialogs(curseforge_mixin, "install")
        chosen = SimpleNamespace(
            file_id=7, display_name="Pack 2", file_name="pack.zip", file_length=0, server_pack_file_id=1
        )
        result = SimpleNamespace(
            pack_mc_version="1.21.1",
            pack_loader="fabric",
            pack_loader_version="",
            managed_mod_files=["x.jar"],
            manual_downloads=[],
        )
        roots = []
        self.patch(curseforge_client, "find_compatible_file", self.after_switch(chosen))
        self.patch(curseforge_client, "install_modpack", lambda _m, _f, root, **_kw: roots.append(root) or result)
        hit = SimpleNamespace(mod_id=5, name="Pack", website_url="")
        labels = []
        self.view._start_curseforge_install(hit, None, lambda label=None, _sensitive=None: labels.append(label))

        self.switch()

        self.assertTrue(self.run_main_loop_until(lambda: roots and self.no_operation_left()))
        self.assertEqual(roots, [self.a.server_dir])
        self.assertEqual(self.bookkeeping(self.a), [".niksnaks-hosting-curseforge.json"])
        self.assertEqual(self.bookkeeping(self.b), [])


class UndoTests(SwitchCase):
    def setUp(self):
        super().setUp()
        from niksnaks_hosting.gtk_ui.views.files import main_view

        self.view = main_view.FilesView()
        self.timers: list = []
        self.patch(main_view.GLib, "timeout_add_seconds", lambda _s, call: self.timers.append(call))
        disk = self.tmp / "disk"
        (disk / "srv" / "r" / "mods").mkdir(parents=True)
        self.remote = RemoteServerInfo(
            {"id": str(uuid.uuid4()), "name": "r", "path": "/srv/r", "host_id": "h", "mc_version": "1.21.1"}
        )
        self.remote.fake_host = FakeHost(disk)
        self.remote_folder = disk / "srv" / "r"
        self.removed_on_host: list[str] = []
        remove_tree = self.remote.fake_host.ops.remove_tree
        self.remote.fake_host.ops.remove_tree = lambda host, path: (
            self.removed_on_host.append(path),
            remove_tree(host, path),
        )

    def trash(self, folder: Path) -> list[Path]:
        return [p for p in folder.rglob("*.trash")]

    def test_a_file_on_a_host_is_erased_there(self):
        (self.remote_folder / "mods" / "x.jar").write_text("jar")
        self.view._server_manager = self.manager
        self.view._server_info = self.remote
        self.view._soft_delete_with_undo(self.remote.server_dir / "mods" / "x.jar", "x", lambda: None)
        self.assertEqual(len(self.trash(self.remote_folder)), 1)

        self.view._server_info = self.b
        self.timers[0]()

        self.assertTrue(self.run_main_loop_until(lambda: not self.trash(self.remote_folder)))

    def test_a_file_here_is_not_looked_for_on_a_host(self):
        jar = self.a.server_dir / "mods" / "x.jar"
        jar.write_text("jar")
        self.view._server_manager = self.manager
        self.view._server_info = self.a
        self.view._soft_delete_with_undo(jar, "x", lambda: None)

        self.view._server_info = self.remote
        self.timers[0]()

        self.assertTrue(self.run_main_loop_until(lambda: not self.trash(self.a.server_dir)))
        self.assertEqual(self.removed_on_host, [])

    def test_the_deleted_mod_is_forgotten_on_its_own_server(self):
        for info in (self.a, self.b):
            (info.server_dir / "mods" / "x.jar").write_text("jar")
            ModState(info.server_dir).record_mod("X", "X", "v1", "x.jar")
        self.view.set_server(self.a, self.manager)
        self.view._confirm_delete_mod(self.a.server_dir / "mods" / "x.jar", "x.jar")

        self.view.set_server(self.b, self.manager)
        self.timers[0]()

        self.assertEqual(ModState(self.a.server_dir).read_mods()["mods"], {})
        self.assertIn("X", ModState(self.b.server_dir).read_mods()["mods"])


class ConnectTabCase(SwitchCase):
    def setUp(self):
        super().setUp()
        from niksnaks_hosting.gtk_ui.views.connect import main_view

        self.view = main_view.ConnectView()
        self.view._alert = lambda title, body: self.fail(f"{title}: {body}")
        self.playit = self.manager.playit_manager
        self.patch(self.playit, "has_claimed_secret", lambda: True)
        self.patch(self.playit, "read_claimed_secret", lambda: "secret")
        for info, port in ((self.a, 25001), (self.b, 25002)):
            (info.server_dir / "server.properties").write_text(f"server-port={port}\n")
            save_playit_config(info.server_dir, {"secret": "secret", "enabled": True, "setup_complete": True})
        self.view.set_server(self.a, self.manager)

    def switch(self) -> None:
        self.view.set_server(self.b, self.manager)
        self.go.set()

    def endpoints(self, info) -> dict:
        config = load_playit_config(info.server_dir)
        return {k: v for k, v in config.items() if k.endswith("_endpoint") and v}


class ConnectTabTests(ConnectTabCase):
    def test_a_new_java_tunnel(self):
        self.patch(self.playit, "add_java_tunnel", self.after_switch((True, "ok", "a.playit.gg:1")))
        self.view._on_manage_java_tunnel()

        self.switch()

        self.assertTrue(self.run_main_loop_until(lambda: not self.view._java_tunnel_in_progress))
        self.assertEqual(self.endpoints(self.a), {"java_endpoint": "a.playit.gg:1"})
        self.assertEqual(self.endpoints(self.b), {})

    def test_a_new_voice_chat_tunnel_that_first_installs_its_mod(self):
        from niksnaks_hosting.gtk_ui.views.connect.mixins import playit_mixin

        self.answer_dialogs(playit_mixin, "install")
        chosen = version("simple-voice-chat", "voicechat.jar")
        self.patch(modrinth_client, "get_project_versions", self.after_switch([chosen]))
        self.patch(modrinth_client, "resolve_required_dependencies", lambda *_a, **_k: [])
        self.patch(modrinth_client, "download_to", lambda _url, dest, **_kw: Path(dest).write_text("jar"))
        made_for = []

        def add_tunnel(server_id, *_args, **_kwargs):
            made_for.append(server_id)
            return True, "ok", "v.playit.gg:2"

        self.patch(self.playit, "add_voicechat_tunnel", add_tunnel)
        self.view._on_manage_voicechat_tunnel()

        self.switch()

        self.assertTrue(self.run_main_loop_until(lambda: made_for and not self.view._voicechat_in_progress))
        self.assertEqual(made_for, [self.a.id])
        self.assertTrue((self.a.server_dir / "mods" / "voicechat.jar").exists())
        self.assertFalse((self.b.server_dir / "mods" / "voicechat.jar").exists())
        self.assertIn("simple-voice-chat", json.dumps(ModState(self.a.server_dir).read_mods()))
        self.assertEqual(self.endpoints(self.a), {"voicechat_endpoint": "v.playit.gg:2"})
        self.assertEqual(self.endpoints(self.b), {})

    def test_a_deleted_tunnel(self):
        from niksnaks_hosting.gtk_ui.views.connect.mixins import playit_mixin

        for info in (self.a, self.b):
            config = load_playit_config(info.server_dir)
            save_playit_config(info.server_dir, {**config, "java_endpoint": f"{info.name}.playit.gg:1"})
        self.view.set_server(self.a, self.manager)
        self.answer_dialogs(playit_mixin, "delete")
        self.patch(self.playit, "delete_java_tunnel", self.after_switch((TunnelDeletion.DELETED, "deleted")))
        self.view._on_delete_java_tunnel()

        self.switch()

        self.assertTrue(self.run_main_loop_until(lambda: not self.view._java_tunnel_in_progress))
        self.assertEqual(self.endpoints(self.a), {})
        self.assertEqual(self.endpoints(self.b), {"java_endpoint": "b.playit.gg:1"})

    def test_servers_on_the_same_port_share_the_new_address(self):
        other = self.local_server("c")
        for info, port in ((self.a, 25001), (self.b, 25002), (other, 25001)):
            (info.server_dir / "server.properties").write_text(f"server-port={port}\n")
            config = {"secret": "secret", "enabled": True, "setup_complete": True, "java_endpoint": "old.playit.gg:1"}
            save_playit_config(info.server_dir, config)
        self.playit._active_server_ids[other.id] = {"endpoint": "old.playit.gg:1", "tunnel_id": "t"}
        self.view.set_server(self.a, self.manager)

        self.view._propagate_tunnel_endpoint(self.a.id, "java_endpoint", 25001, "new.playit.gg:1")

        self.assertEqual(self.endpoints(other), {"java_endpoint": "new.playit.gg:1"})
        self.assertEqual(self.playit.get_endpoint_for(other.id), "new.playit.gg:1")
        self.assertEqual(self.endpoints(self.b), {"java_endpoint": "old.playit.gg:1"})
        self.assertTrue(self.view._has_other_server_with_tunnel_on_port(self.a.id, "java_endpoint", 25001))
        self.assertFalse(self.view._has_other_server_with_tunnel_on_port(self.b.id, "java_endpoint", 25002))


class RemotePollTests(SwitchCase):
    def test_the_poll_does_not_look_for_moved_aside_mods_on_a_host(self):
        from niksnaks_hosting.gtk_ui.views.files.main_view import FilesView

        view = FilesView()
        view._server_manager = self.manager
        view._server_info = RemoteServerInfo({"id": "r", "name": "r", "path": "/srv/r", "host_id": "h"})
        with mock.patch.object(ModState, "read_incompatible", side_effect=AssertionError("asked the host")) as read:
            self.assertEqual(view._build_disabled_snapshot(), ())
        read.assert_not_called()


class DeleteTunnelTests(ConnectTabCase):
    KINDS = {"java": "Java", "bedrock": "Bedrock", "voicechat": "Voice Chat"}
    POLISH = {"No {} tunnel found": "Nie znaleziono tunelu {}", "Voice Chat": "Czat głosowy"}

    def setUp(self):
        super().setUp()
        from niksnaks_hosting.gtk_ui.views.connect.mixins import playit_mixin

        self.answer_dialogs(playit_mixin, "delete")
        self.toasts: list[str] = []
        self.alerts: list[str] = []
        self.patch(self.view, "_toast", lambda text, **_kw: self.toasts.append(text))
        self.patch(self.view, "_alert", lambda title, _body: self.alerts.append(title))
        self.patch(self.playit, "_ensure_api_ready", lambda **_kw: (True, ""))

    def delete(self, kind: str) -> None:
        self.toasts.clear()
        self.alerts.clear()
        config = load_playit_config(self.a.server_dir)
        save_playit_config(self.a.server_dir, {**config, f"{kind}_endpoint": "a.playit.gg:1"})
        self.view.set_server(self.a, self.manager)
        getattr(self.view, f"_on_delete_{kind}_tunnel")()
        self.assertTrue(self.run_main_loop_until(lambda: self.toasts or self.alerts))

    def test_the_tunnel_on_the_port_of_the_server_is_the_one_deleted(self):
        config = load_playit_config(self.a.server_dir)
        save_playit_config(self.a.server_dir, {**config, "bedrock_port": 19140, "voicechat_port": 24460})
        looked_at = []
        self.patch(self.playit, "_list_tunnels_for_port", lambda *port: looked_at.append(port) or [])

        for kind in self.KINDS:
            self.delete(kind)

        self.assertEqual(looked_at, [(25001, "tcp"), (19140, "udp"), (24460, "udp")])

    def test_a_tunnel_playit_no_longer_has_is_cleared_in_every_language(self):
        self.patch(self.playit, "_list_tunnels_for_port", lambda *_a: [])
        for language, translations in (("English", {}), ("Polish", self.POLISH)):
            self.patch(builtins, "_", lambda text, known=translations: known.get(text, text))
            for kind, name in self.KINDS.items():
                with self.subTest(f"{name} in {language}"):
                    self.delete(kind)

                    self.assertEqual(self.alerts, [])
                    self.assertEqual(self.toasts, [f"{name} tunnel already missing"])
                    self.assertEqual(self.endpoints(self.a), {})

    def test_a_tunnel_playit_will_not_delete_keeps_its_address(self):
        self.patch(self.playit, "_list_tunnels_for_port", lambda *_a: [SimpleNamespace(id="t", hostname="h")])
        self.patch(self.playit, "_delete_tunnel", lambda _tunnel: False)
        for kind, name in self.KINDS.items():
            with self.subTest(name):
                self.delete(kind)

                self.assertEqual(self.alerts, [f"Could not delete {name} tunnel"])
                self.assertEqual(self.endpoints(self.a), {f"{kind}_endpoint": "a.playit.gg:1"})
                save_playit_config(self.a.server_dir, {**load_playit_config(self.a.server_dir), f"{kind}_endpoint": ""})
