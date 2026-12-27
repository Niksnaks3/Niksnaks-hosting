from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

# Long enough for a slow home connection, short enough to notice a host that is gone.
CONNECT_TIMEOUT = 20.0
COMMAND_TIMEOUT = 120.0
KEEPALIVE_SECONDS = 20

# How often a running command is checked for new output and for its end.
POLL_SECONDS = 0.02

# How long a failed connection counts before the host is tried again. Without it, every part
# of the app that contacts an unreachable host waits out the full connect timeout, one after
# another. Short enough to notice a host that is back within one status sweep.
CONNECT_RETRY_SECONDS = 15.0


class SshError(RuntimeError):
    """Any problem that kept the app from talking to a host, with a message for the user."""


class HostKeyChanged(SshError):
    """The host answered with another key than the one that was trusted before."""


@dataclass
class CommandResult:
    exit_status: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_status == 0

    @property
    def output(self) -> str:
        """What the command printed, on stdout or stderr."""
        return (self.stdout + self.stderr).strip()

    def check(self, what: str) -> CommandResult:
        if not self.ok:
            detail = self.output or f"exit status {self.exit_status}"
            raise SshError(f"{what}: {detail}")
        return self


@dataclass
class SshCredentials:
    """How to reach one host. The password, if any, is never written to disk."""

    hostname: str
    port: int = 22
    username: str = ""
    password: str = ""
    key_path: str = ""
    key_passphrase: str = ""
    # Base64 of the host key that the app trusted at the first connection.
    known_host_key: str = ""
    # The app's own key, tried only when nothing else was set. This is not key_path. A key
    # that the user set must work, so a failure there is an error and the agent is turned off.
    # The app's key may never have been installed on this host, so a failure here is ignored
    # and the other methods are tried.
    fallback_key_path: str = ""

    @property
    def label(self) -> str:
        who = f"{self.username}@" if self.username else ""
        where = self.hostname if self.port == 22 else f"{self.hostname}:{self.port}"
        return f"{who}{where}"


