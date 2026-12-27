import codecs
import locale
import os
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from niksnaks_hosting.shared.backend.config_manager import ConfigManager
from niksnaks_hosting.shared.backend.loader_launch import resolve_launch_args
from niksnaks_hosting.shared.core.events import EventEmitter
from niksnaks_hosting.shared.remote.ownership import (
    HEARTBEAT_SECONDS,
    other_owner,
    owner_on_this_machine,
)
from niksnaks_hosting.shared.utils import memory_limit
from niksnaks_hosting.shared.utils.constants import (
    CONSOLE_IN_FILE,
    CONSOLE_LOG_FILE,
    EDITION_JAVA,
    JAVA_MISSING_PROPERTY_DEFAULTS,
    LAUNCHER_PID_FILE,
    LOADER_FABRIC,
    ServerStatus,
    get_edition_display_name,
    get_loader_display_name,
    is_bedrock,
    normalize_edition,
    normalize_loader,
)
from niksnaks_hosting.shared.utils.subprocess_utils import hidden_subprocess_kwargs

LOG_HISTORY_LINES = 1000

# How often the folder's inbox is checked for a command from another computer, and how often
# an adopted server's log and process are checked. Each check costs one stat of a small file.
INBOX_POLL_SECONDS = 0.5
ADOPT_POLL_SECONDS = 2.0

# How much of an existing console.log to show for a server that was already running. The log
# of a server that has run for a week is too long to show in full.
ADOPT_TAIL_BYTES = 64 * 1024

# The names a Minecraft server process can have. Bedrock is its own binary. Java Edition runs
# in java on every platform, or in javaw on Windows.
SERVER_PROCESS_NAMES = ("java", "bedrock_server")

# One scan of the machine answers for every server and is kept for a short time. A sweep asks
# about each server in turn, and would otherwise walk every process once per server.
PID_SCAN_CACHE_SECONDS = 3.0

_pid_scan: tuple[float, dict[str, int]] = (0.0, {})
_pid_scan_lock = threading.Lock()


def _legacy_console_encoding() -> str:
    """The encoding of a server that does not write UTF-8: the system's code page.

    This is a Java server older than Java 18 on Windows, which writes the ANSI code page, such
    as cp1252. Newer Java servers and Bedrock write UTF-8. locale.getencoding() returns that
    code page even when Python itself runs in UTF-8 mode.
    """
    try:
        return codecs.lookup(locale.getencoding()).name
    except (LookupError, ValueError):
        return "utf-8"


_LEGACY_CONSOLE_ENCODING = _legacy_console_encoding()


def console_text(line: str) -> str:
    """Decode a line of server output, in whichever encoding the server wrote it.

    The pipe is read as UTF-8 with surrogateescape, so bytes that are not UTF-8 arrive as lone
    surrogates. Such a line is decoded again with the system's code page. A strict read raised
    an error, which ended the reader thread. The app then showed a running server as stopped,
    and nothing read its output any more.
    """
    if line.isascii():
        return line
    try:
        line.encode("utf-8")
        return line
    except UnicodeEncodeError:
        return line.encode("utf-8", "surrogateescape").decode(_LEGACY_CONSOLE_ENCODING, "replace")


def running_server_pids(fresh: bool = False) -> dict[str, int]:
    """The folders on this machine that have a Minecraft server running in them.

    The key is the folder's real path, so it does not matter who started the server. That can
    be another copy of this app, or a systemd unit written from another computer. The match is
    on the working directory, because the command line of such a process can be anything.
    """
    global _pid_scan
    with _pid_scan_lock:
        stamp, found = _pid_scan
        if not fresh and time.monotonic() - stamp < PID_SCAN_CACHE_SECONDS:
            return found

    import psutil

    mine = os.getpid()
    found = {}
    for process in psutil.process_iter(["pid", "name"]):
        try:
            if process.pid == mine:
                continue
            name = (process.info.get("name") or "").lower()
            if not name.startswith(SERVER_PROCESS_NAMES):
                continue
            cwd = process.cwd()
            if cwd:
                found.setdefault(os.path.realpath(cwd), process.pid)
        except Exception:
            # The process ended during the scan, or this account may not look at it.
            continue

    with _pid_scan_lock:
        _pid_scan = (time.monotonic(), found)
    return found


def forget_running_server_pids() -> None:
    """Drop the cached scan, so the next question scans again.

    Called when this app has just changed what is running. A scan from before a launch would
    say that the server it just started does not exist.
    """
    global _pid_scan
    with _pid_scan_lock:
        _pid_scan = (0.0, {})


def server_pid_in(server_dir: Path | str, fresh: bool = False) -> int:
    """The pid of a server running in *server_dir*, or 0 if there is none."""
    try:
        root = os.path.realpath(str(server_dir))
    except OSError:
        return 0
    return running_server_pids(fresh=fresh).get(root, 0)


