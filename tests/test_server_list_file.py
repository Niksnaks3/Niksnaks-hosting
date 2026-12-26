"""servers.json while several threads save it at once.

Run with:  python -m unittest
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import uuid
from unittest import mock

# Every module below reads DATA_DIR at import, so the folder has to be chosen first.
_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("NIKSNAKS_HOSTING_DATA_DIR", _TMP.name)

import niksnaks_hosting.i18n  # noqa: E402,F401  installs the _() builtin
from niksnaks_hosting.shared.backend import server_manager  # noqa: E402
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager  # noqa: E402
from niksnaks_hosting.shared.utils.constants import CONFIG_FILE  # noqa: E402


class ConcurrentSaveTests(unittest.TestCase):
    def setUp(self):
        # servers.json is shared with the other tests, which expect their own servers in
        # it and nothing else. Put it back as it was.
        try:
            original = CONFIG_FILE.read_bytes()
        except FileNotFoundError:
            self.addCleanup(CONFIG_FILE.unlink, missing_ok=True)
        else:
            self.addCleanup(CONFIG_FILE.write_bytes, original)

    def test_saves_from_several_threads_keep_the_file_whole(self):
        manager = ServerManager()
        ids = set()
        for i in range(30):
            # Long names make each write take long enough for saves to overlap.
            info = ServerInfo({"id": str(uuid.uuid4()), "name": f"Server {i}" + " padding" * 200})
            manager._servers[info.id] = info
            ids.add(info.id)
        # Another test can have left a list of its own, which is not what is read here.
        manager._save()

        failed_saves: list[str] = []
        bad_reads: list[str] = []
        saving = threading.Event()

        def save_repeatedly() -> None:
            for _ in range(40):
                manager._save()

        def read_while_saving() -> None:
            while saving.is_set():
                try:
                    with open(CONFIG_FILE, encoding="utf-8") as f:
                        listed = {entry["id"] for entry in json.load(f)["servers"]}
                except FileNotFoundError:
                    continue
                except ValueError as e:
                    bad_reads.append(f"unreadable: {e}")
                    continue
                if not ids <= listed:
                    bad_reads.append(f"{len(ids - listed)} servers missing")

        savers = [threading.Thread(target=save_repeatedly) for _ in range(6)]
        reader = threading.Thread(target=read_while_saving)
        # _save reports a failed write with print() and carries on, so that is where to look.
        with mock.patch.object(server_manager, "print", create=True, side_effect=failed_saves.append):
            saving.set()
            reader.start()
            for thread in savers:
                thread.start()
            for thread in savers:
                thread.join()
            saving.clear()
            reader.join()

        self.assertEqual(failed_saves, [])
        self.assertEqual(bad_reads, [])
        with open(CONFIG_FILE, encoding="utf-8") as f:
            self.assertLessEqual(ids, {entry["id"] for entry in json.load(f)["servers"]})
        leftovers = [p.name for p in CONFIG_FILE.parent.iterdir() if p.name.startswith(CONFIG_FILE.name + ".")]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
