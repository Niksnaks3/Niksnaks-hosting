from __future__ import annotations

import shlex
from typing import TYPE_CHECKING

from niksnaks_hosting.shared.remote.remote_service import (
    CONSOLE_IN,
    CONSOLE_LOG,
    STOP_GRACE_SECONDS,
    UNIT_PREFIX,
    UnitState,
    as_int,
    unit_name,
)
from niksnaks_hosting.shared.remote.ssh_client import CommandResult

if TYPE_CHECKING:
    from niksnaks_hosting.shared.remote.host import SshHost

# Exported again here, so existing imports keep working after the move.
__all__ = [
    "CONSOLE_LOG",
    "STDIN_FIFO",
    "STOP_GRACE_SECONDS",
    "UNIT_PREFIX",
    "SystemdService",
    "UnitState",
    "ensure_user_manager",
    "unit_name",
]

# Minecraft stops on "stop" at its stdin, which systemd cannot type. So the unit keeps a FIFO
# open as the process's stdin. The app writes console commands to it, and stopping the unit
# writes "stop" to it, so the world is saved. A server that a copy of this app runs uses the
# same file name for its inbox, so adding a line works in both cases.
STDIN_FIFO = CONSOLE_IN


class SystemdService:
    """Runs one server as a systemd user service on a host.

    A user service keeps running after the SSH session that started it. Lingering has to be
    enabled for the account, or systemd stops the user's services at logout.
    """

    def __init__(self, host: SshHost, server_id: str, server_dir: str) -> None:
        self.host = host
        self.server_id = server_id
        self.server_dir = str(server_dir)
        self.unit = unit_name(server_id)

    # ------------------------------------------------------------------- plumbing
    @property
    def unit_path(self) -> str:
        return f"{self.host.home}/.config/systemd/user/{self.unit}.service"

    @property
    def fifo_path(self) -> str:
        return f"{self.server_dir}/{STDIN_FIFO}"

    @property
    def log_path(self) -> str:
        return f"{self.server_dir}/{CONSOLE_LOG}"

    def _systemctl(self, *args: str, timeout: float = 60.0) -> CommandResult:
        return self.host.run(["systemctl", "--user", *args], timeout=timeout)

    # --------------------------------------------------------------- installation
    def write_unit(self, description: str, exec_args: list[str], ram_mb: int) -> None:
        """Write the unit file and reload systemd so it takes effect."""
        command = shlex.join(exec_args)

        # sh -c holds the FIFO open for writing on an extra descriptor. Otherwise the server
        # sees end-of-file as soon as the last writer closes it, and treats the console as
        # closed.
        wrapped = (
            f"exec 3<> {shlex.quote(self.fifo_path)}; "
            f"exec {command} <&3 >> {shlex.quote(self.log_path)} 2>&1"
        )

        unit_text = _escape_specifiers(f"""[Unit]
Description={description}
After=network-online.target

[Service]
Type=simple
WorkingDirectory={self.server_dir}
ExecStartPre=/bin/sh -c 'rm -f {shlex.quote(self.fifo_path)}; mkfifo -m 600 {shlex.quote(self.fifo_path)}'
ExecStart=/bin/sh -c {shlex.quote(wrapped)}
ExecStop=/bin/sh -c {shlex.quote(f'echo stop > {shlex.quote(self.fifo_path)}')}
TimeoutStopSec={STOP_GRACE_SECONDS}
KillMode=mixed
Restart=no
MemoryMax={max(256, int(ram_mb) + 512)}M

[Install]
WantedBy=default.target
""")
        unit_file = self.host.path(self.unit_path)
        unit_file.parent.mkdir(parents=True, exist_ok=True)
        unit_file.write_text(unit_text)
        self._systemctl("daemon-reload").check(f"Could not reload systemd on {self.host.name}")

    def remove_unit(self) -> None:
        self._systemctl("disable", "--now", f"{self.unit}.service", timeout=STOP_GRACE_SECONDS + 30)
        self.host.path(self.unit_path).unlink(missing_ok=True)
        self._systemctl("daemon-reload")

    def enable_autostart(self, enabled: bool, description: str = "") -> None:
        # description is not used, because enabling a unit does not rewrite its file.
        self._systemctl("enable" if enabled else "disable", f"{self.unit}.service")

    # -------------------------------------------------------------------- control
    def start(self) -> None:
        self.host.path(self.log_path).write_text("")
        self._systemctl("start", f"{self.unit}.service").check(
            f"Could not start {self.unit} on {self.host.name}"
        )

    def stop(self) -> None:
        # ExecStop sends "stop" to the console, so systemd waits for the save and does not
        # kill the server.
        self._systemctl("stop", f"{self.unit}.service", timeout=STOP_GRACE_SECONDS + 30)

    def kill(self) -> None:
        self._systemctl("kill", "--signal=SIGKILL", f"{self.unit}.service")

    def kill_pid(self, pid: int) -> None:
        self.host.run(["kill", "-9", str(int(pid))], timeout=30)

    def take_warnings(self) -> list[str]:
        # Writing a unit needs no special rights, so there is never anything to report.
        return []

    def send_console(self, line: str) -> None:
        """Send a line to the running server's console.

        The line is appended. For the FIFO of our own unit that makes no difference. For the
        plain file of a copy of this app, overwriting would lose an earlier command that was
        not read yet.
        """
        text = line.rstrip("\n") + "\n"
        self.host.run_shell(
            f"printf %s {shlex.quote(text)} >> {shlex.quote(self.fifo_path)}",
            timeout=20,
        )

    def send_console_file(self, line: str) -> None:
        # The inbox is the same, whoever runs the server.
        self.send_console(line)

    def pid_alive(self, pid: int) -> bool:
        """Whether a process on the host is still running. A zombie counts as ended.

        This rules out `kill -0`. A server started by the host's own copy of this app stays in
        the process table until that app reaps it, so a stop would keep waiting after the
        server has exited.
        """
        script = (
            f"state=$(ps -o stat= -p {int(pid)} 2>/dev/null | head -n1); "
            '[ -n "$state" ] || exit 1; '
            'case "$state" in Z*) exit 1 ;; esac; '
            "exit 0"
        )
        try:
            return self.host.run_shell(script, timeout=20).ok
        except Exception:
            # No answer does not mean the process has ended. Treating it so would show a
            # running server as stopped after every connection problem.
            return True

    # ---------------------------------------------------------------------- state
    def state(self) -> UnitState:
        result = self._systemctl(
            "show",
            f"{self.unit}.service",
            "--property=ActiveState",
            "--property=SubState",
            "--property=MainPID",
            "--property=MemoryCurrent",
            "--property=CPUUsageNSec",
            timeout=30,
        )
        values: dict[str, str] = {}
        for line in result.stdout.splitlines():
            key, _sep, value = line.partition("=")
            values[key.strip()] = value.strip()

        active = values.get("ActiveState", "") == "active"
        return UnitState(
            active=active,
            status=values.get("SubState", values.get("ActiveState", "unknown")),
            pid=as_int(values.get("MainPID")),
            memory_bytes=as_int(values.get("MemoryCurrent")),
            cpu_seconds=as_int(values.get("CPUUsageNSec")) / 1_000_000_000,
        )

    def follow_console(self, tail_lines: int = 0):
        """A channel that streams the console log while it is written.

        Without *tail_lines* it starts at the top of the file. That is right after a start,
        which empties the log. For a server that was already running the file can hold days of
        output, so the caller asks for a screenful.
        """
        where = f"-n {int(tail_lines)}" if tail_lines else "-n +1"
        return self.host.connection.open_stream(
            f"tail {where} -F {shlex.quote(self.log_path)} 2>/dev/null"
        )

    def read_console_tail(self, lines: int = 1000) -> str:
        result = self.host.run(["tail", "-n", str(int(lines)), self.log_path], timeout=30)
        return result.stdout

    def foreign_process_pid(self) -> int:
        """The pid of a JVM in this folder that this unit did not start, or 0.

        The host's own copy of this app starts servers as child processes that systemd does
        not know. Matching on the working directory finds those too. The command line would
        not.
        """
        mine = self.state().pid
        script = (
            f"dir=$(readlink -f {shlex.quote(self.server_dir)} 2>/dev/null); "
            '[ -n "$dir" ] || exit 0; '
            'for p in /proc/[0-9]*; do '
            'pid=${p#/proc/}; '
            '[ -r "$p/cwd" ] || continue; '
            'case "$(readlink "$p/cwd" 2>/dev/null)" in '
            '"$dir") ;; *) continue ;; esac; '
            'case "$(tr "\\0" " " < "$p/cmdline" 2>/dev/null)" in '
            '*java*|*bedrock_server*) printf "%s\\n" "$pid" ;; '
            'esac; '
            "done"
        )
        try:
            result = self.host.run_shell(script, timeout=30)
        except Exception:
            return 0
        for token in result.stdout.split():
            pid = as_int(token)
            if pid and pid != mine:
                return pid
        return 0


