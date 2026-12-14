"""The host's servers.json is never overwritten with a list that could not be read.

Run with:  python -m unittest
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("NIKSNAKS_HOSTING_DATA_DIR", _TMP.name)

import niksnaks_hosting.i18n  # noqa: E402,F401  installs the _() builtin
from niksnaks_hosting.shared.remote import remote_registry  # noqa: E402
from niksnaks_hosting.shared.remote.ssh_client import SshError  # noqa: E402
from tests.fake_host import FakeHost  # noqa: E402

OTHERS = {"servers": [{"id": "a", "name": "Survival"}, {"id": "b", "name": "Creative"}]}


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.disk = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.host = FakeHost(self.disk)
        self.folder = self.disk / "data"
        self.folder.mkdir()
        self.file = self.folder / "servers.json"
        patcher = mock.patch.object(remote_registry, "host_data_dir", return_value="/data")
        patcher.start()
        self.addCleanup(patcher.stop)

    def ids(self) -> list[str]:
        return [entry["id"] for entry in json.loads(self.file.read_text())["servers"]]

    def test_publish_keeps_the_other_servers(self):
        self.file.write_text(json.dumps(OTHERS))
        self.assertTrue(remote_registry.publish_server(self.host, {"id": "c"}))
        self.assertEqual(self.ids(), ["a", "b", "c"])

    def test_publish_creates_a_missing_list(self):
        self.assertTrue(remote_registry.publish_server(self.host, {"id": "c"}))
        self.assertEqual(self.ids(), ["c"])

    def test_a_read_error_writes_nothing(self):
        self.file.write_text(json.dumps(OTHERS))
        with mock.patch.object(self.host.fs, "read_bytes", side_effect=SshError("connection reset")):
            with self.assertRaises(SshError):
                remote_registry.publish_server(self.host, {"id": "c"})
            with self.assertRaises(SshError):
                remote_registry.withdraw_server(self.host, "a")
        self.assertEqual(json.loads(self.file.read_text()), OTHERS)

    def test_a_list_that_is_not_a_list_is_left_alone(self):
        for text in ('{"servers": [', "[]", '{"other": 1}', b"\xff\xfe{}"):
            raw = text if isinstance(text, bytes) else text.encode()
            self.file.write_bytes(raw)
            with self.assertRaises(ValueError):
                remote_registry.publish_server(self.host, {"id": "c"})
            self.assertEqual(self.file.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
