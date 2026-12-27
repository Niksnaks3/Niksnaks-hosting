"""Tell the host's own copy of this app about the servers made on it from here.

A server this app makes on a host has its folder and its unit there, so the copy of this app
on that machine could run it. But the only record is in this app's servers.json. This module
writes the record into the host's servers.json too, and then both can start it, stop it and
show its console.

Only servers made from here are written. An adopted server already has a record on the host
that belongs to the other copy. Overwriting it could undo settings such as whether the server
starts at login.
"""

from __future__ import annotations

import json
import threading
import time
from typing import TYPE_CHECKING, Any

from niksnaks_hosting.shared.remote.remote_adopt import CONFIG_NAME, remote_data_dir

if TYPE_CHECKING:
    from niksnaks_hosting.shared.remote.host import SshHost

# The data folder of each host. Finding it takes several round trips. A folder that was found
# is remembered until the app closes. "Not installed" is only remembered for the time below,
# because someone may be installing the app on that machine.
_data_dirs: dict[str, tuple[str, float]] = {}
_lock = threading.Lock()

RETRY_MISSING_SECONDS = 300.0


def host_data_dir(host: SshHost) -> str:
    """The data folder of the host's copy of this app, or ''."""
    with _lock:
        found = _data_dirs.get(host.id)
    if found is not None:
        folder, at = found
        if folder or time.monotonic() - at < RETRY_MISSING_SECONDS:
            return folder

    folder = remote_data_dir(host)
    with _lock:
        _data_dirs[host.id] = (folder, time.monotonic())
    return folder


def publish_server(host: SshHost, record: dict[str, Any]) -> bool:
    """Put *record* in the host's servers.json, replacing any entry with the same id.

    Returns False when the host has no copy of this app. That is normal and not a failure.
    """
    server_id = str(record.get("id", "") or "")
    if not server_id:
        return False
    folder = host_data_dir(host)
    if not folder:
        return False

    config = host.path(f"{folder}/{CONFIG_NAME}")
    data = _read(config)
    servers = [entry for entry in data["servers"] if str(entry.get("id", "")) != server_id]
    servers.append(record)
    data["servers"] = servers
    _write(config, data)
    return True


def withdraw_server(host: SshHost, server_id: str) -> bool:
    """Remove a server that was deleted here from the host's servers.json."""
    if not server_id:
        return False
    folder = host_data_dir(host)
    if not folder:
        return False

    config = host.path(f"{folder}/{CONFIG_NAME}")
    data = _read(config)
    kept = [entry for entry in data["servers"] if str(entry.get("id", "")) != server_id]
    if len(kept) == len(data["servers"]):
        return False
    data["servers"] = kept
    _write(config, data)
    return True


def _read(config: Any) -> dict[str, Any]:
    """The host's current list. Raises when the file exists but cannot be read.

    Read again every time, because the app on the host also writes this file, for example
    after a rename. Writing back an old copy would undo that.
    """
    try:
        text = config.read_text()
    except FileNotFoundError:
        return {"servers": []}
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("servers"), list):
        raise ValueError(f"{config} is not a server list")
    data["servers"] = [entry for entry in data["servers"] if isinstance(entry, dict)]
    return data


def _write(config: Any, data: dict[str, Any]) -> None:
    """Write the list beside the real file and move it into place.

    The app on the host reads this file whenever it changes. A half-written one would look as
    if every server on that machine was deleted.
    """
    text = json.dumps(data, indent=2)
    config.parent.mkdir(parents=True, exist_ok=True)
    temp = config.with_name(CONFIG_NAME + ".new")
    temp.write_text(text)
    temp.rename(config)
