"""Keep a server running on a Windows host with a Scheduled Task.

A process started over SSH on Windows ends with the session, because OpenSSH puts the session
in a job object and closes it on disconnect. A Scheduled Task runs outside that job object.
`schtasks /Run` hands the work to the Task Scheduler service, and an AtStartup trigger does
the same as systemd's `enable`.

There are three differences with systemd:

* **No FIFO.** Commands for a Java server go over RCON, through the SSH connection that is
  already open (see rcon.py). RCON also returns the server's answer. Bedrock has no RCON, so
  there the launcher checks console.in on a timer and sends new lines to the process's stdin.
* **No ExecStop.** Nothing runs when a task is ended, so the app first asks for a clean stop
  over RCON. A Windows *shutdown* kills the JVM without a save, and then only Minecraft's own
  autosave is left.
* **No memory cap.** schtasks has nothing like MemoryMax. -Xmx still limits the heap, but the
  operating system does not enforce a limit.
"""

from __future__ import annotations

import ntpath
import secrets
import time
import zlib
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import escape as xml_escape

from niksnaks_hosting.shared.remote.host_ops import ps_quote
from niksnaks_hosting.shared.remote.remote_service import (
    CONSOLE_LOG,
    STOP_GRACE_SECONDS,
    UnitState,
    as_int,
    unit_name,
)
from niksnaks_hosting.shared.remote.ssh_client import SshError
from niksnaks_hosting.shared.utils.constants import LAUNCHER_PID_FILE

if TYPE_CHECKING:
    from niksnaks_hosting.shared.remote.host import SshHost

# A separate folder keeps `schtasks /Query` readable and lets this app's tasks be removed
# together.
TASK_FOLDER = "Niksnaks-Hosting"

# Written by the launcher, with its own pid and the JVM's. Without this file the server counts
# as not running. The name is shared with console.in and console.log, because a copy of this
# app on the host reads the file to see whether the launcher still passes the inbox on.
PID_FILE = LAUNCHER_PID_FILE
LAUNCHER = "niksnaks-run.ps1"

# Used in place of a FIFO. The launcher watches this file and sends new lines to the process.
# For a Bedrock server on Windows this is the only way to reach the console.
STDIN_FILE = "console.in"
AUTOSTART_MARKER = "niksnaks-autostart"

# The app reaches RCON through the SSH connection, so the port only has to be free on that
# machine. It is worked out from the server's own port, which is already unique per machine.
RCON_PORT_OFFSET = 10000
RCON_PORT_BASE = 25580
RCON_PORT_SPAN = 900

# How long to wait for the launcher to write down which process it started.
START_TIMEOUT = 60.0


def win_quote(arg: str) -> str:
    """Quote one argument by the rules of the Microsoft C runtime.

    Java parses its arguments by these rules. Without the quotes, a modpack in "C:\\Program
    Files\\..." fails with a file-not-found on "C:\\Program".
    """
    text = str(arg)
    if text and not any(c in text for c in ' \t\n\v"'):
        return text

    out = ['"']
    backslashes = 0
    for char in text:
        if char == "\\":
            backslashes += 1
            continue
        if char == '"':
            # Backslashes are only special right before a quote. Each pair becomes one there,
            # and an odd one escapes the quote.
            out.append("\\" * (backslashes * 2 + 1))
            out.append('"')
        else:
            out.append("\\" * backslashes)
            out.append(char)
        backslashes = 0
    out.append("\\" * (backslashes * 2))
    out.append('"')
    return "".join(out)