def console_has_reader(inbox: Path) -> bool:
    """Whether something has this folder's inbox open for reading.

    A unit written here from another computer keeps console.in open as the server's stdin
    while the server runs. Opening a FIFO for writing works only while something reads it, and
    otherwise fails at once with ENXIO. So this says whether the server is up.

    The process table cannot say that under Flatpak. The sandbox has its own process
    namespace, in which a server started by systemd does not appear.
    """
    try:
        if not inbox.is_fifo():
            # A plain file is the inbox of a server that a copy of this app runs as a child
            # process. Opening it does not say whether anyone reads it.
            return False
        handle = os.open(str(inbox), os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        return False
    os.close(handle)
    return True


def console_is_live(server_dir: Path) -> str:
    """What runs a server in this folder that this app cannot see, or an empty string.

    Returns a phrase for the console. There are three signs in the folder. A unit started from
    another computer holds the inbox open, which console_has_reader checks. A Scheduled Task
    on Windows leaves the pid of a live launcher. Another copy of this app leaves its owner
    marker, which can be out of date, so it is checked last.
    """
    try:
        inbox = server_dir / CONSOLE_IN_FILE
        if inbox.is_fifo():
            return "started from another computer" if console_has_reader(inbox) else ""
    except OSError:
        return ""

    if launcher_is_watching(server_dir):
        return "started from another computer"

    owner = other_owner(server_dir)
    if owner is not None and owner.console:
        return f"started by {owner.label}"
    return ""


def launcher_is_watching(server_dir: Path) -> bool:
    """Whether a Windows launcher in this folder passes the inbox on to the server.

    Windows has no FIFO, so console_has_reader does not work there. A server started from
    another computer runs under the launcher of its Scheduled Task. The launcher watches
    console.in and writes its own pid in the folder while the server is up. If that pid is
    alive, a line in the inbox reaches the server.
    """
    try:
        record = (server_dir / LAUNCHER_PID_FILE).read_text(errors="replace").split()
    except (OSError, ValueError):
        return False
    if not record:
        return False
    try:
        wrapper = int(record[0])
    except ValueError:
        return False
    return pid_alive(wrapper)


def pid_alive(pid: int | None) -> bool:
    """Whether a process is still running. A zombie counts as ended.

    A server started by another copy of this app is that app's child, and stays in the process
    table as a zombie until that app reaps it. pid_exists() alone would then say that a server
    that has saved and exited is still running, and a stop would keep waiting.
    """
    if not pid:
        return False
    try:
        import psutil

        return psutil.Process(int(pid)).status() != psutil.STATUS_ZOMBIE
    except Exception:
        # Usually NoSuchProcess, which means it ended. Any other error, such as a process of
        # another account, says nothing either way. The caller only asks about a process it
        # has already seen.
        return False


def kill_pid(pid: int | None) -> None:
    if not pid:
        return
    try:
        import psutil

        psutil.Process(int(pid)).kill()
    except Exception:
        pass

# How long a server gets to save its world before it is killed. A vanilla world takes a second
# or two. A big modded one with a few hundred loaded chunks can take most of a minute.
STOP_GRACE_SECONDS = 120.0

class ServerProcess(EventEmitter):
    def __init__(
        self,
        server_dir: str,
        java_path: str,
        ram_mb: int = 2048,
        max_players: int = 20,
        jvm_args: str = "",
        loader_type: str = LOADER_FABRIC,
        edition: str = EDITION_JAVA,
        java_path_provider: Callable[[], str] | None = None,
        java_installer: Callable[[Callable[[float, str], None]], tuple[bool, str]] | None = None,
    ):
        super().__init__()
        self.server_dir = Path(server_dir)
        self.java_path = java_path
        self._java_path_provider = java_path_provider
        self._java_installer = java_installer
        # Identifies the Java download that a start is waiting for. A stop clears it, so the
        # server does not start once the download is done.
        self._java_download: object | None = None
        self._start_lock = threading.RLock()
        self.ram_mb = ram_mb
        self.max_players = max(1, int(max_players))
        self.jvm_args = jvm_args
        self.loader_type = normalize_loader(loader_type)
        self.edition = normalize_edition(edition)
        self.player_count = 0
        self._process: subprocess.Popen | None = None
        self._status = ServerStatus.STOPPED
        self._stdout_thread: threading.Thread | None = None
        self._pid: int | None = None
        self._memory_limit_job = None
        # The deque itself has the limit, so dropping the oldest line is O(1). A list would
        # shift a thousand entries for every line.
        self.log_history: deque[str] = deque(maxlen=LOG_HISTORY_LINES)
        # The output of this run, in the server's own folder. A copy of this app on another
        # computer can read it there.
        self._console_log = None
        self._console_lock = threading.Lock()
        self._console_share_open = False
        # Set when the server was already running and not started here. There is no pipe to
        # it, so its console and its stop go through files in the folder.
        self._adopted = False
        self._adopt_stop = threading.Event()
        # Adoption can be started by the thread that builds the process and by every state
        # sweep while the server looks stopped. Without a lock, one server could get two log
        # followers.
        self._adopt_lock = threading.Lock()

    @property
    def status(self) -> str:
        return self._status

    @status.setter
    def status(self, value: str):
        if self._status != value:
            self._status = value
            if value == ServerStatus.STOPPED:
                self._release_memory_limit()
                self._close_console_share()
            self.emit_on_main_thread("status-changed", value)

    def _ensure_server_properties(self) -> None:
        """Write the settings this app relies on into server.properties before the server reads
        it.

        Bedrock has to run with transport=nethernet. For Java, the keys whose Minecraft
        default differs from the app's are added when the file lacks them. Otherwise the
        server fills them in itself. Since 26.3 it sets white-list to "on", while the Connect
        tab read a missing key as off and showed the server as open.

        This never blocks a start. A file that cannot be read is left to the server.
        """
        try:
            if self.is_bedrock:
                from niksnaks_hosting.shared.backend.bedrock_manager import ensure_bedrock_properties

                settings = ensure_bedrock_properties(self.server_dir)
            else:
                settings = ConfigManager(self.server_dir).add_missing(JAVA_MISSING_PROPERTY_DEFAULTS)
        except Exception:
            return
        for setting in settings:
            self._emit_output(f"[Niksnaks-Hosting] Set {setting} in server.properties\n")

    def _release_memory_limit(self) -> None:
        if self._memory_limit_job is not None:
            memory_limit.release(self._memory_limit_job)
            self._memory_limit_job = None

    @property
    def pid(self) -> int | None:
        return self._pid

    @property
    def process(self) -> subprocess.Popen | None:
        return self._process

    @property
    def is_running(self) -> bool:
        return self._status in (ServerStatus.RUNNING, ServerStatus.STARTING)

    @property
    def is_active(self) -> bool:
        """Whether the server's process may still be up: starting, running or stopping.

        is_running turns false as soon as a stop is requested, but the server keeps writing
        its world until it exits. Code that changes the server's files, or that would leave
        the server behind, has to check this property.
        """
        return self._status in (ServerStatus.STARTING, ServerStatus.RUNNING, ServerStatus.STOPPING)

    @property
    def is_bedrock(self) -> bool:
        return is_bedrock(self.edition)

    @property
    def is_remote(self) -> bool:
        """True when the process is on another machine, so its pid means nothing here."""
        return False

    @property
    def command_echoes_back(self) -> bool:
        """Whether a command sent from here comes back in this server's output.

        The app that runs the server sends commands through a pipe, which does not show them,
        so the console view has to. A command that goes through the folder's inbox is typed in
        by the other app, which also writes it to the shared console. An echo here would show
        it twice.
        """
        return self._adopted

    def _build_bedrock_command(self) -> tuple[list[str], str]:
        from niksnaks_hosting.shared.backend.bedrock_manager import BedrockManager

        manager = BedrockManager()
        binary = manager.server_binary(self.server_dir)
        if binary:
            return [str(binary)], ""

        if manager.foreign_binary(self.server_dir):
            return [], (
                "This server's files were made for a different operating system. "
                "Open Properties and use the version button to install the Bedrock server files for this computer."
            )
        return [], "Bedrock server executable not found (reinstall the server files)"

    def start(self) -> bool:
        with self._start_lock:
            if self.is_running or self._attach_if_running_elsewhere():
                return False
            if not self.is_bedrock and self._java_path_provider:
                self.java_path = self._java_path_provider()
                if not self.java_path and self._java_installer:
                    self._java_download = object()
                    self.status = ServerStatus.STARTING
                    threading.Thread(
                        target=self._install_java_and_launch, args=(self._java_download,), daemon=True
                    ).start()
                    return True
            return self._launch()

    def _install_java_and_launch(self, download: object) -> None:
        self._emit_output("[Niksnaks-Hosting] The Java this server needs is missing, downloading it first...\n")
        reported = -1

        def report(fraction: float, text: str) -> None:
            nonlocal reported
            tenth = int(fraction * 10)
            if tenth != reported and self._java_download is download:
                reported = tenth
                self._emit_output(f"[Niksnaks-Hosting] {text}\n")

        ok, message = self._java_installer(report)
        with self._start_lock:
            if self._java_download is not download:
                return
            self._java_download = None
            if not ok:
                self._emit_output(f"[Niksnaks-Hosting] Error: {message}\n")
                self.status = ServerStatus.STOPPED
                self.emit_on_main_thread("java-download-failed")
                return
            self.java_path = self._java_path_provider()
            if not self._attach_if_running_elsewhere() and not self._launch():
                self.status = ServerStatus.STOPPED

    def _cancel_java_download(self) -> bool:
        with self._start_lock:
            if self._java_download is None:
                return False
            self._java_download = None
            self.status = ServerStatus.STOPPED
            self._emit_output("[Niksnaks-Hosting] Start cancelled.\n")
            return True

    def _attach_if_running_elsewhere(self) -> bool:
        # Two JVMs on one world folder corrupt it. Another copy of this app, or a unit written
        # from another computer, may already run a server in this folder. In that case attach
        # to it. The folder is checked as well as the process table, because a sandboxed app
        # cannot see a server that a unit started.
        if not server_pid_in(self.server_dir, fresh=True) and not console_is_live(self.server_dir):
            return False
        if self._status == ServerStatus.STARTING:
            self.status = ServerStatus.STOPPED
        self.adopt_running_state()
        return True

    def _launch(self) -> bool:
        self._adopted = False
        env = None

        if self.is_bedrock:
            cmd, launch_error = self._build_bedrock_command()
            if launch_error:
                self._emit_output(f"[Niksnaks-Hosting] Error: {launch_error}\n")
                return False

            from niksnaks_hosting.shared.backend.bedrock_manager import BedrockManager

            env = BedrockManager().launch_env(self.server_dir)

            # Bedrock has no -Xmx, so the operating system enforces the limit.
            cmd = memory_limit.wrap_command(cmd, self.ram_mb)
            start_message = (
                f"[Niksnaks-Hosting] Starting {get_edition_display_name(self.edition)} server "
                f"with a {self.ram_mb}MB memory limit...\n"
            )
        else:
            if not self.java_path:
                self._emit_output("[Niksnaks-Hosting] Error: No suitable Java runtime found\n")
                return False

            loader_args, launch_error = resolve_launch_args(self.server_dir, self.loader_type)
            if launch_error:
                self._emit_output(f"[Niksnaks-Hosting] Error: {launch_error}\n")
                return False

            cmd = [
                self.java_path,
                f"-Xmx{self.ram_mb}M",
                f"-Xms{self.ram_mb}M",
            ]
            if self.jvm_args:
                cmd.extend(self.jvm_args.split())
            cmd.extend(loader_args)

            loader_name = get_loader_display_name(self.loader_type)
            start_message = f"[Niksnaks-Hosting] Starting {loader_name} server with {self.ram_mb}MB RAM...\n"

        self._ensure_server_properties()

        self.status = ServerStatus.STARTING
        self.player_count = 0
        self._emit_players_changed()
        self._emit_output(start_message)
        self._emit_output(f"[Niksnaks-Hosting] Command: {' '.join(cmd)}\n")

        try:
            popen_kwargs = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "cwd": str(self.server_dir),
                "text": True,
                # Not the locale's encoding, which is cp1252 on Windows. The server's console
                # reads UTF-8, and Bedrock and Java 18+ write it. Bytes that are not UTF-8 are
                # passed on without an error. See console_text.
                "encoding": "utf-8",
                "errors": "surrogateescape",
                "bufsize": 1,
            }
            if env is not None:
                popen_kwargs["env"] = env
            popen_kwargs.update(hidden_subprocess_kwargs())

            self._process = subprocess.Popen(cmd, **popen_kwargs)
            self._pid = self._process.pid
            forget_running_server_pids()
            self._open_console_share()

            if self.is_bedrock:
                self._memory_limit_job = memory_limit.apply_to_process(self._pid, self.ram_mb)

            self._stdout_thread = threading.Thread(target=self._read_output, daemon=True)
            self._stdout_thread.start()

            return True

        except Exception as e:
            self._emit_output(f"[Niksnaks-Hosting] Failed to start server: {e}\n")
            self.status = ServerStatus.STOPPED
            return False

    def stop(self):
        if self._cancel_java_download():
            return
        if self._adopted:
            self._stop_adopted()
            return
        if not self.is_running or not self._process:
            return

        self.status = ServerStatus.STOPPING
        self._emit_output("[Niksnaks-Hosting] Sending stop command...\n")
        self.send_command("stop")

        def _wait_stop():
            try:
                # The same wait as every other stop. A big modded world can take most of a
                # minute to save, and killing it halfway loses chunks.
                self._process.wait(timeout=STOP_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                self._emit_output("[Niksnaks-Hosting] Server did not stop gracefully, killing...\n")
                self.kill()

            self._pid = None
            self.status = ServerStatus.STOPPED
            self._emit_output("[Niksnaks-Hosting] Server stopped.\n")

        threading.Thread(target=_wait_stop, daemon=True).start()

    def stop_and_wait(
        self,
        timeout: float = STOP_GRACE_SECONDS,
        on_wait: Callable[[float], None] | None = None,
    ) -> bool:
        """Stop the server and block until it has saved and exited.

        stop() returns at once and waits on a thread. Use this one when something has to
        happen *after* the world is on disk, such as a backup or quitting. It can take
        minutes, so call it from a worker thread.

        *on_wait* gets the seconds waited so far, every half second. Returns False if the
        server ignored the stop for *timeout* seconds and was killed.
        """
        if self._cancel_java_download():
            return True
        if self._adopted:
            return self._stop_adopted_and_wait(timeout=timeout, on_wait=on_wait)

        process = self._process
        if not self.is_active or not process:
            return True

        if self.is_running:
            self.status = ServerStatus.STOPPING
            self._emit_output("[Niksnaks-Hosting] Saving world and stopping...\n")

            # Bedrock has no save-all. Its stop command saves the world before it exits.
            if not self.is_bedrock:
                self.send_command("save-all flush")
            self.send_command("stop")
        # A stop is already in progress, from the Stop button or a restart, and the server is
        # still writing its world. Wait for it. Returning now would let the app quit, or a
        # backup start, during the save.

        started = time.monotonic()
        deadline = started + max(1.0, float(timeout))
        while process.poll() is None and time.monotonic() < deadline:
            if on_wait:
                on_wait(time.monotonic() - started)
            time.sleep(0.5)

        stopped_on_its_own = process.poll() is not None
        if not stopped_on_its_own:
            self._emit_output("[Niksnaks-Hosting] Server did not stop in time, killing...\n")
            try:
                process.kill()
                process.wait(timeout=5)
            except Exception:
                pass

        self._pid = None
        self.status = ServerStatus.STOPPED
        self.player_count = 0
        self._emit_players_changed()
        self._emit_output("[Niksnaks-Hosting] Server stopped.\n")
        return stopped_on_its_own

    def kill(self):
        if self._cancel_java_download():
            return
        if self._adopted:
            if not self._pid:
                # There is no process to signal, because it belongs to a unit outside this
                # app's sandbox. Say so and stop it normally. A force stop would do nothing
                # and still mark the server as off.
                self._emit_output(
                    "[Niksnaks-Hosting] This server was started from another computer, "
                    "so there is no process here to force. Sending a normal stop.\n"
                )
                self._stop_adopted()
                return
            self._emit_output("[Niksnaks-Hosting] Server killed.\n")
            kill_pid(self._pid)
            self._finish_adopted()
            return
        if self._process:
            try:
                self._process.kill()
                self._process.wait(timeout=5)
            except Exception:
                pass
            self._pid = None
            self.status = ServerStatus.STOPPED
            self.player_count = 0
            self._emit_players_changed()
            self._emit_output("[Niksnaks-Hosting] Server killed.\n")

    def detach(self) -> None:
        """Let go of a server without stopping it.

        A server on this computer needs nothing here. A server on another machine overrides
        this, to end the threads that follow it over SSH.
        """
        return

    def send_command(self, command: str):
        cmd = command.strip()
        if cmd.startswith("/"):
            cmd = cmd[1:]
        if not cmd:
            return

        if self._adopted:
            self._write_inbox(cmd)
            return

        if not self._process or not self._process.stdin:
            return

        try:
            self._process.stdin.write(cmd + "\n")
            self._process.stdin.flush()
        except (OSError, ValueError):
            # ValueError means the pipe was closed or the text cannot be encoded.
            pass

    def _read_output(self):
        try:
            for line in iter(self._process.stdout.readline, ""):
                try:
                    self._handle_output_line(console_text(line))
                except Exception:
                    # Keep reading after a line this app cannot handle. Nothing else empties
                    # the pipe, and once it is full the server hangs on its next write.
                    pass

        except Exception:
            pass
        finally:
            # The output ended, so the process has too. Reap it now, because a zombie looks
            # like a running server to this app's scan and to a copy of the app on another
            # computer.
            try:
                if self._process is not None:
                    self._process.wait(timeout=10)
            except Exception:
                pass
            forget_running_server_pids()

            if self._status != ServerStatus.STOPPED:
                self._pid = None
                self.status = ServerStatus.STOPPED
                self.player_count = 0
                self._emit_players_changed()
                self._emit_output("[Niksnaks-Hosting] Server process ended.\n")

    def _handle_output_line(self, line: str) -> None:
        if self._status == ServerStatus.STARTING and self._is_ready_line(line):
            self.status = ServerStatus.RUNNING

        self._update_player_count_from_output(line)

        self._emit_output(line)

    def _emit_output(self, text: str):
        self.log_history.append(text)
        self._write_console_log(text)
        self.emit_on_main_thread("output-received", text)

    def _emit_players_changed(self):
        self.emit_on_main_thread("players-changed", self.player_count, self.max_players)

    # ------------------------------------------------------- the folder's console
    # A server folder has its own console. console.log is the output of this run, and
    # console.in takes commands. The unit on a remote host uses the same two files, so a copy
    # of this app on another computer can read and control a server started here.

    @property
    def _console_log_path(self) -> Path:
        return self.server_dir / CONSOLE_LOG_FILE

    @property
    def _console_in_path(self) -> Path:
        return self.server_dir / CONSOLE_IN_FILE

    def _open_console_share(self) -> None:
        """Start this run's log and create the folder's inbox for commands."""
        try:
            self.server_dir.mkdir(parents=True, exist_ok=True)
            # Emptied for every run, as the remote unit does, so a later reader only sees this
            # run.
            self._console_log = self._console_log_path.open(
                "w", encoding="utf-8", errors="replace", buffering=1
            )
        except OSError:
            self._console_log = None

        inbox = self._console_in_path
        try:
            # A FIFO left by a unit that used to run this folder would block the open() below
            # forever. Remove whatever is there and make a plain file.
            inbox.unlink(missing_ok=True)
            inbox.touch()
        except OSError:
            self._console_share_open = self._console_log is not None
            return

        self._console_share_open = True
        self._adopt_stop.clear()
        self._claim_folder()
        threading.Thread(target=self._read_inbox, daemon=True).start()

    def _close_console_share(self) -> None:
        self._adopt_stop.set()
        if not self._console_share_open:
            # This object never opened the files, so it must not close or remove them. An
            # adopted server's files belong to whatever runs it.
            return
        self._console_share_open = False
        with self._console_lock:
            handle, self._console_log = self._console_log, None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        try:
            self._console_in_path.unlink(missing_ok=True)
        except OSError:
            pass
        self._release_folder()

    def _write_console_log(self, text: str) -> None:
        with self._console_lock:
            handle = self._console_log
            if handle is None:
                return
            try:
                handle.write(text)
            except (OSError, ValueError):
                # A full disk must not stop the server. The console on screen keeps working,
                # and only the file for other computers ends here.
                self._console_log = None

    def _read_inbox(self) -> None:
        """Send every line added to console.in to the running server.

        Another computer appends the line to the file over SFTP, and this passes it on to the
        server's stdin.
        """
        path = self._console_in_path
        offset = 0
        pending = ""
        last_claim = time.monotonic()
        while not self._adopt_stop.wait(INBOX_POLL_SECONDS):
            # This thread already wakes up on a timer, so it refreshes the folder's marker as
            # well.
            if time.monotonic() - last_claim >= HEARTBEAT_SECONDS:
                last_claim = time.monotonic()
                self._claim_folder()
            try:
                size = path.stat().st_size
            except OSError:
                # Somebody removed the file, so nothing more can arrive through it.
                return
            if size < offset:
                # A writer used > and not >>. Read again from the start.
                offset = 0
            if size == offset:
                continue
            try:
                with path.open("rb") as handle:
                    handle.seek(offset)
                    chunk = handle.read()
            except OSError:
                continue
            offset += len(chunk)
            pending += chunk.decode("utf-8", errors="replace")
            # Keep a partial last line for the next round, because the writer is not finished
            # with it.
            *lines, pending = pending.split("\n")
            for line in lines:
                text = line.strip()
                if not text:
                    continue
                # Echoed, so this console also shows the command that the other computer sent.
                self._emit_output(f"> {text}\n")
                self.send_command(text)

    def _write_inbox(self, line: str) -> None:
        """Send a command to whatever runs the server in this folder.

        A unit written from another computer holds console.in open as the process's stdin, so
        an added line goes straight to the server. A copy of this app that runs it as a child
        process watches the same file and types the line in.
        """
        path = self._console_in_path
        text = line.rstrip("\n") + "\n"
        try:
            if path.is_fifo():
                # Nothing empties a FIFO without a reader, and a normal open would block this
                # thread forever.
                handle = os.open(str(path), os.O_WRONLY | os.O_NONBLOCK)
                try:
                    os.write(handle, text.encode("utf-8"))
                finally:
                    os.close(handle)
            else:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(text)
        except OSError as e:
            self._emit_output(f"[Niksnaks-Hosting] Could not send the command: {e}\n")

    def _claim_folder(self) -> None:
        """Record in the folder that this app runs the server and reads its inbox.

        Other computers can read this. Without it they cannot tell an inbox that nobody reads
        from one that has not been read yet. A stop sent to an inbox that nobody reads ends
        with the server being killed.
        """
        try:
            from niksnaks_hosting.shared.remote.ownership import claim

            claim(self.server_dir, pid=int(self._pid or 0))
        except Exception:
            pass

    def _release_folder(self) -> None:
        try:
            from niksnaks_hosting.shared.remote.ownership import release

            release(self.server_dir)
        except Exception:
            pass

    def _console_reaches_server(self) -> bool:
        """Whether a line in this folder's inbox would reach the server.

        There are three ways. A systemd unit written here from another computer holds the
        inbox open as the process's stdin, and then it is a FIFO. A Scheduled Task on Windows
        runs a launcher that watches the file and keeps its pid in the folder. Otherwise a
        copy of this app runs the server and watches the file, which the owner marker says.

        The marker is checked last, because it stays for a few minutes after an app closes.
        Trusting an old one would make a stop wait the full time on a console that nobody
        reads and then kill the server.
        """
        try:
            if self._console_in_path.is_fifo():
                # A FIFO without a reader is left from a stopped unit, and a line written to
                # it goes nowhere.
                return console_has_reader(self._console_in_path)
        except OSError:
            pass
        if launcher_is_watching(self.server_dir):
            return True
        try:
            from niksnaks_hosting.shared.remote.ownership import console_is_watched

            return console_is_watched(self.server_dir)
        except Exception:
            return False

    # ------------------------------------------------------------------- adoption
    def adopt_running_state(self) -> None:
        """Attach to a server in this folder that this app did not start.

        Another copy of this app on this machine can have started it, or a copy on another
        computer through a systemd unit. The process runs on this machine and its console is
        in the folder, so it can be shown and controlled here.
        """
        if not self._adopt_lock.acquire(blocking=False):
            return
        try:
            self._adopt_running_state()
        finally:
            self._adopt_lock.release()

    def _adopt_running_state(self) -> None:
        if self.is_running:
            return
        if self._process is not None and self._process.poll() is None:
            return
        pid = server_pid_in(self.server_dir)
        # Either the process is visible, or only its traces in the folder are. The second is
        # normal for a server started from another computer, because its unit runs outside
        # this app's sandbox.
        runner = "" if pid else console_is_live(self.server_dir)
        if not pid and not runner:
            return

        self._adopted = True
        self._pid = pid or None
        self._adopt_stop.clear()
        self.status = ServerStatus.RUNNING
        if pid:
            self._emit_output(
                f"[Niksnaks-Hosting] This server is already running here as process {pid}, "
                "started by something else. Reading its console from the server folder.\n"
            )
        else:
            self._emit_output(
                f"[Niksnaks-Hosting] This server is already running here, {runner}. "
                "Reading its console from the server folder, and it can be stopped "
                "from here.\n"
            )
        threading.Thread(target=self._follow_console_log, daemon=True).start()
        threading.Thread(target=self._watch_adopted_server, daemon=True).start()

    def refresh_state(self) -> None:
        """Check again whether something else has started this server.

        A running server already has a thread that watches it. A stopped one does not, so
        without this check a server started from another computer would show as off until the
        app restarts.
        """
        if self._status != ServerStatus.STOPPED:
            return
        self.adopt_running_state()

    def _follow_console_log(self) -> None:
        """Follow the folder's log for a server this app did not start."""
        path = self._console_log_path
        try:
            offset = max(0, path.stat().st_size - ADOPT_TAIL_BYTES)
        except OSError:
            offset = 0
        skip_partial = offset > 0
        pending = ""
        while not self._adopt_stop.is_set():
            try:
                size = path.stat().st_size
            except OSError:
                # There is no log yet, for example for a Bedrock server started by an older
                # build. Keep checking, because it can appear at any time.
                if self._adopt_stop.wait(INBOX_POLL_SECONDS):
                    return
                continue
            if size < offset:
                offset = 0
            if size > offset:
                try:
                    with path.open("rb") as handle:
                        handle.seek(offset)
                        chunk = handle.read()
                except OSError:
                    chunk = b""
                offset += len(chunk)
                text = chunk.decode("utf-8", errors="replace")
                if skip_partial:
                    # A byte offset usually falls inside a line, so skip that half line.
                    skip_partial = False
                    _before, _sep, text = text.partition("\n")
                pending += text
                *lines, pending = pending.split("\n")
                for line in lines:
                    self._handle_adopted_line(line + "\n")
            if self._adopt_stop.wait(INBOX_POLL_SECONDS):
                return

    def _handle_adopted_line(self, line: str) -> None:
        self._update_player_count_from_output(line)
        self._emit_output(line)

    def _watch_adopted_server(self) -> None:
        """Watch for an adopted server to end. There is no process object to wait on."""
        while not self._adopt_stop.wait(ADOPT_POLL_SECONDS):
            if not self._adopted_alive():
                self._emit_output("[Niksnaks-Hosting] The server stopped.\n")
                self._finish_adopted()
                return

    def _adopted_alive(self) -> bool:
        """Whether the adopted server is still up, however it was found."""
        if self._pid:
            return pid_alive(self._pid)
        return bool(console_is_live(self.server_dir))

    def _stop_adopted(self) -> None:
        """Stop a server this app did not start, through the folder's console."""
        if not self._begin_adopted_stop():
            return
        threading.Thread(target=self._await_adopted_stop, daemon=True).start()

    def _begin_adopted_stop(self) -> bool:
        """Check that the stop can be delivered and announce it. Returns False if it cannot."""
        if not self._console_reaches_server():
            self._emit_output(
                "[Niksnaks-Hosting] Nothing is listening to this server's console, so a "
                "stop sent from here would not arrive. It was started by something that "
                "does not read the server folder, such as an older Niksnaks-Hosting or a "
                "script. Stop it where it was started, or use Force stop.\n"
            )
            return False

        self.status = ServerStatus.STOPPING
        self._emit_output("[Niksnaks-Hosting] Sending stop command...\n")
        return True

    def _await_adopted_stop(
        self,
        timeout: float = STOP_GRACE_SECONDS,
        on_wait: Callable[[float], None] | None = None,
    ) -> bool:
        """Send the stop and block until the world is on disk. Runs on a worker thread.

        Separate from _stop_adopted, because quitting has to wait for the save before it takes
        a backup, while the Stop button does not wait.
        """
        pid = self._pid
        if not self.is_bedrock:
            self.send_command("save-all flush")
        self.send_command("stop")

        started = time.monotonic()
        deadline = started + max(1.0, float(timeout))
        while time.monotonic() < deadline and self._adopted_alive():
            if on_wait:
                on_wait(time.monotonic() - started)
            time.sleep(0.5)

        stopped_on_its_own = not self._adopted_alive()
        if not stopped_on_its_own:
            if pid:
                self._emit_output("[Niksnaks-Hosting] Server did not stop in time, killing...\n")
                kill_pid(pid)
            else:
                # It is still up and this app cannot kill it. Say so and set the status back
                # to running, so the user can try again.
                self._emit_output(
                    "[Niksnaks-Hosting] The server has not stopped, and there is no "
                    "process here to force it. Stop it on the computer it was "
                    "started from.\n"
                )
                self.status = ServerStatus.RUNNING
                return False
        self._emit_output("[Niksnaks-Hosting] Server stopped.\n")
        self._finish_adopted()
        return stopped_on_its_own

    def _stop_adopted_and_wait(
        self,
        timeout: float = STOP_GRACE_SECONDS,
        on_wait: Callable[[float], None] | None = None,
    ) -> bool:
        """What closing the app does with a server here that it did not start.

        If a second copy of this app *on this computer* runs it, that copy saves and backs it
        up when it closes, so this one leaves it alone.

        If it was started from another computer over SSH, nobody here watches it, because that
        app leaves it running when it closes. The world is on this machine, so this app stops
        and saves it.
        """
        keeper = owner_on_this_machine(self.server_dir)
        if keeper is not None:
            self._emit_output(
                "[Niksnaks-Hosting] Leaving this server running: another copy of "
                f"Niksnaks-Hosting on this computer ({keeper.label}) is running it and "
                "will stop it when it closes.\n"
            )
            return True

        self._emit_output(
            "[Niksnaks-Hosting] This server was started from another computer, but it "
            "is running on this one. Saving and stopping it before closing.\n"
        )
        if not self._begin_adopted_stop():
            return False
        return self._await_adopted_stop(timeout=timeout, on_wait=on_wait)

    def _finish_adopted(self) -> None:
        self._adopt_stop.set()
        self._adopted = False
        self._pid = None
        self.player_count = 0
        self.status = ServerStatus.STOPPED
        self._emit_players_changed()


    def set_max_players(self, max_players: int):
        self.max_players = max(1, int(max_players))
        if self.player_count > self.max_players:
            self.player_count = self.max_players
        self._emit_players_changed()

    def _is_ready_line(self, line: str) -> bool:
        if self.is_bedrock:
            return "Server started." in line
        return "Done" in line and "For help" in line

    def _update_player_count_from_output(self, line: str):
        if self.is_bedrock:
            self._update_bedrock_player_count(line)
            return

        list_match = re.search(r"There are\s+(\d+)\s+of a max of\s+(\d+)\s+players online", line)
        if list_match:
            self.player_count = int(list_match.group(1))
            self.max_players = max(1, int(list_match.group(2)))
            self._emit_players_changed()
            return

        if " joined the game" in line:
            self.player_count = min(self.max_players, self.player_count + 1)
            self._emit_players_changed()
            return

        if " left the game" in line:
            self.player_count = max(0, self.player_count - 1)
            self._emit_players_changed()

    def _update_bedrock_player_count(self, line: str):
        list_match = re.search(r"There are\s+(\d+)/(\d+)\s+players online", line)
        if list_match:
            self.player_count = int(list_match.group(1))
            self.max_players = max(1, int(list_match.group(2)))
            self._emit_players_changed()
            return

        if "Player connected:" in line:
            self.player_count = min(self.max_players, self.player_count + 1)
            self._emit_players_changed()
            return

        if "Player disconnected:" in line:
            self.player_count = max(0, self.player_count - 1)
            self._emit_players_changed()
