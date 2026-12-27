"""The interface for keeping a server running on a host.

Linux uses systemd user units, which hold a FIFO open as the process's stdin and send "stop"
to it at shutdown. Windows uses Scheduled Tasks, which keep running after the SSH session but
have no stdin, so console input goes over RCON.

The code for the console, the player counter and the status only uses the methods in this file
and does not know which of the two it has.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from niksnaks_hosting.shared.utils.constants import CONSOLE_IN_FILE, CONSOLE_LOG_FILE

# One unit or task per server. The name tells a person reading `systemctl --user list-units`
# or `schtasks /Query` what it is, and lets the app find its own again.
UNIT_PREFIX = "niksnaks-"

# The same two files as for a server on this computer, so any copy of the app can read and use
# the console. Named here too, because all remote code imports them from this module.
CONSOLE_LOG = CONSOLE_LOG_FILE
CONSOLE_IN = CONSOLE_IN_FILE

# Long enough for a big modded world to be saved. Killing a server during the save damages a
# region file.
STOP_GRACE_SECONDS = 180


def unit_name(server_id: str) -> str:
    """A name that is unique per server and valid as a file name and as a task name."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "", str(server_id))[:40] or "server"
    return f"{UNIT_PREFIX}{safe}"


@dataclass
class UnitState:
    """The state of the server process according to the host."""

    active: bool
    status: str
    pid: int = 0
    memory_bytes: int = 0
    cpu_seconds: float = 0.0


@runtime_checkable
class RemoteService(Protocol):
    """One server, run on a host by that host's service manager.

    SystemdService and WindowsTaskService implement this.
    """

    host: Any
    server_id: str
    server_dir: str
    unit: str

    # --------------------------------------------------------------- installation
    def write_unit(self, description: str, exec_args: list[str], ram_mb: int) -> None:
        """Define the server in the host's service manager, replacing an earlier definition."""

    def remove_unit(self) -> None:
        """Remove the definition, so a deleted server leaves nothing that points at a missing folder."""

    def enable_autostart(self, enabled: bool, description: str = "") -> None:
        """Set whether the host starts this server when it boots.

        description is the server's display name. SystemdService does not use it, because
        enable and disable do not touch the unit file. WindowsTaskService has to rewrite the
        whole task to change the trigger, and without the name it would replace the task's
        description with the server's id.
        """

    # -------------------------------------------------------------------- control
    def start(self) -> None: ...

    def stop(self) -> None:
        """Stop the server cleanly and wait for the world to be saved."""

    def kill(self) -> None: ...

    def kill_pid(self, pid: int) -> None:
        """Kill one process by id, whoever started it.

        For an adopted server. It is not in our unit or task, so kill() would hit the wrong
        target, but the pid from foreign_process_pid() can be killed directly.
        """

    def send_console(self, line: str) -> None:
        """Send a line to the running server's console."""

    def take_warnings(self) -> list[str]:
        """What the last write_unit could not do, to be shown once in the console.

        These are setup steps that may fail without stopping the start, such as a firewall
        rule that this account has no rights for.
        """

    # ---------------------------------------------------------------------- state
    def state(self) -> UnitState: ...

    def follow_console(self, tail_lines: int = 0) -> Any:
        """A paramiko channel that streams the console log while it is written.

        *tail_lines* is how many existing lines to replay first. A start needs none, because
        it empties the log. A server that was already running needs a screenful.
        """

    def read_console_tail(self, lines: int = 1000) -> str: ...

    def foreign_process_pid(self) -> int:
        """The pid of a server in this folder that this service did not start, or 0.

        Two JVMs on one world folder corrupt it. The service manager only knows its own unit,
        so state() does not see a server that the host's own copy of this app runs as a child
        process. A start has to be refused in that case.
        """

    def send_console_file(self, line: str) -> None:
        """Send a line to a server in this folder that this service did not start.

        send_console() uses the FIFO, stdin file or RCON port of our unit or task. A process
        that something else started has none of those, but the copy of this app that started
        it watches the folder's inbox.
        """

    def pid_alive(self, pid: int) -> bool:
        """Whether one process is still running on the host, whoever started it."""


def as_int(value: str | None) -> int:
    """A counter from a service manager, with every way to write "unset" turned into zero."""
    try:
        number = int(str(value or "0").strip() or "0")
    except ValueError:
        return 0
    # systemd reports an unset counter as the largest unsigned 64-bit number.
    return 0 if number < 0 or number >= 2**63 else number
