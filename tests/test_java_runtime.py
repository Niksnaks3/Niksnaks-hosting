"""Run with:  python -m unittest"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tarfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from tempfile import mkdtemp
from unittest import mock

import requests

from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from niksnaks_hosting.shared.utils.constants import CONFIG_FILE, JRES_DIR, ServerStatus

FAKE_JAVA = "#!/bin/sh\necho started by the downloaded java\n"


def jre_archive() -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        member = tarfile.TarInfo("jdk-jre/bin/java")
        member.size = len(FAKE_JAVA)
        member.mode = 0o755
        archive.addfile(member, io.BytesIO(FAKE_JAVA.encode()))
    return data.getvalue()


class Response:
    def __init__(self, body: bytes):
        self.body = body
        self.headers = {"content-length": str(len(body))}

    def raise_for_status(self) -> None:
        pass

    def iter_content(self, chunk_size: int):
        yield self.body


@unittest.skipIf(sys.platform == "win32", "the stand-in for Java is a shell script")
class NoJavaCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(CONFIG_FILE.unlink, missing_ok=True)
        self.addCleanup(shutil.rmtree, JRES_DIR, ignore_errors=True)
        shutil.rmtree(JRES_DIR, ignore_errors=True)
        JRES_DIR.mkdir(parents=True)
        path = mock.patch.dict(os.environ, {"PATH": mkdtemp()})
        path.start()
        self.addCleanup(path.stop)
        self.downloads: list[str] = []
        self.online = True
        get = mock.patch.object(requests, "get", self.get)
        get.start()
        self.addCleanup(get.stop)
        self.manager = ServerManager()

    def get(self, url: str, **_kwargs) -> Response:
        if not self.online:
            raise requests.ConnectionError("offline")
        self.downloads.append(url)
        return Response(jre_archive())

    def install_java(self, version: int) -> None:
        self.assertEqual(self.manager.java_manager.download_jre_sync(version)[0], True)

    def console_after_start(self, info: ServerInfo) -> str:
        self.assertIsNone(self.manager.start_server(info.id))
        return self.wait_for_console(info)

    def wait_for_console(self, info: ServerInfo) -> str:
        process = self.manager.get_process(info.id)
        deadline = time.monotonic() + 5
        while "started by" not in "".join(process.log_history) and time.monotonic() < deadline:
            time.sleep(0.01)
        return "".join(process.log_history)


class RestoreWithoutJavaTests(NoJavaCase):
    def backup(self, name: str = "niksnaks-hosting-full-backup-1.21.1-20260101-000000.zip", files=None) -> Path:
        archive = Path(mkdtemp()) / name
        with zipfile.ZipFile(archive, "w") as zf:
            for member, content in (files or {"fabric-server-launch.jar": b"x", "world/level.dat": b"x"}).items():
                zf.writestr(member, content)
        return archive

    def minecraft_jar(self, version: str) -> bytes:
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as zf:
            zf.writestr("version.json", json.dumps({"id": version}))
        return data.getvalue()

    def test_a_restored_server_starts_right_away(self):
        steps = []

        ok, message, info = self.manager.create_server_from_backup(
            "Copy", self.backup(), progress_callback=lambda fraction, _text: steps.append(fraction)
        )

        self.assertTrue(ok, message)
        self.assertEqual(steps, sorted(steps))
        self.assertIn("started by the downloaded java", self.console_after_start(info))

    def test_java_that_is_there_already_is_not_downloaded_again(self):
        self.install_java(21)
        self.downloads.clear()

        self.assertTrue(self.manager.create_server_from_backup("Copy", self.backup())[0])

        self.assertEqual(self.downloads, [])

    def test_a_bedrock_server_needs_no_java(self):
        archive = self.backup(files={"bedrock_server": b"x", "bedrock_server.exe": b"x"})

        self.assertTrue(self.manager.create_server_from_backup("Copy", archive)[0])

        self.assertEqual(self.downloads, [])

    def test_a_failed_download_keeps_the_restored_server(self):
        self.online = False

        ok, message, info = self.manager.create_server_from_backup("Copy", self.backup())

        self.assertTrue(ok, message)
        self.assertEqual(self.manager.servers, [info])
        self.assertTrue((info.server_dir / "world" / "level.dat").exists())
        self.online = True
        self.assertIn("started by the downloaded java", self.console_after_start(info))

    def test_a_renamed_backup_gets_the_java_its_minecraft_needs(self):
        jar = self.minecraft_jar("26.1")
        for loader, files in (
            ("fabric", {"fabric-server-launch.jar": b"x", "server.jar": jar}),
            ("neoforge", {"libraries/net/minecraft/server/26.1/server-26.1.jar": jar}),
        ):
            with self.subTest(loader):
                info = self.manager.create_server_from_backup("Copy", self.backup("my backup (1).zip", files))[2]

                self.assertEqual((info.mc_version, info.java_version), ("26.1", 25))
                self.assertTrue(self.manager.java_manager.is_java_available(25))


class StartWithoutJavaTests(NoJavaCase):
    def setUp(self):
        super().setUp()
        self.info = self.server("Survival")

    def server(self, name: str) -> ServerInfo:
        info = self.manager.add_server(name, "1.21.1")
        (info.server_dir / "fabric-server-launch.jar").write_text("x")
        (info.server_dir / "server.properties").write_text(f"server-port={25600 + len(self.manager.servers)}\n")
        return info

    def hold_the_download(self) -> threading.Event:
        self.asked, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def get(url: str, **kwargs) -> Response:
            self.asked.set()
            go.wait(5)
            return self.get(url, **kwargs)

        self.enterContext(mock.patch.object(requests, "get", get))
        return go

    def test_starting_downloads_the_missing_java(self):
        self.assertIn("started by the downloaded java", self.console_after_start(self.info))
        self.assertEqual(len(self.downloads), 1)

    def test_a_failed_download_is_reported_and_start_can_be_tried_again(self):
        self.online = False
        process = self.manager.get_process(self.info.id)
        failed = threading.Event()
        process.connect("java-download-failed", lambda _process: failed.set())

        self.assertIsNone(self.manager.start_server(self.info.id))

        self.assertTrue(failed.wait(5))
        self.assertEqual(process.status, ServerStatus.STOPPED)
        self.assertIn("offline", "".join(process.log_history))
        self.online = True
        self.assertIn("started by the downloaded java", self.console_after_start(self.info))

    def test_a_stop_during_the_download_keeps_the_server_off(self):
        for stop in ("stop", "stop_and_wait", "kill"):
            with self.subTest(stop):
                info = self.server(stop)
                go = self.hold_the_download()
                self.manager.start_server(info.id)
                process = self.manager.get_process(info.id)
                self.assertTrue(self.asked.wait(5))
                self.assertTrue(process.is_active)

                getattr(process, stop)()
                go.set()
                self.manager.java_manager.download_jre_sync(21)
                time.sleep(0.1)

                self.assertEqual(process.status, ServerStatus.STOPPED)
                self.assertNotIn("Command:", "".join(process.log_history))
                shutil.rmtree(JRES_DIR / "jre-21")

    def test_quitting_during_the_download_does_not_leave_a_server_behind(self):
        go = self.hold_the_download()
        self.manager.start_server(self.info.id)
        self.assertTrue(self.asked.wait(5))

        self.manager.shutdown_all_gracefully()
        go.set()
        self.manager.java_manager.download_jre_sync(21)
        time.sleep(0.1)

        self.assertNotIn("Command:", "".join(self.manager.get_process(self.info.id).log_history))

    def test_two_servers_share_one_download(self):
        other = self.server("Creative")
        go = self.hold_the_download()

        for info in (self.info, other):
            self.manager.start_server(info.id)
        self.assertTrue(self.manager.get_process(other.id).is_active)
        go.set()

        for info in (self.info, other):
            self.assertIn("started by the downloaded java", self.wait_for_console(info))
        self.assertEqual(len(self.downloads), 1)

    def test_an_unpacking_cut_short_does_not_pass_for_java(self):
        with mock.patch.object(tarfile.TarFile, "extractall", self.extract_and_break):
            ok, _message = self.manager.java_manager.download_jre_sync(21)

        self.assertFalse(ok)
        self.assertFalse(self.manager.java_manager.is_java_available(21))
        self.assertIn("started by the downloaded java", self.console_after_start(self.info))

    @staticmethod
    def extract_and_break(_archive, path: Path) -> None:
        (path / "jdk-jre" / "bin").mkdir(parents=True)
        (path / "jdk-jre" / "bin" / "java").write_text(FAKE_JAVA)
        raise OSError("disk full")

    def test_another_java_version_counts_from_the_next_start(self):
        self.install_java(21)
        self.manager.get_process(self.info.id)

        self.manager.set_java_version(self.info.id, 25)

        self.assertIn("jre-25", self.console_after_start(self.info))


if __name__ == "__main__":
    unittest.main()
