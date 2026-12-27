"""Read something that may be on another computer without blocking the window.

A server on this computer is read directly. It is a disk read, and a thread would only make
the page flicker. A server on a host is read on a thread, because a computer that is switched
off only fails after the whole connect timeout, and the main loop has to keep running
meanwhile.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib


def read_then_show(
    remote: bool,
    read: Callable[[], Any],
    show: Callable[[Any], None],
    fallback: Any,
    still_wanted: Callable[[], bool] | None = None,
) -> None:
    """Run *read*, then pass its answer to *show* on the main thread.

    *show* always runs on the main thread, so it can build widgets. If the host cannot be
    reached, *show* gets *fallback*, so the rest of the tab keeps working.

    *still_wanted* drops an answer that arrives after the user moved on. Without it, a slow
    host could fill the page of a different server.
    """
    if not remote:
        try:
            show(read())
        except Exception:
            show(fallback)
        return

    def worker() -> None:
        try:
            answer = read()
        except Exception:
            answer = fallback

        def finish() -> bool:
            if still_wanted is None or still_wanted():
                show(answer)
            return False

        GLib.idle_add(finish)

    threading.Thread(target=worker, daemon=True).start()