class WindowsTaskService:
    """Runs one server as a Scheduled Task on a Windows host."""

    def __init__(self, host: SshHost, server_id: str, server_dir: str) -> None:
        self.host = host
        self.server_id = str(server_id)
        self.server_dir = str(server_dir)
        self.unit = unit_name(server_id)
        self.task = f"\\{TASK_FOLDER}\\{self.unit}"
        self._pids: tuple[int, int, str] = (0, 0, "")
        self._bedrock: bool | None = None
        self._warnings: list[str] = []

    # ------------------------------------------------------------------- plumbing
    @property
    def ops(self) -> Any:
        return self.host.ops

    @property
    def log_path(self) -> str:
        return f"{self.server_dir}/{CONSOLE_LOG}"

    @property
    def pid_path(self) -> str:
        return f"{self.server_dir}/{PID_FILE}"

    @property
    def launcher_path(self) -> str:
        return f"{self.server_dir}/{LAUNCHER}"

    @property
    def stdin_path(self) -> str:
        return f"{self.server_dir}/{STDIN_FILE}"

    @property
    def autostart_path(self) -> str:
        return f"{self.server_dir}/{AUTOSTART_MARKER}"

    @property
    def firewall_rule(self) -> str:
        return f"Niksnaks-Hosting-RCON-{self.server_id}"

    @property
    def rcon_port(self) -> int:
        """An RCON port that no other server on this host gets.

        Worked out from the server's own port, which the app already keeps unique per machine.
        A hash of the server id does not work. With fifty servers in a range of a thousand
        ports, two of them collide about 70% of the time, and the console of the second server
        then stops working without a message.
        """
        server_port = self._server_port()
        if server_port:
            offset = server_port + RCON_PORT_OFFSET
            return offset if offset < 65536 else server_port - RCON_PORT_OFFSET
        # There is no properties file yet, so use a fixed port for this server.
        return RCON_PORT_BASE + zlib.crc32(self.server_id.encode("utf-8")) % RCON_PORT_SPAN

    def _server_port(self) -> int:
        from niksnaks_hosting.shared.backend.config_manager import ConfigManager

        try:
            config = ConfigManager(self.host.path(self.server_dir))
            config.load()
            return config.get_int("server-port", 0)
        except Exception:
            return 0

    def _schtasks(self, *args: str, timeout: float = 60.0):
        return self.host.run(["schtasks", *args], timeout=timeout)

    def _register_task(self, description: str, at_startup: bool) -> None:
        """Register the definition with the Task Scheduler, replacing the old one.

        write_unit and enable_autostart both use this. S4U lets a task start without anyone
        logged in, but registering one needs a right that some accounts do not have. The
        fallback is an interactive token, which only works while the user is signed in.
        """
        xml_path = f"{self.ops.script_dir(self.host)}/{self.unit}.xml"
        remote = self.host.path(xml_path)
        remote.parent.mkdir(parents=True, exist_ok=True)
        try:
            result = None
            for interactive in (False, True):
                xml = self._task_xml(description, at_startup, interactive=interactive)
                # schtasks reads a task definition as UTF-16. For UTF-8 it gives a parse error
                # without a useful message.
                remote.write_bytes(b"\xff\xfe" + xml.encode("utf-16-le"))
                result = self._schtasks("/Create", "/TN", self.task, "/XML", self.ops.to_native(xml_path), "/F")
                if result.ok:
                    return
            raise SshError(
                _("Could not set up the server task on {}: {}").format(
                    self.host.name, result.output or _("exit status {}").format(result.exit_status)
                )
            )
        finally:
            try:
                remote.unlink(missing_ok=True)
            except Exception:
                pass

    # --------------------------------------------------------------- installation
    def write_unit(self, description: str, exec_args: list[str], ram_mb: int) -> None:
        """Define the server in the Task Scheduler, replacing the old definition.

        ram_mb is not used. -Xmx is already in exec_args, and a Scheduled Task has nothing
        like systemd's MemoryMax.
        """
        self._bedrock = None
        self._ensure_rcon()
        self._write_launcher(exec_args)

        at_startup = self.host.path(self.autostart_path).exists()
        self._register_task(description or self.unit, at_startup)

    def remove_unit(self) -> None:
        try:
            self._schtasks("/End", "/TN", self.task, timeout=STOP_GRACE_SECONDS + 30)
        except Exception:
            pass
        try:
            self._schtasks("/Delete", "/TN", self.task, "/F")
        except Exception:
            pass
        try:
            self.ops.run_script(
                self.host,
                f"Remove-NetFirewallRule -DisplayName {ps_quote(self.firewall_rule)} "
                "-ErrorAction SilentlyContinue | Out-Null",
                timeout=30,
            )
        except Exception:
            pass

    def enable_autostart(self, enabled: bool, description: str = "") -> None:
        marker = self.host.path(self.autostart_path)
        if enabled:
            marker.write_text("1")
        else:
            marker.unlink(missing_ok=True)
        # The trigger is part of the task definition, so the whole task is written again. The
        # caller passes the description, or this would replace it with the server's id.
        if self.host.path(self.launcher_path).is_file():
            self._register_task(description or self.unit, enabled)

    # -------------------------------------------------------------------- control
    def start(self) -> None:
        # The caller may think the server is stopped while it runs, after a missed poll or a
        # restart of the app. MultipleInstancesPolicy makes schtasks /Run do nothing for a
        # task that is already running. If the pid file was deleted first, nothing would write
        # it again, and the running server could no longer be found. So ask the task itself
        # before touching anything.
        if self.state().active:
            return
        self.host.path(self.log_path).write_text("")
        self.host.path(self.stdin_path).write_text("")
        self.host.path(self.pid_path).unlink(missing_ok=True)
        self._pids = (0, 0, "")
        self._schtasks("/Run", "/TN", self.task).check(
            f"Could not start {self.unit} on {self.host.name}"
        )

        # The task starts the launcher, which starts the JVM and then writes the pid file.
        # That takes a moment, so wait for it here.
        deadline = time.monotonic() + START_TIMEOUT
        saw_launcher = False
        while time.monotonic() < deadline:
            try:
                wrapper, java, _name = self._read_pids()
            except Exception:
                wrapper = java = 0
            if java:
                return
            saw_launcher = saw_launcher or bool(wrapper)
            time.sleep(0.5)

        # The pid file did not appear, so report what happened. This used to count as success,
        # and a few seconds later the app said that the server had "stopped on its own".
        tail = self.read_console_tail(20).strip()
        if tail:
            detail = _("its last output was:\n{}").format(tail)
        elif saw_launcher:
            detail = _("it wrote nothing to its log, so the server program never got as far as starting")
        else:
            detail = _("its launcher did not respond. Check that PowerShell may run scripts there")
        raise SshError(_("The server did not start on {}: {}").format(self.host.name, detail))

    def stop(self) -> None:
        """Ask for a clean stop first, and end the task only when that fails.

        There is no ExecStop, so the save has to be requested through the console. Ending the
        task directly would kill the server without a save.
        """
        asked = False
        try:
            self.send_console("stop")
            asked = True
        except Exception:
            pass

        if asked:
            deadline = time.monotonic() + STOP_GRACE_SECONDS
            while time.monotonic() < deadline:
                try:
                    if not self.state().active:
                        self._end_task()
                        return
                except Exception:
                    pass
                time.sleep(2.0)

        self.kill()

    def kill(self) -> None:
        self._end_task()
        try:
            wrapper, java, _name = self._read_pids()
        except Exception:
            wrapper = java = 0
        for pid in (java, wrapper):
            if pid:
                try:
                    self.host.run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=60)
                except Exception:
                    pass
        try:
            self.host.path(self.pid_path).unlink(missing_ok=True)
        except Exception:
            pass
        self._pids = (0, 0, "")

    def kill_pid(self, pid: int) -> None:
        self.host.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"], timeout=60)

    def take_warnings(self) -> list[str]:
        warnings, self._warnings = self._warnings, []
        return warnings

    def _end_task(self) -> None:
        try:
            self._schtasks("/End", "/TN", self.task, timeout=60)
        except Exception:
            pass

    def send_console(self, line: str) -> None:
        """Send a line to the server, over RCON or through the inbox file.

        A Java server uses RCON, which is immediate and returns an answer. Bedrock has no
        RCON, so its lines go into the file that the launcher passes on to stdin. The file is
        also used while RCON is not up, for example during an adopted server's first run.
        """
        text = line.strip()
        if not text:
            return

        if not self._is_bedrock():
            from niksnaks_hosting.shared.remote.rcon import send_rcon

            port, password = self._rcon_settings()
            if password:
                try:
                    send_rcon(self.host, port, password, text)
                    return
                except Exception:
                    # Continue below, because the file works even when the RCON port does not.
                    pass

        self._append_stdin(text)

    def _append_stdin(self, text: str) -> None:
        """Add a line to the file that the launcher passes on to the process.

        The line is appended, because the launcher remembers how far it has read. Overwriting
        would lose an earlier command that was not read yet.
        """
        path = self.host.path(self.stdin_path)
        try:
            existing = path.read_bytes()
        except Exception:
            existing = b""
        if existing and not existing.endswith(b"\n"):
            existing += b"\n"
        path.write_bytes(existing + text.encode("utf-8") + b"\n")

    def send_console_file(self, line: str) -> None:
        """Send a line to a server in this folder that this task did not start.

        This uses the inbox and never RCON. Our RCON port belongs to a server this task
        started, while the copy of this app that started the other one watches the inbox.
        """
        text = line.strip()
        if text:
            self._append_stdin(text)

    def pid_alive(self, pid: int) -> bool:
        try:
            return self._tasklist(int(pid)) is not None
        except Exception:
            # A lost connection does not mean that the process has ended.
            return True

    def _is_bedrock(self) -> bool:
        """Whether this folder has a Bedrock server, which has no RCON."""
        if self._bedrock is None:
            try:
                self._bedrock = self.host.path(f"{self.server_dir}/bedrock_server.exe").is_file()
            except Exception:
                return False
        return bool(self._bedrock)

    # ---------------------------------------------------------------------- state
    def state(self) -> UnitState:
        wrapper, java, expected = self._read_pids()
        if not java:
            return UnitState(active=False, status="dead")

        row = self._tasklist(java)
        if row is None:
            # The pid file is old. The JVM is gone and the launcher did not clean up, as after
            # a crash.
            return UnitState(active=False, status="dead", pid=0)

        name, memory, cpu = row
        if not self._is_ours(name, expected):
            # Windows reuses pids, so check that this process is still the server.
            return UnitState(active=False, status="dead", pid=0)

        return UnitState(
            active=True,
            status="running",
            pid=java or wrapper,
            memory_bytes=memory,
            cpu_seconds=cpu,
        )

    def follow_console(self, tail_lines: int = 0) -> Any:
        """Stream the console log, starting with what is already in it.

        Get-Content -Wait prints the file and then follows it, like `tail -F`. Without
        *tail_lines* the whole file is sent, which is right after a start because that empties
        the log. For a server that was already running the caller asks for a screenful.
        """
        self.ops.sweep_scripts(self.host)
        window = f" -Tail {int(tail_lines)}" if tail_lines else ""
        body = f"""$log = {ps_quote(self.ops.to_native(self.log_path))}
for ($i = 0; $i -lt 60; $i++) {{
    if (Test-Path -LiteralPath $log) {{ break }}
    Start-Sleep -Milliseconds 500
}}
Get-Content -LiteralPath $log -Encoding utf8{window} -Wait"""
        return self.ops.open_script_stream(self.host, body)

    def read_console_tail(self, lines: int = 1000) -> str:
        # Taken on the host, as SystemdService does with `tail -n`. Copying the whole log over
        # SFTP to keep only the last lines would transfer everything the server ever printed.
        body = f"""$log = {ps_quote(self.ops.to_native(self.log_path))}
if (Test-Path -LiteralPath $log) {{
    Get-Content -LiteralPath $log -Encoding utf8 -Tail {int(lines)}
}}"""
        try:
            result = self.ops.run_script(self.host, body, timeout=30)
        except Exception:
            return ""
        return result.stdout

    def foreign_process_pid(self) -> int:
        """The pid of a JVM in this folder that this task did not start, or 0.

        Windows does not show a process's working directory to other processes, so this
        matches on the command line. It finds a server from the host's own copy of this app
        when the command line has the folder in it. It misses one that was started with
        relative paths only.
        """
        _wrapper, mine, _name = self._read_pids()
        needle = self.ops.to_native(self.server_dir)
        body = f"""$needle = {ps_quote(needle)}
$rows = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object {{ $_.Name -match '^(java|javaw|bedrock_server)' }} |
    Where-Object {{ $_.CommandLine -and $_.CommandLine.Contains($needle) }})
foreach ($row in $rows) {{ Write-Output $row.ProcessId }}"""
        try:
            result = self.ops.run_script(self.host, body, timeout=45)
        except Exception:
            return 0
        for token in result.stdout.split():
            pid = as_int(token)
            if pid and pid != mine:
                return pid
        return 0

    # ------------------------------------------------------------------- internals
    def _read_pids(self) -> tuple[int, int, str]:
        """What the launcher wrote: its own pid, the JVM's pid and the JVM's name."""
        try:
            raw = self.host.path(self.pid_path).read_text(errors="replace")
        except FileNotFoundError:
            return (0, 0, "")
        parts = raw.split()
        wrapper = as_int(parts[0]) if parts else 0
        java = as_int(parts[1]) if len(parts) > 1 else 0
        name = parts[2] if len(parts) > 2 else ""
        self._pids = (wrapper, java, name)
        return self._pids

    @staticmethod
    def _is_ours(running: str, expected: str) -> bool:
        """Whether the process with that pid is still the one that was started."""
        if expected:
            return running.strip().lower() == expected.strip().lower()
        # An older launcher did not write the name, so compare with the usual names of a
        # Minecraft server.
        return any(running.lower().startswith(known) for known in ("java", "bedrock_server"))

    def _tasklist(self, pid: int) -> tuple[str, int, float] | None:
        """Look up one process without starting PowerShell.

        state() runs every few seconds per running server, and PowerShell is slow to start.
        Only digits go into this command line.
        """
        result = self.host.connection.run(
            f'cmd /c tasklist /FI "PID eq {int(pid)}" /FO CSV /NH /V', timeout=30
        )
        for line in result.stdout.splitlines():
            row = _split_csv(line.strip())
            if len(row) < 8 or as_int(row[1]) != int(pid):
                continue
            # The thousands separator depends on the host's locale, so keep only the digits.
            memory_kb = as_int("".join(c for c in row[4] if c.isdigit()))
            return row[0], memory_kb * 1024, _hms_seconds(row[7])
        return None

    def _rcon_settings(self) -> tuple[int, str]:
        from niksnaks_hosting.shared.backend.config_manager import ConfigManager

        config = ConfigManager(self.host.path(self.server_dir))
        config.load()
        port = config.get_int("rcon.port", self.rcon_port)
        return port or self.rcon_port, config.get("rcon.password", "")

    def _ensure_rcon(self) -> None:
        """Turn RCON on in server.properties before the next start.

        An adopted server was made without RCON, so it gets a working console after one
        restart.
        """
        from niksnaks_hosting.shared.backend.config_manager import ConfigManager

        if self._is_bedrock():
            return

        try:
            config = ConfigManager(self.host.path(self.server_dir))
            config.load()
            changed = False
            if not config.get_bool("enable-rcon", False):
                config.set_value("enable-rcon", "true")
                changed = True
            if not config.get_int("rcon.port", 0):
                config.set_value("rcon.port", str(self.rcon_port))
                changed = True
            if not config.get("rcon.password", ""):
                config.set_value("rcon.password", secrets.token_hex(16))
                changed = True
            if not config.get("broadcast-rcon-to-ops", ""):
                # Otherwise every command this app sends is shown to all players.
                config.set_value("broadcast-rcon-to-ops", "false")
                changed = True
            if changed:
                config.save()
            self._restrict_rcon_to_loopback(config.get_int("rcon.port", 0) or self.rcon_port)
        except Exception:
            # A new server only writes its properties file during the first run. RCON then
            # works from the second start.
            pass

    def _restrict_rcon_to_loopback(self, port: int) -> None:
        """Block the RCON port for every other machine.

        This app reaches RCON through the SSH connection, which arrives as 127.0.0.1. But RCON
        listens on the same address as the server, and that has to stay open for players. A
        firewall rule can close only this port. Windows does not apply firewall rules to
        loopback traffic, so a rule that blocks every remote address does not affect the SSH
        tunnel.

        Adding a rule needs Administrator rights, which the login account often lacks. That
        failure is reported to the user. The password on the port has 128 bits of randomness,
        so an open port is not an emergency, but the user should know about it.
        """
        if not port:
            return
        # -ErrorAction Stop makes a refused rule raise. The cmdlet would otherwise print an
        # error, carry on and count as a success.
        script = f"""$name = {ps_quote(self.firewall_rule)}
Remove-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue | Out-Null
New-NetFirewallRule -DisplayName $name -Direction Inbound -Action Block -Protocol TCP `
    -LocalPort {int(port)} -RemoteAddress Any -ErrorAction Stop | Out-Null"""
        try:
            ok = self.ops.run_script(self.host, script, timeout=30).ok
        except Exception:
            ok = False
        if not ok:
            self._warnings.append(
                _(
                    "The remote console port {port} on {host} could not be closed to the "
                    "network, because that needs an administrator account. It is guarded by a "
                    "long random password, but if {host} is reachable from the internet, "
                    "consider blocking port {port} on it yourself."
                ).format(port=int(port), host=self.host.name)
            )

    def _write_launcher(self, exec_args: list[str]) -> None:
        """The script that the task runs.

        cmd does the redirection and not .NET. With .NET, two asynchronous handlers would
        write stdout and stderr to one file in the order they happen to run, which mixes a
        stack trace with other lines.

        The script also replaces the FIFO that systemd gives a Linux server. It watches
        console.in and sends new lines to the process's stdin. Java servers normally use RCON,
        but for Bedrock this is the only way to send "stop" on Windows and have the world
        saved.
        """
        native_dir = self.ops.to_native(self.server_dir)
        native_log = self.ops.to_native(self.log_path)
        native_pid = self.ops.to_native(self.pid_path)
        native_stdin = self.ops.to_native(self.stdin_path)

        inner = " ".join(win_quote(a) for a in exec_args) + f" >> {win_quote(native_log)} 2>&1"

        script = f"""$ErrorActionPreference = 'Continue'
$dir = {ps_quote(native_dir)}
$pidFile = {ps_quote(native_pid)}
$inFile = {ps_quote(native_stdin)}
Set-Location -LiteralPath $dir

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $env:ComSpec
# With /s /c, cmd removes only the outer pair of quotes. The program path has quotes of its
# own, and no other form keeps those.
$psi.Arguments = '/s /c "' + {ps_quote(inner)} + '"'
$psi.WorkingDirectory = $dir
$psi.UseShellExecute = $false
$psi.CreateNoWindow = $true
$psi.RedirectStandardInput = $true

$proc = [System.Diagnostics.Process]::Start($psi)

$wanted = {ps_quote(ntpath.basename(self.ops.to_native(exec_args[0])))}
$javaPid = 0
$javaName = ''
for ($i = 0; $i -lt 150; $i++) {{
    if ($proc.HasExited) {{ break }}
    try {{
        $kids = @(Get-CimInstance Win32_Process -Filter ("ParentProcessId=" + $proc.Id) -ErrorAction SilentlyContinue)
    }} catch {{
        $kids = @()
    }}
    # Not always the first child. cmd also starts conhost.exe next to a console program,
    # and either of the two can come first.
    $match = @($kids | Where-Object {{ $_.Name -ieq $wanted }})
    if ($match.Count -eq 0) {{
        $match = @($kids | Where-Object {{ $_.Name -ine 'conhost.exe' }})
    }}
    if ($match.Count -gt 0) {{
        $javaPid = $match[0].ProcessId
        $javaName = $match[0].Name
        break
    }}
    Start-Sleep -Milliseconds 200
}}

# The file also gets the image name. Windows reuses pids quickly, and without a name to
# compare, the app could take another program with the same pid for the server.
$record = $proc.Id.ToString() + ' ' + $javaPid.ToString() + ' ' + $javaName
Set-Content -LiteralPath $pidFile -Value $record -Encoding ascii -Force

# Until the process ends, watch console.in and send new lines to it. The file is opened
# with FileShare.ReadWrite, so the app can add to it at the same time. $offset is how much
# has been sent already, so no command is sent twice.
$offset = 0
while (-not $proc.HasExited) {{
    try {{
        $share = [IO.FileShare]::ReadWrite
        $stream = [IO.File]::Open($inFile, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::Read, $share)
        try {{
            # start() empties the file, so a shorter file means a new run.
            if ($stream.Length -lt $offset) {{ $offset = 0 }}
            if ($stream.Length -gt $offset) {{
                $stream.Position = $offset
                $reader = New-Object IO.StreamReader($stream)
                $text = $reader.ReadToEnd()
                $offset = $stream.Length
                foreach ($line in ($text -split "`n")) {{
                    $typed = $line.TrimEnd("`r")
                    if ($typed -ne '') {{ $proc.StandardInput.WriteLine($typed) }}
                }}
                $proc.StandardInput.Flush()
            }}
        }} finally {{
            $stream.Dispose()
        }}
    }} catch {{
        # The file can be locked or missing for a moment. Try again on the next pass, because
        # the server is still running.
    }}
    Start-Sleep -Milliseconds 250
}}

$proc.WaitForExit()
Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
exit $proc.ExitCode
"""
        self.host.path(self.launcher_path).write_bytes(b"\xef\xbb\xbf" + script.encode("utf-8"))

    def _task_xml(self, description: str, at_startup: bool, interactive: bool = False) -> str:
        account = self.ops.account(self.host)
        arguments = (
            "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
            f'"{self.ops.to_native(self.launcher_path)}"'
        )
        trigger = "<BootTrigger><Enabled>true</Enabled></BootTrigger>" if at_startup else ""
        logon = "InteractiveToken" if interactive else "S4U"

        # PT0S means "no limit". The default is three days, after which the Task Scheduler
        # would kill the server.
        return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>Niksnaks-Hosting</Author>
    <Description>{xml_escape(description)}</Description>
  </RegistrationInfo>
  <Triggers>{trigger}</Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{xml_escape(account)}</UserId>
      <LogonType>{logon}</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>powershell.exe</Command>
      <Arguments>{xml_escape(arguments)}</Arguments>
      <WorkingDirectory>{xml_escape(self.ops.to_native(self.server_dir))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _split_csv(line: str) -> list[str]:
    """Parse tasklist /FO CSV, which quotes every field and escapes nothing."""
    fields: list[str] = []
    current: list[str] = []
    in_quotes = False
    for char in line:
        if char == '"':
            in_quotes = not in_quotes
        elif char == "," and not in_quotes:
            fields.append("".join(current))
            current = []
        else:
            current.append(char)
    fields.append("".join(current))
    return fields


def _hms_seconds(value: str) -> float:
    """Parse tasklist's CPU time, which looks like 0:01:23, or N/A when unknown."""
    parts = value.strip().split(":")
    if len(parts) != 3:
        return 0.0
    try:
        hours, minutes, seconds = (float(p) for p in parts)
    except ValueError:
        return 0.0
    return hours * 3600 + minutes * 60 + seconds
