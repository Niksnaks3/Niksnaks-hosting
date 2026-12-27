import json
import re
import shutil
import threading
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from niksnaks_hosting.shared.backend import backups, component_updates, world_files
from niksnaks_hosting.shared.backend.bedrock_manager import (
    BEDROCK_PRESERVED_FILES,
    BedrockManager,
    BedrockVersionOption,
)
from niksnaks_hosting.shared.backend.config_manager import ConfigManager
from niksnaks_hosting.shared.backend.download_manager import DownloadManager
from niksnaks_hosting.shared.backend.java_manager import JavaManager
from niksnaks_hosting.shared.backend.playit_config import load_playit_config
from niksnaks_hosting.shared.backend.playit_manager import PlayitManager
from niksnaks_hosting.shared.backend.preferences_manager import PreferencesManager
from niksnaks_hosting.shared.backend.server_process import ServerProcess, running_server_pids
from niksnaks_hosting.shared.backend.stats import ServerStats
from niksnaks_hosting.shared.core.events import EventEmitter
from niksnaks_hosting.shared.utils.constants import (
    BEDROCK_DEFAULT_PORT,
    BEDROCK_SERVER_BINARY,
    CONFIG_FILE,
    DEFAULT_RAM_MB,
    DEFAULT_SERVER_PORT,
    EDITION_BEDROCK,
    EDITION_JAVA,
    LOADER_FABRIC,
    LOADER_NEOFORGE,
    MAX_SERVER_PORT,
    MIN_SERVER_PORT,
    SERVERS_DIR,
    USER_ICON_FILE,
    ServerStatus,
    default_port_for_edition,
    get_forge_full_version,
    get_loader_display_name,
    get_required_java_version,
    is_bedrock,
    normalize_edition,
    normalize_loader,
    ports_bound_by,
    uses_installer,
)
from niksnaks_hosting.shared.utils.deletion import (
    delete_registered,
    extended_path,
    register_pending_deletion,
    unregister_pending_deletion,
)
from niksnaks_hosting.shared.utils.storage import (
    free_bytes,
    human_size,
    install_space_needed,
    replace_file,
    scratch_dir,
)

# Where servers go on a host. This is in the login user's home, so no extra privileges are
# needed.
REMOTE_SERVERS_DIR = "niksnaks-hosting/servers"

UPDATE_WORK_PREFIX = ".niksnaks-hosting-update-"
LOADER_SCRIPT_FILES = ("run.bat", "run.sh", "user_jvm_args.txt")

# How long stop_all waits per server when the main loop is already gone.
# shutdown_all_gracefully uses the longer default of the process.
EMERGENCY_STOP_SECONDS = 10.0

class RuntimeSwapError(Exception):
    """A new server runtime could not be moved into place. undone says whether the old one is back."""

    def __init__(self, error: Exception, undone: bool):
        super().__init__(str(error))
        self.undone = undone


def _swap_in_runtime(root: Path, staged: Path, stash: Path, installer: bool) -> None:
    """Move the old loader runtime from *root* into *stash*, and the one in *staged* into *root*."""
    from niksnaks_hosting.shared.backend.loader_launch import FABRIC_LAUNCH_JAR, LOADER_JAR_GLOBS

    # Only the files of a runtime. Anything else an installer writes stays in the staging
    # folder, so it cannot replace existing mods, config or worlds.
    incoming = [
        item
        for item in staged.iterdir()
        if item.name == "libraries" or item.name in LOADER_SCRIPT_FILES or item.suffix == ".jar"
    ]
    outgoing = {root / item.name for item in incoming} | {root / "server.jar", root / FABRIC_LAUNCH_JAR}
    if installer:
        outgoing.update(root / name for name in LOADER_SCRIPT_FILES)
        for pattern in LOADER_JAR_GLOBS.values():
            outgoing.update(jar for jar in root.glob(pattern) if "installer" not in jar.name.lower())
    moves = [(path, stash / path.name) for path in outgoing if path.exists() or path.is_symlink()]
    moves += [(item, root / item.name) for item in incoming]

    stash.mkdir()
    done: list[tuple[Path, Path]] = []
    try:
        for source, target in moves:
            source.rename(target)
            done.append((source, target))
    except OSError as error:
        undone = True
        for source, target in reversed(done):
            try:
                target.rename(source)
            except OSError:
                undone = False
        raise RuntimeSwapError(error, undone) from error


def _merge_into(root: Path, staged: Path, stash: Path, keep: frozenset[str] = frozenset()) -> None:
    """Move what *staged* holds into *root* file by file, and the files it replaces into *stash*.

    Folders are merged, so other content in them stays, such as a pack the user added. A
    top-level name in *keep* that *root* already has is left alone.
    """
    done: list[tuple[Path, Path]] = []

    def move(source: Path, target: Path) -> None:
        source.rename(target)
        done.append((source, target))

    def merge(source_dir: Path, target_dir: Path, stash_dir: Path, top: bool) -> None:
        for item in sorted(source_dir.iterdir()):
            target = target_dir / item.name
            if not (target.exists() or target.is_symlink()):
                move(item, target)
            elif top and item.name in keep:
                continue
            elif item.is_dir() and target.is_dir():
                merge(item, target, stash_dir / item.name, False)
            elif item.is_dir() or target.is_dir():
                raise IsADirectoryError(f"{target} is in the way of the new server files")
            else:
                stash_dir.mkdir(parents=True, exist_ok=True)
                move(target, stash_dir / item.name)
                move(item, target)

    try:
        merge(staged, root, stash, True)
    except OSError as error:
        undone = True
        for source, target in reversed(done):
            try:
                target.rename(source)
            except OSError:
                undone = False
        raise RuntimeSwapError(error, undone) from error

DAILY_BACKUP_KINDS = ("off", "world", "full")
DEFAULT_DAILY_TIME = "04:00"


def valid_daily_time(value: str) -> str:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    if not match:
        return ""
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return ""
    return f"{hour:02d}:{minute:02d}"


class ServerInfo:
    def __init__(self, data: dict):
        self.id: str = data.get("id", str(uuid.uuid4()))
        self.name: str = data.get("name", _("Unnamed Server"))
        self.mc_version: str = data.get("mc_version", "")

        # Servers created before Bedrock support existed have no edition stored.
        self.edition: str = normalize_edition(data.get("edition", EDITION_JAVA))
        self.loader_type: str = normalize_loader(data.get("loader_type", LOADER_FABRIC))
        self.loader_version: str = data.get("loader_version", "")

        stored_ram = int(data.get("ram_mb") or 0)
        self.ram_mb: int = stored_ram if stored_ram > 0 else DEFAULT_RAM_MB
        self.java_version: int = data.get("java_version", 21)
        self.jvm_args: str = data.get("jvm_args", "")
        self.icon_path: str = data.get("icon_path", "")
        self.created_at: str = data.get("created_at", datetime.now().isoformat())
        self.path: str = data.get("path", "")
        self.autostart: bool = data.get("autostart", False)
        # Empty means this computer. Servers made before SSH support have no value, so they
        # need no migration.
        self.host_id: str = str(data.get("host_id", "") or "")
        # Only set for a server adopted from the copy of this app on the host, when its id was
        # already in use here. The unit name and the folder on the host are built from it, so
        # both apps mean the same server.
        self.remote_id: str = str(data.get("remote_id", "") or "")
        # True for a server this app made on a host. The copy of this app over there gets its
        # record and every change to it. False for an adopted server, whose record belongs to
        # that other copy. Writing over it would undo its settings.
        self.mirrored: bool = bool(data.get("mirrored", False))
        self.daily_restart: bool = bool(data.get("daily_restart", False))
        backup = str(data.get("daily_backup", "off") or "off")
        self.daily_backup: str = backup if backup in DAILY_BACKUP_KINDS else "off"
        self.daily_time: str = valid_daily_time(str(data.get("daily_time", "") or "")) or DEFAULT_DAILY_TIME

    @property
    def is_remote(self) -> bool:
        return bool(self.host_id)

    @property
    def unit_id(self) -> str:
        """The id the host uses for this server, which can differ from the local one."""
        return self.remote_id or self.id

    @property
    def host(self):
        """The machine this server lives on."""
        from niksnaks_hosting.shared.remote.hosts_manager import get_hosts_manager

        return get_hosts_manager().require(self.host_id)

    @property
    def server_dir(self) -> Path:
        """The server's folder, on whichever machine it is.

        For a remote server this is a RemotePath, which has the same methods as a Path but
        works over SFTP. Callers can use the same code for both.
        """
        if self.is_remote:
            return self.host.path(self.path or f"{self.host.home}/{REMOTE_SERVERS_DIR}/{self.id}")
        if self.path:
            return Path(self.path)
        return SERVERS_DIR / self.id

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "mc_version": self.mc_version,
            "edition": self.edition,
            "loader_type": self.loader_type,
            "loader_version": self.loader_version,
            "ram_mb": self.ram_mb,
            "java_version": self.java_version,
            "jvm_args": self.jvm_args,
            "icon_path": self.icon_path,
            "created_at": self.created_at,
            "path": str(self.server_dir),
            "autostart": self.autostart,
            "host_id": self.host_id,
            "remote_id": self.remote_id,
            "mirrored": self.mirrored,
            "daily_restart": self.daily_restart,
            "daily_backup": self.daily_backup,
            "daily_time": self.daily_time,
        }

