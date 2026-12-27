from __future__ import annotations

import contextlib
import os
import shutil
import sys
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from niksnaks_hosting.shared.backend.config_manager import ConfigManager, configured_level_name
from niksnaks_hosting.shared.utils.constants import BEDROCK_WORLDS_DIR, is_bedrock
from niksnaks_hosting.shared.utils.deletion import robust_rmtree
from niksnaks_hosting.shared.utils.storage import scratch_dir
from niksnaks_hosting.shared.utils.worlds import pick_world_dir

if TYPE_CHECKING:
    from niksnaks_hosting.shared.backend.server_manager import ServerInfo

# Bedrock worlds come as .mcworld. This app's own exports and backups are plain .zip.
WORLD_ARCHIVE_SUFFIXES = (".mcworld", ".zip")

HOST_UNPACK_PREFIX = ".niksnaks-hosting-unpack-"
HOST_IMPORT_PREFIX = ".niksnaks-hosting-import-"
HOST_STAGING_PREFIXES = (HOST_UNPACK_PREFIX, HOST_IMPORT_PREFIX)
# Unpacking the backup of a whole server can take a slow host longer than the usual ten
# minutes.
HOST_UNPACK_TIMEOUT = 3600.0


def _restore_exec_bits(archive: zipfile.ZipFile, destination: Path) -> None:
    """Set the execute permissions again, which zipfile.extractall drops.

    Without this, a Bedrock server restored from a backup cannot start.
    """
    if sys.platform == "win32":
        return
    for entry in archive.infolist():
        if entry.is_dir() or not (entry.external_attr >> 16) & 0o111:
            continue
        target = destination / entry.filename
        try:
            target.chmod(target.stat().st_mode | 0o111)
        except OSError:
            continue

