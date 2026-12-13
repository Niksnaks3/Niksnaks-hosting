"""Stopping a server, and reading what it prints, without losing its world.

Run with:  python -m unittest
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest import mock

# Every module below reads DATA_DIR at import, so the folder has to be chosen first.
_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("NIKSNAKS_HOSTING_DATA_DIR", _TMP.name)

import niksnaks_hosting.i18n  # noqa: E402,F401  installs the _() builtin
from niksnaks_hosting.shared.backend import server_process  # noqa: E402
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager  # noqa: E402
from niksnaks_hosting.shared.backend.server_process import (  # noqa: E402
    STOP_GRACE_SECONDS,
    ServerProcess,
    console_text,
)
from niksnaks_hosting.shared.utils.constants import ServerStatus  # noqa: E402
from niksnaks_hosting.shared.utils.migration import BACKUPS_DIR  # noqa: E402


class FakeServer:
    """The parts of subprocess.Popen a stop uses: a server that exits when it is told to."""

    def __init__(self) -> None:
        self.pid = 4242
        self.stdin = io.StringIO()
        self.exited = threading.Event()
        self.killed = False
        self.wait_timeouts: list[float | None] = []

    def poll(self):
        return 0 if self.exited.is_set() else None

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if not self.exited.wait(timeout):
            raise subprocess.TimeoutExpired("server", timeout)
        return 0

    def kill(self) -> None:
        self.killed = True
        self.exited.set()


def fake_running_server(status: str = ServerStatus.RUNNING) -> tuple[ServerProcess, FakeServer]:
    process = ServerProcess(tempfile.mkdtemp(dir=_TMP.name), java_path="java")
    fake = FakeServer()
    process._process = fake
    process._pid = fake.pid
    process._status = status
    return process, fake


def wait_until(condition, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class StopTests(unittest.TestCase):
    def test_a_stopping_server_is_still_active(self):
        process = ServerProcess(tempfile.mkdtemp(dir=_TMP.name), java_path="java")
        for status, active in (
            (ServerStatus.STOPPED, False),
            (ServerStatus.STARTING, True),
            (ServerStatus.RUNNING, True),
            (ServerStatus.STOPPING, True),
        ):
            with self.subTest(status=status):
                process._status = status
                self.assertEqual(process.is_active, active)

    def test_the_stop_button_gives_the_server_the_full_grace_period(self):
        process, fake = fake_running_server()

        process.stop()

        self.assertTrue(wait_until(lambda: fake.wait_timeouts), "stop() never waited for the server")
        self.assertEqual(fake.wait_timeouts[0], STOP_GRACE_SECONDS)
        self.assertEqual(process.status, ServerStatus.STOPPING)
        self.assertIn("stop\n", fake.stdin.getvalue())

        fake.exited.set()
        self.assertTrue(wait_until(lambda: process.status == ServerStatus.STOPPED))
        self.assertFalse(fake.killed)

    def test_stop_and_wait_waits_out_a_stop_already_under_way(self):
        # The Stop button was pressed a moment ago; now the app is closing.
        process, fake = fake_running_server(ServerStatus.STOPPING)
        threading.Timer(1.0, fake.exited.set).start()

        started = time.monotonic()
        stopped_on_its_own = process.stop_and_wait(timeout=30)

        self.assertTrue(stopped_on_its_own)
        self.assertGreaterEqual(time.monotonic() - started, 0.9)
        self.assertTrue(fake.exited.is_set())
        self.assertFalse(fake.killed)
        self.assertEqual(process.status, ServerStatus.STOPPED)
        # The stop the button sent is not sent a second time.
        self.assertEqual(fake.stdin.getvalue(), "")


class StoppingServerTests(unittest.TestCase):
    """A server that is still saving, as the rest of the app sees it."""

    def setUp(self):
        self.manager = ServerManager()
        # Known to this manager only: servers.json is shared with the other tests.
        self.root = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.info = ServerInfo({"id": str(uuid.uuid4()), "name": "Big pack", "path": str(self.root)})
        self.manager._servers[self.info.id] = self.info
        (self.root / "world" / "region").mkdir(parents=True)
        (self.root / "world" / "level.dat").write_text("being saved")
        self.process, self.fake = fake_running_server(ServerStatus.STOPPING)
        self.manager._processes[self.info.id] = self.process

    def tearDown(self):
        self.fake.exited.set()

    def test_nothing_touches_the_world_while_it_is_being_saved(self):
        archive = self.root / BACKUPS_DIR / "niksnaks-hosting-backup-20250101-000000.zip"
        archive.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("world/level.dat", "from the backup")
        elsewhere = Path(tempfile.mkdtemp(dir=_TMP.name)) / "downloaded"
        (elsewhere / "region").mkdir(parents=True)
        (elsewhere / "level.dat").write_text("imported")

        attempts = {
            "world backup": lambda: self.manager.create_world_backup(self.info.id),
            "full backup": lambda: self.manager.create_full_backup(self.info.id),
            "reset": lambda: self.manager.create_world_folder(self.info.id, "world"),
            "import": lambda: self.manager.import_world_folder(self.info.id, elsewhere),
            "restore": lambda: self.manager.restore_world_backup(self.info.id, archive),
        }
        for name, attempt in attempts.items():
            with self.subTest(name):
                ok, _msg = attempt()
                self.assertFalse(ok)
        self.assertEqual((self.root / "world" / "level.dat").read_text(), "being saved")
        self.assertEqual(sorted(p.name for p in (self.root / BACKUPS_DIR).iterdir()), [archive.name])

    def test_it_still_counts_as_running(self):
        # The window backs a server up when it leaves this list, and quitting closes on
        # one that is not in it.
        self.assertIn(self.info.id, self.manager.get_running_server_ids())
        self.assertIn(self.info.id, self.manager.get_running_local_server_ids())
        self.assertTrue(self.manager.is_any_local_server_running())

    def test_quitting_waits_for_the_save_before_the_backup(self):
        exited_when_backed_up: list[bool] = []
        threading.Timer(1.0, self.fake.exited.set).start()

        def backup(server_id, auto=False, progress_callback=None):
            exited_when_backed_up.append(self.fake.exited.is_set())
            return True, "backup.zip"

        with mock.patch.object(self.manager, "create_world_backup", side_effect=backup):
            self.manager.preferences._settings["auto_backup_on_stop"] = True
            self.manager.shutdown_all_gracefully()

        self.assertEqual(exited_when_backed_up, [True])
        self.assertFalse(self.fake.killed)


class ConsoleOutputTests(unittest.TestCase):
    def test_a_line_that_is_not_utf8_is_read_in_the_system_code_page(self):
        with mock.patch.object(server_process, "_LEGACY_CONSOLE_ENCODING", "cp1252"):
            read = "Café".encode("cp1252").decode("utf-8", "surrogateescape")
            self.assertEqual(console_text(read), "Café")
            self.assertEqual(console_text("Ádám"), "Ádám")
            self.assertEqual(console_text("plain"), "plain")

    def test_output_that_is_not_utf8_does_not_stop_the_console(self):
        # A stand-in server: what Bedrock or Java 18+ prints (UTF-8), what an older Java
        # server on Windows prints (the ANSI code page), bytes that are neither, and then
        # the line that says it is up.
        child = (
            "import sys\n"
            "out = sys.stdout.buffer\n"
            "out.write('\\u00c1d\\u00e1m joined the game\\n'.encode('utf-8'))\n"
            "out.write('Caf\\u00e9 is open\\n'.encode('cp1252'))\n"
            "out.write(b'\\x81\\x8d stray bytes\\n')\n"
            "out.write(b'Done (1.0s)! For help, type \"help\"\\n')\n"
            "out.flush()\n"
        )
        real_popen = subprocess.Popen

        def start_stand_in(_cmd, **kwargs):
            return real_popen([sys.executable, "-c", child], **kwargs)

        process = ServerProcess(tempfile.mkdtemp(dir=_TMP.name), java_path=sys.executable)
        with (
            mock.patch.object(server_process, "resolve_launch_args", return_value=([], "")),
            mock.patch.object(server_process.subprocess, "Popen", side_effect=start_stand_in),
            mock.patch.object(server_process, "_LEGACY_CONSOLE_ENCODING", "cp1252"),
        ):
            self.assertTrue(process.start())
            process._stdout_thread.join(timeout=15)
        process.process.stdin.close()
        process.process.stdout.close()

        console = "".join(process.log_history)
        self.assertIn("Ádám joined the game", console)
        self.assertIn("Café is open", console)
        self.assertIn("stray bytes", console)
        self.assertIn("Done (1.0s)! For help", console)
        self.assertIn("Server process ended", console)
        self.assertEqual(process.status, ServerStatus.STOPPED)


if __name__ == "__main__":
    unittest.main()
