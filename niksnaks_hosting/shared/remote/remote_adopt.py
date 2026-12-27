"""Adopt the servers that a copy of this app on the host already manages.

That copy has a servers.json with everything it manages, and reading it is enough to control
those servers from here. The folders are already on the host and the unit or task is written
on every start, so nothing has to be moved or converted.

Discovery writes nothing on the host. Importing only writes to this app's own servers.json,
and the copy on the host keeps its list.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from niksnaks_hosting.shared.utils.constants import APP_ID, LEGACY_APP_ID

if TYPE_CHECKING:
    from niksnaks_hosting.shared.backend.server_manager import ServerManager
    from niksnaks_hosting.shared.remote.host import SshHost

CONFIG_NAME = "servers.json"

# Where an install keeps its data, per platform, relative to the login user's home.
# NIKSNAKS_HOSTING_DATA_DIR cannot be read, because a variable from the desktop session does
# not exist in an SSH session. A host that uses it needs the folder filled in by hand.
#
# Flatpak comes first, because that is how this app is normally installed on Linux. Flatpak
# sets HOME to ~/.var/app/<id>, so the data is not in the ~/.local/share that an SSH session
# sees.
DATA_DIR_CANDIDATES = {
    "posix": (
        f".var/app/{APP_ID}/data/niksnaks-hosting",
        # A host that still runs a version with the old ID.
        f".var/app/{LEGACY_APP_ID}/data/niksnaks-hosting",
        ".local/share/niksnaks-hosting",
        # A Mac counts as POSIX here, but keeps its data in another place.
        "Library/Application Support/Niksnaks-Hosting",
    ),
    "windows": ("AppData/Local/Niksnaks-Hosting",),
}


@dataclass
class RemoteServerCandidate:
    """One server that the host's copy of this app manages."""

    remote_id: str
    name: str
    path: str
    mc_version: str = ""
    edition: str = ""
    loader_type: str = ""
    loader_version: str = ""
    ram_mb: int = 0
    java_version: int = 0
    jvm_args: str = ""
    autostart: bool = False
    created_at: str = ""

    # Worked out here and not in the dialog, so the rules are in one place.
    folder_exists: bool = True
    already_imported: bool = False
    refused: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def importable(self) -> bool:
        return not self.refused and not self.already_imported

    @property
    def summary(self) -> str:
        bits = [b for b in (self.mc_version, self.loader_type) if b]
        return " · ".join(bits) if bits else self.path


def remote_data_dirs(host: SshHost) -> list[str]:
    """Where to look for the host's data folder, most likely first."""
    platform = getattr(host.ops, "platform", "posix")
    home = host.home
    return [f"{home}/{tail}" for tail in DATA_DIR_CANDIDATES.get(platform, DATA_DIR_CANDIDATES["posix"])]


def remote_data_dir(host: SshHost) -> str:
    """The data folder of the host's copy of this app, or ''.

    There are two passes. An install that has been run has a servers.json, even an empty one.
    Only without one does a folder with the right name count. A removed Flatpak can leave such
    a folder behind, and new servers put there would never show up in the app that is in use.
    """
    folders = remote_data_dirs(host)
    for folder in folders:
        try:
            if host.path(f"{folder}/{CONFIG_NAME}").is_file():
                return folder
        except Exception:
            continue
    for folder in folders:
        try:
            if host.path(folder).is_dir():
                return folder
        except Exception:
            continue
    return ""


