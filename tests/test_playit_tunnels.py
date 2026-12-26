"""Deleting playit tunnels, against a stand-in for playit's API.

Run with:  python -m unittest
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace
from unittest import mock

from niksnaks_hosting.shared.backend.playit_manager import PlayitManager


class DeleteTunnelTests(unittest.TestCase):
    def setUp(self):
        self.playit = PlayitManager()
        self.server_dir = mkdtemp()
        (Path(self.server_dir) / "server.properties").write_text("server-port=25001\n")
        self.tunnels = [
            SimpleNamespace(id="t1", hostname="one.playit.gg"),
            SimpleNamespace(id="t2", hostname="two.playit.gg"),
        ]
        self.undeletable: set[str] = set()

        def tunnels_for_port(port, protocol):
            return self.tunnels if (port, protocol) == (25001, "tcp") else []

        for name, stand_in in (
            ("_ensure_api_ready", lambda **_kw: (True, "")),
            ("_list_tunnels_for_port", tunnels_for_port),
            ("_delete_tunnel", lambda tunnel: tunnel.id not in self.undeletable),
        ):
            patcher = mock.patch.object(self.playit, name, stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.playit._active_server_ids = {
            "by-id": {"tunnel_id": "t1", "endpoint": "one.playit.gg:9"},
            "by-name": {"tunnel_id": "gone", "endpoint": "two.playit.gg"},
            "other": {"tunnel_id": "t9", "endpoint": "nine.playit.gg"},
        }
        self.announced: list[str] = []
        patcher = mock.patch.object(self.playit, "_emit_endpoint_changed", self.announced.append)
        patcher.start()
        self.addCleanup(patcher.stop)

    def active(self) -> dict:
        return {sid: (info["tunnel_id"], info["endpoint"]) for sid, info in self.playit._active_server_ids.items()}

    def assert_both_forgotten(self) -> None:
        self.assertEqual(
            self.active(), {"by-id": (None, ""), "by-name": ("gone", ""), "other": ("t9", "nine.playit.gg")}
        )
        self.assertEqual(self.announced, ["by-id", "by-name"])

    def test_deleting_a_servers_tunnel(self):
        ok, message = self.playit.delete_java_tunnel(self.server_dir)

        self.assertEqual((ok, message), (True, "Java tunnel deleted"))
        self.assert_both_forgotten()

    def test_deleting_by_port(self):
        delete = self.playit.delete_tunnels_by_port

        self.assertEqual(delete(25001, "tcp"), (True, "deleted 2 tunnel(s) for port 25001"))
        self.assert_both_forgotten()
        self.assertEqual(delete(1, "tcp"), (True, "no tunnels to delete"))

    def test_regenerating_deletes_the_old_one_first(self):
        added = (True, "ready", "new.gg:1")
        with mock.patch.object(self.playit, "_add_tunnel_for_protocol", return_value=added) as add:
            result = self.playit.regenerate_java_tunnel("by-id", self.server_dir)

        self.assertEqual(result, (True, "Java tunnel domain regenerated: new.gg:1", "new.gg:1"))
        add.assert_called_once()
        self.assert_both_forgotten()

    def test_nothing_is_forgotten_when_playit_refuses(self):
        self.undeletable = {"t1", "t2"}
        before = self.active()

        self.assertEqual(self.playit.delete_java_tunnel(self.server_dir), (False, "Failed to delete java tunnel"))
        self.assertEqual(self.active(), before)
        self.assertEqual(self.announced, [])

    def test_a_missing_tunnel_is_reported(self):
        self.tunnels = []
        # The Connect tab looks for this text to tell "missing" from "failed".
        self.assertEqual(self.playit.delete_java_tunnel(self.server_dir), (False, "No java tunnel found"))
