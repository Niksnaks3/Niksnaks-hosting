"""The commands that differ between a Linux host and a Windows host.

SshHost objects are made at startup from hosts.json, before any connection, because the app
must start while hosts are switched off. The platform is unknown at that point, so SshHost
cannot have a subclass per platform. It gets one of the classes below on first connect, and
code that needs a platform's command asks that object.

A RemotePath is always POSIX, because SFTP is POSIX even on Windows. OpenSSH's SFTP server
returns /C:/Users/nik for a home folder. to_native() is used only where a path goes into a
command line.
"""

from __future__ import annotations

import re
import shlex
import uuid
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

from niksnaks_hosting.shared.remote.remote_service import RemoteService
from niksnaks_hosting.shared.remote.ssh_client import CommandResult, SshError

if TYPE_CHECKING:
    from niksnaks_hosting.shared.remote.host import SshHost

PLATFORM_POSIX = "posix"
PLATFORM_WINDOWS = "windows"

# Where the app puts its temporary scripts on a Windows host, relative to the login user's
# home, so no extra privileges are needed.
WINDOWS_SCRIPT_DIR = "niksnaks-hosting/tmp"

# Bedrock is published for x64 only. There is no ARM build for either platform.
BEDROCK_ARCHES = {"x86_64", "AMD64", "amd64", "x64"}


class HostOps(ABC):
    """Everything that differs per platform."""

    platform: str = PLATFORM_POSIX
    # Adoptium's name for this platform, and the name of its java binary.
    java_os_name: str = "linux"
    java_binary: str = "java"
    bedrock_binary: str = "bedrock_server"

    # ------------------------------------------------------------------- commands
    @abstractmethod
    def run(
        self, host: SshHost, args: list[str], timeout: float = 120.0, cwd: Any = None
    ) -> CommandResult: ...

    @abstractmethod
    def which(self, host: SshHost, program: str) -> str:
        """Where a program is, written for a command line. Empty if it is missing."""

    @abstractmethod
    def home(self, host: SshHost) -> str:
        """The login user's home folder, as a POSIX path."""

    # ---------------------------------------------------------------------- paths
    def to_native(self, path: Any) -> str:
        """A POSIX path, written the way this host's command line expects."""
        return str(path)

    # ------------------------------------------------------------------- transfer
    @abstractmethod
    def download_command(self, host: SshHost, url: str, dest: str, user_agent: str = "") -> str:
        """A command that downloads *url* to the POSIX path *dest*, for use with stream()."""

    def bedrock_command(self, server_dir: str, binary: str) -> list[str]:
        """How to launch the Bedrock server. On some platforms this needs more than its path."""
        return [binary]

    @abstractmethod
    def extract_archive(self, host: SshHost, archive: str, dest: str, timeout: float | None = None) -> CommandResult:
        """Unpack an archive into a folder. Both are POSIX paths."""

    def make_executable(self, host: SshHost, path: str) -> None:
        """Make files executable. Windows has no execute bit, so this does nothing there."""

    @abstractmethod
    def remove_tree(self, host: SshHost, path: str) -> None: ...

    @abstractmethod
    def merge_update(self, host: SshHost, work: str, root: str, keep: tuple[str, ...], timeout: float) -> CommandResult:
        """Move *work*/new into *root* file by file, and the files it replaces into *work*/old.

        Folders are merged, and a top-level name in *keep* that *root* already has is left
        alone. Exit status 0 means done. 1 means it failed and every move was undone. 2 means
        the undo failed too, and *work* has old files, so it has to stay.
        """

    # --------------------------------------------------------------- capabilities
    @abstractmethod
    def requirements(self, host: SshHost) -> list[str]:
        """What this host still needs before it can run a server. Empty means ready."""

    @abstractmethod
    def ensure_service_manager(self, host: SshHost) -> tuple[bool, str]:
        """Whether servers here keep running after the SSH session ends, and the reason if not."""

    @abstractmethod
    def service(self, host: SshHost, server_id: str, server_dir: str) -> RemoteService: ...

    def supports_bedrock(self, arch: str) -> bool:
        return arch in BEDROCK_ARCHES

    @abstractmethod
    def default_data_dir(self, host: SshHost) -> str:
        """Where a copy of this app on that machine keeps its data."""

    # ------------------------------------------------------------------ key login
    @abstractmethod
    def append_authorized_key(self, host: SshHost, public_line: str) -> None:
        """Add one key to the login user's authorized_keys, once."""

    def append_admin_authorized_key(self, host: SshHost, public_line: str) -> bool:
        """The second place a key may have to go. Only Windows has one, so this is False elsewhere."""
        return False

    @abstractmethod
    def revoke_authorized_key(self, host: SshHost, public_line: str) -> bool:
        """Remove this app's key from every place it was put."""