class SshConnection:
    """One SSH connection, shared by every part of the app that talks to a host.

    paramiko's Transport carries several channels, so commands and file transfers can run at
    the same time over one TCP connection. The lock is only for connecting and reconnecting.
    An open channel belongs to the code that asked for it.
    """

    def __init__(self, credentials: SshCredentials) -> None:
        self.credentials = credentials
        self._client: Any = None
        self._sftp: Any = None
        self._lock = threading.RLock()
        self._trusted_key: str = credentials.known_host_key
        # When the last attempt failed and why, so the same answer can be given without
        # waiting again.
        self._failed_until: float = 0.0
        self._failed_reason: str = ""

    # ------------------------------------------------------------------ lifetime
    @property
    def is_connected(self) -> bool:
        client = self._client
        if client is None:
            return False
        transport = client.get_transport()
        return bool(transport and transport.is_active())

    def connect(self) -> None:
        with self._lock:
            if self.is_connected:
                return
            self._connect_locked()

    def _connect_locked(self) -> None:
        if time.monotonic() < self._failed_until:
            raise SshError(self._failed_reason)

        paramiko = _import_paramiko()
        creds = self.credentials

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(_RecordingHostKeyPolicy(self))

        pkey = None
        if creds.key_path:
            pkey = _load_private_key(creds.key_path, creds.key_passphrase)
        elif not creds.password:
            # Nothing was set, but the app installs its own key on every host it sets up. A
            # host that lost its key_path, for example because an older version could not test
            # the key login, can still be reached with that key.
            pkey = _load_optional_key(creds.fallback_key_path)

        try:
            client.connect(
                hostname=creds.hostname,
                port=int(creds.port or 22),
                username=creds.username or None,
                password=creds.password or None,
                pkey=pkey,
                timeout=CONNECT_TIMEOUT,
                auth_timeout=CONNECT_TIMEOUT,
                banner_timeout=CONNECT_TIMEOUT,
                # An agent or a ~/.ssh key is fine when nothing was set. It must not silently
                # replace a key that the user chose.
                allow_agent=not creds.key_path,
                look_for_keys=not creds.key_path and not creds.password,
            )
        except HostKeyChanged:
            raise
        except Exception as e:
            self._failed_reason = _describe_connect_failure(e, creds)
            self._failed_until = time.monotonic() + CONNECT_RETRY_SECONDS
            raise SshError(self._failed_reason) from e

        transport = client.get_transport()
        if transport is not None:
            # NAT and sshd's ClientAlive timers drop idle connections, so send keepalives.
            transport.set_keepalive(KEEPALIVE_SECONDS)

        self._failed_until = 0.0
        self._failed_reason = ""
        self._client = client
        self._sftp = None

    def close(self) -> None:
        with self._lock:
            sftp, client = self._sftp, self._client
            self._sftp = self._client = None
        for closable in (sftp, client):
            try:
                if closable is not None:
                    closable.close()
            except Exception:
                pass

    def _ensure(self) -> Any:
        with self._lock:
            if not self.is_connected:
                self._connect_locked()
            return self._client

    @property
    def server_banner(self) -> str:
        """The name the SSH server gave during the handshake.

        OpenSSH for Windows sends SSH-2.0-OpenSSH_for_Windows_9.5, which gives the host's
        platform without a round trip.
        """
        client = self._client
        transport = client.get_transport() if client is not None else None
        return str(getattr(transport, "remote_version", "") or "")

    # ------------------------------------------------------------------ commands
    def run(self, command: str, timeout: float = COMMAND_TIMEOUT) -> CommandResult:
        """Run a shell command and collect what it printed.

        This waits for the command's exit status and not for the end of its output. A command
        that starts something in the background, such as a service, passes its output channel
        on to that child. Reading until the end would then hang long after the command has
        finished.
        """
        client = self._ensure()
        try:
            channel = client.get_transport().open_session()
        except Exception as e:
            raise SshError(f"Could not run a command on {self.credentials.label}: {e}") from e

        out = bytearray()
        err = bytearray()
        try:
            channel.settimeout(POLL_SECONDS)
            channel.exec_command(command)
            deadline = time.monotonic() + timeout

            while True:
                drained = False
                while channel.recv_ready():
                    out += channel.recv(65536)
                    drained = True
                while channel.recv_stderr_ready():
                    err += channel.recv_stderr(65536)
                    drained = True

                if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                    break
                if time.monotonic() > deadline:
                    raise SshError(
                        f"A command on {self.credentials.label} did not finish within "
                        f"{int(timeout)} seconds: {command[:80]}"
                    )
                if not drained:
                    time.sleep(POLL_SECONDS)

            status = channel.recv_exit_status()
        except SshError:
            raise
        except Exception as e:
            raise SshError(f"Could not run a command on {self.credentials.label}: {e}") from e
        finally:
            try:
                channel.close()
            except Exception:
                pass

        return CommandResult(
            status,
            out.decode("utf-8", errors="replace"),
            err.decode("utf-8", errors="replace"),
        )

    def open_stream(self, command: str) -> Any:
        """Start a command and return its channel, for output that arrives over time."""
        client = self._ensure()
        try:
            transport = client.get_transport()
            channel = transport.open_session()
            channel.set_combine_stderr(True)
            channel.exec_command(command)
            return channel
        except Exception as e:
            raise SshError(f"Could not start a command on {self.credentials.label}: {e}") from e

    def open_tunnel(self, remote_host: str, remote_port: int, timeout: float = 20.0) -> Any:
        """A socket-like channel to a port on the host, opened from the host itself.

        RCON to a Windows server uses this. The connection starts on the host, so the port
        does not have to be reachable from anywhere else.
        """
        client = self._ensure()
        try:
            transport = client.get_transport()
            channel = transport.open_channel(
                "direct-tcpip", (remote_host, int(remote_port)), ("127.0.0.1", 0), timeout=timeout
            )
        except Exception as e:
            raise SshError(
                f"Could not reach port {remote_port} on {self.credentials.label}: {e}"
            ) from e
        channel.settimeout(timeout)
        return channel

    # ---------------------------------------------------------------------- sftp
    def sftp(self) -> Any:
        with self._lock:
            if self._sftp is not None and self.is_connected:
                return self._sftp
            client = self._ensure()
            try:
                self._sftp = client.open_sftp()
            except Exception as e:
                raise SshError(f"Could not open a file session on {self.credentials.label}: {e}") from e
            return self._sftp

    # ----------------------------------------------------------------- host keys
    @property
    def trusted_key(self) -> str:
        return self._trusted_key

    def _offered_key(self, key: Any) -> None:
        """Called during the handshake with the key the host sent."""
        offered = key.get_base64()
        if self._trusted_key and offered != self._trusted_key:
            raise HostKeyChanged(
                f"{self.credentials.hostname} answered with a different host key than the one "
                "this app trusted before. Either the server was rebuilt, or something is "
                "impersonating it. Remove the host and add it again only if you expected this."
            )
        self._trusted_key = offered


