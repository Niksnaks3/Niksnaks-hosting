"""A marker file in a server folder that says which copy of this app manages the server.

After adoption, two installs can use the same server folder: the one on the host that made it,
and this one. That is safe as long as they do not both start it at the same moment. That would
put two JVMs on one world folder and corrupt it.

RemoteService.foreign_process_pid() finds a server that is already running. The marker shows
that another install is about to start one, or manages it. It is refreshed while the server
runs. A marker that nobody has refreshed for a few minutes is left from an app that was
closed, and is ignored.

The marker also says whether anyone reads the folder's inbox. A server started by another copy
of this app only takes commands through that inbox, and only while that copy watches it. The
inbox itself does not show that. With the marker, a stop can report that nothing is listening.
Without it, the stop would wait and then kill the server.

The marker is advisory and does not block a start. A real lock that stayed after a crash would
leave a server that cannot be started.
"""

from __future__ import annotations

import json
import os
import socket
import time
import uuid
from dataclasses import dataclass
from typing import Any

from niksnaks_hosting.shared.utils.constants import DATA_DIR

OWNER_FILE = "niksnaks-owner.json"

# Identifies this installation and not this run, so restarting the app does not look like a
# second app.
INSTALL_ID_FILE = DATA_DIR / "install-id"

# How often a running server's marker is refreshed, and how long it stays valid after that.
# The second is much longer, because a laptop that slept through a refresh still manages its
# servers.
HEARTBEAT_SECONDS = 30.0
STALE_AFTER_SECONDS = 300.0

_cached_id: str = ""


@dataclass
class Owner:
    """The contents of the marker in a server folder."""

    install_id: str
    label: str
    at: float
    # Whether this owner watches the folder's inbox and sends the lines to the server. Every
    # current release does. It is only false for a marker from a release without the inbox.
    console: bool = False
    pid: int = 0
    # The computer that install is on. Empty for a marker from a release that did not record
    # it.
    machine: str = ""

    @property
    def age(self) -> float:
        return max(0.0, time.time() - self.at)

    @property
    def fresh(self) -> bool:
        return self.age < STALE_AFTER_SECONDS

    @property
    def is_us(self) -> bool:
        return self.install_id == install_id()


def install_id() -> str:
    """A fixed id for this installation, made once and saved."""
    global _cached_id
    if _cached_id:
        return _cached_id
    try:
        if INSTALL_ID_FILE.is_file():
            text = INSTALL_ID_FILE.read_text(encoding="ascii").strip()
            if text:
                _cached_id = text
                return _cached_id
    except Exception:
        pass

    _cached_id = uuid.uuid4().hex
    try:
        INSTALL_ID_FILE.parent.mkdir(parents=True, exist_ok=True)
        INSTALL_ID_FILE.write_text(_cached_id, encoding="ascii")
    except Exception:
        # An id that cannot be saved still works for this run. The next run then looks like a
        # different app, which gives an extra warning but no damage.
        pass
    return _cached_id


def this_machine() -> str:
    """The name of the computer this app runs on."""
    try:
        return socket.gethostname() or ""
    except Exception:
        return ""


def install_label() -> str:
    """The other machine's name, for the warning the user sees."""
    machine = this_machine()
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if machine and user:
        return f"{user} on {machine}"
    return machine or user or _("another computer")


def read_owner(server_dir: Any) -> Owner | None:
    """The marker's contents, or None if there is none that can be read.

    *server_dir* is the folder object, a Path for a server on this machine and a RemotePath
    for one on a host. Both have read_text, so this works for both.
    """
    try:
        data = json.loads((server_dir / OWNER_FILE).read_text(errors="replace"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        return Owner(
            install_id=str(data.get("install_id", "") or ""),
            label=str(data.get("label", "") or ""),
            at=float(data.get("at") or 0.0),
            console=bool(data.get("console", False)),
            pid=int(data.get("pid") or 0),
            machine=str(data.get("machine", "") or ""),
        )
    except (TypeError, ValueError):
        return None


def other_owner(server_dir: Any) -> Owner | None:
    """A different install that managed this server recently."""
    owner = read_owner(server_dir)
    if owner is None or owner.is_us or not owner.fresh or not owner.install_id:
        return None
    return owner


def owner_on_this_machine(server_dir: Any) -> Owner | None:
    """Another install of this app on *this* computer that manages the server now.

    Closing the app uses this for a server it did not start. A second install on this computer
    saves and backs up its own server when it closes. A server started from another computer
    over SSH has nobody here watching it, because that app leaves it running when it closes.
    The world is on this computer, so this app then has to stop and save it.

    A marker that was not refreshed for a few minutes counts as no marker.
    """
    owner = other_owner(server_dir)
    if owner is None:
        return None
    if owner.machine:
        return owner if owner.machine == this_machine() else None
    # Written by a release that did not record the machine. The label ends in the hostname, so
    # the same account on this computer matches exactly. Anything else counts as another
    # computer. If that is wrong, the server is stopped and saved, which is safer than leaving
    # it running.
    return owner if owner.label == install_label() else None


def console_is_watched(server_dir: Any) -> bool:
    """Whether a copy of this app reads this folder's inbox right now.

    A stop checks this first. A line in an inbox that nobody reads does nothing, and at the
    end of the wait the server would be killed while its world is half written.
    """
    owner = read_owner(server_dir)
    return bool(owner and owner.fresh and owner.console)


def claim(server_dir: Any, pid: int = 0) -> None:
    """Record that this app manages the server now, with the time."""
    payload = {
        "install_id": install_id(),
        "label": install_label(),
        "at": time.time(),
        # Everything that writes a marker already watches the inbox at that point.
        "console": True,
        "pid": int(pid or 0),
        "machine": this_machine(),
    }
    try:
        (server_dir / OWNER_FILE).write_text(json.dumps(payload, indent=2))
    except Exception:
        # A server may run even when its marker cannot be written.
        pass


def release(server_dir: Any) -> None:
    """Remove this app's marker, so another app sees the folder as free at once.

    Only this app's own marker is removed. Removing someone else's could cause the double
    start that the marker is there to prevent.
    """
    try:
        owner = read_owner(server_dir)
        if owner is not None and not owner.is_us:
            return
        (server_dir / OWNER_FILE).unlink(missing_ok=True)
    except Exception:
        pass
