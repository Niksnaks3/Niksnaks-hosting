"""What goes into a server's server.properties before the server gets to read it.

Run with:  python -m unittest
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

# Every module below reads DATA_DIR at import, so the folder has to be chosen first.
_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("NIKSNAKS_HOSTING_DATA_DIR", _TMP.name)

import niksnaks_hosting.i18n  # noqa: E402,F401  installs the _() builtin
from niksnaks_hosting.shared.backend.config_manager import ConfigManager  # noqa: E402
from niksnaks_hosting.shared.backend.server_process import ServerProcess  # noqa: E402
from niksnaks_hosting.shared.utils.constants import EDITION_BEDROCK, EDITION_JAVA  # noqa: E402


class ServerFolderCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.properties = self.root / "server.properties"

    def write(self, text: str) -> None:
        self.properties.write_text(text, encoding="utf-8")

    def read(self) -> str:
        return self.properties.read_text(encoding="utf-8")


class AddMissingTests(ServerFolderCase):
    def test_adds_only_the_keys_the_file_lacks(self):
        self.write("#Minecraft server properties\nmotd=hello\nwhite-list=true\n")
        added = ConfigManager(self.root).add_missing({"white-list": "false", "pvp": "true"})
        self.assertEqual(added, ["pvp=true"])
        self.assertEqual(self.read(), "#Minecraft server properties\nmotd=hello\nwhite-list=true\npvp=true\n")

    def test_a_file_with_every_key_is_left_alone(self):
        self.write("white-list=true\n")
        self.assertEqual(ConfigManager(self.root).add_missing({"white-list": "false"}), [])
        self.assertEqual(self.read(), "white-list=true\n")

    def test_no_file_yet_gets_one(self):
        self.assertEqual(ConfigManager(self.root).add_missing({"white-list": "false"}), ["white-list=false"])
        self.assertEqual(self.read(), "white-list=false\n")


class BeforeStartTests(ServerFolderCase):
    def prepare(self, edition: str) -> ServerProcess:
        process = ServerProcess(str(self.root), java_path="java", edition=edition)
        process._ensure_server_properties()
        return process

    def test_a_new_java_server_starts_with_the_whitelist_off(self):
        # What the create dialog leaves: no white-list= at all, which Minecraft 26.3 and
        # later fill in as true on the first start.
        self.write("motd=a Niksnaks-Hosting server\nserver-port=25565\n")
        process = self.prepare(EDITION_JAVA)
        self.assertEqual(ConfigManager(self.root).get("white-list"), "false")
        self.assertIn("[Niksnaks-Hosting] Set white-list=false in server.properties\n", process.log_history)

    def test_a_whitelist_someone_switched_on_stays_on(self):
        self.write("white-list=true\n")
        process = self.prepare(EDITION_JAVA)
        self.assertEqual(self.read(), "white-list=true\n")
        self.assertEqual(list(process.log_history), [])

    @unittest.skipUnless(importlib.util.find_spec("requests"), "bedrock_manager needs requests")
    def test_bedrock_still_gets_its_transport_and_no_java_keys(self):
        self.write("allow-list=false\ntransport=raknet\n")
        self.prepare(EDITION_BEDROCK)
        self.assertEqual(self.read(), "allow-list=false\ntransport=nethernet\n")


if __name__ == "__main__":
    unittest.main()
