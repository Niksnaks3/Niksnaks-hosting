"""What the tests of gtk_ui/ share.

They are skipped where GTK or a display is missing, except when REQUIRE_GTK is set: CI
sets it, so that a broken install there fails instead of testing nothing.
"""

from __future__ import annotations

import os
import time
import unittest

import niksnaks_hosting.i18n  # noqa: F401  installs the _() builtin

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk

    HAVE_GTK = Gtk.init_check()
    if HAVE_GTK:
        Adw.init()
except (ImportError, ValueError):
    HAVE_GTK = False

if os.environ.get("REQUIRE_GTK") and not HAVE_GTK:
    raise RuntimeError("REQUIRE_GTK is set, but GTK 4, libadwaita or a display is missing")


@unittest.skipUnless(HAVE_GTK, "needs GTK 4, libadwaita and a display")
class GtkCase(unittest.TestCase):
    """Real widgets, never shown on screen."""

    def run_main_loop_until(self, condition, seconds: float = 5.0) -> bool:
        """Let GLib.idle_add callbacks and timers run until *condition* holds."""
        context = GLib.MainContext.default()
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() > deadline:
                return False
            while context.iteration(False):
                pass
            time.sleep(0.01)
        return True


class YesDialog:
    """Stands in for Adw.AlertDialog: whoever opens it gets the answer *response* at once."""

    response = ""

    def connect(self, _signal, callback) -> None:
        self._callback = callback

    def present(self, _parent) -> None:
        self._callback(self, self.response)

    def __getattr__(self, name):
        return lambda *_args: None