# ===========================================================================  POSIX
class PosixOps(HostOps):
    """Linux and the BSDs: systemd user units, a FIFO for stdin, POSIX paths.

    The commands here must stay byte for byte the same as before. A change could alter paths
    that are already saved in servers.json.
    """

    platform = PLATFORM_POSIX
    java_os_name = "linux"
    java_binary = "java"
    bedrock_binary = "bedrock_server"

    def run(
        self, host: SshHost, args: list[str], timeout: float = 120.0, cwd: Any = None
    ) -> CommandResult:
        command = shlex.join(args)
        if cwd:
            command = f"cd {shlex.quote(str(cwd))} && {command}"
        return host.connection.run(command, timeout=timeout)

    def which(self, host: SshHost, program: str) -> str:
        result = host.connection.run(
            f"sh -lc {shlex.quote(f'command -v {shlex.quote(program)} || true')}", timeout=20
        )
        text = result.stdout.strip()
        return text.splitlines()[0] if text else ""

    def home(self, host: SshHost) -> str:
        result = host.connection.run('printf %s "$HOME"', timeout=20)
        return result.stdout.strip() or f"/home/{host.credentials.username}"

    # ------------------------------------------------------------------- transfer
    def download_command(self, host: SshHost, url: str, dest: str, user_agent: str = "") -> str:
        if self.which(host, "curl"):
            agent = f"-A {shlex.quote(user_agent)} " if user_agent else ""
            return f"curl -fsSL --retry 2 {agent}-o {shlex.quote(dest)} {shlex.quote(url)}"
        if self.which(host, "wget"):
            agent = f"-U {shlex.quote(user_agent)} " if user_agent else ""
            return f"wget -q {agent}-O {shlex.quote(dest)} {shlex.quote(url)}"
        raise SshError(
            _(
                "{} has neither curl nor wget installed, so it cannot fetch server files. "
                "Install one of them and try again."
            ).format(host.name)
        )

    def extract_archive(self, host: SshHost, archive: str, dest: str, timeout: float | None = None) -> CommandResult:
        if archive.endswith(".zip"):
            return host.run(["unzip", "-oq", archive, "-d", dest], timeout=timeout or 600)
        return host.run(["tar", "-xzf", archive, "-C", dest, "--no-same-owner"], timeout=timeout or 600)

    def make_executable(self, host: SshHost, path: str) -> None:
        host.run(["chmod", "+x", path], timeout=20)

    def bedrock_command(self, server_dir: str, binary: str) -> list[str]:
        """Bedrock has its own shared libraries and looks for them in its folder.

        Without LD_LIBRARY_PATH the server exits at once with a linker error about libCrypto,
        which looks like a broken download.
        """
        return ["env", f"LD_LIBRARY_PATH={server_dir}", binary]

    def remove_tree(self, host: SshHost, path: str) -> None:
        host.run(["rm", "-rf", "--", path], timeout=300)

    def merge_update(self, host: SshHost, work: str, root: str, keep: tuple[str, ...], timeout: float) -> CommandResult:
        return host.run(["sh", "-c", _MERGE_UPDATE_SH, "sh", work, root, *keep], timeout=timeout)

    # --------------------------------------------------------------- capabilities
    def requirements(self, host: SshHost) -> list[str]:
        missing: list[str] = []
        if not self.which(host, "curl") and not self.which(host, "wget"):
            missing.append(_("curl or wget, to download server files"))
        if not self.which(host, "systemctl"):
            missing.append(_("systemd, to keep servers running after you disconnect"))
        if not self.which(host, "tar"):
            missing.append(_("tar, to unpack the Java runtime"))
        if not self.which(host, "unzip"):
            missing.append(_("unzip, to unpack modpacks"))
        return missing

    def ensure_service_manager(self, host: SshHost) -> tuple[bool, str]:
        from niksnaks_hosting.shared.remote.systemd_service import ensure_user_manager

        return ensure_user_manager(host)

    def service(self, host: SshHost, server_id: str, server_dir: str) -> RemoteService:
        from niksnaks_hosting.shared.remote.systemd_service import SystemdService

        return SystemdService(host, server_id, server_dir)

    def default_data_dir(self, host: SshHost) -> str:
        return f"{host.home}/.local/share/niksnaks-hosting"

    # ------------------------------------------------------------------ key login
    def append_authorized_key(self, host: SshHost, public_line: str) -> None:
        from niksnaks_hosting.shared.remote.key_auth import authorized_key_script

        result = host.run_shell(authorized_key_script(public_line), timeout=60)
        if not result.ok:
            raise SshError(
                _("Could not add the key to {}: {}").format(
                    host.name, result.output or _("exit status {}").format(result.exit_status)
                )
            )

    def revoke_authorized_key(self, host: SshHost, public_line: str) -> bool:
        from niksnaks_hosting.shared.remote.key_auth import revoke_key_script

        return host.run_shell(revoke_key_script(public_line), timeout=60).ok


