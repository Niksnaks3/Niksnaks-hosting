from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from niksnaks_hosting.shared.utils.constants import TEMP_DIR

# Flatpak gives the sandbox its own /tmp in RAM, about half the memory in size. A modpack
# download can fill that while the disk is nearly empty, so temporary files go next to the
# servers.

MIN_INSTALL_FREE_BYTES = 1024**3

# An archive needs its own size to download, about the same again when unpacked, and some more
# for the mods and libraries that the install adds.
INSTALL_SIZE_FACTOR = 4

STALE_SCRATCH_SECONDS = 24 * 60 * 60


def human_size(num_bytes: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num_bytes) < 1024 or unit == "GB":
            return f"{num_bytes:.0f} {unit}" if unit == "B" else f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f} GB"


def free_bytes(path: Path | str) -> int:
    """Free space on the filesystem of *path*, or of its nearest existing parent."""
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return 0


def install_space_needed(archive_bytes: int) -> int:
    return max(MIN_INSTALL_FREE_BYTES, archive_bytes * INSTALL_SIZE_FACTOR)


def replace_file(path: Path, text: str) -> None:
    """Write *text* to *path* in one step, so a reader sees the old file or the new one.

    The staging file gets a unique name. Another copy of this app, here or over SFTP, can save
    the same file at the same moment. With a shared staging file, one writer would move the
    other's half-written file into place. As with every file from mkstemp, only this user can
    read the result.
    """
    fd, staging = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".new")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            # Write it to disk before it replaces the old file, so a power cut leaves one of
            # the two and not an empty file.
            os.fsync(f.fileno())
        os.replace(staging, path)
    except BaseException:
        try:
            os.unlink(staging)
        except OSError:
            pass
        raise


def _prune_stale_scratch() -> None:
    """Delete temporary folders from a run that was killed before it could clean up."""
    cutoff = time.time() - STALE_SCRATCH_SECONDS
    try:
        entries = list(TEMP_DIR.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.stat().st_mtime > cutoff:
                continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            continue


@contextlib.contextmanager
def scratch_dir(prefix: str) -> Iterator[Path]:
    """A temporary folder on the app's own storage and not in the sandbox's RAM.

    It is on the same filesystem as the servers, so the final move is a rename and not a copy.
    """
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    _prune_stale_scratch()
    with tempfile.TemporaryDirectory(prefix=prefix, dir=TEMP_DIR) as td:
        yield Path(td)
