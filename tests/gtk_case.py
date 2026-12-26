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
    def run_main_loop_until(self, condition, seconds: float = 5.0) -> bool:
        context = GLib.MainContext.default()
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() > deadline:
                return False
            while context.iteration(False):
                pass
            time.sleep(0.01)
        return True


class AnsweringDialog:
    response = ""

    def connect(self, _signal, callback) -> None:
        self._callback = callback

    def present(self, _parent) -> None:
        self._callback(self, self.response)

    def __getattr__(self, name):
        return lambda *_args: None
