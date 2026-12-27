from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from niksnaks_hosting.shared.backend.loader_launch import resolve_launch_args
from niksnaks_hosting.shared.backend.server_process import ServerProcess
from niksnaks_hosting.shared.remote.ownership import HEARTBEAT_SECONDS
from niksnaks_hosting.shared.remote.remote_service import STOP_GRACE_SECONDS
from niksnaks_hosting.shared.utils.constants import (
    EDITION_JAVA,
    LOADER_FABRIC,
    ServerStatus,
    get_edition_display_name,
    get_loader_display_name,
)

if TYPE_CHECKING:
    from niksnaks_hosting.shared.remote.host import SshHost

# How often the unit is asked whether it is still up. Console output has its own stream, so
# this only has to notice a server that stopped without printing anything.
STATE_POLL_SECONDS = 5.0

# How often the app checks whether a server it did not start has stopped after a stop. Each
# check is an SSH round trip, so this is slower than for a local server.
FOREIGN_STOP_POLL_SECONDS = 2.0

# How much of an existing console.log to replay for a server that was already running. The log
# of a server that has run for a week is too long to show in full.
ADOPT_TAIL_LINES = 500


class RemoteServerProcess(ServerProcess):
    """A server on another machine, with the same interface as a local one.

    The console view, the player counter and the sidebar use the same code for both. This
    class only overrides how the process starts and stops, how a command reaches it and where
    its output comes from. host.ops decides between systemd and the Task Scheduler.
    """

    def __init__(
        self,
        host: SshHost,
        server_id: str,
        server_dir: str,
        java_path: str,
        ram_mb: int = 2048,
        max_players: int = 20,
        jvm_args: str = "",
        loader_type: str = LOADER_FABRIC,
        edition: str = EDITION_JAVA,
        description: str = "",
        java_path_provider: Callable[[], str] | None = None,
    ) -> None:
        super().__init__(
            server_dir=".",
            java_path=java_path,
            ram_mb=ram_mb,
            max_players=max_players,
            jvm_args=jvm_args,
            loader_type=loader_type,
            edition=edition,
        )
        self.host = host
        self.server_id = server_id
        # The base class made this a Path. It is a folder on the host, so set it again.
        self.server_dir = host.path(server_dir)
        self.description = description or f"Minecraft server {server_id}"
        # Finding Java on the host takes an SSH round trip and is only needed at start. As a
        # callable, it keeps the constructor off the network.
        self._java_path_provider = java_path_provider
        self._service = None
        self._service_lock = threading.Lock()
        self._console_channel = None
        self._console_thread: threading.Thread | None = None
        self._watch_thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._last_heartbeat = 0.0
        # Set when the running process was found and not started by this class. It has no unit
        # or task of ours, so the app checks its pid on the host.
        self._foreign = False
        # Set when the host could not be reached, so the app can say that and does not show
        # the server as switched off.
        self.host_unreachable = False
        self._unreachable_said = ""

    # ------------------------------------------------------------------ identity
    @property
    def service(self):
        """The systemd or Task Scheduler service for this server, made on first use.

        Finding out which one can require an SSH round trip, and __init__ runs on the main
        thread, so it is not done there.
        """
        with self._service_lock:
            if self._service is None:
                self._service = self.host.ops.service(self.host, self.server_id, str(self.server_dir))
            return self._service

    @property
    def is_remote(self) -> bool:
        return True

    @property
    def pid(self) -> int | None:
        return self._pid

    @property
    def process(self):
        # There is no local process object, so no code may expect one.
        return None

    @property
    def command_echoes_back(self) -> bool:
        # Only for a server something else started. Its commands go through the folder's
        # inbox, and the app on the host writes them to the console log that is shown here.
        return self._foreign

    # -------------------------------------------------------------------- launch
    def _build_command(self) -> tuple[list[str], str]:
        ops = self.host.ops
        if self.is_bedrock:
            binary = ops.to_native(self.server_dir / ops.bedrock_binary)
            return ops.bedrock_command(ops.to_native(self.server_dir), binary), (
                f"[Niksnaks-Hosting] Starting {get_edition_display_name(self.edition)} server "
                f"on {self.host.name}...\n"
            )

        if not self.java_path and self._java_path_provider:
            try:
                self.java_path = self._java_path_provider()
            except Exception:
                self.java_path = ""
        if not self.java_path:
            return [], ""

        # A Windows host needs win_args.txt, because its classpath separator is ';'. With
        # unix_args.txt the whole classpath would be read as one path.
        loader_args, launch_error = resolve_launch_args(
            self.server_dir, self.loader_type, prefer_windows=ops.platform == "windows"
        )
        if launch_error:
            self._emit_output(f"[Niksnaks-Hosting] Error: {launch_error}\n")
            return [], ""

        command = [self.java_path, f"-Xmx{self.ram_mb}M", f"-Xms{self.ram_mb}M"]
        if self.jvm_args:
            command.extend(self.jvm_args.split())
        command.extend(loader_args)
        loader_name = get_loader_display_name(self.loader_type)
        return command, (
            f"[Niksnaks-Hosting] Starting {loader_name} server on {self.host.name} "
            f"with {self.ram_mb}MB RAM...\n"
        )

    def start(self) -> bool:
        """Ask the host to start the server. Only the status change happens on this thread.

        A start over SSH takes about six round trips, such as reading the loader's args file,
        looking for a running process, writing the unit and starting it. This is called from a
        button press, so doing that here would freeze the window until the host answers.
        """
        if self.is_running:
            return False

        self._foreign = False
        self.status = ServerStatus.STARTING
        self.player_count = 0
        self._emit_players_changed()
        threading.Thread(target=self._start_on_host, daemon=True).start()
        return True

    def _start_on_host(self) -> None:
        command, start_message = self._build_command()
        if not command:
            if self.java_path or self.is_bedrock:
                self._emit_output("[Niksnaks-Hosting] Error: could not work out how to start this server\n")
            else:
                self._emit_output("[Niksnaks-Hosting] Error: No suitable Java runtime found\n")
            self.status = ServerStatus.STOPPED
            return

        # Two JVMs on one world folder corrupt it, and the host's own copy of this app may use
        # the same folder. The service manager only knows its own unit, so ask the machine
        # itself.
        foreign = 0
        try:
            foreign = self.service.foreign_process_pid()
        except Exception:
            foreign = 0
        if foreign:
            self._emit_output(
                "[Niksnaks-Hosting] This server is already running on "
                f"{self.host.name} as process {foreign}, started by something else. "
                "Attaching to it instead of starting a second copy.\n"
            )
            self.adopt_running_state(pid=foreign)
            if self._status == ServerStatus.STARTING:
                # The adoption did not happen here, because a state sweep was first. Do not
                # leave the status on starting.
                self.status = ServerStatus.STOPPED
            return

        # Nothing is running, but another install of this app may manage this folder and be
        # about to start the server. This is a warning and no refusal, because the marker can
        # be left from a crash.
        other = self._other_owner()
        if other:
            self._emit_output(
                f"[Niksnaks-Hosting] Heads up: {other.label} is also managing this server. "
                "Starting it in two places at once would damage the world.\n"
            )

        self._ensure_server_properties()

        self._emit_output(start_message)
        self._emit_output(f"[Niksnaks-Hosting] Command: {' '.join(command)}\n")

        try:
            self.service.write_unit(self.description, command, self.ram_mb)
            # Setup steps that failed without stopping the start. They are shown here because
            # this is the first place with a console.
            for warning in self.service.take_warnings():
                self._emit_output(f"[Niksnaks-Hosting] {warning}\n")
            self.service.start()
        except Exception as e:
            self._emit_output(f"[Niksnaks-Hosting] Failed to start server: {e}\n")
            self.status = ServerStatus.STOPPED
            return

        self._stopping = threading.Event()
        # Ask for the pid now, because the performance view needs it as soon as the server
        # runs.
        try:
            self._pid = self.service.state().pid or None
        except Exception:
            self._pid = None
        self._claim_ownership()
        self._start_console_reader()
        self._start_state_watch()

    def stop(self) -> None:
        if not self.is_running:
            return
        self.status = ServerStatus.STOPPING

        if self._foreign:
            threading.Thread(target=self._stop_foreign, daemon=True).start()
            return

        def worker() -> None:
            try:
                # The unit's ExecStop sends "stop" to the console, so systemd waits for the
                # world to be saved and does not kill the process.
                self.service.stop()
            except Exception as e:
                self._emit_output(f"[Niksnaks-Hosting] Could not stop the server: {e}\n")
            finally:
                self._finish_stopped()

        threading.Thread(target=worker, daemon=True).start()

    def _stop_foreign(self, timeout: float = STOP_GRACE_SECONDS) -> bool:
        """Stop a server on the host that something else started.

        It has no unit of ours. systemctl would report success for a unit that was never
        loaded, while the server kept running. But the server does read the inbox in its
        folder, either directly as its stdin or through the host's own copy of this app. So
        "stop" goes there, and the pid shows when the server has ended.
        """
        pid = int(self._pid or 0)

        if not self._console_reaches_server():
            self._emit_output(
                f"[Niksnaks-Hosting] Nothing on {self.host.name} is listening to this "
                "server's console, so a stop sent from here would not arrive. It was "
                "started by something that does not read the server folder, such as an "
                "older Niksnaks-Hosting or a script. Stop it over there, update the copy of "
                "this app on that computer, or use Force stop.\n"
            )
            self.status = ServerStatus.RUNNING
            return False

        self._emit_output("[Niksnaks-Hosting] Sending stop command...\n")
        try:
            if not self.is_bedrock:
                self.service.send_console_file("save-all flush")
            self.service.send_console_file("stop")
        except Exception as e:
            self._emit_output(f"[Niksnaks-Hosting] Could not stop the server: {e}\n")
            self.status = ServerStatus.RUNNING
            return False

        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline:
            time.sleep(FOREIGN_STOP_POLL_SECONDS)
            try:
                if pid and not self.service.pid_alive(pid):
                    break
                if not pid and not self.service.foreign_process_pid():
                    break
            except Exception:
                continue
        else:
            self._emit_output("[Niksnaks-Hosting] Server did not stop in time, killing...\n")
            try:
                if pid:
                    self.service.kill_pid(pid)
            except Exception:
                pass
            self._finish_stopped()
            return False

        self._emit_output("[Niksnaks-Hosting] Server stopped.\n")
        self._finish_stopped()
        return True

    def stop_and_wait(
        self,
        timeout: float = STOP_GRACE_SECONDS,
        on_wait: Callable[[float], None] | None = None,
    ) -> bool:
        """Do nothing. Closing this app never stops a server on another machine.

        Quitting calls this on every server, so it has the same signature as in the base
        class. For a local server, closing the app is the last chance to save the world, so
        the base class stops it. A server on a host is run by that machine's service manager
        and keeps running, often with players on it.

        The copy of this app on the host stops and backs up the server when that copy is
        closed. See ServerProcess._stop_adopted_and_wait.

        ServerManager.shutdown_all_gracefully already leaves remote servers out. This protects
        them from any other caller.
        """
        return True

    def stop_on_host_and_wait(self) -> bool:
        """Stop the server on its host and block until it is down, as a restart needs.

        Quitting uses stop_and_wait, which leaves the server alone. Returns False when the
        server is still up, or when the host cannot be asked.
        """
        self.stop()
        while self._status == ServerStatus.STOPPING:
            time.sleep(0.2)
        if self.is_active:
            return False
        try:
            return not self.service.state().active
        except Exception as e:
            self._note_unreachable(e)
            return False

    def kill(self) -> None:
        def worker() -> None:
            try:
                if self._foreign and self._pid:
                    # The service manager does not know this server, but its pid can be killed
                    # directly.
                    self.service.kill_pid(int(self._pid))
                else:
                    self.service.kill()
            except Exception:
                pass
            self._finish_stopped()

        # Killing takes an SSH round trip, and this is called from a button press.
        threading.Thread(target=worker, daemon=True).start()

    def detach(self) -> None:
        """Stop following this server and change nothing about it.

        Used when the app forgets a host. The unit or task, the folder and the record in the
        host's own copy of this app all stay. Only this app's console channel, state poller
        and ownership marker end. The marker must go, because this install no longer manages
        the folder.
        """
        self._stopping.set()
        self._release_ownership()
        try:
            if self._console_channel is not None:
                self._console_channel.close()
        except Exception:
            pass
        self._console_channel = None

    def send_command(self, command: str) -> None:
        if not self.is_running:
            return

        def worker() -> None:
            try:
                # A server that something else started has no FIFO or console port of ours,
                # but it does read the folder's inbox.
                if self._foreign:
                    self.service.send_console_file(command)
                else:
                    self.service.send_console(command)
            except Exception as e:
                self._emit_output(f"[Niksnaks-Hosting] Could not send the command: {e}\n")

        # This takes an SSH round trip, and it is called from the console's text field.
        threading.Thread(target=worker, daemon=True).start()

    # -------------------------------------------------------------------- output
    def _start_console_reader(self, tail_lines: int = 0) -> None:
        stopping = self._stopping

        def reader() -> None:
            try:
                channel = self.service.follow_console(tail_lines=tail_lines)
            except Exception as e:
                self._emit_output(f"[Niksnaks-Hosting] Lost the console: {e}\n")
                return

            self._console_channel = channel
            pending = ""
            try:
                while not stopping.is_set():
                    if channel.recv_ready():
                        chunk = channel.recv(65536).decode("utf-8", errors="replace")
                        if not chunk:
                            break
                        pending += chunk
                        # Keep a partial last line for the next chunk, so it is not shown as
                        # two lines.
                        *lines, pending = pending.split("\n")
                        for line in lines:
                            self._handle_output_line(line + "\n")
                    elif channel.exit_status_ready():
                        break
                    else:
                        time.sleep(0.1)
            except Exception:
                pass
            finally:
                if pending.strip():
                    self._handle_output_line(pending)
                try:
                    channel.close()
                except Exception:
                    pass

        self._console_thread = threading.Thread(target=reader, daemon=True)
        self._console_thread.start()

    def _start_state_watch(self) -> None:
        """Notice a server that stopped without this app asking for it."""
        stopping = self._stopping

        def watcher() -> None:
            while not stopping.is_set():
                time.sleep(STATE_POLL_SECONDS)
                if stopping.is_set() or self._status == ServerStatus.STOPPED:
                    return
                if self._foreign:
                    # There is no unit or task to ask about this process, so check its pid.
                    # That is much cheaper than the scan that found it, which walks every
                    # process on the host.
                    try:
                        if self._pid:
                            active = self.service.pid_alive(int(self._pid))
                        else:
                            active = bool(self.service.foreign_process_pid())
                    except Exception:
                        continue
                else:
                    try:
                        state = self.service.state()
                    except Exception as e:
                        # A lost connection does not mean that the server stopped, so the
                        # status stays. Say in the console that the host cannot be reached.
                        self._note_unreachable(e)
                        continue
                    self._clear_unreachable()
                    active = state.active
                    if active:
                        self._pid = state.pid or self._pid
                if active:
                    # This thread already wakes up on a timer, so it refreshes the marker as
                    # well.
                    if time.monotonic() - self._last_heartbeat >= HEARTBEAT_SECONDS:
                        self._claim_ownership()
                    continue
                if self._status != ServerStatus.STOPPING:
                    self._emit_output("[Niksnaks-Hosting] The server stopped on its own.\n")
                self._finish_stopped()
                return

        self._watch_thread = threading.Thread(target=watcher, daemon=True, name=f"watch-{self.server_id}")
        self._watch_thread.start()

    def _console_reaches_server(self) -> bool:
        """Whether a line in this folder's inbox would reach the server.

        There are two ways. A unit of ours, possibly written from a third computer, holds the
        inbox open as the process's stdin, and then it is a FIFO. Otherwise a copy of this app
        on the host runs the server and watches the file, which the owner marker says. Neither
        is true for a server started by an older release. A stop sent there would end with the
        server being killed after the wait.
        """
        from niksnaks_hosting.shared.remote.ownership import console_is_watched
        from niksnaks_hosting.shared.remote.remote_service import CONSOLE_IN

        try:
            if (self.server_dir / CONSOLE_IN).is_fifo():
                return True
        except Exception:
            pass
        try:
            return console_is_watched(self.server_dir)
        except Exception:
            # The host could not be asked, which does not mean that nobody reads the inbox.
            # Try the stop and let it time out.
            return True

    # ------------------------------------------------------------------ ownership
    def _other_owner(self):
        """Another install of this app that managed this folder recently."""
        try:
            from niksnaks_hosting.shared.remote.ownership import other_owner

            return other_owner(self.server_dir)
        except Exception:
            return None

    def _claim_ownership(self) -> None:
        # A server this app only found is managed by whatever started it. Writing our marker
        # would tell the other install that this app had taken over.
        if self._foreign:
            return
        try:
            from niksnaks_hosting.shared.remote.ownership import claim

            claim(self.server_dir, pid=int(self._pid or 0))
            self._last_heartbeat = time.monotonic()
        except Exception:
            pass

    def _release_ownership(self) -> None:
        """Remove the marker off the main thread, because it takes an SFTP round trip."""

        def worker() -> None:
            try:
                from niksnaks_hosting.shared.remote.ownership import release

                release(self.server_dir)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _finish_stopped(self) -> None:
        if self._status == ServerStatus.STOPPED:
            return
        self._release_ownership()
        self._stopping.set()
        self._pid = None
        self.status = ServerStatus.STOPPED
        self.player_count = 0
        self._emit_players_changed()
        try:
            if self._console_channel is not None:
                self._console_channel.close()
        except Exception:
            pass
        self._console_channel = None

    # --------------------------------------------------------------------- state
    def _note_unreachable(self, error: Exception) -> None:
        """Say in this server's console that its host could not be reached.

        Said once per reason. Repeating it at every poll would fill the console.
        """
        self.host_unreachable = True
        text = f"[Niksnaks-Hosting] Could not reach {self.host.name}: {error}\n"
        if text == self._unreachable_said:
            return
        self._unreachable_said = text
        self._emit_output(text)

    def _clear_unreachable(self) -> None:
        if self.host_unreachable:
            self.host_unreachable = False
            self._unreachable_said = ""
            self._emit_output(f"[Niksnaks-Hosting] {self.host.name} is reachable again.\n")

    def adopt_running_state(self, pid: int | None = None) -> None:
        """Attach to a server that is already running.

        Without *pid*, this is the case at app launch. Servers on a host keep running after
        the app closes, so each one is asked whether it is up. For those that are, the console
        is attached as if the app had started them.

        With *pid*, foreign_process_pid() found the process. Something else started it, so it
        is not in our unit or task and service.state() never reports it as active. The watcher
        then checks that pid and not the service manager.
        """
        if not self._adopt_lock.acquire(blocking=False):
            return
        try:
            self._adopt_running_state(pid)
        finally:
            self._adopt_lock.release()

    def _adopt_running_state(self, pid: int | None = None) -> None:
        if self._status != ServerStatus.STOPPED and pid is None:
            # Another call attached first, while this one was waiting for the host.
            return

        self._foreign = pid is not None
        if not self._foreign:
            try:
                state = self.service.state()
            except Exception as e:
                # Without a message, a host that cannot be reached looks the same as a server
                # that somebody switched off.
                self._note_unreachable(e)
                return
            self._clear_unreachable()
            if state.active:
                pid = state.pid
            else:
                # Our unit is not up, but the server can still be running. The host's own copy
                # of this app starts servers as child processes that no service manager knows.
                # Without this scan, such a server would show as stopped here.
                try:
                    pid = self.service.foreign_process_pid()
                except Exception:
                    pid = 0
                if not pid:
                    return
                self._foreign = True

        self._pid = pid
        self.status = ServerStatus.RUNNING
        self._stopping = threading.Event()
        self._claim_ownership()
        if self._foreign:
            self._emit_output(
                f"[Niksnaks-Hosting] This server is running on {self.host.name} as "
                f"process {pid}, started by something else. Its console is read from "
                "the server folder, so it can still be watched and stopped from here.\n"
            )
        # The follower replays the last lines itself. Fetching them separately would show them
        # twice.
        self._start_console_reader(tail_lines=ADOPT_TAIL_LINES)
        self._start_state_watch()