def safe_extract_zip(
    archive: Path,
    destination: Path,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> None:
    """Extract *archive* into *destination*, refusing entries that would end up outside it.

    With *on_progress* the files are extracted one at a time, to report (done, total, name).
    extractall is faster but reports nothing, and a world of a few gigabytes then looks like a
    hang.
    """
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with zipfile.ZipFile(archive, "r") as zf:
        entries = zf.infolist()
        for entry in entries:
            if not (root / entry.filename).resolve().is_relative_to(root):
                raise ValueError(_("Archive contains invalid paths."))

        if on_progress is None:
            zf.extractall(root)
        else:
            total = len(entries)
            for done, entry in enumerate(entries, start=1):
                zf.extract(entry, root)
                on_progress(done, total, entry.filename)

        _restore_exec_bits(zf, root)

def copy_tree_with_progress(
    source: Path,
    destination: Path,
    on_file: Callable[[str], None] | None = None,
) -> None:
    """Copy a file or a whole folder, reporting each file.

    shutil.copytree has no callback per file, so a restore would show no progress for a minute
    or two. Going down one level at a time builds every target from its own parent.
    relative_to is not reliable on a staging path with mixed separators.
    """
    if not source.is_dir():
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        if on_file:
            on_file(source.name)
        return

    destination.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        copy_tree_with_progress(item, destination / item.name, on_file=on_file)

def count_files(root: Path) -> int:
    """The number of files under *root*, for the progress of a copy."""
    return sum(len(files) for _parent, _subdirs, files in os.walk(root))


def remove_world_folders(info: ServerInfo, *folders: Path) -> None:
    """Delete the world folders that a reset, an import or a restore replaces.

    Only the folders named here are touched. Raises OSError if one cannot be removed
    completely, because the new world is copied to the same place and would be mixed with the
    old one.
    """
    for folder in folders:
        if not (folder.exists() or folder.is_symlink()):
            continue
        if info.is_remote:
            info.host.ops.remove_tree(info.host, str(folder))
            gone = not folder.exists()
        else:
            gone = robust_rmtree(folder)
        if not gone:
            raise OSError(_("Could not delete {}. Close any program that is using it and try again.").format(folder))


def remove_on_host_quietly(host, path) -> None:
    """Clean up after an import or restore. A failure here must not hide the result."""
    with contextlib.suppress(Exception):
        host.ops.remove_tree(host, str(path))


def sweep_host_leftovers(info: ServerInfo) -> None:
    """Delete what an interrupted import or restore left in the server folder."""
    host = info.host
    for item in info.server_dir.iterdir():
        if item.name.startswith(HOST_STAGING_PREFIXES):
            host.ops.remove_tree(host, str(item))


def unpack_on_host(info: ServerInfo, archive):
    """Unpack a zip that is on the server's host into a new folder inside the server."""
    host = info.host
    staging = info.server_dir / f"{HOST_UNPACK_PREFIX}{uuid.uuid4().hex}"
    staging.mkdir(parents=True)
    try:
        result = host.ops.extract_archive(host, str(archive), str(staging), timeout=HOST_UNPACK_TIMEOUT)
        if not result.ok:
            raise OSError(
                _("Could not unpack {} on {}: {}").format(
                    archive.name, host.name, result.output or _("exit status {}").format(result.exit_status)
                )
            )
    except BaseException:
        remove_on_host_quietly(host, staging)
        raise
    return staging


def _paths_overlap(a: Path, b: Path) -> bool:
    """Whether one of two folders on this computer is the other, or is inside it."""
    if not (isinstance(a, Path) and isinstance(b, Path)):
        # A folder on a host and one chosen here cannot be the same.
        return False
    a, b = a.resolve(), b.resolve()
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def is_importable_world_dir(item: Path) -> bool:
    if not item.is_dir():
        return False
    if not (item / "level.dat").is_file():
        return False

    markers = (
        "db",  # Bedrock keeps every dimension in one LevelDB
        "region",
        "data",
        "playerdata",
        "poi",
        "entities",
        "stats",
        "advancements",
        "dimensions",
        "DIM-1",
        "DIM1",
        "session.lock",
        "uid.dat",
    )
    return any((item / marker).exists() for marker in markers)


def world_dirs(server_root: Path) -> list[Path]:
    if not server_root.is_dir():
        return []

    level_name = configured_level_name(server_root)

    # Bedrock keeps its worlds in worlds/<level-name>/.
    bedrock_root = server_root / BEDROCK_WORLDS_DIR
    if bedrock_root.is_dir():
        found = pick_world_dir(bedrock_root, level_name)
        if found:
            return found

    # The world the server loads, and not the first one by name. With a level-name other than
    # "world", that used to be an old copy or a modpack folder.
    return pick_world_dir(server_root, level_name)


def _find_world_root(extracted: Path) -> Path | None:
    """Find the world inside an extracted archive.

    A .mcworld has level.dat at the top of the archive. This app's own world zips have it one
    level down, in the world's folder.
    """
    if is_importable_world_dir(extracted):
        return extracted

    try:
        children = sorted((p for p in extracted.iterdir() if p.is_dir()), key=lambda p: p.name.lower())
    except OSError:
        return None

    return next((child for child in children if is_importable_world_dir(child)), None)


def reset_world(info: ServerInfo, seed: str = "", level_type: str = "") -> tuple[bool, str]:
    root = info.server_dir
    bedrock = is_bedrock(info.edition)
    level_name = configured_level_name(root)
    # Bedrock makes worlds/<level-name>/ again at the next start and keeps the name.
    container = root / BEDROCK_WORLDS_DIR if bedrock else root
    world_dir = container / (level_name or "Bedrock level") if bedrock else root / "world"

    try:
        container.mkdir(parents=True, exist_ok=True)
        remove_world_folders(info, container / level_name, world_dir)

        world_dir.mkdir(parents=True, exist_ok=True)
        cfg = ConfigManager(root)
        cfg.load()
        if not bedrock:
            cfg.set_value("level-name", "world")
        cfg.set_value("level-seed", seed.strip())
        if level_type and not bedrock:
            cfg.set_value("level-type", level_type)
        cfg.save()
    except Exception as e:
        return False, str(e)

    return True, world_dir.name


def import_world(info: ServerInfo, source: str | Path) -> tuple[bool, str]:
    """Import a world from a folder or from a .mcworld/.zip archive."""
    src = Path(source).expanduser()

    if src.is_file():
        if src.suffix.lower() not in WORLD_ARCHIVE_SUFFIXES:
            return False, _("Select a .mcworld or .zip world archive")
        with scratch_dir("niksnaks-hosting-world-") as td:
            staged = td / "extracted"
            try:
                safe_extract_zip(src, staged)
            except (OSError, ValueError, zipfile.BadZipFile) as e:
                return False, str(e)

            world = _find_world_root(staged)
            if not world:
                return False, _("Archive does not contain a Minecraft world")
            return _replace_world(info, world)

    if not src.is_dir():
        return False, _("Selected world folder does not exist")
    if not is_importable_world_dir(src):
        return False, _("Selected folder does not look like a Minecraft world")

    return _replace_world(info, src)


def _replace_world(info: ServerInfo, src: Path) -> tuple[bool, str]:
    root = info.server_dir
    bedrock = is_bedrock(info.edition)
    level_name = configured_level_name(root)
    container = root / BEDROCK_WORLDS_DIR if bedrock else root
    dst = container / (level_name or "Bedrock level") if bedrock else root / "world"
    replaced = (container / level_name, dst)
    # The world being imported can be inside the folders that are about to be deleted, when
    # the user picks the server's own world. Deleting first would lose both.
    if any(_paths_overlap(src, folder) for folder in replaced):
        return False, _("This is the server's own world folder. Choose a copy stored somewhere else.")
    if info.is_remote:
        return _replace_world_on_host(info, src, container, dst, replaced)
    try:
        container.mkdir(parents=True, exist_ok=True)
        remove_world_folders(info, *replaced)
    except OSError as e:
        # Nothing has been copied yet, so there is nothing to clean up.
        return False, str(e)

    try:
        shutil.copytree(src, dst)
        _point_config_at_world(root, bedrock, src)
    except Exception as e:
        if dst.exists():
            robust_rmtree(dst)
        return False, str(e)

    return True, dst.name


def _replace_world_on_host(info: ServerInfo, src: Path, container, dst, replaced) -> tuple[bool, str]:
    """The same for a server on a host: upload one zip, unpack it there, then swap the folders."""
    host = info.host
    staging = None
    uploaded = info.server_dir / f"{HOST_IMPORT_PREFIX}{uuid.uuid4().hex}.zip"
    try:
        sweep_host_leftovers(info)
        try:
            with scratch_dir("niksnaks-hosting-world-") as td:
                archive = td / "world.zip"
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
                    for item in src.rglob("*"):
                        if item.is_file():
                            zf.write(item, arcname="world/" + item.relative_to(src).as_posix())
                host.upload(archive, uploaded)
            staging = unpack_on_host(info, uploaded)
        finally:
            with contextlib.suppress(Exception):
                uploaded.unlink(missing_ok=True)

        container.mkdir(parents=True, exist_ok=True)
        remove_world_folders(info, *replaced)
        (staging / "world").rename(dst)
        _point_config_at_world(info.server_dir, is_bedrock(info.edition), src)
    except Exception as e:
        return False, str(e)
    finally:
        if staging is not None:
            remove_on_host_quietly(host, staging)

    return True, dst.name


def _point_config_at_world(root, bedrock: bool, src: Path) -> None:
    # Bedrock worlds keep their settings in the level and not in server.properties. Their
    # level.dat is not the Java NBT format that this reader understands.
    if bedrock:
        return
    from niksnaks_hosting.shared.utils.nbt_utils import get_world_info

    seed, wtype = get_world_info(src)
    cfg = ConfigManager(root)
    cfg.load()
    cfg.set_value("level-name", "world")
    cfg.set_value("level-seed", seed or "")
    if wtype:
        cfg.set_value("level-type", wtype)
    cfg.save()


def export_world(info: ServerInfo, world: str | Path, destination: str | Path) -> tuple[bool, str]:
    world_path = Path(world)
    if not world_path.is_absolute():
        world_path = info.server_dir / world_path
    if not world_path.is_dir():
        return False, _("World folder does not exist")

    try:
        world_path.resolve().relative_to(info.server_dir.resolve())
    except ValueError:
        return False, _("World folder is outside this server")

    dest = Path(destination).expanduser()
    if dest.suffix.lower() not in WORLD_ARCHIVE_SUFFIXES:
        dest = dest.with_name(dest.name + ".zip")
    dest.parent.mkdir(parents=True, exist_ok=True)

    # Minecraft only accepts a .mcworld with its contents at the top of the archive. This
    # app's own .zip exports keep the world's folder.
    flat = dest.suffix.lower() == ".mcworld"

    try:
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
            for item in world_path.rglob("*"):
                if not item.is_file():
                    continue
                relative = item.relative_to(world_path)
                arc = relative if flat else Path(world_path.name) / relative
                zf.write(item, arcname=str(arc).replace("\\", "/"))
    except Exception as e:
        return False, str(e)

    return True, str(dest)
