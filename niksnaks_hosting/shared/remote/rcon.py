"""Minecraft's remote console protocol (RCON), over the SSH connection that is already open.

Windows has no mkfifo, so a server there cannot get a writable stdin the way a Linux one does.
RCON is a second way to send commands, and the protocol is small enough to write here without
a dependency.

RCON opens a TCP port with a password. This app reaches it through a direct-tcpip channel on
the host, so for the server the connection comes from 127.0.0.1. Others may still be able to
reach the port, because RCON listens on the same address as the server, and that has to stay
open for players. WindowsTaskService._restrict_rcon_to_loopback tries to add a firewall rule
that closes the port to the network, and says so in the console when that fails. This module
does not check it.
"""

from __future__ import annotations

import struct
from typing import Any

from niksnaks_hosting.shared.remote.ssh_client import SshError

# Packet types, from the Source RCON protocol Minecraft implements.
AUTH = 3
AUTH_RESPONSE = 2
EXEC_COMMAND = 2
RESPONSE_VALUE = 0

# The request id in the answer to a failed login.
AUTH_FAILED = -1

# The server answers in one packet unless the reply is very long. A larger length than this
# means the length field is damaged.
MAX_PACKET = 4 * 1024 * 1024

RCON_TIMEOUT = 20.0


class RconError(SshError):
    """The console could not be reached or did not accept the command."""


class RconClient:
    """One short RCON session over an SSH channel.

    Not kept open between commands. They are rare, and an open connection would have to be
    watched for errors.
    """

    def __init__(self, channel: Any, password: str) -> None:
        self._channel = channel
        self._password = password
        self._next_id = 1

    # ------------------------------------------------------------------- protocol
    def _pack(self, request_id: int, packet_type: int, body: str) -> bytes:
        payload = struct.pack("<ii", request_id, packet_type) + body.encode("utf-8") + b"\x00\x00"
        return struct.pack("<i", len(payload)) + payload

    def _read_exactly(self, count: int) -> bytes:
        data = bytearray()
        while len(data) < count:
            try:
                chunk = self._channel.recv(count - len(data))
            except TimeoutError as e:
                raise RconError(_("The server's console did not answer in time.")) from e
            if not chunk:
                raise RconError(_("The server closed the console connection."))
            data += chunk
        return bytes(data)

    def _read_packet(self) -> tuple[int, int, str]:
        (length,) = struct.unpack("<i", self._read_exactly(4))
        if length < 10 or length > MAX_PACKET:
            raise RconError(_("The server's console sent something this app cannot read."))
        payload = self._read_exactly(length)
        request_id, packet_type = struct.unpack("<ii", payload[:8])
        # Two null bytes at the end: one ends the body, one ends the packet.
        body = payload[8:-2].decode("utf-8", errors="replace")
        return request_id, packet_type, body

    def _send(self, packet_type: int, body: str) -> int:
        request_id = self._next_id
        self._next_id += 1
        self._channel.sendall(self._pack(request_id, packet_type, body))
        return request_id

    # ---------------------------------------------------------------------- usage
    def login(self) -> None:
        sent = self._send(AUTH, self._password)
        while True:
            request_id, packet_type, _body = self._read_packet()
            # Minecraft first sends an empty RESPONSE_VALUE. The result of the login is in the
            # AUTH_RESPONSE after it.
            if packet_type != AUTH_RESPONSE:
                continue
            if request_id == AUTH_FAILED:
                raise RconError(
                    _("The server's console refused this app's password. Restart the server once.")
                )
            if request_id != sent:
                raise RconError(_("The server's console answered a question nobody asked."))
            return

    def command(self, line: str) -> str:
        sent = self._send(EXEC_COMMAND, line)
        # A second, empty command marks the end of the reply. The server answers in order, so
        # once the answer to this one arrives, the real reply is complete. Without it, a reply
        # of several packets would be cut off after the first.
        marker = self._send(RESPONSE_VALUE, "")

        parts: list[str] = []
        while True:
            request_id, _packet_type, body = self._read_packet()
            if request_id == marker:
                return "".join(parts)
            if request_id == sent:
                parts.append(body)

    def close(self) -> None:
        try:
            self._channel.close()
        except Exception:
            pass


def send_rcon(host: Any, port: int, password: str, line: str, timeout: float = RCON_TIMEOUT) -> str:
    """Log in, send one command and disconnect."""
    if not password:
        raise RconError(
            _("This server has no console password set yet. Restart it once and try again.")
        )
    channel = host.connection.open_tunnel("127.0.0.1", int(port), timeout=timeout)
    client = RconClient(channel, password)
    try:
        client.login()
        return client.command(line)
    finally:
        client.close()
