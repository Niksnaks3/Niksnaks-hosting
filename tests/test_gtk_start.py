"""Run with:  python -m unittest"""

from __future__ import annotations

from unittest import mock

import requests

from niksnaks_hosting.shared.backend.server_manager import ServerManager
from niksnaks_hosting.shared.utils.constants import CONFIG_FILE
from tests.gtk_case import AnsweringDialog, GtkCase


class StartButtonTests(GtkCase):
    def test_a_java_download_that_fails_is_shown(self):
        from niksnaks_hosting.gtk_ui.views import server_detail

        self.addCleanup(CONFIG_FILE.unlink, missing_ok=True)
        manager = ServerManager()
        view = server_detail.ServerDetailView(manager)
        view.load_server(manager.add_server("Survival", "1.21.1"))
        shown = []

        class Dialog(AnsweringDialog):
            @classmethod
            def new(cls, *texts):
                shown.append(texts)
                return cls()

            def present(self, _parent):
                pass

        with (
            mock.patch.object(manager.java_manager, "get_java_path", return_value=None),
            mock.patch.object(requests, "get", side_effect=requests.ConnectionError("offline")),
            mock.patch.object(server_detail.Adw, "AlertDialog", Dialog),
        ):
            view._toggle_btn.emit("clicked")
            self.assertTrue(self.run_main_loop_until(lambda: shown))

        self.assertEqual(len(shown), 1)
        title, message = shown[0]
        self.assertEqual(title, "Cannot Start Server")
        self.assertIn("could not be downloaded", message)
        self.assertEqual(view._toggle_btn.get_label(), "Start")
