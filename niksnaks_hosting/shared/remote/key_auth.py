"""Log in once with a password and install a key for every later login.

A password is never written to disk, so without a key a host could only be used until the app
closed. The password is used once to install a key, as ssh-copy-id does.

There is one key for the whole app, not one per host. When a host is removed, revoke_key()
takes the key's line out of that host's authorized_keys.

The private key is not encrypted, and is in the app's data folder. This is safer than saving
the password. It can be revoked per host by deleting one line, it only works on hosts the user
added, and it is never sent over the network. Encrypting it would need a passphrase at every
launch, and saving that passphrase has the same problem as saving the password.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from niksnaks_hosting.shared.remote.ssh_client import SshConnection, SshCredentials, SshError
from niksnaks_hosting.shared.utils.constants import DATA_DIR
from niksnaks_hosting.shared.utils.subprocess_utils import hidden_subprocess_kwargs

if TYPE_CHECKING:
    from niksnaks_hosting.shared.remote.host import SshHost

KEY_DIR = DATA_DIR / "ssh"
KEY_PATH = KEY_DIR / "id_ed25519"
PUBLIC_KEY_PATH = KEY_DIR / "id_ed25519.pub"

# Written at the end of the authorized_keys line, so a person reading that file knows which
# app the key belongs to.
KEY_COMMENT = "niksnaks-hosting"

ProgressFn = Callable[[str], None]

# Two hosts can be set up at the same time, and only one of them may generate the key.
_key_lock = threading.Lock()


@dataclass
class KeyAuthResult:
    """Whether the app can now log in without a password, and the reason if not."""

    installed: bool
    already: bool = False
    detail: str = ""


# --------------------------------------------------------------------- the app's key
def ensure_app_key() -> tuple[str, str]:
    """The app's keypair, generated on first use. Returns (private path, public line)."""
    with _key_lock:
        KEY_DIR.mkdir(parents=True, exist_ok=True)
        _harden_directory(KEY_DIR)

        if KEY_PATH.is_file():
            public_line = _public_line_for(KEY_PATH)
            # The public file can be missing after an interrupted write. Rebuild it from the
            # private one.
            if not PUBLIC_KEY_PATH.is_file():
                PUBLIC_KEY_PATH.write_text(public_line + "\n", encoding="ascii")
            return str(KEY_PATH), public_line

        return _generate_key()


def existing_app_key() -> str:
    """The path to the app's key if it already has one. Never makes one.

    ensure_app_key() makes a key when there is none, which is only right when it is about to
    be installed.
    """
    return str(KEY_PATH) if KEY_PATH.is_file() else ""


def _generate_key() -> tuple[str, str]:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import (
            Encoding,
            NoEncryption,
            PrivateFormat,
            PublicFormat,
        )
    except ImportError as e:  # paramiko pulls this in, so it is here whenever SSH is
        raise SshError(
            _("This build cannot create an SSH key, so a password cannot be saved as one.")
        ) from e

    private = Ed25519PrivateKey.generate()
    # PrivateFormat.OpenSSH is what paramiko's Ed25519Key reads, and
    # ssh_client._load_private_key tries that type first.
    pem = private.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption())
    raw_public = private.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH)
    public_line = f"{raw_public.decode('ascii')} {KEY_COMMENT}"

    _write_private(KEY_PATH, pem)
    PUBLIC_KEY_PATH.write_text(public_line + "\n", encoding="ascii")
    return str(KEY_PATH), public_line


def _public_line_for(private_path: Path) -> str:
    """Get the public key from the private key file."""
    try:
        from cryptography.hazmat.primitives.serialization import (
            Encoding,
            PublicFormat,
            load_ssh_private_key,
        )

        private = load_ssh_private_key(private_path.read_bytes(), password=None)
        raw = private.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH)
        return f"{raw.decode('ascii')} {KEY_COMMENT}"
    except Exception as e:
        raise SshError(
            _("The app's SSH key at {} could not be read: {}").format(private_path, e)
        ) from e


def _write_private(path: Path, data: bytes) -> None:
    """Write the private key so that no other user can read it at any moment."""
    path.unlink(missing_ok=True)
    if sys.platform == "win32":
        path.write_bytes(data)
        _harden_windows(path)
        return

    # O_EXCL with the mode set at creation. Writing first and changing the mode after would
    # leave the key readable for a moment.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def _harden_directory(path: Path) -> None:
    if sys.platform == "win32":
        _harden_windows(path)
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _harden_windows(path: Path) -> None:
    """Remove the inherited ACLs and give only this user access.

    chmod does not change a Windows ACL. The file is already in the user's own AppData, so a
    failure here does not stop the setup.
    """
    user = os.environ.get("USERNAME") or ""
    if not user:
        return
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            capture_output=True,
            text=True,
            timeout=30,
            **hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        pass