# =========================================================================  Windows
class WindowsOps(HostOps):
    """Windows: Scheduled Tasks keep servers running, RCON takes console input, and PowerShell
    scripts handle anything with user data.

    There are two rules. Every command line starts with `cmd /c`, because OpenSSH for Windows
    uses whatever DefaultShell is set to, and in PowerShell %USERPROFILE% is plain text. And
    user data never goes into a command line. It goes into a PowerShell script that is written
    over SFTP and run as a file, which avoids quoting bugs.
    """

    platform = PLATFORM_WINDOWS
    java_os_name = "windows"
    java_binary = "java.exe"
    bedrock_binary = "bedrock_server.exe"

    # ---------------------------------------------------------------------- paths
    def to_native(self, path: Any) -> str:
        text = str(path)
        # SFTP writes a drive as /C:/Users/nik. A command line needs C:\Users\nik.
        if re.match(r"^/[A-Za-z]:", text):
            text = text[1:]
        return text.replace("/", "\\")

    # ------------------------------------------------------------------- commands
    def run(
        self, host: SshHost, args: list[str], timeout: float = 120.0, cwd: Any = None
    ) -> CommandResult:
        """Run a program with exactly these arguments, and collect its output.

        This does not use `& 'prog' 'arg'`. PowerShell then builds the command line itself,
        and 5.1 does not escape a double quote inside an argument, so the program receives it
        without the quotes. 7.3 changed this again, so no form is right on every version.
        Passing .NET a command line that is quoted by the C runtime's rules works on all of
        them.
        """
        if not args:
            return CommandResult(0, "", "")

        from niksnaks_hosting.shared.remote.windows_task_service import win_quote

        command_line = " ".join(win_quote(a) for a in args[1:])
        location = f"$psi.WorkingDirectory = {ps_quote(self.to_native(cwd))}\n" if cwd else ""

        body = f"""$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = {ps_quote(self.to_native(args[0]))}
$psi.Arguments = {ps_quote(command_line)}
{location}$psi.UseShellExecute = $false
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$psi.CreateNoWindow = $true
$proc = [System.Diagnostics.Process]::Start($psi)
# Read both streams at the same time. Reading them one after the other deadlocks when a
# program fills the pipe that is not being read, as a Forge installer does.
$outTask = $proc.StandardOutput.ReadToEndAsync()
$errTask = $proc.StandardError.ReadToEndAsync()
$proc.WaitForExit()
[Console]::Out.Write($outTask.GetAwaiter().GetResult())
[Console]::Error.Write($errTask.GetAwaiter().GetResult())
exit $proc.ExitCode"""
        return self.run_script(host, body, timeout=timeout)

    def which(self, host: SshHost, program: str) -> str:
        # Only called with names from this app, so no user data goes into the command.
        safe = re.sub(r"[^A-Za-z0-9_.-]", "", program)
        if not safe:
            return ""
        result = host.connection.run(f"cmd /c where {safe} 2>NUL", timeout=20)
        for line in result.stdout.splitlines():
            found = line.strip()
            if found:
                return found
        return ""

    def home(self, host: SshHost) -> str:
        # Ask the SFTP server and not a shell, because every RemotePath on this host is built
        # from this path. OpenSSH returns /C:/Users/nik.
        try:
            return host.fs.normalize(".")
        except Exception:
            return f"/C:/Users/{host.credentials.username}"

    def account(self, host: SshHost) -> str:
        """The login account as Windows writes it, MACHINE\\user, asked for once.

        A Scheduled Task must name the account it runs as. The bare user name is not enough,
        because a local and a domain account can have the same one. Registering the wrong
        account fails without a useful message.
        """
        cached = getattr(host, "_windows_account", "")
        if cached:
            return str(cached)
        try:
            result = host.connection.run("cmd /c whoami", timeout=20)
            name = result.stdout.strip().splitlines()[0].strip() if result.stdout.strip() else ""
        except Exception:
            name = ""
        name = name or host.credentials.username
        host._windows_account = name
        return name

    # ------------------------------------------------------------- script running
    def script_dir(self, host: SshHost) -> str:
        return f"{host.home}/{WINDOWS_SCRIPT_DIR}"

    def run_script(self, host: SshHost, body: str, timeout: float = 120.0) -> CommandResult:
        """Write a PowerShell script over SFTP, run it, then delete it.

        Paths with spaces, ampersands and percent signs work in a file without extra quoting.
        The first lines of the script turn a missing program into exit status 127, the same as
        a POSIX shell, so callers can check for it on both platforms.
        """
        folder = self.script_dir(host)
        host.path(folder).mkdir(parents=True, exist_ok=True)
        remote = f"{folder}/run-{uuid.uuid4().hex[:12]}.ps1"

        script = _POWERSHELL_PREAMBLE + body + "\n" + _POWERSHELL_EPILOGUE
        # UTF-8 with a BOM. PowerShell 5.1 reads a file without one in the system codepage,
        # which breaks any non-ASCII path in it.
        host.path(remote).write_bytes(b"\xef\xbb\xbf" + script.encode("utf-8"))

        command = (
            "cmd /c powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass "
            f'-File "{self.to_native(remote)}"'
        )
        try:
            return host.connection.run(command, timeout=timeout)
        finally:
            try:
                host.path(remote).unlink(missing_ok=True)
            except Exception:
                pass

    def open_script_stream(self, host: SshHost, body: str) -> Any:
        """The same, for output that arrives over time. The script stays on the host.

        It is still in use when this call returns, so it cannot be deleted here. The next
        start removes old ones.
        """
        folder = self.script_dir(host)
        host.path(folder).mkdir(parents=True, exist_ok=True)
        remote = f"{folder}/stream-{uuid.uuid4().hex[:12]}.ps1"
        script = _POWERSHELL_PREAMBLE + body + "\n" + _POWERSHELL_EPILOGUE
        host.path(remote).write_bytes(b"\xef\xbb\xbf" + script.encode("utf-8"))
        return host.connection.open_stream(
            "cmd /c powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass "
            f'-File "{self.to_native(remote)}"'
        )

    def sweep_scripts(self, host: SshHost, keep: int = 40) -> None:
        """Delete old scripts that could not be deleted right after use, and keep the newest of
        each kind.

        A "stream-" script is still in use after the call that wrote it, because a console or
        a download reads from the channel it started. The same goes for a "get-" script.
        download_command only returns a command line and does not know when the transfer ends.
        """
        try:
            folder = host.path(self.script_dir(host))
            all_entries = list(folder.iterdir())
            for prefix in ("stream-", "get-"):
                entries = sorted(
                    (p for p in all_entries if p.name.startswith(prefix)),
                    key=lambda p: p.name,
                )
                for stale in entries[:-keep] if len(entries) > keep else []:
                    stale.unlink(missing_ok=True)
        except Exception:
            pass

    # ------------------------------------------------------------------- transfer
    def download_command(self, host: SshHost, url: str, dest: str, user_agent: str = "") -> str:
        """curl.exe comes with Windows 10 1803 and later. Older versions use .NET."""
        # The caller runs the returned command line on its own channel, after this call. So
        # old scripts are cleaned up here, before that download starts.
        self.sweep_scripts(host)
        folder = self.script_dir(host)
        host.path(folder).mkdir(parents=True, exist_ok=True)
        remote = f"{folder}/get-{uuid.uuid4().hex[:12]}.ps1"

        body = f"""$url = {ps_quote(url)}
$dest = {ps_quote(self.to_native(dest))}
$agent = {ps_quote(user_agent)}
$code = 1
try {{
    if ($agent) {{
        & curl.exe -fsSL --retry 2 -A $agent -o $dest $url
    }} else {{
        & curl.exe -fsSL --retry 2 -o $dest $url
    }}
    $code = $LASTEXITCODE
}} catch {{
    $code = 1
}}
if ($code -ne 0) {{
    $ProgressPreference = 'SilentlyContinue'
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    if ($agent) {{
        Invoke-WebRequest -Uri $url -OutFile $dest -UseBasicParsing -UserAgent $agent
    }} else {{
        Invoke-WebRequest -Uri $url -OutFile $dest -UseBasicParsing
    }}
    # The fallback throws when it fails, so here it has worked. $LASTEXITCODE still has the
    # status of the failed first attempt, and the epilogue would exit with that.
    $global:LASTEXITCODE = 0
}}"""
        host.path(remote).write_bytes(
            b"\xef\xbb\xbf" + (_POWERSHELL_PREAMBLE + body + "\n" + _POWERSHELL_EPILOGUE).encode("utf-8")
        )
        return (
            "cmd /c powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass "
            f'-File "{self.to_native(remote)}"'
        )

    def extract_archive(self, host: SshHost, archive: str, dest: str, timeout: float | None = None) -> CommandResult:
        """bsdtar reads both zip and tar.gz, and comes with Windows 10 1803 and later."""
        body = f"""$archive = {ps_quote(self.to_native(archive))}
$dest = {ps_quote(self.to_native(dest))}
$code = 1
try {{
    & tar.exe -xf $archive -C $dest
    $code = $LASTEXITCODE
}} catch {{
    $code = 1
}}
if ($code -ne 0) {{
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($archive, $dest)
    # Clear the status of the failed first attempt, as in download_command. Otherwise the
    # epilogue reports the archive as unreadable.
    $global:LASTEXITCODE = 0
}}"""
        return self.run_script(host, body, timeout=timeout or 900)

    def remove_tree(self, host: SshHost, path: str) -> None:
        body = (
            f"$target = {ps_quote(self.to_native(path))}\n"
            "if (Test-Path -LiteralPath $target) { "
            "Remove-Item -LiteralPath $target -Recurse -Force -ErrorAction SilentlyContinue }"
        )
        self.run_script(host, body, timeout=300)

    def merge_update(self, host: SshHost, work: str, root: str, keep: tuple[str, ...], timeout: float) -> CommandResult:
        body = _merge_update_body(self.to_native(work), self.to_native(root), keep)
        return self.run_script(host, body, timeout=timeout)

    # --------------------------------------------------------------- capabilities
    def requirements(self, host: SshHost) -> list[str]:
        missing: list[str] = []
        if not self.which(host, "powershell"):
            missing.append(_("Windows PowerShell, which this app uses to run everything else"))
        if not self.which(host, "schtasks"):
            missing.append(_("the Task Scheduler, to keep servers running after you disconnect"))
        # curl.exe is not required, because download_command uses Invoke-WebRequest without
        # it. PowerShell is enough, and that is checked above.
        return missing

    def ensure_service_manager(self, host: SshHost) -> tuple[bool, str]:
        if not self.which(host, "schtasks"):
            return False, _(
                "{} has no Task Scheduler, so servers could not be kept running there."
            ).format(host.name)
        return True, ""

    def service(self, host: SshHost, server_id: str, server_dir: str) -> RemoteService:
        from niksnaks_hosting.shared.remote.windows_task_service import WindowsTaskService

        return WindowsTaskService(host, server_id, server_dir)

    def default_data_dir(self, host: SshHost) -> str:
        return f"{host.home}/AppData/Local/Niksnaks-Hosting"

    # ------------------------------------------------------------------ key login
    def append_authorized_key(self, host: SshHost, public_line: str) -> None:
        result = self.run_script(host, _authorized_key_body(public_line, admin=False), timeout=60)
        if not result.ok:
            raise SshError(
                _("Could not add the key to {}: {}").format(
                    host.name, result.output or _("exit status {}").format(result.exit_status)
                )
            )

    def append_admin_authorized_key(self, host: SshHost, public_line: str) -> bool:
        """The file where OpenSSH on Windows looks for administrators' keys.

        The default sshd_config ends with a Match Group administrators block that points at
        C:\\ProgramData\\ssh\\administrators_authorized_keys. For those accounts the file in
        the profile is ignored. The ACLs of this file are set by SID, because the
        Administrators group has another name on a localised Windows.
        """
        check = self.run_script(host, _ADMIN_CHECK_BODY, timeout=30)
        if "admin" not in check.stdout.lower():
            return False
        return self.run_script(host, _authorized_key_body(public_line, admin=True), timeout=60).ok

    def revoke_authorized_key(self, host: SshHost, public_line: str) -> bool:
        return self.run_script(host, _revoke_key_body(public_line), timeout=60).ok


