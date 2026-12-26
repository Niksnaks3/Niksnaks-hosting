"""Making backups of a server, finding them, and putting them back.

The functions here do the work on disk. Whether a server may be touched right now, and
building a new server out of a backup, is ServerManager's side of it.
"""

from __future__ import annotations

import contextlib
import re
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from niksnaks_hosting.shared.backend.config_manager import configured_level_name
from niksnaks_hosting.shared.backend.world_files import (
    copy_tree_with_progress,
    count_files,
    remove_on_host_quietly,
    remove_world_folders,
    safe_extract_zip,
    sweep_host_leftovers,
    unpack_on_host,
    world_dirs,
)
from niksnaks_hosting.shared.utils.constants import (
    BEDROCK_BINARY_NAMES,
    BEDROCK_WORLDS_DIR,
    EDITION_BEDROCK,
    EDITION_JAVA,
    LOADER_FABRIC,
    LOADER_FORGE,
    LOADER_NEOFORGE,
    is_bedrock,
)
from niksnaks_hosting.shared.utils.deletion import (
    delete_registered,
    register_pending_deletion,
    robust_rmtree,
    unregister_pending_deletion,
)
from niksnaks_hosting.shared.utils.migration import BACKUPS_DIR, LEGACY_BACKUPS_DIR
from niksnaks_hosting.shared.utils.storage import scratch_dir

if TYPE_CHECKING:
    from niksnaks_hosting.shared.backend.server_manager import ServerInfo

Report = Callable[[float, str], None]

BACKUP_DIR_NAMES = (BACKUPS_DIR, LEGACY_BACKUPS_DIR)
WORLD_BACKUP_PREFIXES = ("niksnaks-hosting-backup-", "hosty-backup-")
AUTO_BACKUP_PREFIXES = ("niksnaks-hosting-auto-backup-", "hosty-auto-backup-")
FULL_BACKUP_PREFIXES = ("niksnaks-hosting-full-backup-", "hosty-full-backup-")
FULL_BACKUP_NAME_RE = r"^(?:niksnaks-hosting|hosty)-full-backup-(.+)-\d{8}-\d{6}(?:-\d+)?\.zip$"
BACKUP_KINDS = (WORLD_BACKUP_PREFIXES, AUTO_BACKUP_PREFIXES, FULL_BACKUP_PREFIXES)
BACKUP_MAX_AGE_DAYS = 30
# Kept whatever their age: after a month without backups, the age rule alone would
# leave only the newest one, and nothing to go back to if that one is bad.
BACKUPS_KEPT_PER_KIND = 3

# Two backups finishing at once must not pick the same free name.
_backup_name_lock = threading.Lock()


@dataclass(frozen=True)
class FullBackupOption:
    """A full backup on disk that a new server can be built from."""

    path: Path
    server_id: str
    server_name: str
    edition: str
    mc_version: str
    created_at: datetime

    @property
    def label(self) -> str:
        stamp = self.created_at.strftime("%Y-%m-%d %H:%M")
        version = self.mc_version or _("unknown version")
        return f"{self.server_name} · {version} · {stamp}"


def is_full_backup(path: Path) -> bool:
    return path.name.startswith(FULL_BACKUP_PREFIXES)


def backup_game_version(zip_path: Path) -> str:
    name = Path(zip_path).name
    match = re.match(FULL_BACKUP_NAME_RE, name)
    return match.group(1) if match else ""


def list_full_backups(servers: Iterable[ServerInfo]) -> list[FullBackupOption]:
    """Every full backup of these servers, newest first."""
    options: list[FullBackupOption] = []

    for info in servers:
        # Only this computer's. A backup on another machine cannot be unpacked into a
        # new server anyway -- create_server_from_backup reads the archive with
        # zipfile, off this disk -- and looking for one is an SSH round trip per
        # server, from a dialog's constructor, that raises when the machine is asleep.
        if info.is_remote:
            continue
        for dir_name in BACKUP_DIR_NAMES:
            backups_dir = info.server_dir / dir_name
            if not backups_dir.is_dir():
                continue
            try:
                entries = list(backups_dir.iterdir())
            except OSError:
                continue

            for path in entries:
                if path.suffix.lower() != ".zip" or not path.name.startswith(FULL_BACKUP_PREFIXES):
                    continue
                if not path.is_file():
                    continue
                try:
                    created = datetime.fromtimestamp(path.stat().st_mtime)
                except OSError:
                    continue
                options.append(
                    FullBackupOption(
                        path=path,
                        server_id=info.id,
                        server_name=info.name,
                        edition=info.edition,
                        mc_version=backup_game_version(path) or info.mc_version,
                        created_at=created,
                    )
                )

    return sorted(options, key=lambda option: option.created_at, reverse=True)


