"""Restarting a server that runs on another computer.

Run with:  python -m unittest
"""

from __future__ import annotations

import threading
import time
import unittest
import uuid
from pathlib import Path
from tempfile import mkdtemp
from unittest import mock

import niksnaks_hosting.i18n  # noqa: F401  installs the _() builtin
from niksnaks_hosting.shared.backend.server_manager import ServerManager
from niksnaks_hosting.shared.remote import remote_process
from niksnaks_hosting.shared.remote.remote_process import RemoteServerProcess
from niksnaks_hosting.shared.remote.remote_service import UnitState
from niksnaks_hosting.shared.remote.ssh_client import SshError
from niksnaks_hosting.shared.utils.constants import ServerStatus
from tests.fake_host import FakeHost
from tests.test_remote_worlds import RemoteServerInfo
from tests.test_server_stop import wait_until


class ClosedChannel:
    """A console stream with nothing in it."""

    def recv_ready(self):
        return False

    def exit_status_ready(self):
        return True

    def close(self):
        pass


class FakeService:
    """The host's service manager: remembers what it was asked and whether the server is up."""

    def __init__(self) -> None:
        self.active = True
        self.reachable = True
        self.calls: list[str] = []

    def _reach(self) -> None:
        if not self.reachable:
            raise SshError("connection lost")

    def state(self) -> UnitState:
        self._reach()
        return UnitState(active=self.active, status="running" if self.active else "dead", pid=7 if self.active else 0)

    def stop(self) -> None:
        self._reach()
        self.calls.append("stop")
        self.active = False

    def start(self) -> None:
        self._reach()
        self.calls.append("start")
        self.active = True

    def write_unit(self, description, exec_args, ram_mb) -> None:
        pass

    def take_warnings(self) -> list[str]:
        return []

    def foreign_process_pid(self) -> int:
        return 0

    def follow_console(self, tail_lines=0):
        return ClosedChannel()


class RemoteRestartTests(unittest.TestCase):
    def setUp(self):
        poll = mock.patch.object(remote_process, "STATE_POLL_SECONDS", 0.3)
        poll.start()
        self.addCleanup(poll.stop)

        self.manager = ServerManager()
        disk = Path(mkdtemp())
        (disk / "srv" / "rock").mkdir(parents=True)
        self.host = FakeHost(disk)
        self.info = RemoteServerInfo(
            {"id": str(uuid.uuid4()), "name": "rock", "edition": "bedrock", "path": "/srv/rock", "host_id": "h"}
        )
        self.info.fake_host = self.host
        self.info.daily_restart = True
        self.service = FakeService()
        self.host.ops.service = lambda host, server_id, server_dir: self.service
        self.host.ops.bedrock_binary = "bedrock_server"
        self.host.ops.bedrock_command = lambda server_dir, binary: [binary]

        self.process = RemoteServerProcess(self.host, self.info.id, "/srv/rock", "", edition="bedrock")
        self.manager._servers[self.info.id] = self.info
        self.manager._processes[self.info.id] = self.process
        self.addCleanup(self.process.detach)
        self.process.adopt_running_state()
        self.assertEqual(self.process.status, ServerStatus.RUNNING)

    def watchers(self) -> int:
        return sum(t.name == f"watch-{self.info.id}" for t in threading.enumerate())

    def test_restart_stops_and_starts_the_server_on_its_host(self):
        self.manager.restart_server(self.info.id)

        self.assertTrue(wait_until(lambda: self.service.calls == ["stop", "start"]), self.service.calls)
        self.assertTrue(wait_until(lambda: self.process.is_running))

    def test_the_daily_restart_really_restarts(self):
        ok, message = self.manager.run_daily_task(self.info.id)

        self.assertTrue(ok, message)
        self.assertTrue(wait_until(lambda: self.service.calls == ["stop", "start"]), self.service.calls)

    def test_the_daily_restart_says_so_when_the_host_cannot_be_reached(self):
        self.service.reachable = False

        ok, message = self.manager.run_daily_task(self.info.id)

        self.assertFalse(ok)
        self.assertIn("not restarted", message)
        self.assertEqual(self.service.calls, [])

    def test_a_restart_leaves_one_watcher_behind(self):
        self.manager.restart_server(self.info.id)
        self.assertTrue(wait_until(lambda: self.service.calls == ["stop", "start"]))
        time.sleep(1.0)

        self.assertEqual(self.watchers(), 1)

    def test_quitting_still_leaves_the_server_running(self):
        self.manager.shutdown_all_gracefully()
        self.manager.stop_all()

        self.assertEqual(self.service.calls, [])
        self.assertTrue(self.process.is_running)