def _config_stamp() -> tuple[int, int]:
    """Values that change whenever anything writes to servers.json."""
    try:
        stat = CONFIG_FILE.stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (0, 0)


def _disk_servers() -> list[dict]:
    """The entries in servers.json right now, whoever wrote them."""
    try:
        with open(CONFIG_FILE) as f:
            data = json.load(f)
        entries = data["servers"]
    except Exception:
        return []
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def _adopt_fields(existing: ServerInfo, fresh: ServerInfo) -> None:
    """Copy the changes another copy of this app made into this object.

    The object is kept, because the server's process, config and row all refer to it. The id
    is never copied, because it is what makes the two records the same server.
    """
    for field in fresh.to_dict():
        if field != "id":
            setattr(existing, field, getattr(fresh, field))


def _host_record(info: ServerInfo) -> dict:
    """The entry that the server's own machine should keep in its list."""
    record = info.to_dict()
    # On that machine it is a local server.
    record["id"] = info.unit_id
    record["host_id"] = ""
    record["remote_id"] = ""
    record.pop("mirrored", None)
    # The unit already starts it at boot. If the other app did so too, the same world would be
    # started twice.
    record["autostart"] = False
    record["daily_restart"] = False
    record["daily_backup"] = "off"
    return record


@dataclass
class StartRefusal:
    """Why start_server did not start a server. *kind* is missing, busy, mods, port or closing."""

    kind: str
    message: str
    port_type: str = ""
    port: int = 0
    own_port: bool = False