# ------------------------------------------------------------------ installing it
def ensure_key_auth(
    host: SshHost, password: str, progress: ProgressFn | None = None
) -> KeyAuthResult:
    """Install the app's key on *host*, so later launches need no password.

    The password opens the connection that installs the key. It is removed from the
    credentials only after a login with the key alone has worked, so after a failure the host
    works as before.
    """

    def step(text: str) -> None:
        if progress:
            progress(text)

    key_path, public_line = ensure_app_key()
    credentials = host.credentials

    # The connection that the password opened may have to be opened again halfway, so the
    # credentials must have the password.
    if password and not credentials.password:
        credentials.password = password

    # Already set up. Check that the key still works and do not write the file again.
    if credentials.key_path == key_path and _key_login_works(host, key_path):
        return KeyAuthResult(installed=True, already=True)

    try:
        step(_("Setting up key login on {}").format(host.name))
        host.ops.append_authorized_key(host, public_line)
    except SshError as e:
        return KeyAuthResult(installed=False, detail=str(e))

    if not _key_login_works(host, key_path):
        # Windows keeps administrators' keys in another file and ignores the one in the
        # profile for those accounts. Which one applies depends on the sshd config, so install
        # the key, test it, and try the other file only when that fails.
        moved = False
        try:
            moved = host.ops.append_admin_authorized_key(host, public_line)
        except SshError:
            moved = False

        if not moved or not _key_login_works(host, key_path):
            return KeyAuthResult(
                installed=False,
                detail=_(
                    "{} accepted the key file but would not log in with it. Its SSH server "
                    "may have key logins turned off."
                ).format(host.name),
            )

    # The key works, so the password is no longer needed.
    credentials.key_path = key_path
    credentials.password = ""
    credentials.key_passphrase = ""

    # Close the connection that used the password, so everything after this uses the key.
    # SshConnection opens again on next use. An error here does not matter, because the key
    # was just shown to work, and reporting a failure would make the caller put the password
    # back.
    try:
        host.close()
        host.connect()
    except SshError:
        pass

    return KeyAuthResult(installed=True)


def _key_login_works(host: SshHost, key_path: str) -> bool:
    """Open a temporary connection that can only use the key.

    SshConnection turns the agent and ~/.ssh off when a key path is set, so a success here
    proves that this key works.
    """
    credentials = host.credentials
    probe = SshCredentials(
        hostname=credentials.hostname,
        port=credentials.port,
        username=credentials.username,
        password="",
        key_path=key_path,
        known_host_key=host.connection.trusted_key or credentials.known_host_key,
    )
    connection = SshConnection(probe)
    try:
        connection.connect()
        return connection.run("printf ok", timeout=20).stdout.strip() == "ok"
    except Exception:
        return False
    finally:
        connection.close()


def authorized_key_script(public_line: str) -> str:
    """The shell script that adds one key to authorized_keys, once.

    A separate function, so it can be run with a temporary $HOME and tested. The hard cases
    are a file whose last line has no newline, and a second run that must not add the key
    again.

    This is a raw string, so every backslash below is for the shell and not for Python.
    """
    quoted = shlex.quote(public_line)
    return rf"""
set -e
ak="$HOME/.ssh/authorized_keys"
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
touch "$ak"
chmod 600 "$ak"
# If the last line has no newline, the key would be added to that line.
if [ -s "$ak" ] && [ "$(tail -c1 "$ak" | wc -l)" -eq 0 ]; then
    printf '\n' >> "$ak"
fi
if ! grep -qxF {quoted} "$ak"; then
    printf '%s\n' {quoted} >> "$ak"
fi
"""


def revoke_key_script(public_line: str) -> str:
    """The shell script that removes this app's key from authorized_keys."""
    quoted = shlex.quote(public_line)
    return rf"""
# In a UTF-8 locale grep takes a line that is not valid UTF-8 for binary and leaves it out of the copy.
export LC_ALL=C
ak="$HOME/.ssh/authorized_keys"
tmp="$ak.niksnaks-tmp"
key={quoted}
[ -f "$ak" ] || exit 0
total=$(grep -c '' "$ak"); [ $? -le 1 ] || exit 1
matches=$(grep -cxF -- "$key" "$ak"); [ $? -le 1 ] || exit 1
[ "$matches" -gt 0 ] || exit 0
rm -f "$tmp"
# grep exits 1 when it prints nothing, which is the case where this key was the only line.
grep -vxF -- "$key" "$ak" > "$tmp"; [ $? -le 1 ] || {{ rm -f "$tmp"; exit 1; }}
# A failed write can still exit 0 or 1, so the copy has to be counted before it replaces the original.
kept=$(grep -c '' "$tmp"); [ $? -le 1 ] && [ "$kept" -eq $((total - matches)) ] || {{ rm -f "$tmp"; exit 1; }}
chmod 600 "$tmp" && mv -f "$tmp" "$ak" || {{ rm -f "$tmp"; exit 1; }}
"""


def revoke_key(host: SshHost) -> bool:
    """Remove the app's key from *host*. True when the file no longer lists it."""
    # Without a key file nothing was ever installed, and ensure_app_key() would make a new key
    # only to remove it.
    if not KEY_PATH.is_file():
        return True

    try:
        _key_path, public_line = ensure_app_key()
    except SshError:
        return False
    try:
        return host.ops.revoke_authorized_key(host, public_line)
    except SshError:
        return False
