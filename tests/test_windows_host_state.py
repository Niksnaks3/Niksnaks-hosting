"""Asking a Windows host whether a server runs, when the connection drops.

Run with:  python -m unittest
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import mkdtemp
from unittest import mock

import niksnaks_hosting.i18n  # noqa: F401  installs the _() builtin
from niksnaks_hosting.shared.remote import remote_process, windows_task_service
from niksnaks_hosting.shared.remote.remote_process import RemoteServerProcess
from niksnaks_hosting.shared.remote.ssh_client import CommandResult, SshError
from niksnaks_hosting.shared.remote.windows_task_service import WindowsTaskService
from niksnaks_hosting.shared.utils.constants import ServerStatus
from tests.fake_host import FakeHost
from tests.test_remote_restart import ClosedChannel
from tests.test_server_stop import wait_until

TASKLIST_ROW = '"java.exe","42","Services","0","1,024 K","Running","me","0:00:07","N/A"\n'


class WindowsStateTests(unittest.TestCase):
    def setUp(self):
        disk = Path(mkdtemp())
        self.folder = disk / "srv" / "pack"
        self.folder.mkdir(parents=True)
        self.host = FakeHost(disk)
        self.service = WindowsTaskService(self.host, "pack", "/srv/pack")
        self.pid_file = disk / self.service.pid_path.lstrip("/")
        self.pid_file.write_text("41 42 java.exe")
        self.tasks = TASKLIST_ROW
        self.host.connection = mock.Mock(run=lambda *_a, **_k: CommandResult(0, self.tasks, ""))
        self.host.run = lambda _args, **_k: CommandResult(0, "", "")

    def link_down(self):
        return mock.patch.object(self.host.fs, "read_bytes", side_effect=SshError("connection lost"))

    def test_running_and_stopped_are_told_apart(self):
        self.assertTrue(self.service.state().active)
        self.pid_file.unlink()
        self.assertFalse(self.service.state().active)

    def test_a_lost_connection_is_not_a_stopped_server(self):
        with self.link_down(), self.assertRaises(SshError):
            self.service.state()

    def test_the_console_says_the_host_is_gone_and_the_server_keeps_its_status(self):
        lines: list[str] = []
        process = RemoteServerProcess(self.host, "pack", "/srv/pack", "java")
        process._service = self.service
        process.connect("output-received", lambda _p, text: lines.append(text))
        self.addCleanup(process.detach)
        with (
            mock.patch.object(remote_process, "STATE_POLL_SECONDS", 0.05),
            mock.patch.object(self.service, "follow_console", return_value=ClosedChannel()),
        ):
            process.adopt_running_state()
            self.assertEqual(process.status, ServerStatus.RUNNING)
            with self.link_down():
                self.assertTrue(wait_until(lambda: any("Could not reach testhost" in line for line in lines)), lines)
                self.assertEqual(process.status, ServerStatus.RUNNING)
            self.assertTrue(wait_until(lambda: any("reachable again" in line for line in lines)), lines)
        self.assertFalse(any("stopped on its own" in line for line in lines), lines)

    def test_a_stop_waits_through_a_dropped_connection(self):
        answers = [SshError("connection lost"), mock.Mock(active=True), mock.Mock(active=False)]
        with (
            mock.patch.object(self.service, "state", side_effect=answers) as state,
            mock.patch.object(self.service, "send_console"),
            mock.patch.object(self.service, "kill") as kill,
            mock.patch.object(windows_task_service.time, "sleep"),
        ):
            self.service.stop()

        self.assertEqual(state.call_count, 3)
        kill.assert_not_called()