class ServerManager(EventEmitter):
    def __init__(self):
        super().__init__()
        self._servers: dict[str, ServerInfo] = {}
        self._processes: dict[str, ServerProcess] = {}
        self._mods_operation_counts: dict[str, int] = {}
        self._mods_operation_lock = threading.Lock()
        self._stats: dict[str, ServerStats] = {}
        self._remote_java: dict[str, object] = {}
        # A server's picture is in its folder, so for a remote server every look is an SFTP
        # read. The sidebar looks each time a row is rebuilt, so the picture is cached.
        self._icon_cache: dict[str, bytes] = {}
        # Held during one sweep over the servers, so sweeps cannot overlap when a host is
        # slow.
        self._remote_refresh = threading.Semaphore(1)
        # What servers.json held when this app last read or wrote it, and which ids this app
        # deleted. On disk, a server that another copy just added looks the same as one this
        # app just removed. These two tell them apart.
        self._config_stamp: tuple[int, int] = (0, 0)
        self._disk_ids: set[str] = set()
        self._forgotten: set[str] = set()
        # The last record sent to each host for the servers made there, so an unchanged record
        # is not sent again.
        self._mirrored: dict[str, str] = {}
        self._mirror_queue: set[str] = set()
        self._mirror_lock = threading.Lock()
        self._mirror_busy = False
        # get_process is called from the main thread and from the sweep. Without a lock, two
        # callers could each build a process for the same server, and one of them would keep a
        # console reader running unused.
        self._process_lock = threading.RLock()
        self._save_lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._closing = False
        self.java_manager = JavaManager()
        self.download_manager = DownloadManager()
        self.bedrock_manager = BedrockManager()
        self.playit_manager = PlayitManager()
        self.preferences = PreferencesManager()
        self._load()

    def _load(self):
        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE) as f:
                    data = json.load(f)
                for entry in data.get("servers", []):
                    info = ServerInfo(entry)
                    self._servers[info.id] = info
                self._disk_ids = set(self._servers)
            except Exception as e:
                print(f"Failed to load servers: {e}")
        self._config_stamp = _config_stamp()

    def _save(self):
        """Write the list, and keep entries in the file that this app does not know.

        A copy of this app on another computer can add an entry to this file when it makes a
        server here, and this app may not have read it yet. An unknown id is therefore written
        back unchanged, and the next sweep reads it.
        """
        # The window, the web panel's threads and the scheduler all save. Two saves at once
        # used to damage the file, because one moved the shared staging file into place while
        # the other was still writing it.
        with self._save_lock:
            # One copy of the list for the whole write, because a sweep on another thread can
            # add or remove a server meanwhile.
            listed = list(self._servers.values())
            records = [info.to_dict() for info in listed]
            known = {info.id for info in listed} | self._forgotten
            carried = False
            for entry in _disk_servers():
                entry_id = str(entry.get("id", "") or "")
                if entry_id and entry_id not in known:
                    records.append(entry)
                    carried = True

            try:
                CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
                # Written beside the real file and moved into place. Another copy of this app
                # reads the file whenever it changes, and a half-written one would look as if
                # every server was deleted.
                replace_file(CONFIG_FILE, json.dumps({"servers": records}, indent=2))
                self._disk_ids = {str(r.get("id", "") or "") for r in records}
                # Normally the file now holds only what this app knows, so it does not have to
                # be read again. If it also holds an entry this app has not read, the mark
                # stays unset and the next sweep reads the file.
                self._config_stamp = (0, 0) if carried else _config_stamp()
            except Exception as e:
                print(f"Failed to save servers: {e}")

        self._mirror_to_hosts()

    def absorb_external_changes(self) -> bool:
        """Read what another copy of this app has written to the server list.

        A copy on another computer adds an entry here when it makes a server on this machine,
        and removes it when the server is deleted. Reading the file after every change makes
        those servers appear here without a restart.
        """
        stamp = _config_stamp()
        if stamp == self._config_stamp:
            return False
        self._config_stamp = stamp

        try:
            with open(CONFIG_FILE) as f:
                data = json.load(f)
            entries = data["servers"]
            if not isinstance(entries, list):
                return False
        except Exception:
            # An unreadable file does not mean that there are no servers. Treating it as an
            # empty list would empty the window.
            return False

        changed = False
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            server_id = str(entry.get("id", "") or "")
            if not server_id or server_id in self._forgotten:
                continue
            seen.add(server_id)
            try:
                fresh = ServerInfo(entry)
            except Exception:
                continue
            existing = self._servers.get(server_id)
            if existing is None:
                # A separate signal, because nobody at this computer asked for this server and
                # the window should not select it.
                self._servers[server_id] = fresh
                self.emit_on_main_thread("server-appeared", server_id)
                changed = True
            elif existing.to_dict() != fresh.to_dict():
                _adopt_fields(existing, fresh)
                self._icon_cache.pop(server_id, None)
                self.emit_on_main_thread("server-changed", server_id)
                changed = True

        # Only entries that were in the file last time count as removed. A server this app has
        # just added is not in the file yet, and must stay.
        for server_id in sorted(self._disk_ids - seen):
            if server_id not in self._servers:
                continue
            self._servers.pop(server_id, None)
            self._processes.pop(server_id, None)
            self._icon_cache.pop(server_id, None)
            self.emit_on_main_thread("server-removed", server_id)
            changed = True

        self._disk_ids = seen
        return changed

    # ------------------------------------------------------------ the other end
    def _mirror_to_hosts(self) -> None:
        """Send each host's copy of this app the records of the servers made on it from here.

        Always on a thread, because it is an SSH round trip per host and it runs after
        ordinary actions such as a rename. An unreachable host gets the records in the next
        round.
        """
        ids = [info.id for info in list(self._servers.values()) if info.host_id and info.mirrored]
        if not ids:
            return
        with self._mirror_lock:
            self._mirror_queue.update(ids)
            if self._mirror_busy:
                return
            self._mirror_busy = True
        threading.Thread(target=self._mirror_worker, daemon=True).start()

    def _mirror_worker(self) -> None:
        from niksnaks_hosting.shared.remote.remote_registry import publish_server

        while True:
            with self._mirror_lock:
                if not self._mirror_queue:
                    self._mirror_busy = False
                    return
                server_id = self._mirror_queue.pop()

            info = self._servers.get(server_id)
            if info is None or not (info.host_id and info.mirrored):
                continue
            try:
                record = _host_record(info)
                written = json.dumps(record, sort_keys=True)
                if self._mirrored.get(server_id) == written:
                    continue
                if publish_server(info.host, record):
                    self._mirrored[server_id] = written
            except Exception:
                # A failure here is not reported. The record is sent again on the next change
                # or the next state sweep.
                continue

    def _withdraw_from_host(self, info: ServerInfo) -> None:
        """Remove a deleted server from the list its own machine keeps."""
        try:
            host, unit_id = info.host, info.unit_id
        except Exception:
            # The host was removed from this app, together with its servers. There is nothing
            # to send.
            return

        def worker() -> None:
            from niksnaks_hosting.shared.remote.remote_registry import withdraw_server

            try:
                withdraw_server(host, unit_id)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    @property
    def servers(self) -> list[ServerInfo]:
        return sorted(self._servers.values(), key=lambda s: s.created_at)

    def get_server(self, server_id: str) -> ServerInfo | None:
        return self._servers.get(server_id)

    def add_server(
        self,
        name: str,
        mc_version: str,
        loader_version: str = "",
        ram_mb: int = DEFAULT_RAM_MB,
        java_version: int | None = None,
        loader_type: str = LOADER_FABRIC,
        edition: str = EDITION_JAVA,
        host_id: str = "",
    ) -> ServerInfo:

        server_id = str(uuid.uuid4())
        java_ver = java_version if java_version is not None else get_required_java_version(mc_version)

        if host_id:
            from niksnaks_hosting.shared.remote.hosts_manager import get_hosts_manager
            from niksnaks_hosting.shared.remote.remote_adopt import remote_data_dir

            host = get_hosts_manager().require(host_id)
            # Inside the data folder of the app on the host, when there is one, so that app
            # can open the server. A Flatpak install can only see its own data folder, and
            # could not open one in the login user's home.
            try:
                data_dir = remote_data_dir(host)
            except Exception:
                data_dir = ""
            root = f"{data_dir}/servers" if data_dir else f"{host.home}/{REMOTE_SERVERS_DIR}"
            server_path = f"{root}/{server_id}"
        else:
            server_path = str(SERVERS_DIR / server_id)

        info = ServerInfo(
            {
                "id": server_id,
                "name": name,
                "mc_version": mc_version,
                "edition": normalize_edition(edition),
                "loader_type": normalize_loader(loader_type),
                "loader_version": loader_version,
                "ram_mb": ram_mb,
                "java_version": java_ver,
                "path": server_path,
                "host_id": host_id,
                # Made by this app on that machine, so the copy of this app there gets its
                # record.
                "mirrored": bool(host_id),
            }
        )

        info.server_dir.mkdir(parents=True, exist_ok=True)

        self._servers[server_id] = info
        self._save()
        self.emit_on_main_thread("server-added", server_id)

        return info

    def attach_server(self, info: ServerInfo) -> ServerInfo:
        """Add an existing server folder to this app's list without changing the folder.

        add_server() makes a new server, with a new id and a new folder. Here the folder
        already exists on a host with a world in it, made by another copy of this app.
        """
        if not info.id:
            raise ValueError("a server record needs an id")
        if info.id in self._servers:
            raise ValueError(f"a server with the id {info.id} is already in this app")

        self._servers[info.id] = info
        self._save()
        self.emit_on_main_thread("server-added", info.id)
        return info

    def rename_server(self, server_id: str, new_name: str):
        info = self._servers.get(server_id)
        if info:
            info.name = new_name
            self._save()
            self.emit_on_main_thread("server-changed", server_id)

    def set_server_icon(self, server_id: str, source_image: str) -> tuple[bool, str]:
        """Set a server's picture in its own folder, on whichever machine it is.

        In the server's folder every copy of this app can see it, and Minecraft reads the
        picture for its multiplayer list from the same place.
        """
        info = self._servers.get(server_id)
        if not info:
            return False, _("Server not found.")

        from niksnaks_hosting.shared.utils.image_utils import png_bytes, write_minecraft_server_icon

        try:
            picture = info.server_dir / USER_ICON_FILE
            picture.parent.mkdir(parents=True, exist_ok=True)
            picture.write_bytes(png_bytes(source_image, 128))
        except Exception as e:
            return False, _("Could not save the picture: {}").format(e)

        # A failure here is ignored. The host took the first write and will normally take this
        # one, and a pack may overwrite this file anyway.
        try:
            write_minecraft_server_icon(source_image, info.server_dir)
        except Exception:
            pass

        info.icon_path = str(picture)
        self._icon_cache.pop(server_id, None)
        self._save()
        self.emit_on_main_thread("server-changed", server_id)
        return True, ""

    def icon_bytes(self, info: ServerInfo) -> bytes:
        """A server's picture as bytes, read from its own folder.

        The path in servers.json is a path on the server's own machine, so for a remote server
        it does not exist here. Reading through the folder object works for both. The result
        is cached per server, because the sidebar asks again whenever a player joins or
        leaves.
        """
        cached = self._icon_cache.get(info.id)
        if cached is not None:
            return cached

        try:
            picture = info.server_dir / USER_ICON_FILE
            data = picture.read_bytes() if picture.is_file() else b""
        except Exception:
            # The host could not be asked, which does not mean there is no picture. Caching
            # "none" would leave the row without one until the app restarts.
            return b""

        if not data and info.icon_path and not info.is_remote:
            # An older release could store the picture outside the server folder.
            try:
                stored = Path(info.icon_path)
                if stored.is_file():
                    data = stored.read_bytes()
            except OSError:
                return b""

        self._icon_cache[info.id] = data
        return data

    def get_autostart_servers(self) -> list[ServerInfo]:
        return [server for server in self._servers.values() if server.autostart]

    def set_server_autostart(self, server_id: str, autostart: bool) -> tuple[bool, str | None]:
        info = self._servers.get(server_id)
        if not info:
            return False, _("Server not found.")

        info.autostart = autostart
        self._save()

        if info.is_remote:
            # On another machine, autostart cannot mean "when this app opens", because the
            # host can boot without anyone opening the app. The host's service manager starts
            # the server.
            def apply_remote() -> None:
                try:
                    host = info.host
                    host.ops.service(host, info.unit_id, str(info.server_dir)).enable_autostart(
                        autostart, description=info.name
                    )
                except Exception:
                    # The setting is saved anyway. An unreachable host gets it the next time
                    # its unit is written, which is at start.
                    pass

            threading.Thread(target=apply_remote, daemon=True).start()

        self.emit_on_main_thread("server-changed", server_id)
        return True, None

    def update_server_ram(self, server_id: str, ram_mb: int):
        info = self._servers.get(server_id)
        if info:
            info.ram_mb = ram_mb
            self._save()
            proc = self._processes.get(server_id)
            if proc:
                proc.ram_mb = ram_mb
            self.emit_on_main_thread("server-changed", server_id)

    def set_java_version(self, server_id: str, java_version: int) -> None:
        info = self._servers.get(server_id)
        if info:
            info.java_version = java_version
            self._save()
            self.emit_on_main_thread("server-changed", server_id)

    def set_jvm_args(self, server_id: str, jvm_args: str) -> None:
        info = self._servers.get(server_id)
        if info:
            info.jvm_args = jvm_args
            self._save()
            self.emit_on_main_thread("server-changed", server_id)

    def set_server_schedule(self, server_id: str, restart: bool, backup: str, at: str) -> tuple[bool, str]:
        info = self._servers.get(server_id)
        if not info:
            return False, _("Server not found.")
        if backup not in DAILY_BACKUP_KINDS:
            return False, _("Unknown backup kind.")
        at = valid_daily_time(at)
        if not at:
            return False, _("The time has to be HH:MM.")
        info.daily_restart = bool(restart)
        info.daily_backup = backup
        info.daily_time = at
        self._save()
        self.emit_on_main_thread("server-changed", server_id)
        return True, ""

    def create_backup(self, server_id: str, kind: str, progress_callback=None) -> tuple[bool, str]:
        if kind == "full":
            return self.create_full_backup(server_id)
        return self.create_world_backup(server_id, progress_callback=progress_callback)

    def run_daily_task(self, server_id: str) -> tuple[bool, str]:
        info = self._servers.get(server_id)
        if not info:
            return False, _("Server not found.")
        backup = info.daily_backup if not info.is_remote else "off"
        if not info.daily_restart and backup == "off":
            return True, ""
        if self.is_mod_operation_active(server_id):
            return False, _("Mods are being installed or updated.")
        process = self.get_process(server_id)
        was_running = bool(process and process.is_running)
        if backup == "off":
            if was_running:
                ok, message = self._restart_and_wait(server_id)
                return ok, message or _("Restarted")
            return True, ""

        # A web panel job may have claimed the server since the check above.
        if not self.try_begin_mod_operation(server_id):
            return False, _("Mods are being installed or updated.")
        try:
            if was_running:
                process.stop_and_wait()
            ok, message = self.create_backup(server_id, backup)
        finally:
            self.end_mod_operation(server_id)
        if was_running:
            self.start_server(server_id)
        return ok, message

    def update_server_runtime(
        self,
        server_id: str,
        mc_version: str,
        loader_version: str | None = None,
        progress_callback=None,
        compatibility_plan: dict | None = None,
        loader_type: str | None = None,
    ) -> tuple[bool, str]:

        from niksnaks_hosting.shared.utils.constants import get_required_java_version

        info = self._servers.get(server_id)
        if not info:
            return False, _("Server not found")

        if is_bedrock(info.edition):
            return False, _("Use the Bedrock updater for Bedrock Edition servers")

        if info.is_remote:
            # Refuse a server on another computer. Everything below downloads, runs and writes
            # on this computer, but would move the old loader out of the folder on the host.
            # The create-server wizard can install on a host, this function cannot yet.
            return False, _(
                "Changing the Minecraft version of a server on {} is not supported yet. "
                "Its mods and worlds would have to be rebuilt on that computer, and this "
                "app can only do that here. Nothing has been changed."
            ).format(info.host.name)

        process = self._processes.get(server_id)
        if process and process.is_active:
            return False, _("Cannot update version while server is running")

        mc_version = str(mc_version or "").strip()
        target_loader = normalize_loader(loader_type) if loader_type else info.loader_type
        if loader_version is not None:
            loader_version = str(loader_version or "").strip()
        elif target_loader != info.loader_type:

            loader_version = ""
        elif uses_installer(target_loader):

            loader_version = ""
        else:
            loader_version = info.loader_version
        if not mc_version:
            return False, _("Minecraft version is required")

        try:
            java_req = get_required_java_version(mc_version)
        except Exception:
            java_req = 21

        root = info.server_dir
        root.mkdir(parents=True, exist_ok=True)

        def progress(frac: float, msg: str) -> None:
            if progress_callback:
                progress_callback(frac, msg)

        progress(0.02, _("Creating full backup"))
        backup_ok, backup_msg = self.create_full_backup(server_id)
        if not backup_ok:
            return False, _("Could not create full backup before updating: {}").format(backup_msg)

        try:
            ok, msg, loader_version = self._install_runtime(
                root, mc_version, target_loader, loader_version, java_req, progress
            )
        except RuntimeSwapError:
            return False, _(
                "The new version could not be put in place, and the old one could not be put back "
                "completely. Restore the full backup {} to get the server working again."
            ).format(backup_msg)
        if not ok:
            return False, _("The update failed and nothing was changed: {}").format(msg)

        info.mc_version = mc_version
        info.java_version = max(info.java_version, java_req)
        info.loader_type = target_loader
        info.loader_version = loader_version
        self._save()
        existing_process = self._processes.get(server_id)
        if existing_process:
            existing_process.loader_type = target_loader

        progress(0.90, _("Checking installed content compatibility"))
        plan = compatibility_plan or component_updates.scan(info, mc_version, target_loader)

        progress(0.93, _("Updating compatible mods and datapacks"))
        applied, failed = component_updates.update_compatible(info, mc_version, plan, target_loader)

        progress(0.97, _("Moving incompatible files aside"))
        disabled = component_updates.move_incompatible_aside(info, plan)

        self.emit_on_main_thread("server-changed", server_id)
        progress(1.0, _("Server runtime updated"))

        disabled_count = sum(len(v) for v in disabled.values())
        detail = _("Updated to Minecraft {}.").format(mc_version) + _(" Updated {} compatible file(s).").format(applied)
        if disabled_count:
            detail += _(" Disabled {} incompatible file(s).").format(disabled_count)
        if failed:
            detail += _(" {} compatible update(s) failed.").format(failed)
        return True, detail

    def _install_runtime(
        self, root: Path, mc_version: str, target_loader: str, loader_version: str, java_req: int, progress
    ) -> tuple[bool, str, str]:
        """Install the new runtime in a separate folder, then swap it in.

        Returns (ok, error, loader version). The server stays as it was, unless the swap fails
        and cannot be undone. That raises RuntimeSwapError.
        """
        if not self.java_manager.is_java_available(java_req):
            ok, msg = self.java_manager.download_jre_sync(
                java_req,
                progress_callback=lambda f, text: progress(0.05 + f * 0.20, text),
            )
            if not ok:
                return False, _("Failed to download Java {}: {}").format(java_req, msg), loader_version

        java_path = self.java_manager.get_java_path(java_req) or self.java_manager.get_java_for_mc(mc_version) or "java"
        installer = uses_installer(target_loader)

        if installer:
            loader_name = get_loader_display_name(target_loader)

            if target_loader == LOADER_NEOFORGE:
                build = loader_version or self.download_manager.get_neoforge_recommended_version(mc_version)
            else:
                build = loader_version or self.download_manager.get_forge_recommended_build(mc_version)
            if not build:
                missing = _("No {} build available for Minecraft {}").format(loader_name, mc_version)
                return False, missing, loader_version
            loader_version = build

            progress(0.28, _("Downloading {} installer").format(loader_name))
            if target_loader == LOADER_NEOFORGE:
                installer_path = self.download_manager.download_neoforge_installer(
                    build,
                    progress_callback=lambda f, text: progress(0.28 + f * 0.14, text),
                )
            else:
                installer_path = self.download_manager.download_forge_installer(
                    get_forge_full_version(mc_version, build),
                    progress_callback=lambda f, text: progress(0.28 + f * 0.14, text),
                )
            if not installer_path:
                return False, _("Failed to download {} installer").format(loader_name), loader_version
        else:
            progress(0.28, _("Downloading Fabric installer"))
            installer_path = self.download_manager.download_installer(
                progress_callback=lambda f, text: progress(0.28 + f * 0.12, text),
            )
            if not installer_path:
                return False, _("Failed to download Fabric installer"), loader_version

        work = root / f"{UPDATE_WORK_PREFIX}{uuid.uuid4().hex}"
        staged = work / "new"
        # Journaled, so this folder is deleted at the next launch when the app quits halfway.
        register_pending_deletion(work)
        keep_work = False
        try:
            staged.mkdir(parents=True)
            if installer:
                progress(0.44, _("Installing {} server").format(loader_name))
                if target_loader == LOADER_NEOFORGE:
                    ok, msg = self.download_manager.install_neoforge_server(
                        java_path=java_path,
                        installer_jar=installer_path,
                        mc_version=mc_version,
                        server_dir=str(staged),
                        progress_callback=lambda f, text: progress(0.44 + f * 0.46, text),
                    )
                else:
                    ok, msg = self.download_manager.install_forge_server(
                        java_path=java_path,
                        installer_jar=installer_path,
                        mc_version=mc_version,
                        forge_build=build,
                        server_dir=str(staged),
                        progress_callback=lambda f, text: progress(0.44 + f * 0.46, text),
                    )
            else:
                progress(0.42, _("Downloading Minecraft {} server").format(mc_version))
                ok, msg = self.download_manager.download_server_jar(
                    mc_version,
                    str(staged),
                    progress_callback=lambda f, text: progress(0.42 + f * 0.22, text),
                )
                if ok:
                    progress(0.66, _("Installing Fabric server"))
                    ok, msg = self.download_manager.install_fabric_server(
                        java_path=java_path,
                        installer_jar=installer_path,
                        mc_version=mc_version,
                        server_dir=str(staged),
                        loader_version=loader_version or None,
                        progress_callback=lambda f, text: progress(0.66 + f * 0.30, text),
                    )
            if ok:
                _swap_in_runtime(root, staged, work / "old", installer)
        except RuntimeSwapError as e:
            # Files that could not be moved back are in work/old, so that folder stays.
            keep_work = not e.undone
            if keep_work:
                raise
            ok, msg = False, str(e)
        except OSError as e:
            ok, msg = False, str(e)
        finally:
            if keep_work:
                unregister_pending_deletion(work)
            else:
                delete_registered(work)
        return ok, msg, loader_version

    def install_bedrock_server(
        self,
        server_id: str,
        option: BedrockVersionOption,
        progress_callback=None,
        keep_existing_config: bool = False,
    ) -> tuple[bool, str]:
        """Install the Bedrock server files. Raises RuntimeSwapError if a failed swap could not be undone."""
        info = self._servers.get(server_id)
        if not info:
            return False, _("Server not found")

        if info.is_remote:
            # BedrockManager downloads and unpacks on this computer. A host downloads and
            # unpacks its own zip, the same way as in the create-server wizard.
            from niksnaks_hosting.shared.remote.remote_install import BedrockSwapError, install_remote_bedrock

            try:
                install_remote_bedrock(
                    info.host,
                    str(info.server_dir),
                    option,
                    progress=progress_callback,
                    keep_existing_config=keep_existing_config,
                )
            except BedrockSwapError as e:
                raise RuntimeSwapError(e, undone=False) from e
            except Exception as e:
                return False, _("Could not install the Bedrock server on {}: {}").format(
                    info.host.name, e
                )

            info.mc_version = option.version
            info.edition = EDITION_BEDROCK
            self._save()
            self.emit_on_main_thread("server-changed", server_id)
            return True, _("Bedrock server {} installed on {}.").format(option.version, info.host.name)

        ok, msg = self._install_bedrock_files(info.server_dir, option, progress_callback, keep_existing_config)
        if not ok:
            return False, msg

        info.mc_version = option.version
        info.edition = EDITION_BEDROCK
        self._save()
        self.emit_on_main_thread("server-changed", server_id)
        return True, msg

    def _install_bedrock_files(
        self, root: Path, option: BedrockVersionOption, progress_callback, keep_existing_config: bool
    ) -> tuple[bool, str]:
        """Unpack the package in a separate folder, then move its files in.

        The server stays as it was, unless the move fails and cannot be undone. That raises
        RuntimeSwapError.
        """

        def progress(frac: float, msg: str) -> None:
            if progress_callback:
                progress_callback(frac, msg)

        package = self.bedrock_manager.download_package(option, progress_callback=lambda f, m: progress(f * 0.7, m))
        if not package:
            return False, _("Failed to download Bedrock server {}").format(option.version)

        root.mkdir(parents=True, exist_ok=True)
        work = root / f"{UPDATE_WORK_PREFIX}{uuid.uuid4().hex}"
        # Paths in the package are up to 124 characters long. Inside the work folder they pass
        # Windows' limit of 260.
        staged = extended_path(work) / "new"
        register_pending_deletion(work)
        keep_work = False
        try:
            staged.mkdir(parents=True)
            ok, msg = self.bedrock_manager.unpack(package, staged, lambda f, m: progress(0.7 + f * 0.3, m))
            if ok:
                keep = frozenset(BEDROCK_PRESERVED_FILES) if keep_existing_config else frozenset()
                _merge_into(extended_path(root), staged, extended_path(work) / "old", keep)
                msg = _("Bedrock server {} installed").format(option.version)
        except RuntimeSwapError as e:
            # Files that could not be moved back are in work/old, so that folder stays.
            keep_work = not e.undone
            if keep_work:
                raise
            ok, msg = False, str(e)
        except OSError as e:
            ok, msg = False, str(e)
        finally:
            if keep_work:
                unregister_pending_deletion(work)
            else:
                delete_registered(work)
        if ok:
            progress(1.0, msg)
        return ok, msg

    def update_bedrock_server(
        self,
        server_id: str,
        option: BedrockVersionOption,
        progress_callback=None,
    ) -> tuple[bool, str]:

        info = self._servers.get(server_id)
        if not info:
            return False, _("Server not found")

        if not is_bedrock(info.edition):
            return False, _("This server is not a Bedrock Edition server")

        process = self._processes.get(server_id)
        if process and process.is_active:
            return False, _("Cannot update version while server is running")

        def progress(frac: float, msg: str) -> None:
            if progress_callback:
                progress_callback(frac, msg)

        # Backups only work for servers on this computer. The update of a server on another
        # machine still goes ahead, and its result says that there was no backup. The package
        # does not touch worlds/, and the settings files are kept.
        unbacked = ""
        backup_msg = ""
        if info.is_remote:
            unbacked = _(
                " No full backup was taken first: backing up a server on another computer"
                " is not supported yet."
            )
        else:
            progress(0.02, _("Creating full backup"))
            backup_ok, backup_msg = self.create_full_backup(server_id)
            if not backup_ok:
                return False, _("Could not create full backup before updating: {}").format(backup_msg)

        # The package does not touch worlds/. server.properties, allowlist.json and
        # permissions.json are kept, so the settings stay.
        try:
            ok, msg = self.install_bedrock_server(
                server_id,
                option,
                progress_callback=lambda frac, text: progress(0.05 + frac * 0.95, text),
                keep_existing_config=True,
            )
        except RuntimeSwapError as e:
            if info.is_remote:
                return False, str(e)
            return False, _(
                "The new version could not be put in place, and the old one could not be put back "
                "completely. Restore the full backup {} to get the server working again."
            ).format(backup_msg)
        if not ok:
            return False, _("The update failed and nothing was changed: {}").format(msg)

        progress(1.0, _("Server runtime updated"))
        return True, _("Updated to Bedrock {}.").format(option.version) + unbacked

    def bedrock_versions(self, info: ServerInfo) -> list[BedrockVersionOption]:
        """The Bedrock builds for the machine this server is on.

        Version numbers match across platforms, but the downloads do not. A Windows host
        cannot run the Linux build.
        """
        platform = ""
        if info.is_remote:
            try:
                platform = info.host.ops.platform
            except Exception:
                platform = ""
        return self.bedrock_manager.fetch_versions(platform)

    def bedrock_binary_name(self, info: ServerInfo) -> str:
        """The name of the Bedrock executable on the machine this server is on.

        A Windows host managed from a Linux desktop has a bedrock_server.exe, and the other
        way round.
        """
        if not info.is_remote:
            return BEDROCK_SERVER_BINARY
        try:
            return info.host.ops.bedrock_binary
        except Exception:
            return BEDROCK_SERVER_BINARY

    def bedrock_runtime_missing(self, server_id: str) -> bool:
        """Whether a Bedrock server has no executable that its machine can run."""
        info = self._servers.get(server_id)
        if not info or not is_bedrock(info.edition):
            return False
        try:
            return not self.bedrock_manager.is_installed(info.server_dir, self.bedrock_binary_name(info))
        except Exception:
            # The host could not be asked, which does not mean the files are missing. Saying
            # so would offer to reinstall a server that is fine.
            return False

    def repair_bedrock_runtime(
        self,
        server_id: str,
        option: BedrockVersionOption | None = None,
        progress_callback=None,
    ) -> tuple[bool, str]:
        """Install the Bedrock executable for this computer, keeping worlds and settings.

        No backup is made first, because there is no working runtime to save.
        """
        info = self._servers.get(server_id)
        if not info:
            return False, _("Server not found")

        if not is_bedrock(info.edition):
            return False, _("This server is not a Bedrock Edition server")

        process = self._processes.get(server_id)
        if process and process.is_active:
            return False, _("Cannot reinstall the server files while the server is running")

        if self.bedrock_manager.is_installed(info.server_dir, self.bedrock_binary_name(info)):
            return True, _("The Bedrock server files are already installed.")

        def progress(frac: float, msg: str) -> None:
            if progress_callback:
                progress_callback(frac, msg)

        if option is None:
            progress(0.0, _("Looking up the Bedrock server..."))
            options = self.bedrock_versions(info)
            option = next((entry for entry in options if not entry.preview), options[0] if options else None)
        if not option:
            return False, _("Could not reach the Bedrock server download page")

        foreign = self.bedrock_manager.foreign_binary(info.server_dir, self.bedrock_binary_name(info))

        try:
            ok, msg = self.install_bedrock_server(
                server_id,
                option,
                progress_callback=progress,
                keep_existing_config=True,
            )
        except RuntimeSwapError as e:
            if info.is_remote:
                return False, str(e)
            return False, _("Could not put the Bedrock server files in place: {}").format(e)
        if not ok:
            return False, msg

        if foreign:
            foreign.unlink(missing_ok=True)

        where = info.host.name if info.is_remote else _("this computer")
        return True, _("Installed Bedrock server {} for {}.").format(option.version, where)

    def delete_incompatible_component(
        self, server_id: str, kind: str, project_id: str = "", filename: str = ""
    ) -> tuple[bool, str]:
        info = self._servers.get(server_id)
        if not info:
            return False, _("Server not found")
        ok, message = component_updates.delete_moved_aside(info.server_dir, kind, project_id, filename)
        if ok:
            self.emit_on_main_thread("server-changed", server_id)
        return ok, message

    def restore_server(self, server_data: dict) -> bool:
        try:
            info = ServerInfo(server_data)
        except Exception:
            return False

        if not info.id or info.id in self._servers:
            return False

        self._servers[info.id] = info
        self._save()
        self.emit_on_main_thread("server-added", info.id)
        return True

    def delete_server(self, server_id: str, delete_files: bool = True):
        info = self._servers.get(server_id)
        if not info:
            return

        if self.playit_manager.is_running_for(server_id):
            self.playit_manager.stop_server(server_id)

        process = self._processes.get(server_id)
        if process and process.is_running:
            process.kill()

        if server_id in self._processes:
            del self._processes[server_id]

        if info.is_remote:
            # The unit or task is separate from the folder. Remove it too, or the host keeps a
            # service that points at nothing.
            try:
                host = info.host
                host.ops.service(host, info.unit_id, str(info.server_dir)).remove_unit()
            except Exception:
                pass
            if delete_files:
                self.delete_server_files(info)
        elif delete_files and info.server_dir.exists():
            # Journaled first. If a file is locked or the app stops during the delete, the
            # next launch finishes it.
            register_pending_deletion(info.server_dir)
            delete_registered(info.server_dir)

        del self._servers[server_id]
        # Remember the id. The entry may still be on disk, or another copy of this app may
        # have just written it, and it must not be read back in as a new server.
        self._forgotten.add(server_id)
        self._mirrored.pop(server_id, None)
        if info.is_remote and info.mirrored:
            self._withdraw_from_host(info)
        self._save()
        self.emit_on_main_thread("server-removed", server_id)

    def delete_server_files(self, info: ServerInfo) -> bool:
        """Delete a server's folder on whichever machine it is, and return whether it is gone.

        Blocks, so call it from a worker thread.
        """
        if not info.is_remote:
            return delete_registered(info.server_dir)
        try:
            info.host.ops.remove_tree(info.host, str(info.server_dir))
            return not info.server_dir.exists()
        except Exception:
            return False

    def servers_on_host(self, host_id: str) -> list[ServerInfo]:
        """Every server in this app's list that is on one machine."""
        wanted = str(host_id or "")
        return [info for info in self.servers if info.host_id == wanted]

    def forget_server(self, server_id: str) -> bool:
        """Remove this app's record of a server and leave the server alone.

        Unlike delete_server, this stops nothing and deletes no folder. The unit or task on
        the host stays, and so does the record in the host's own copy of this app.
        """
        info = self._servers.get(server_id)
        if not info:
            return False

        if self.playit_manager.is_running_for(server_id):
            # The tunnel is a process on this computer. Once the server is gone from the list,
            # nothing could turn it off later.
            self.playit_manager.stop_server(server_id)

        process = self._processes.pop(server_id, None)
        if process is not None:
            process.detach()

        del self._servers[server_id]
        # Remember the id, as delete_server does. The entry may still be on disk, or another
        # copy of this app may write it back, and it must not be read in again as a new
        # server.
        self._forgotten.add(server_id)
        self._mirrored.pop(server_id, None)
        self._icon_cache.pop(server_id, None)
        self._save()
        self.emit_on_main_thread("server-removed", server_id)
        return True

    def get_process(self, server_id: str) -> ServerProcess | None:
        info = self._servers.get(server_id)
        if not info:
            return None

        with self._process_lock:
            return self._make_process(server_id, info)

    def _make_process(self, server_id: str, info: ServerInfo) -> ServerProcess:
        if server_id not in self._processes:
            server_is_bedrock = is_bedrock(info.edition)
            default_max_players = 10 if server_is_bedrock else 20

            if info.is_remote:
                from niksnaks_hosting.shared.remote.remote_process import RemoteServerProcess

                # Nothing here may contact the host. This runs on the main thread while the
                # window builds its first row, so an unreachable host would delay the window
                # by the whole connect timeout. The thread started below asks the host.
                process = RemoteServerProcess(
                    host=info.host,
                    server_id=info.unit_id,
                    server_dir=str(info.server_dir),
                    java_path="",
                    java_path_provider=lambda i=info: self.remote_java_path(i),
                    ram_mb=info.ram_mb,
                    max_players=default_max_players,
                    jvm_args=info.jvm_args,
                    loader_type=info.loader_type,
                    edition=info.edition,
                    description=info.name,
                )
                self._processes[server_id] = process
                threading.Thread(
                    target=self._prepare_remote_process,
                    args=(server_id, process),
                    daemon=True,
                ).start()
            else:
                config = self.get_config(server_id)
                max_players = default_max_players
                if config:
                    config.load()
                    max_players = config.get_int("max-players", default_max_players)

                process = ServerProcess(
                    server_dir=str(info.server_dir),
                    java_path="",
                    java_path_provider=lambda: self.java_manager.get_java_path(info.java_version) or "",
                    java_installer=lambda report: self.java_manager.download_jre_sync(info.java_version, report),
                    ram_mb=info.ram_mb,
                    max_players=max_players,
                    jvm_args=info.jvm_args,
                    loader_type=info.loader_type,
                    edition=info.edition,
                )
                self._processes[server_id] = process
                # A server may already run in this folder that this app did not start. Another
                # copy of this app or a unit written from another computer can do that.
                # Scanning the process table is slow, so it runs on a thread and the row is
                # updated later.
                threading.Thread(target=process.adopt_running_state, daemon=True).start()

        return self._processes[server_id]

    def _prepare_remote_process(self, server_id: str, process) -> None:
        """Ask the host for everything about a remote server that only it knows.

        Whether the server runs comes first, because the server list needs that. An
        unreachable host then costs one connect timeout and not a second one for the player
        limit.
        """
        process.adopt_running_state()
        if process.host_unreachable:
            return

        config = self.get_config(server_id)
        if config:
            try:
                config.load()
                process.set_max_players(config.get_int("max-players", process.max_players))
            except Exception:
                # The player limit is only shown on screen, so a failure here must not discard
                # the state that was already found.
                pass

    def refresh_server_states(self) -> None:
        """Ask every machine which of its servers are running, without blocking the app.

        The state cannot be remembered. A server on another computer keeps running while the
        app is closed and can be started from there. A local one can be started by another
        copy of this app, or by a unit that a copy on another computer wrote here over SSH.

        One worker does the whole sweep and sweeps never overlap. An unreachable host takes a
        connect timeout per server, and overlapping sweeps would pile up threads.
        """
        # Read the list first, because another copy of this app may have just made a server on
        # this machine.
        self.absorb_external_changes()
        # A host that was unreachable when something changed gets its records now.
        self._mirror_to_hosts()

        if not self._remote_refresh.acquire(blocking=False):
            return

        server_ids = [info.id for info in self.servers]
        if not server_ids:
            self._remote_refresh.release()
            return

        def worker() -> None:
            try:
                # Walk this machine's processes once for the whole sweep. Every refresh_state
                # below uses the same result.
                try:
                    running_server_pids(fresh=True)
                except Exception:
                    pass
                for server_id in server_ids:
                    process = self.get_existing_process(server_id)
                    try:
                        if process is None:
                            # Creating the process already asks for the state, so there is
                            # nothing more to do here.
                            self.get_process(server_id)
                        else:
                            process.refresh_state()
                    except Exception:
                        continue
            finally:
                self._remote_refresh.release()

        threading.Thread(target=worker, daemon=True).start()

    def remote_java(self, info: ServerInfo):
        """The Java manager for the host a server lives on."""
        from niksnaks_hosting.shared.remote.remote_java import RemoteJavaManager

        manager = self._remote_java.get(info.host_id)
        if manager is None:
            manager = RemoteJavaManager(info.host)
            self._remote_java[info.host_id] = manager
        return manager

    def remote_java_path(self, info: ServerInfo) -> str:
        try:
            return self.remote_java(info).java_path(info.java_version)
        except Exception:
            return ""

    def get_existing_process(self, server_id: str) -> ServerProcess | None:
        return self._processes.get(server_id)

    def server_id_of(self, process: ServerProcess) -> str | None:
        return next((server_id for server_id, known in self._processes.items() if known is process), None)

    def get_stats(self, server_id: str) -> ServerStats | None:
        """The one ServerStats for this server's process, made on first use."""
        process = self.get_process(server_id)
        if not process:
            return None
        stats = self._stats.get(server_id)
        if stats is None or stats.process is not process:
            stats = ServerStats(process)
            self._stats[server_id] = stats
        return stats

    def get_config(self, server_id: str) -> ConfigManager | None:
        info = self._servers.get(server_id)
        if not info:
            return None
        # The path object and not its text, because the object knows which machine the file is
        # on.
        return ConfigManager(info.server_dir)

    # The three lists below count a server that is stopping as running, because it is still
    # writing its world. The window starts the backup when a server leaves this list, and
    # quitting waits until the list is empty.

    def is_any_server_running(self) -> bool:
        return any(p.is_active for p in self._processes.values())

    def get_running_server_ids(self) -> list[str]:
        return [sid for sid, p in self._processes.items() if p.is_active]

    def get_running_local_server_ids(self) -> list[str]:
        """Running servers whose world is on this computer, including any still stopping.

        Closing the app works through this list. Servers on a host are left out, because their
        own machine keeps them running. See shutdown_all_gracefully.
        """
        ids = []
        for server_id, process in self._processes.items():
            if not process.is_active:
                continue
            info = self._servers.get(server_id)
            if info is None or info.is_remote:
                continue
            ids.append(server_id)
        return ids

    def is_any_local_server_running(self) -> bool:
        return bool(self.get_running_local_server_ids())

    def server_bound_ports(self, info: ServerInfo) -> set[int]:
        """The ports *info* uses once it starts, read from its server.properties.

        A server on a host that is not connected right now is left out. This is called while a
        window is being built, and connecting to an unreachable host would block that window
        for the whole connect timeout. The file is read again once the host is back.
        """
        default = default_port_for_edition(info.edition)
        try:
            if info.is_remote and not getattr(info.host, "is_connected", False):
                return set()
            cfg = ConfigManager(info.server_dir)
            cfg.load()
            port = cfg.get_int("server-port", default)
            # Bedrock's IPv6 port is a separate setting, so read it.
            ports = {port, cfg.get_int("server-portv6", port + 1)} if is_bedrock(info.edition) else {port}
        except Exception:
            return set()
        return {p for p in ports if MIN_SERVER_PORT <= p <= MAX_SERVER_PORT}

    def ports_in_use(self, exclude_server_id: str = "", host_id: str = "") -> dict[int, str]:
        """The ports that servers on one machine use, mapped to the server that uses each.

        Only one machine, because a server here and one on a host can both use port 25565.
        Asking every host would also read server.properties over SFTP on the window's thread,
        which blocks for the connect timeout when a host is unreachable.
        """
        wanted = str(host_id or "")
        owners: dict[int, str] = {}
        for sid, info in self._servers.items():
            if sid == exclude_server_id or info.host_id != wanted:
                continue
            for port in self.server_bound_ports(info):
                owners.setdefault(port, info.name)
        return owners

    def find_port_conflict(
        self, port: int, edition: str = EDITION_JAVA, exclude_server_id: str = "", host_id: str = ""
    ) -> str | None:
        """Name of the server already using *port* (or its Bedrock IPv6 port), if any."""
        owners = self.ports_in_use(exclude_server_id, host_id)
        for candidate in sorted(ports_bound_by(port, edition)):
            if candidate in owners:
                return owners[candidate]
        return None

    def get_next_available_port(
        self, edition: str = EDITION_JAVA, exclude_server_id: str = "", host_id: str = ""
    ) -> int:
        """The first port from this edition's default upwards that no server uses.

        Bedrock steps by two, because it also takes the next port for IPv6.
        """
        owners = self.ports_in_use(exclude_server_id, host_id)
        step = 2 if is_bedrock(edition) else 1
        port = default_port_for_edition(edition)
        while port + step - 1 <= MAX_SERVER_PORT and not ports_bound_by(port, edition).isdisjoint(owners):
            port += step
        return port

    def set_server_port(self, server_id: str, port: int) -> None:
        info = self._servers.get(server_id)
        if not info:
            return
        cfg = self.get_config(server_id)
        if cfg:
            cfg.load()
            cfg.set_value("server-port", port)
            # Bedrock binds IPv6 separately. Left at its old value, it would conflict with the
            # server that uses the old pair.
            if is_bedrock(info.edition):
                cfg.set_value("server-portv6", port + 1)
            cfg.save()

    def get_bedrock_port(self, server_id: str) -> int:
        info = self._servers.get(server_id)
        if not info:
            return BEDROCK_DEFAULT_PORT
        # A Bedrock server listens on this port itself. On a Java server the Bedrock traffic
        # goes to Geyser, which has its own port.
        if is_bedrock(info.edition):
            try:
                server_cfg = self.get_config(server_id)
                if server_cfg:
                    server_cfg.load()
                    return server_cfg.get_int("server-port", BEDROCK_DEFAULT_PORT)
            except Exception:
                pass
            return BEDROCK_DEFAULT_PORT
        try:
            cfg = load_playit_config(info.server_dir)
            return int(cfg.get("bedrock_port", BEDROCK_DEFAULT_PORT))
        except Exception:
            return BEDROCK_DEFAULT_PORT

    def get_voicechat_port(self, server_id: str) -> int:
        info = self._servers.get(server_id)
        if not info:
            return 24454
        try:
            cfg = load_playit_config(info.server_dir)
            return int(cfg.get("voicechat_port", 24454))
        except Exception:
            return 24454

    def set_bedrock_port(self, server_id: str, port: int) -> None:
        info = self._servers.get(server_id)
        if not info:
            return
        from niksnaks_hosting.shared.backend.playit_config import save_playit_config

        cfg = load_playit_config(info.server_dir)
        cfg["bedrock_port"] = port
        save_playit_config(info.server_dir, cfg)

    def set_voicechat_port(self, server_id: str, port: int) -> None:
        info = self._servers.get(server_id)
        if not info:
            return
        from niksnaks_hosting.shared.backend.playit_config import save_playit_config

        cfg = load_playit_config(info.server_dir)
        cfg["voicechat_port"] = port
        save_playit_config(info.server_dir, cfg)

    def check_bedrock_port_conflict(self, server_id: str) -> int | None:
        port = self.get_bedrock_port(server_id)
        if not self.has_bedrock_tunnel(server_id):
            for sid in self._servers:
                if sid != server_id and self.has_bedrock_tunnel(sid):
                    break
            else:
                return None
        for sid, info in self._servers.items():
            if sid == server_id:
                continue
            proc = self._processes.get(sid)
            if not proc or not proc.is_running:
                continue
            if self.get_bedrock_port(sid) == port:
                return port
        return None

    def check_voicechat_port_conflict(self, server_id: str) -> int | None:
        port = self.get_voicechat_port(server_id)
        if not self.has_voicechat_tunnel(server_id):
            for sid in self._servers:
                if sid != server_id and self.has_voicechat_tunnel(sid):
                    break
            else:
                return None
        for sid, info in self._servers.items():
            if sid == server_id:
                continue
            proc = self._processes.get(sid)
            if not proc or not proc.is_running:
                continue
            if self.get_voicechat_port(sid) == port:
                return port
        return None

    def has_bedrock_tunnel(self, server_id: str) -> bool:
        info = self._servers.get(server_id)
        if not info:
            return False
        try:
            cfg = load_playit_config(info.server_dir)
            return bool(str(cfg.get("bedrock_endpoint", "")).strip())
        except Exception:
            return False

    def has_voicechat_tunnel(self, server_id: str) -> bool:
        info = self._servers.get(server_id)
        if not info:
            return False
        try:
            cfg = load_playit_config(info.server_dir)
            return bool(str(cfg.get("voicechat_endpoint", "")).strip())
        except Exception:
            return False

    def check_port_conflict(self, server_id: str) -> int | None:
        """The port that keeps this server from starting, because a running server uses it."""
        info = self._servers.get(server_id)
        if not info:
            return None
        mine = self.server_bound_ports(info)
        if not mine:
            return None
        for sid, other in self._servers.items():
            # Same machine only. Two servers on different computers can use the same port.
            if sid == server_id or other.host_id != info.host_id:
                continue
            proc = self._processes.get(sid)
            if not proc or not proc.is_running:
                continue
            clash = mine & self.server_bound_ports(other)
            if clash:
                return min(clash)
        return None

    def begin_mod_operation(self, server_id: str) -> None:
        if not server_id:
            return
        with self._mods_operation_lock:
            count = int(self._mods_operation_counts.get(server_id, 0)) + 1
            self._mods_operation_counts[server_id] = count
        self.emit_on_main_thread("mods-operation-changed", server_id, True, count)

    def try_begin_mod_operation(self, server_id: str) -> bool:
        """begin_mod_operation, but only when nothing else is running on that server.

        The check and the claim happen under one lock, so two requests at the same moment
        cannot both succeed. Start, the daily task and the web panel all refuse while the
        claim is held.
        """
        if not server_id:
            return False
        with self._mods_operation_lock:
            if int(self._mods_operation_counts.get(server_id, 0)) > 0:
                return False
            self._mods_operation_counts[server_id] = 1
        self.emit_on_main_thread("mods-operation-changed", server_id, True, 1)
        return True

    def end_mod_operation(self, server_id: str) -> None:
        if not server_id:
            return
        with self._mods_operation_lock:
            count = int(self._mods_operation_counts.get(server_id, 0)) - 1
            if count <= 0:
                self._mods_operation_counts.pop(server_id, None)
                count = 0
            else:
                self._mods_operation_counts[server_id] = count
        self.emit_on_main_thread("mods-operation-changed", server_id, count > 0, count)

    def is_mod_operation_active(self, server_id: str) -> bool:
        if not server_id:
            return False
        return int(self._mods_operation_counts.get(server_id, 0)) > 0

    def start_server(self, server_id: str) -> StartRefusal | None:
        """Start a server after the checks that both the window and the web panel need.

        Returns None once the process has been asked to start, or a StartRefusal with the
        reason. The refusal has the facts, such as the port and who uses it, and a complete
        sentence. The GTK window builds its own dialog text from the facts, and the web panel
        shows the sentence.
        """
        info = self._servers.get(server_id)
        process = self.get_process(server_id)
        if not info or not process:
            return StartRefusal("missing", _("This server no longer exists."))
        if process.status in (ServerStatus.STARTING, ServerStatus.RUNNING, ServerStatus.STOPPING):
            return StartRefusal("busy", _("The server is already running."))
        if self.is_mod_operation_active(server_id):
            return StartRefusal(
                "mods", _("Mods are currently being installed or updated. Please wait for the operation to finish.")
            )

        bedrock = is_bedrock(info.edition)
        port = self.check_port_conflict(server_id)
        if port is not None:
            return self._port_refusal("Bedrock" if bedrock else "Java", port, server_id, own_port=True)
        if not bedrock:
            port = self.check_bedrock_port_conflict(server_id)
            if port is not None:
                return self._port_refusal("Bedrock", port, server_id)
            port = self.check_voicechat_port_conflict(server_id)
            if port is not None:
                return self._port_refusal("Voice Chat", port, server_id)
            self.playit_manager.configure_voicechat_mod(
                info.server_dir, server_id, voicechat_port=self.get_voicechat_port(server_id)
            )
        with self._start_lock:
            if self._closing:
                return StartRefusal("closing", _("Niksnaks-Hosting is closing."))
            process.start()
        return None

    def begin_closing(self) -> None:
        """Refuse every start from now on, after a start already in progress has begun."""
        with self._start_lock:
            self._closing = True

    def restart_server(self, server_id: str) -> None:
        """Stop, wait for the world to be saved, then start again. Runs on a worker thread."""
        threading.Thread(
            target=self._restart_and_wait, args=(server_id,), daemon=True, name=f"restart-{server_id}"
        ).start()

    def _restart_and_wait(self, server_id: str) -> tuple[bool, str]:
        process = self.get_process(server_id)
        if not process:
            return False, _("Server not found.")
        if process.is_remote:
            if not process.stop_on_host_and_wait():
                return False, _("The server could not be stopped, so it was not restarted.")
        else:
            process.stop_and_wait()
        refusal = self.start_server(server_id)
        return (False, refusal.message) if refusal else (True, "")

    def _port_refusal(self, port_type: str, port: int, server_id: str, own_port: bool = False) -> StartRefusal:
        holder = self.running_server_name_on_port(port_type, port, server_id)
        # The server's own port is in server.properties. The Bedrock and voice chat ports
        # belong to the tunnels and are changed where the tunnels are managed.
        if own_port:
            where = _("To change the port, open the Properties tab and edit the port under Network.")
        else:
            where = _(
                "To change the port, open the {} tunnel management dialog in Connect view and edit the local port."
            ).format(port_type)
        message = _("{} port {} is already in use by {}. A server is already running on this port.\n\n{}").format(
            port_type, port, holder, where
        )
        return StartRefusal("port", message, port_type=port_type, port=port, own_port=own_port)

    def running_server_name_on_port(self, port_type: str, port: int, except_id: str = "") -> str:
        """'"Name"' of the running server holding *port*, or a translated 'another server'."""
        for sid, info in self._servers.items():
            if sid == except_id:
                continue
            proc = self._processes.get(sid)
            if not proc or not proc.is_running:
                continue
            if port_type == "Java":
                cfg = self.get_config(sid)
                held = bool(cfg) and cfg.try_load() and cfg.get_int("server-port", DEFAULT_SERVER_PORT) == port
            elif port_type == "Bedrock":
                held = self.get_bedrock_port(sid) == port
            else:
                held = self.get_voicechat_port(sid) == port
            if held:
                return f'"{info.name}"'
        return _("another server")

    def stop_all(self):
        """Stop every local server with a short wait, as a last step at quit.

        shutdown_all_gracefully gives a world as long as it needs. This runs from do_shutdown,
        when the main loop is ending and no progress can be shown.

        Servers on a host are left out, because they keep running there.
        """
        self.begin_closing()
        self.playit_manager.stop()
        for server_id in self.get_running_local_server_ids():
            process = self._processes.get(server_id)
            # A server that is already stopping is left to finish. Killing it after the short
            # wait here could cut off its save.
            if process and process.is_running:
                process.stop_and_wait(timeout=EMERGENCY_STOP_SECONDS)

    def shutdown_all_gracefully(self, progress_callback: Callable[[float, str, str], None] | None = None) -> None:
        """Stop every server *on this computer*, wait for it to save, and back up its world.

        Quitting the app runs this before stop_all. Each server is asked to save and exit, and
        is only killed if it ignores that. The auto backup is taken here as well, because the
        poll that normally takes it stops with the window.

        Servers on a host are left out. Their machine's service manager keeps them running,
        and the copy of this app on the host stops and backs them up when it closes. For that
        copy they are local servers, even when they were started from here.

        Blocks and can take minutes. Call it from a worker thread with a progress dialog that
        shows (fraction, title, detail).
        """
        # A server started by a restart, a daily task or the web panel after the list below
        # was made would be killed by stop_all ten seconds later, without a backup.
        self.begin_closing()
        running = self.get_running_local_server_ids()
        self.playit_manager.stop()
        if not running:
            return

        want_backups = self.preferences.auto_backup_on_stop
        # One step to stop each server and one to back it up, so each phase takes half of the
        # bar.
        steps = len(running) * (2 if want_backups else 1)
        step = 0

        def report(fraction: float, title: str, detail: str) -> None:
            if progress_callback:
                progress_callback(max(0.0, min(1.0, fraction)), title, detail)

        def name_of(server_id: str) -> str:
            info = self.get_server(server_id)
            return info.name if info else server_id

        # Stop every server first, then back them up. If the computer is shutting down,
        # stopping them matters most. Remember a server that would not stop, because a backup
        # of a world that is still being written may not restore.
        down: list[str] = []
        for server_id in running:
            name = name_of(server_id)
            base = step / steps
            report(base, _("Stopping servers"), _("Saving and stopping {}...").format(name))

            # The server does not report how far its save is, so show the elapsed seconds
            # while the bar stands still.
            def on_wait(elapsed: float) -> None:
                report(base, "", _("Saving and stopping {}... {}s").format(name, int(elapsed)))

            process = self._processes.get(server_id)
            if process:
                process.stop_and_wait(on_wait=on_wait)
                if not process.is_active:
                    down.append(server_id)
            step += 1

        if want_backups:
            for server_id in down:
                name = name_of(server_id)
                base = step / steps

                def on_backup_progress(fraction: float, message: str) -> None:
                    report(base + fraction / steps, "", _("{}: {}").format(name, message))

                report(base, _("Backing up worlds"), _("Backing up {}...").format(name))
                # A world without a folder reports that there was nothing to back up, which is
                # fine because the server has already saved.
                self.create_world_backup(server_id, auto=True, progress_callback=on_backup_progress)
                step += 1

        report(1.0, _("Closing"), "")

    def _why_files_are_busy(self, server_id: str) -> str:
        if not self.get_server(server_id):
            return _("Server not found")
        process = self._processes.get(server_id)
        return _("Server is running") if process and process.is_active else ""

    def create_world_folder(self, server_id: str, seed: str = "", level_type: str = "") -> tuple[bool, str]:
        busy = self._why_files_are_busy(server_id)
        if busy:
            return False, busy
        return self._announce_if_changed(server_id, world_files.reset_world(self._servers[server_id], seed, level_type))

    def import_world_folder(self, server_id: str, source: str | Path) -> tuple[bool, str]:
        """Import a world from a folder or from a .mcworld/.zip archive."""
        busy = self._why_files_are_busy(server_id)
        if busy:
            return False, busy
        return self._announce_if_changed(server_id, world_files.import_world(self._servers[server_id], source))

    def _announce_if_changed(self, server_id: str, result: tuple[bool, str]) -> tuple[bool, str]:
        if result[0]:
            self.emit_on_main_thread("server-changed", server_id)
        return result

    def export_world_zip(self, server_id: str, world: str | Path, destination: str | Path) -> tuple[bool, str]:
        info = self.get_server(server_id)
        if not info:
            return False, _("Server not found")
        return world_files.export_world(info, world, destination)

    def create_world_backup(self, server_id: str, auto: bool = False, progress_callback=None) -> tuple[bool, str]:
        return self._back_up(server_id, lambda info: backups.back_up_world(info, auto, progress_callback))

    def create_full_backup(self, server_id: str) -> tuple[bool, str]:
        return self._back_up(server_id, backups.back_up_everything)

    def _back_up(self, server_id: str, make: Callable[[ServerInfo], tuple[bool, str]]) -> tuple[bool, str]:
        info = self.get_server(server_id)
        if info and info.is_remote:
            return False, _("Backups are only made of servers on this computer.")
        busy = self._why_files_are_busy(server_id)
        if busy:
            return False, busy
        ok, message = make(info)
        if ok and self.preferences.auto_delete_old_backups:
            backups.delete_old_backups(info)
        return ok, message

    def list_full_backups(self) -> list[backups.FullBackupOption]:
        """Every full backup across all servers, newest first."""
        return backups.list_full_backups(self.servers)

    def create_server_from_backup(
        self,
        name: str,
        archive: str | Path,
        ram_mb: int = DEFAULT_RAM_MB,
        source_server_id: str = "",
        progress_callback=None,
        port: int | None = None,
    ) -> tuple[bool, str, ServerInfo | None]:
        """Make a new server from a full backup."""

        def report(fraction: float, message: str) -> None:
            if progress_callback:
                progress_callback(fraction, message)

        src = Path(archive).expanduser()
        if not src.is_file():
            return False, _("Backup file not found"), None
        if src.suffix.lower() != ".zip":
            return False, _("Select a full backup .zip archive"), None

        source = self.get_server(source_server_id) if source_server_id else None

        # The archive is unpacked to a staging folder and then copied into place, so both
        # copies have to fit on the disk.
        needed = install_space_needed(src.stat().st_size)
        available = free_bytes(SERVERS_DIR)
        if available < needed:
            return False, _("Not enough free space: about {needed} is needed and {free} is free.").format(
                needed=human_size(needed), free=human_size(available)
            ), None

        with scratch_dir("niksnaks-hosting-clone-") as td:
            staged = td / "server"
            report(0.05, _("Reading backup..."))
            try:
                world_files.safe_extract_zip(src, staged)
            except (OSError, ValueError, zipfile.BadZipFile) as e:
                return False, str(e), None

            if not any(staged.iterdir()):
                return False, _("Backup archive is empty"), None

            report(0.45, _("Detecting server type..."))
            edition, loader_type = backups.detect_backup_layout(staged, source)
            mc_version = (
                backups.backup_game_version(src)
                or backups.staged_game_version(staged)
                or (source.mc_version if source else "")
            )

            info = self.add_server(
                name=name,
                mc_version=mc_version,
                loader_version=source.loader_version if source else "",
                ram_mb=ram_mb,
                java_version=source.java_version if source else None,
                loader_type=loader_type,
                edition=edition,
            )

            report(0.55, _("Copying server files..."))
            try:
                for item in staged.iterdir():
                    # The new server starts without backups and does not get the source
                    # server's.
                    if item.name in backups.BACKUP_DIR_NAMES:
                        continue
                    destination = info.server_dir / item.name
                    if item.is_dir():
                        shutil.copytree(item, destination, dirs_exist_ok=True)
                    else:
                        shutil.copy2(item, destination)
            except Exception as e:
                self.delete_server(info.id, delete_files=True)
                return False, str(e), None

        report(0.92, _("Applying server settings..."))
        try:
            cfg = ConfigManager(info.server_dir)
            cfg.load()
            # A server made from a backup has the same port as its source, so give it its own.
            # Both can then run at the same time.
            chosen_port = port or self.get_next_available_port(
                edition, exclude_server_id=info.id, host_id=info.host_id
            )
            cfg.set_value("server-port", chosen_port)
            if is_bedrock(edition):
                cfg.set_value("server-portv6", chosen_port + 1)
                cfg.set_value("server-name", name)
            cfg.save()
            if not is_bedrock(edition):
                cfg.set_eula(True)
        except Exception as e:
            self.delete_server(info.id, delete_files=True)
            return False, str(e), None

        if self.bedrock_runtime_missing(info.id):
            report(0.95, _("Downloading Bedrock server files..."))
            self.repair_bedrock_runtime(
                info.id,
                progress_callback=lambda frac, text: report(0.95 + frac * 0.05, text),
            )
        elif not is_bedrock(edition) and not self.java_manager.is_java_available(info.java_version):
            # A failure here is harmless, because starting the server tries the download
            # again.
            self.java_manager.download_jre_sync(
                info.java_version, progress_callback=lambda frac, text: report(0.93 + frac * 0.07, text)
            )

        self.emit_on_main_thread("server-changed", info.id)
        return True, info.id, info

    def restore_world_backup(self, server_id: str, zip_path: Path, progress_callback=None) -> tuple[bool, str]:
        """Restore a backup, reporting (fraction, message) on the way."""

        def report(fraction: float, message: str) -> None:
            if progress_callback:
                progress_callback(max(0.0, min(1.0, fraction)), message)

        busy = self._why_files_are_busy(server_id)
        if busy:
            return False, busy

        info = self._servers[server_id]
        if not info.server_dir.exists():
            return False, _("Server directory does not exist")

        if not zip_path.exists():
            return False, _("Backup file not found")

        try:
            backups.restore(info, zip_path, report)
            if info.is_remote or not backups.is_full_backup(zip_path) or not self.bedrock_runtime_missing(server_id):
                report(1.0, _("Restored."))
                return True, _("Restored.")

            # The runtime download reports its own 0..1, so map it to the last part of the
            # bar.
            report(0.97, _("Downloading Bedrock server files..."))
            ok, detail = self.repair_bedrock_runtime(
                server_id,
                progress_callback=lambda frac, text: report(0.97 + frac * 0.03, text),
            )
            if ok:
                return True, _("Restored. {}").format(detail)
            return True, _("Restored, but the Bedrock server files could not be installed: {}").format(detail)
        except Exception as e:
            return False, str(e)
