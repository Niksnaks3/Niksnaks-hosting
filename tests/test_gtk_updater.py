"""Run with:  python -m unittest"""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

from tests.gtk_case import GtkCase

OLD = "[Application]\nname=app\n\n[Instance]\napp-commit=aaa\n"
NEW = OLD.replace("aaa", "bbb")


class EmptyFlatpakUpdateTest(GtkCase):
    def finish_empty_update(self, installed: str) -> list[tuple[str, str | None]]:
        from niksnaks_hosting.gtk_ui.updater import PROGRESS_EMPTY, AppUpdater
        from niksnaks_hosting.shared.backend import update_manager

        shown = []

        def show_toast(message, button_label=None, on_button=None, timeout=0):
            shown.append((message, button_label))
            return mock.Mock()

        def run(command, **_kwargs):
            return SimpleNamespace(stdout=installed if "--latest-version" in command else OLD, returncode=0)

        updater = AppUpdater(mock.Mock(), lambda: SimpleNamespace(show_toast=show_toast))
        updater._monitor_path = "/monitor"
        updater._busy = True
        progress = mock.Mock()
        progress.unpack.return_value = ({"status": PROGRESS_EMPTY},)
        with (
            mock.patch.object(update_manager.subprocess, "run", run),
            mock.patch.object(update_manager.Path, "read_text", lambda *_a, **_k: OLD),
        ):
            updater._on_update_progress(None, None, "/monitor", None, None, progress)
            self.assertTrue(self.run_main_loop_until(lambda: shown))
        self.assertFalse(updater._busy)
        return shown

    def test_nothing_was_installed_so_no_restart_is_offered(self):
        [(message, button)] = self.finish_empty_update(installed=OLD)
        self.assertIn("Could not update", message)
        self.assertIsNone(button)

    def test_restart_is_offered_when_something_else_installed_the_update(self):
        self.assertEqual(self.finish_empty_update(installed=NEW), [("Update installed", "Restart")])


class FlatpakUpdateCheckStartTest(GtkCase):
    def started(self, update_check: str) -> bool:
        from niksnaks_hosting.gtk_ui import updater

        env = {"FLATPAK_ID": "app", "NIKSNAKS_HOSTING_UPDATE_CHECK": update_check}
        with (
            mock.patch.dict("os.environ", env),
            mock.patch.object(updater.AppUpdater, "_start_flatpak_monitor") as monitor,
            mock.patch.object(updater.GLib, "timeout_add_seconds") as timer,
        ):
            updater.AppUpdater(mock.Mock(), lambda: None).start()
        self.assertEqual(monitor.called, timer.called)
        return monitor.called

    def test_a_store_build_never_looks_for_updates(self):
        self.assertFalse(self.started("0"))

    def test_a_build_for_our_own_repo_does(self):
        self.assertTrue(self.started("1"))