def ensure_user_manager(host: SshHost) -> tuple[bool, str]:
    """Check that the account can run user services that keep running after logout.

    Without lingering, systemd stops every user service when the SSH session ends.
    """
    if not host.which("systemctl"):
        return False, _("{} has no systemd, so servers cannot be kept running there.").format(host.name)

    probe = host.run(["systemctl", "--user", "is-system-running"], timeout=30)
    if probe.exit_status == 127 or "Failed to connect" in probe.output:
        return False, _(
            "{} has systemd but no user session for this account. Ask an administrator to run "
            "'loginctl enable-linger {}' on it."
        ).format(host.name, host.credentials.username or "youruser")

    linger = host.run(["loginctl", "show-user", host.credentials.username or "", "--property=Linger"], timeout=30)
    if "Linger=no" in linger.stdout:
        enabled = host.run(["loginctl", "enable-linger"], timeout=30)
        if not enabled.ok:
            return False, _(
                "Servers on {} would stop as soon as you disconnect. Run "
                "'loginctl enable-linger {}' on it, or ask an administrator to."
            ).format(host.name, host.credentials.username or "youruser")
    return True, ""


def _escape_specifiers(unit_text: str) -> str:
    """Double every % for systemd, which expands %h, %i and others in unit files.

    A server folder or Java path can contain a percent sign. Without this it would change into
    something else, or the unit would not load.
    """
    body = unit_text.replace("%", "%%")
    # Only values are escaped, because section headers and keys have no specifiers.
    return body