def peek_backup_edition(archive: Path) -> str:
    """Read a backup's archive index to see which edition it holds, without extracting."""
    try:
        with zipfile.ZipFile(archive, "r") as zf:
            names = zf.namelist()
    except (OSError, zipfile.BadZipFile):
        return EDITION_JAVA

    roots = {name.split("/", 1)[0] for name in names}
    return EDITION_BEDROCK if roots.intersection(BEDROCK_BINARY_NAMES) else EDITION_JAVA


def detect_backup_layout(staged: Path, source: ServerInfo | None) -> tuple[str, str]:
    """Work out (edition, loader) from the files a backup actually contains.

    The archive is the only reliable witness for a backup browsed off disk; a
    backup taken from a known server just confirms what that server already says.
    """
    from niksnaks_hosting.shared.backend.loader_launch import is_loader_installed

    if any((staged / name).is_file() for name in BEDROCK_BINARY_NAMES):
        return EDITION_BEDROCK, LOADER_FABRIC
    if source and is_bedrock(source.edition):
        return EDITION_BEDROCK, LOADER_FABRIC

    for loader in (LOADER_NEOFORGE, LOADER_FORGE, LOADER_FABRIC):
        if is_loader_installed(staged, loader):
            return EDITION_JAVA, loader

    return EDITION_JAVA, source.loader_type if source else LOADER_FABRIC


# -- making them ---------------------------------------------------------------------------


def back_up_world(info: ServerInfo, auto: bool = False, progress_callback=None) -> tuple[bool, str]:
    root = info.server_dir
    if not root.exists():
        return False, _("Server directory does not exist")

    worlds = world_dirs(root)
    if not worlds:
        return False, _("No world folder found")

    prefix = AUTO_BACKUP_PREFIXES[0] if auto else WORLD_BACKUP_PREFIXES[0]
    name = f"{prefix}{datetime.now().strftime('%Y%m%d-%H%M%S')}"

    def on_file(done: int, total: int) -> None:
        if progress_callback:
            progress_callback(done / total, _("Backing up world... {}/{}").format(done, total))

    try:
        # Listing first costs a second walk but is what turns the zip loop into a
        # fraction; without it a backup taken while the app is quitting looks hung.
        files = [item for item in worlds[0].rglob("*") if item.is_file()]
        backup_path = _write_backup(root / BACKUPS_DIR, name, root, files, on_file)
    except Exception as e:
        return False, str(e)

    return True, backup_path.name


def back_up_everything(info: ServerInfo) -> tuple[bool, str]:
    root = info.server_dir
    if not root.exists():
        return False, _("Server directory does not exist")

    backups_dir = root / BACKUPS_DIR
    version = info.mc_version if info.mc_version else "unknown"
    name = f"{FULL_BACKUP_PREFIXES[0]}{version}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"

    try:
        files = [item for item in root.rglob("*") if item.is_file() and not item.is_relative_to(backups_dir)]
        backup_path = _write_backup(backups_dir, name, root, files)
    except Exception as e:
        return False, str(e)

    return True, backup_path.name


def _write_backup(backups_dir: Path, name: str, root: Path, files: list[Path], on_file=None) -> Path:
    """Zip *files* into backups_dir as <name>.zip, a name that only appears once the zip is complete."""
    backups_dir.mkdir(parents=True, exist_ok=True)
    part = backups_dir / f".{name}-{uuid.uuid4().hex}.part"
    # Journaled so that one cut off by a quit is deleted at the next launch.
    register_pending_deletion(part)
    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as zf:
            for done, item in enumerate(files, start=1):
                zf.write(item, arcname=item.relative_to(root).as_posix())
                if on_file:
                    on_file(done, len(files))
        with _backup_name_lock:
            target = backups_dir / f"{name}.zip"
            copy = 1
            while target.exists():
                copy += 1
                target = backups_dir / f"{name}-{copy}.zip"
            part.rename(target)
    except BaseException:
        delete_registered(part)
        raise
    unregister_pending_deletion(part)
    return target


