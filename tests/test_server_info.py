"""A server's record: what is written to servers.json, and what is taken over from it.

Run with:  python -m unittest
"""

from __future__ import annotations

import json
import unittest
import uuid

from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from niksnaks_hosting.shared.utils.constants import CONFIG_FILE

# Every field, with a value that is not its default.
CHANGED = {
    "name": "Changed",
    "mc_version": "1.20.4",
    "edition": "bedrock",
    "loader_type": "neoforge",
    "loader_version": "20.4.1",
    "ram_mb": 7168,
    "java_version": 17,
    "jvm_args": "-Dx=1",
    "icon_path": "/pictures/icon.png",
    "created_at": "2025-01-01T00:00:00",
    "path": "/somewhere/else",
    "autostart": True,
    "remote_id": "over-there",
    "mirrored": True,
    "daily_restart": True,
    "daily_backup": "full",
    "daily_time": "05:30",
}


class ServerRecordTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(CONFIG_FILE.unlink, missing_ok=True)

    def test_every_field_survives_saving_and_loading(self):
        info = ServerInfo({"id": "x", **CHANGED})

        self.assertEqual(vars(ServerInfo(info.to_dict())), vars(info))
        self.assertEqual(set(info.to_dict()), set(vars(info)))

    def test_the_example_covers_every_field(self):
        defaults = ServerInfo({"id": "x"}).to_dict()

        # A host id would need that host to exist, so the server stays on this computer.
        self.assertEqual(set(CHANGED), set(defaults) - {"id", "host_id"})
        for field, value in CHANGED.items():
            self.assertNotEqual(defaults[field], value, field)

    def test_every_change_made_by_another_copy_of_the_app_is_taken_over(self):
        manager = ServerManager()
        info = ServerInfo({"id": str(uuid.uuid4()), "name": "Before"})
        manager.attach_server(info)

        CONFIG_FILE.write_text(json.dumps({"servers": [{"id": info.id, **CHANGED}]}))

        self.assertTrue(manager.absorb_external_changes())
        # The same object: processes and rows on screen hold on to it.
        self.assertIs(manager.get_server(info.id), info)
        self.assertEqual({field: getattr(info, field) for field in CHANGED}, CHANGED)