# ==================================================================  PowerShell bits
# PowerShell 7.3 has a preference that turns a failing native command into a terminating
# error. It is switched off, or a server that writes a warning to stderr would look like a
# failure. A missing program still raises, and is reported as 127 to match a POSIX shell.
_POWERSHELL_PREAMBLE = """$ErrorActionPreference = 'Continue'
if (Test-Path variable:PSNativeCommandUseErrorActionPreference) {
    $PSNativeCommandUseErrorActionPreference = $false
}
$global:LASTEXITCODE = 0
try {
"""

_POWERSHELL_EPILOGUE = """}
catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 127
}
if ($null -eq $LASTEXITCODE) { exit 0 }
exit $LASTEXITCODE
"""


def ps_quote(value: Any) -> str:
    """A PowerShell literal in single quotes. Only a quote inside it needs escaping."""
    return "'" + str(value).replace("'", "''") + "'"


_ADMIN_CHECK_BODY = """$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($id)
if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Output 'admin'
} elseif ($id.Groups.Value -contains 'S-1-5-32-544') {
    Write-Output 'admin'
} else {
    Write-Output 'user'
}"""


_UTF8_NO_BOM = "(New-Object System.Text.UTF8Encoding($false))"


def _authorized_key_body(public_line: str, admin: bool) -> str:
    """Add one key, once, to a file that sshd reads.

    Every write uses [System.IO.File] with UTF-8 without a BOM. In PowerShell 5.1, > and
    Out-File write UTF-16LE and Add-Content uses the system codepage. sshd ignores an
    authorized_keys file that starts with a BOM and does not say so. -Encoding ascii has no
    BOM, but Get-Content then replaces every non-ASCII character with '?'. This function reads
    the file and writes it back, so that would damage an existing key with such a character in
    its comment.

    Reading, checking and writing happen in one call, so two runs cannot both add the key.
    """
    if admin:
        target = "($env:ProgramData + '\\ssh\\administrators_authorized_keys')"
        acl = """& icacls "$file" /inheritance:r /grant "*S-1-5-32-544:F" /grant "*S-1-5-18:F" | Out-Null"""
    else:
        target = "($env:USERPROFILE + '\\.ssh\\authorized_keys')"
        acl = ""

    return f"""$key = {ps_quote(public_line)}
$file = {target}
$dir = Split-Path -Parent $file
if (-not (Test-Path -LiteralPath $dir)) {{ New-Item -ItemType Directory -Path $dir -Force | Out-Null }}
$lines = @()
if (Test-Path -LiteralPath $file) {{
    $lines = @([IO.File]::ReadAllLines($file))
}}
if ($lines -notcontains $key) {{
    $lines = @($lines | Where-Object {{ $_ -ne '' }}) + $key
    [IO.File]::WriteAllLines($file, $lines, {_UTF8_NO_BOM})
}}
{acl}"""


