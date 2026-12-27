"""Reset this install to how it was after installation, without deleting anything on a host.

A reset deletes the servers on this computer with their worlds, mods and backups. It also
deletes the settings, the cached downloads and the Java runtimes the app installed. There is
no undo, so the button is red and asks twice.

Servers on a host are only forgotten, the same as when that host is removed. The unit or task,
the folder and the record in the host's own copy of this app all stay, and adding the host
again brings the servers back. The app's login key is removed from each host, because a reset
app should not keep access.

Emptying the app's records is quick and runs on the main thread. Deleting server folders is
slow and would freeze the window, so a worker does that.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from niksnaks_hosting.shared.utils.constants import CACHE_DIR, DATA_DIR, JRES_DIR, SERVERS_DIR, TEMP_DIR
from niksnaks_hosting.shared.utils.deletion import (
    delete_registered,
    pending_deletions,
    register_pending_deletion,
    robust_rmtree,
)

# Reports (fraction, title, detail), the arguments of ProgressDialog.update.
ProgressFn = Callable[[float, str, str], None]

# The folders that a first launch makes. constants.py made them at import and does not run
# again, so they are emptied and not removed. A file that will not delete can then also be
# recorded by its own path.
_SKELETON = (SERVERS_DIR, JRES_DIR, CACHE_DIR, TEMP_DIR)

# How many leftover paths a message names. A longer list would not be read.
_MAX_NAMED_LEFTOVERS = 3


@dataclass
class ResetPlan:
    """What the records phase removed, and the folders the worker still has to delete."""

    server_dirs: list[Path] = field(default_factory=list)
    local_servers: int = 0
    remote_servers: int = 0


@dataclass
class ResetReport:
    """What a reset could not delete."""

    kept_keys: list[str] = field(default_factory=list)
    leftovers: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.kept_keys and not self.leftovers


def prepare(manager, preferences) -> ResetPlan:
    """Empty the app's own records, and journal the folders to delete.

    Runs on the main thread, and everything in it is quick. Servers are killed without saving,
    because their worlds are about to be deleted. The folders are only journaled here and
    run() deletes them, so after a crash in between the next launch finishes the work.

    The settings go back to their defaults first. Any code that still saves the preferences
    during the reset then writes the defaults.
    """
    preferences.reset_to_defaults()

    # One call that stops every tunnel. They are processes on this computer, and their servers
    # are about to be deleted.
    manager.playit_manager.stop()

    plan = ResetPlan()
    for info in list(manager.servers):
        if info.is_remote:
            # forget_server leaves the unit or task, the folder and the host's own record as
            # they are.
            manager.forget_server(info.id)
            plan.remote_servers += 1
            continue

        server_dir = info.server_dir
        # Journal the folder before the record goes. Only the record knows where a server
        # outside the data folder is, so without the journal that folder would never be
        # deleted.
        register_pending_deletion(server_dir)
        manager.delete_server(info.id, delete_files=False)
        plan.server_dirs.append(server_dir)
        plan.local_servers += 1

    return plan


def run(plan: ResetPlan, hosts, progress: ProgressFn | None = None) -> ResetReport:
    """Delete the files, remove the login keys, and empty the data folder.

    Blocks and can take long, so call it from a worker thread with a progress dialog. Every
    round trip to a host happens before the host list is emptied, because it needs the list.
    """
    report = ResetReport()
    host_list = hosts.ssh_hosts() if hosts is not None else []
    steps = max(1, len(plan.server_dirs) + len(host_list) + 1)
    step = 0

    def say(title: str, detail: str) -> None:
        if progress is not None:
            progress(min(1.0, step / steps), title, detail)

    for server_dir in plan.server_dirs:
        say(_("Deleting servers"), _("Removing {}...").format(server_dir.name))
        if not delete_registered(server_dir):
            report.leftovers.append(str(server_dir))
        step += 1

    if host_list:
        # Imported here, because an app without hosts does not need the SSH modules. A build
        # without paramiko can still reset this computer.
        from niksnaks_hosting.shared.remote.key_auth import KEY_PATH, revoke_key

        for host in host_list:
            say(_("Forgetting hosts"), _("Taking this app's key back off {}...").format(host.name))
            # Only for a host this app installed its key on. Otherwise an unreachable host
            # delays the reset for a connect timeout, to remove a key that was never there.
            if host.credentials.key_path == str(KEY_PATH):
                try:
                    revoked = revoke_key(host)
                except Exception:
                    revoked = False
                if not revoked:
                    report.kept_keys.append(host.name)
            step += 1

    if hosts is not None:
        # Safe on this thread. The registry has its own lock and emits on the main thread, and
        # nothing above still needs the hosts.
        hosts.remove_all()

    say(_("Clearing settings and downloads"), str(DATA_DIR))
    report.leftovers.extend(wipe_data_dir())
    step += 1

    clear_autostart()

    # Name each path once, even when several steps failed on it.
    report.leftovers = list(dict.fromkeys(report.leftovers))

    # Record these paths again, because the journal was rebuilt. The next launch deletes what
    # was locked just now, for example by a Java process that had only just ended.
    for path in report.leftovers:
        if os.path.lexists(path):
            register_pending_deletion(path)

    say(_("Finishing"), "")
    return report


def wipe_data_dir() -> list[str]:
    """Empty the app's data folder, and keep the folders that a first launch makes.

    Returns what could not be deleted. On Windows that can happen for a file that is still
    open, and the caller records it for the next launch.
    """
    # Read before the sweep and written back after it. An entry for a path outside this
    # folder, such as a locked server on another drive, is the only record that the path must
    # be deleted.
    outstanding = [path for path in pending_deletions() if not _inside_data_dir(path)]

    leftovers: list[str] = []
    for entry in _entries(DATA_DIR):
        targets = _entries(entry) if entry in _SKELETON else [entry]
        for target in targets:
            if not robust_rmtree(target):
                leftovers.append(str(target))

    for folder in _SKELETON:
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    for path in outstanding:
        if os.path.lexists(path):
            register_pending_deletion(path)

    return leftovers


def clear_autostart() -> None:
    """Remove the app from the programs that Windows starts at login.

    This registry value is not in the data folder. The default setting is off, but the value
    would stay until the next launch. On Linux the portal manages this setting, and asking it
    here would show a permission dialog during the reset, so the next launch handles it.
    """
    if sys.platform != "win32":
        return
    try:
        from niksnaks_hosting.shared.utils.portal import request_background

        request_background(False, lambda *_args: None)
    except Exception:
        pass


def describe_leftovers(paths: list[str]) -> str:
    """The leftover paths as text for a message, with a limit on how many are named."""
    named = ", ".join(paths[:_MAX_NAMED_LEFTOVERS])
    extra = len(paths) - _MAX_NAMED_LEFTOVERS
    if extra <= 0:
        return named
    if extra == 1:
        return _("{}, and 1 more").format(named)
    return _("{}, and {} more").format(named, extra)


def _entries(folder: Path) -> list[Path]:
    try:
        return list(folder.iterdir())
    except OSError:
        return []


def _inside_data_dir(path: Path | str) -> bool:
    """Whether emptying the data folder already deletes *path*."""
    root = os.path.normcase(os.path.abspath(str(DATA_DIR)))
    candidate = os.path.normcase(os.path.abspath(str(path)))
    return candidate == root or candidate.startswith(root + os.sep)
