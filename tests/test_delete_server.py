"""Deleting a server that lives on another computer.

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
from niksnaks_hosting.shared.backend.server_manager import ServerManager
from niksnaks_hosting.shared.remote.ssh_client import SshError
from niksnaks_hosting.shared.utils.deletion import pending_deletions, register_pending_deletion
from tests.fake_host import FakeHost
from tests.gtk_case import GtkCase, YesDialog
from tests.test_remote_worlds import RemoteServerInfo


def remote_server(manager: ServerManager) -> tuple[RemoteServerInfo, Path]:
    """A server on a fake host, and the folder that stands for it on the host's disk."""
    disk = Path(mkdtemp())
    folder = disk / "srv" / "pack"
    (folder / "world").mkdir(parents=True)
    (folder / "world" / "level.dat").write_text("w")
    info = RemoteServerInfo({"id": str(uuid.uuid4()), "name": "pack", "path": "/srv/pack", "host_id": "h"})
    info.fake_host = FakeHost(disk)
    info.fake_host.ops.service = lambda *_args: SimpleNamespace(remove_unit=lambda: None)
    manager._servers[info.id] = info
    return info, folder


class DeleteFilesTests(unittest.TestCase):
    def setUp(self):
        self.manager = ServerManager()
        self.info, self.folder = remote_server(self.manager)

    def test_the_folder_on_the_host_is_deleted(self):
        self.manager.delete_server(self.info.id, delete_files=False)
        self.assertTrue(self.folder.exists())

        self.assertTrue(self.manager.delete_server_files(self.info))
        self.assertFalse(self.folder.exists())

    def test_a_host_that_cannot_be_reached_is_reported(self):
        with mock.patch.object(self.info.fake_host.ops, "remove_tree", side_effect=SshError("gone")):
            self.assertFalse(self.manager.delete_server_files(self.info))
        self.assertTrue(self.folder.exists())

    def test_a_folder_on_a_host_is_never_journaled_as_a_local_one(self):
        # The journal is replayed against this computer's disk at the next launch.
        with self.assertRaises(TypeError):
            register_pending_deletion(self.info.server_dir)
        self.assertEqual(pending_deletions(), [])


class DeleteDialogTests(GtkCase):
    def setUp(self):
        from niksnaks_hosting.gtk_ui import application

        self.application = application
        self.manager = ServerManager()
        self.info, self.folder = remote_server(self.manager)
        self.toasts: list[tuple[str, object]] = []
        self.timers: list = []
        window = SimpleNamespace(
            show_toast=lambda text, on_button=None, **_kw: self.toasts.append((text, on_button)),
            sidebar=SimpleNamespace(select_server=lambda _id: None),
            detail_view=SimpleNamespace(load_server=lambda _info: None),
        )
        self.app = SimpleNamespace(_server_manager=self.manager, _window=window)

    def delete(self) -> None:
        from gi.repository import GLib

        with (
            mock.patch.object(self.application.Adw, "AlertDialog", type("Yes", (YesDialog,), {"response": "delete"})),
            mock.patch.object(self.application.GLib, "timeout_add_seconds", lambda _s, call: self.timers.append(call)),
        ):
            self.application.NiksnaksHostingApplication._on_delete_server(
                self.app, None, GLib.Variant("s", self.info.id)
            )

    def test_the_files_go_once_undo_has_run_out(self):
        self.delete()
        self.assertTrue(self.folder.exists(), "deleted while undo was still on offer")
        self.assertEqual(pending_deletions(), [])

        self.timers[0]()

        self.assertTrue(self.run_main_loop_until(lambda: not self.folder.exists()))

    def test_undo_keeps_the_files(self):
        self.delete()
        undo = self.toasts[0][1]
        with mock.patch.object(self.manager, "restore_server", return_value=True):
            undo()

        self.timers[0]()

        self.assertFalse(self.run_main_loop_until(lambda: not self.folder.exists(), seconds=0.5))

    def test_files_that_could_not_be_deleted_are_mentioned(self):
        self.delete()
        with mock.patch.object(self.info.fake_host.ops, "remove_tree", side_effect=SshError("gone")):
            self.timers[0]()
            self.assertTrue(self.run_main_loop_until(lambda: len(self.toasts) == 2))
        self.assertIn("testhost", self.toasts[1][0])
