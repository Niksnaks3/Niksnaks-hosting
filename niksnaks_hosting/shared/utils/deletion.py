"""Delete files and folders completely, also when a file is locked or the app quits.

shutil.rmtree(ignore_errors=True) often leaves files behind on Windows without reporting it. A
read-only file cannot be deleted, and a file that is still open cannot be deleted until it is
closed. That can be the Java process that has just ended, a virus scanner or the search
indexer. robust_rmtree clears the read-only bit and tries again for a few seconds.

Files can also stay behind when the app quits during the few seconds of an undo toast. So
every path that waits for deletion is written to a journal. The journal is handled at quit and
again at the next launch.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from niksnaks_hosting.shared.remote.paths import is_remote
from niksnaks_hosting.shared.utils.constants import DATA_DIR

PENDING_DELETIONS_FILE = DATA_DIR / "pending-deletions.json"

# Where the Files tab puts a deleted file while its undo toast is shown. Anything found here
# at launch is an interrupted deletion, and is deleted.
TRASH_DIR_NAME = ".niksnaks-hosting-trash"

# Waits between attempts. Together about 4 s, enough for a virus scanner or indexer to let go
# of a file, and short enough not to look like a hang.
_RETRY_DELAYS = (0.2, 0.5, 1.0, 2.3)

_journal_lock = threading.Lock()


def _os_path(path: Path | str) -> str:
    """*path* for operating system calls. On Windows in the extended-length form.

    Libraries in a modpack can make a path longer than MAX_PATH. The normal form cannot delete
    those, and the \\\\?\\ form can.
    """
    p = os.path.abspath(str(path))
    if sys.platform == "win32" and not p.startswith("\\\\?\\"):
        p = "\\\\?\\UNC" + p[1:] if p.startswith("\\\\") else "\\\\?\\" + p
    return p


def extended_path(path: Path | str) -> Path:
    """*path* made absolute, and on Windows in the form without the MAX_PATH limit."""
    return Path(_os_path(path))


def _canonical(path: Path | str) -> str:
    """One way to write each path, so journal entries can be compared."""
    return os.path.normcase(os.path.abspath(str(path)))


def _make_writable_and_retry(func, failed_path, exc) -> None:
    """rmtree onexc handler that makes the path writable and tries once more.

    Windows refuses to delete a read-only file, and every system refuses when the parent
    folder is not writable, so both are changed. The retry loop handles what still fails.
    """
    if isinstance(exc, FileNotFoundError):
        return
    for target in (failed_path, os.path.dirname(failed_path)):
        try:
            # chmod follows symlinks, and the target of a link can be outside the tree. When
            # deleting a link fails, the parent folder is the cause anyway.
            if os.path.islink(target):
                continue
            os.chmod(target, stat.S_IRWXU)
        except OSError:
            continue
        try:
            func(failed_path)
            return
        except OSError:
            continue


def _delete_single(target: str) -> None:
    try:
        os.unlink(target)
    except FileNotFoundError:
        pass
    except OSError:
        _make_writable_and_retry(os.unlink, target, None)


def robust_rmtree(path: Path | str, max_attempts: int = 1 + len(_RETRY_DELAYS)) -> bool:
    """Remove a file or a whole folder and return whether it is really gone.

    Never raises. A symlink itself is removed and not what it points at.
    """
    # A RemotePath is neither, and its str() would be a path on this computer.
    if not isinstance(path, (str, os.PathLike)):
        return False
    target = _os_path(path)
    for attempt in range(max(1, max_attempts)):
        if attempt:
            time.sleep(_RETRY_DELAYS[min(attempt - 1, len(_RETRY_DELAYS) - 1)])
        try:
            if os.path.islink(target) or not os.path.isdir(target):
                _delete_single(target)
            else:
                shutil.rmtree(target, onexc=_make_writable_and_retry)
        except OSError:
            pass
        if not os.path.lexists(target):
            return True
    return not os.path.lexists(target)


def _load_journal() -> list[str]:
    try:
        with open(PENDING_DELETIONS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [entry for entry in data if isinstance(entry, str) and entry.strip()]


def _store_journal(entries: list[str]) -> None:
    try:
        if entries:
            with open(PENDING_DELETIONS_FILE, "w", encoding="utf-8") as f:
                json.dump(entries, f, indent=2)
        else:
            PENDING_DELETIONS_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def register_pending_deletion(path: Path | str) -> None:
    """Record that *path* must be deleted, so it still happens after a quit or crash."""
    if is_remote(path):
        raise TypeError("only folders on this computer can be registered for deletion")
    entry = os.path.abspath(str(path))
    with _journal_lock:
        entries = _load_journal()
        if not any(_canonical(e) == _canonical(entry) for e in entries):
            entries.append(entry)
            _store_journal(entries)


def unregister_pending_deletion(path: Path | str) -> None:
    """Remove the record, because the deletion was undone."""
    canonical = _canonical(path)
    with _journal_lock:
        entries = _load_journal()
        remaining = [e for e in entries if _canonical(e) != canonical]
        if len(remaining) != len(entries):
            _store_journal(remaining)


def pending_deletions() -> list[str]:
    """Every path that still has to be deleted.

    A reset empties the data folder, and the journal is in that folder. It uses this to write
    the journal again afterwards, or a path outside the folder would never be deleted.
    """
    with _journal_lock:
        return _load_journal()


def delete_registered(path: Path | str, max_attempts: int = 1 + len(_RETRY_DELAYS)) -> bool:
    """Delete *path* and remove its journal entry once it is gone.

    On failure the entry stays and the next launch tries again. Blocks, so call it from a
    worker thread.
    """
    if robust_rmtree(path, max_attempts=max_attempts):
        unregister_pending_deletion(path)
        return True
    return False


def purge_pending_deletions(live_server_dirs: Iterable[Path | str], max_attempts: int = 1 + len(_RETRY_DELAYS)) -> None:
    """Finish every deletion that a previous run did not.

    An entry that is a live server's folder, or contains one, is dropped without deleting
    anything, because that delete was undone. The trash folder in each live server is emptied
    too, since nothing in there can be undone any more. Blocks, so call it from a worker
    thread.
    """
    live = [_canonical(d) for d in live_server_dirs]

    # List the trash folders before the slow work starts. The user cannot have deleted
    # anything yet at that point, so a file deleted later, with its undo toast still on
    # screen, is not in this list.
    trash_leftovers: list[Path] = []
    for server_dir in live_server_dirs:
        trash = Path(server_dir) / TRASH_DIR_NAME
        try:
            trash_leftovers.extend(trash.iterdir())
        except OSError:
            continue

    with _journal_lock:
        entries = _load_journal()

    settled: set[str] = set()
    for entry in entries:
        canonical = _canonical(entry)
        if any(canonical == d or d.startswith(canonical + os.sep) for d in live):
            settled.add(canonical)
        elif robust_rmtree(entry, max_attempts=max_attempts):
            settled.add(canonical)

    if settled:
        # Entries added while this ran must stay, so read the journal again and remove only
        # what was handled.
        with _journal_lock:
            current = _load_journal()
            _store_journal([e for e in current if _canonical(e) not in settled])

    for item in trash_leftovers:
        robust_rmtree(item, max_attempts=max_attempts)
