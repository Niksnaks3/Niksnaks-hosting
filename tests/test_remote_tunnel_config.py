"""Tunnel mods are configured for servers on this computer only.

Playit runs here and cannot reach a server on a host. Writing a mod's settings for one
used to create the host's folder on this computer.

Run with:  python -m unittest
"""

from __future__ import annotations

import unittest
import uuid
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace
from unittest import mock

import niksnaks_hosting.i18n  # noqa: F401  installs the _() builtin
from niksnaks_hosting.shared.backend import mod_installer
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from tests.fake_host import FakeHost
from tests.test_remote_worlds import RemoteServerInfo


class RemoteTunnelConfigTests(unittest.TestCase):
    def setUp(self):
        self.manager = ServerManager()
        self.tmp = Path(mkdtemp())
        # The same path means a folder on the host, and would mean this one if it were
        # taken for a local path.
        self.local_twin = self.tmp / "srv" / "pack"
        self.info = RemoteServerInfo(
            {"id": str(uuid.uuid4()), "name": "pack", "path": str(self.local_twin), "host_id": "h"}
        )
        (self.tmp / "disk").mkdir()
        self.info.fake_host = FakeHost(self.tmp / "disk")
        self.info.server_dir.mkdir(parents=True)
        self.manager._servers[self.info.id] = self.info

    def test_starting_a_remote_server_leaves_this_computer_alone(self):
        started = []
        process = SimpleNamespace(status="stopped", is_active=False, start=lambda: started.append(True))
        with mock.patch.object(self.manager, "get_process", return_value=process):
            refusal = self.manager.start_server(self.info.id)

        self.assertIsNone(refusal)
        self.assertEqual(started, [True])
        self.assertFalse(self.local_twin.exists())

    def test_installing_a_tunnel_mod_on_a_remote_server_leaves_this_computer_alone(self):
        for slug in ("geyser", "floodgate", "simple-voice-chat"):
            with self.subTest(slug):
                mod_installer.configure_known_mod(self.manager, self.info, slug=slug)
                self.assertFalse(self.local_twin.exists())

    def test_a_local_server_still_gets_its_voice_chat_settings(self):
        root = self.tmp / "local"
        info = ServerInfo({"id": str(uuid.uuid4()), "name": "local", "path": str(root)})
        root.mkdir()

        mod_installer.configure_known_mod(self.manager, info, slug="simple-voice-chat")

        settings = root / "config" / "voicechat" / "voicechat-server.properties"
        self.assertIn("port=24454", settings.read_text())