def delete_old_backups(info: ServerInfo) -> None:
    """Delete this app's backups older than BACKUP_MAX_AGE_DAYS, except the newest few of each kind."""
    backups_dir = info.server_dir / BACKUPS_DIR
    if not backups_dir.is_dir():
        return
    dated = []
    for path in backups_dir.glob("*.zip"):
        try:
            dated.append((path.stat().st_mtime, path))
        except OSError:
            continue
    dated.sort(reverse=True)
    cutoff = time.time() - BACKUP_MAX_AGE_DAYS * 86400
    for prefixes in BACKUP_KINDS:
        of_kind = [(mtime, path) for mtime, path in dated if path.name.startswith(prefixes)]
        for mtime, path in of_kind[BACKUPS_KEPT_PER_KIND:]:
            if mtime < cutoff:
                with contextlib.suppress(OSError):
                    path.unlink()


# -- putting them back ---------------------------------------------------------------------


def restore(info: ServerInfo, zip_path: Path, report: Report) -> None:
    """Put a backup back on disk, reporting (fraction, message) as it goes. Raises when it fails."""
    unpack = _restore_on_host if info.is_remote else _restore_here
    unpack(info, zip_path, is_full_backup(zip_path), report)


def _restore_here(info: ServerInfo, zip_path: Path, is_full: bool, report: Report) -> None:
    """restore for a server on this computer.

    The work splits into reading the archive out to a staging folder and copying that
    into the server, and both halves are slow enough to be worth showing separately.
    """
    root = info.server_dir
    with scratch_dir("niksnaks-hosting-restore-") as td:
        tmp_root = td.resolve()

        report(0.01, _("Reading backup..."))
        safe_extract_zip(
            zip_path,
            tmp_root,
            on_progress=lambda done, total, name: report(
                0.02 + 0.48 * (done / total if total else 1.0),
                _("Reading backup... {}/{}").format(done, total),
            ),
        )

        # Copying is the other half of the work, so it needs its own file count
        # to divide by. The tree was just written, so this walk is cheap.
        copy_total = 0
        copied = 0

        def on_copied(_name: str) -> None:
            nonlocal copied
            copied += 1
            report(
                0.55 + 0.42 * (copied / copy_total if copy_total else 1.0),
                _("Restoring files... {}/{}").format(copied, copy_total),
            )

        if is_full:
            report(0.51, _("Clearing old server files..."))
            for item in root.iterdir():
                if item.name in BACKUP_DIR_NAMES:
                    continue
                # Anything that survives here ends up mixed into the restored
                # server, so locked and read-only files must go too.
                robust_rmtree(item)

            copy_total = count_files(tmp_root)
            report(0.55, _("Restoring files..."))
            for item in tmp_root.iterdir():
                copy_tree_with_progress(item, root / item.name, on_file=on_copied)
        else:
            extracted_worlds = world_dirs(tmp_root)
            if not extracted_worlds:
                raise OSError(_("This backup does not contain any world data."))
            backed_up = extracted_worlds[0]

            bedrock = is_bedrock(info.edition)
            container = root / BEDROCK_WORLDS_DIR if bedrock else root
            container.mkdir(parents=True, exist_ok=True)
            # The backup goes back as the world server.properties names, whatever
            # its folder was called when it was taken, so that it is the one the
            # server loads. That folder is all that is cleared: a world backup
            # holds one world and nothing else, so whatever else got deleted here
            # would be gone for good.
            dst = container / configured_level_name(root)

            copy_total = count_files(backed_up)
            report(0.51, _("Clearing the old world..."))
            remove_world_folders(info, dst)

            report(0.55, _("Restoring world..."))
            copy_tree_with_progress(backed_up, dst, on_file=on_copied)


def _restore_on_host(info: ServerInfo, zip_path, is_full: bool, report: Report) -> None:
    """restore for a server on a host, where the backup zip already is."""
    host = info.host
    root = info.server_dir
    sweep_host_leftovers(info)
    report(0.05, _("Unpacking backup on {}...").format(host.name))
    staging = unpack_on_host(info, zip_path)
    try:
        if is_full:
            report(0.5, _("Clearing old server files..."))
            kept = (*BACKUP_DIR_NAMES, staging.name)
            remove_world_folders(info, *(item for item in root.iterdir() if item.name not in kept))
            report(0.8, _("Restoring files..."))
            for item in staging.iterdir():
                if item.name not in BACKUP_DIR_NAMES:
                    item.rename(root / item.name)
            return

        extracted = world_dirs(staging)
        if not extracted:
            raise OSError(_("This backup does not contain any world data."))
        container = root / BEDROCK_WORLDS_DIR if is_bedrock(info.edition) else root
        container.mkdir(parents=True, exist_ok=True)
        dst = container / configured_level_name(root)
        report(0.5, _("Clearing the old world..."))
        remove_world_folders(info, dst)
        report(0.8, _("Restoring world..."))
        extracted[0].rename(dst)
    finally:
        remove_on_host_quietly(host, staging)