def _revoke_key_body(public_line: str) -> str:
    """Remove the key from both files it can be in.

    Each element of the list has parentheses, because in PowerShell the comma binds tighter
    than +. Without them, "a" + $x, $y + "b" is one string and not two paths. The loop then
    runs once with a file name that does not exist, and that gives no error, because a missing
    file is normal here.

    Reads and writes UTF-8 without a BOM like _authorized_key_body, so the other keys in the
    file stay intact.
    """
    return f"""$key = {ps_quote(public_line)}
$files = @(($env:USERPROFILE + '\\.ssh\\authorized_keys'), ($env:ProgramData + '\\ssh\\administrators_authorized_keys'))
foreach ($file in $files) {{
    if (Test-Path -LiteralPath $file) {{
        $lines = @([IO.File]::ReadAllLines($file))
        if ($lines -contains $key) {{
            $kept = @($lines | Where-Object {{ $_ -ne $key }})
            [IO.File]::WriteAllLines($file, $kept, {_UTF8_NO_BOM})
        }}
    }}
}}"""


# ===================================================================  update merge
# Run as: sh -c SCRIPT sh WORK ROOT [KEEP...]. See HostOps.merge_update. The undo uses the
# listing made at the start and the place where each entry is now. It needs no log during the
# moves, which a full disk could cut short.
_MERGE_UPDATE_SH = r"""set -u
# A dropped connection must not stop the moves halfway.
trap "" HUP PIPE
work=$1 root=$2
shift 2
nl='
'
keep=$nl
for name in "$@"; do keep=$keep$name$nl; done
cd "$work" || exit 1
if [ -n "$(find new -name "*$nl*")" ]; then
    echo "A file name in the package has a line break in it." >&2
    exit 1
fi
list=$(cd new && find . ! -name . -print) || exit 1
IFS=$nl
set -f

kept() {
    case $keep in *"$nl$1$nl"*) return 0 ;; esac
    return 1
}

undo() {
    status=0
    for rel in $list; do
        rel=${rel#./}
        if [ ! -e "new/$rel" ] && [ ! -L "new/$rel" ]; then
            mv -f -- "$root/$rel" "new/$rel" || { status=1; continue; }
        fi
        if [ ! -d "new/$rel" ] && { [ -e "old/$rel" ] || [ -L "old/$rel" ]; }; then
            mv -f -- "old/$rel" "$root/$rel" || status=1
        fi
    done
    return $status
}

fail() {
    undo || exit 2
    rm -rf -- "$work"
    exit 1
}

for rel in $list; do
    rel=${rel#./}
    src=new/$rel
    dest=$root/$rel
    if [ ! -e "$src" ] && [ ! -L "$src" ]; then
        continue
    elif [ ! -e "$dest" ] && [ ! -L "$dest" ]; then
        mv -f -- "$src" "$dest" || fail
    elif [ "$rel" = "${rel#*/}" ] && kept "$rel"; then
        continue
    elif [ -d "$src" ] && [ -d "$dest" ]; then
        continue
    elif [ -d "$src" ] || [ -d "$dest" ]; then
        printf '%s is in the way of the new server files\n' "$dest" >&2
        fail
    else
        case $rel in
            */*) stash=old/${rel%/*} ;;
            *) stash=old ;;
        esac
        [ -d "$stash" ] || mkdir -p -- "$stash" || fail
        mv -f -- "$dest" "old/$rel" || fail
        mv -f -- "$src" "$dest" || fail
    fi
done
rm -rf -- "$work"
exit 0
"""