class _RecordingHostKeyPolicy:
    """Trust the first key a host sends, and refuse any other key later.

    paramiko's AutoAddPolicy would accept a changed key without a message. Refusing it is what
    detects an interception.
    """

    def __init__(self, connection: SshConnection) -> None:
        self._connection = connection

    def missing_host_key(self, _client: Any, _hostname: str, key: Any) -> None:
        self._connection._offered_key(key)


def _import_paramiko() -> Any:
    try:
        import paramiko
    except ImportError as e:
        raise SshError(
            "SSH support needs the paramiko library, which is not installed in this build."
        ) from e
    return paramiko


def _key_classes(paramiko: Any) -> list[Any]:
    """The key types this paramiko can read, in the order to try them.

    Looked up by name, because paramiko 5 removed DSSKey. Reading that attribute raised
    AttributeError before any key was tried, which broke every key login in the app.
    """
    wanted = ("Ed25519Key", "ECDSAKey", "RSAKey", "DSSKey")
    return [cls for cls in (getattr(paramiko, name, None) for name in wanted) if cls is not None]


def _load_optional_key(key_path: str) -> Any:
    """A key to try if it is there, or None. Never raises.

    The caller has other ways to log in, so a missing or unreadable file must not fail the
    connection.
    """
    if not key_path:
        return None
    try:
        return _load_private_key(key_path)
    except SshError:
        return None


def _load_private_key(key_path: str, passphrase: str = "") -> Any:
    paramiko = _import_paramiko()
    errors: list[str] = []
    # paramiko cannot tell the key type from the file, so try each one.
    for key_class in _key_classes(paramiko):
        try:
            return key_class.from_private_key_file(key_path, password=passphrase or None)
        except Exception as e:  # noqa: PERF203 - the type of failure is the useful part
            errors.append(f"{key_class.__name__}: {e}")
            if "password" in str(e).lower() or "passphrase" in str(e).lower():
                raise SshError(
                    f"The key at {key_path} is protected by a passphrase. Enter it with the key."
                ) from e
    raise SshError(f"Could not read the private key at {key_path}. Tried: {'; '.join(errors)}")


def _describe_connect_failure(error: Exception, creds: SshCredentials) -> str:
    text = str(error) or error.__class__.__name__
    lowered = text.lower()
    where = creds.label
    if "authentication" in lowered:
        return (
            f"{where} refused the login. Check the username, and the password or key you gave it."
        )
    if "timed out" in lowered or "timeout" in lowered:
        return f"{where} did not answer in time. Check the address, the port, and any firewall."
    if "refused" in lowered:
        return f"Nothing is listening for SSH on {where}."
    if "name or service not known" in lowered or "getaddrinfo" in lowered:
        return f"Could not look up the address {creds.hostname}."
    return f"Could not connect to {where}: {text}"