def discover_remote_servers(
    manager: ServerManager, host: SshHost, data_dir: str = ""
) -> tuple[list[RemoteServerCandidate], str]:
    """Read the host's servers.json. Returns the servers and the folder they came from.

    An empty list with a folder means the app is installed there but has no servers. An empty
    list without a folder means it was not found, and the caller should let the user give the
    folder.
    """
    candidates = [data_dir] if data_dir else remote_data_dirs(host)

    # A host can have more than one install, such as an unused Flatpak next to a native one.
    # The one with servers counts. The first readable one is remembered, so "installed without
    # servers" still differs from "not installed".
    empty_folder = ""
    for folder in candidates:
        config = host.path(f"{folder}/{CONFIG_NAME}")
        try:
            if not config.is_file():
                continue
            data = json.loads(config.read_text(errors="replace"))
        except Exception:
            continue

        entries = data.get("servers", []) if isinstance(data, dict) else []
        if not entries:
            empty_folder = empty_folder or folder
            continue

        candidates_out: list[RemoteServerCandidate] = []
        for raw in entries:
            if not isinstance(raw, dict):
                continue
            try:
                candidates_out.append(_classify(manager, host, raw))
            except Exception:
                # One damaged entry, such as a ram_mb that is not a number, must not hide the
                # other servers.
                remote_id = str(raw.get("id", "") or "")
                bad = RemoteServerCandidate(
                    remote_id=remote_id,
                    name=str(raw.get("name", "") or remote_id or _("Unnamed server")),
                    path=str(raw.get("path", "") or ""),
                    raw=raw,
                )
                bad.refused = _("Its entry on {} could not be read.").format(host.name)
                candidates_out.append(bad)
        return candidates_out, folder

    return [], empty_folder


def _classify(manager: ServerManager, host: SshHost, raw: dict[str, Any]) -> RemoteServerCandidate:
    remote_id = str(raw.get("id", "") or "")
    path = str(raw.get("path", "") or "")

    candidate = RemoteServerCandidate(
        remote_id=remote_id,
        name=str(raw.get("name", "") or remote_id or _("Unnamed server")),
        path=path,
        mc_version=str(raw.get("mc_version", "") or ""),
        edition=str(raw.get("edition", "") or ""),
        loader_type=str(raw.get("loader_type", "") or ""),
        loader_version=str(raw.get("loader_version", "") or ""),
        ram_mb=int(raw.get("ram_mb") or 0),
        java_version=int(raw.get("java_version") or 0),
        jvm_args=str(raw.get("jvm_args", "") or ""),
        autostart=bool(raw.get("autostart", False)),
        created_at=str(raw.get("created_at", "") or ""),
        raw=raw,
    )

    if not remote_id or not path:
        candidate.refused = _("Its entry on {} is incomplete.").format(host.name)
        return candidate

    # A record that already has a host means that app manages a server on a third machine.
    # This app has no login for that machine and cannot reach it.
    if str(raw.get("host_id", "") or ""):
        candidate.refused = _(
            "{} is managing this server on a third computer, which this app cannot reach."
        ).format(host.name)
        return candidate

    try:
        candidate.folder_exists = host.path(path).is_dir()
    except Exception:
        candidate.folder_exists = False
    if not candidate.folder_exists:
        candidate.refused = _("Its folder is not on {} any more.").format(host.name)
        return candidate

    for existing in manager.servers:
        if existing.host_id == host.id and existing.unit_id == remote_id:
            candidate.already_imported = True
            break

    return candidate


def import_remote_servers(
    manager: ServerManager, host: SshHost, chosen: list[RemoteServerCandidate]
) -> tuple[list[str], list[str]]:
    """Add the chosen servers to this app. Returns (imported ids, problems).

    The id is kept where possible, because the unit name and the folder on the host are built
    from it. When a local server already has that id, this one gets a new id. The original is
    then saved as remote_id and used for everything sent to the host.
    """
    from niksnaks_hosting.shared.backend.server_manager import ServerInfo

    imported: list[str] = []
    problems: list[str] = []

    for candidate in chosen:
        if not candidate.importable:
            continue

        taken = manager.get_server(candidate.remote_id) is not None
        local_id = _fresh_id(manager) if taken else candidate.remote_id

        record = dict(candidate.raw)
        record["id"] = local_id
        record["host_id"] = host.id
        record["remote_id"] = candidate.remote_id if taken else ""
        record["path"] = candidate.path
        # The app on the host decides about autostart, until the user turns it on here.
        record["autostart"] = False

        try:
            info = ServerInfo(record)
            manager.attach_server(info)
        except Exception as e:
            problems.append(_("{}: {}").format(candidate.name, e))
            continue

        imported.append(local_id)

    return imported, problems


def _fresh_id(manager: ServerManager) -> str:
    import uuid

    while True:
        candidate = str(uuid.uuid4())
        if manager.get_server(candidate) is None:
            return candidate