def _merge_update_body(work: str, root: str, keep: tuple[str, ...]) -> str:
    names = ", ".join(ps_quote(name) for name in keep)
    return f"""$work = {ps_quote(work)}
$root = {ps_quote(root)}
$keep = @({names})
$moved = New-Object 'System.Collections.Generic.List[object]'

function Test-Entry([string]$path) {{
    [IO.File]::Exists($path) -or [IO.Directory]::Exists($path)
}}

function Move-Entry([string]$source, [string]$target) {{
    if ([IO.Directory]::Exists($source)) {{
        [IO.Directory]::Move($source, $target)
    }} else {{
        [IO.File]::Move($source, $target)
    }}
}}

function Merge-Folder([string]$from, [string]$into, [string]$stash, [bool]$top) {{
    foreach ($item in ([IO.Directory]::GetFileSystemEntries($from) | Sort-Object)) {{
        $name = [IO.Path]::GetFileName($item)
        $target = [IO.Path]::Combine($into, $name)
        if (-not (Test-Entry $target)) {{
            Move-Entry $item $target
            $moved.Add(@($item, $target))
        }} elseif ($top -and ($keep -contains $name)) {{
            continue
        }} elseif ([IO.Directory]::Exists($item) -and [IO.Directory]::Exists($target)) {{
            Merge-Folder $item $target ([IO.Path]::Combine($stash, $name)) $false
        }} elseif ([IO.Directory]::Exists($item) -or [IO.Directory]::Exists($target)) {{
            throw "$target is in the way of the new server files"
        }} else {{
            [void][IO.Directory]::CreateDirectory($stash)
            $old = [IO.Path]::Combine($stash, $name)
            Move-Entry $target $old
            $moved.Add(@($target, $old))
            Move-Entry $item $target
            $moved.Add(@($item, $target))
        }}
    }}
}}

try {{
    Merge-Folder ([IO.Path]::Combine($work, 'new')) $root ([IO.Path]::Combine($work, 'old')) $true
}} catch {{
    $problem = $_.Exception
    while ($problem.InnerException) {{ $problem = $problem.InnerException }}
    [Console]::Error.WriteLine($problem.Message)
    $undone = $true
    for ($i = $moved.Count - 1; $i -ge 0; $i--) {{
        try {{
            Move-Entry $moved[$i][1] $moved[$i][0]
        }} catch {{
            [Console]::Error.WriteLine($_.Exception.Message)
            $undone = $false
        }}
    }}
    if (-not $undone) {{ exit 2 }}
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    exit 1
}}
Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue"""


# ======================================================================  detection
_POSIX_OPS = PosixOps()
_WINDOWS_OPS = WindowsOps()


def make_ops(platform: str) -> HostOps:
    return _WINDOWS_OPS if platform == PLATFORM_WINDOWS else _POSIX_OPS


def detect_platform(host: SshHost) -> tuple[str, str]:
    """Work out what platform the host runs, starting with the cheapest check.

    This uses host.connection directly and never host.run. host.run asks ops, and choosing ops
    is what this function does, so that would hang.
    """
    banner = host.connection.server_banner.lower()
    if "windows" in banner:
        found = _probe_windows(host)
        if found:
            return found
        return PLATFORM_WINDOWS, "AMD64"

    try:
        result = host.connection.run("uname -sm", timeout=20)
    except Exception:
        result = CommandResult(1, "", "")

    text = result.stdout.strip()
    if result.ok and text:
        system, _sep, machine = text.partition(" ")
        # Git for Windows and Cygwin both answer uname, but the machine is Windows and has no
        # systemd.
        if any(marker in system.upper() for marker in ("MINGW", "MSYS", "CYGWIN")):
            return PLATFORM_WINDOWS, machine.strip() or "AMD64"
        return PLATFORM_POSIX, machine.strip() or "x86_64"

    found = _probe_windows(host)
    if found:
        return found
    return PLATFORM_POSIX, "x86_64"


def _probe_windows(host: SshHost) -> tuple[str, str] | None:
    try:
        result = host.connection.run('cmd /c "ver & echo %PROCESSOR_ARCHITECTURE%"', timeout=20)
    except Exception:
        return None
    text = result.stdout
    if "windows" not in text.lower():
        return None
    arch = ""
    for line in reversed(text.splitlines()):
        candidate = line.strip()
        if candidate and "%" not in candidate and " " not in candidate:
            arch = candidate
            break
    return PLATFORM_WINDOWS, arch or "AMD64"
