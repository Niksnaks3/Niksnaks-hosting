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

# Where servers go on a remote host: under the login user's home, so no privileges
# beyond the account itself are ever needed.
REMOTE_SERVERS_DIR = "niksnaks-hosting/servers"

UPDATE_WORK_PREFIX = ".niksnaks-hosting-update-"
LOADER_SCRIPT_FILES = ("run.bat", "run.sh", "user_jvm_args.txt")

# What stop_all allows a server when there is no longer a main loop to wait on. The
# unhurried path is shutdown_all_gracefully, which uses the process default instead.
EMERGENCY_STOP_SECONDS = 10.0

class RuntimeSwapError(Exception):
    """A new server runtime could not be moved into place. undone says whether the old one is back."""

    def __init__(self, error: Exception, undone: bool):
        super().__init__(str(error))
        self.undone = undone


def _swap_in_runtime(root: Path, staged: Path, stash: Path, installer: bool) -> None:
    """Move the old loader runtime from *root* into *stash* and the one in *staged* into *root*."""
    from niksnaks_hosting.shared.backend.loader_launch import FABRIC_LAUNCH_JAR, LOADER_JAR_GLOBS

    # Only what makes up a runtime. Anything else an installer writes stays behind, so
    # it can never replace the mods, config or worlds that are already there.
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

    Folders are merged rather than replaced, so whatever else is in them, such as a pack the
    user added, stays. A top-level name in *keep* that *root* already has is left alone.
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
        # Empty means this computer, which is what every server made before SSH
        # support existed was, so old entries need no migrating.
        self.host_id: str = str(data.get("host_id", "") or "")
        # Set only for a server adopted from a copy of this app already installed on the
        # host, where that id was already taken locally. The unit name and the folder on
        # the host are built from this, so the two apps agree about which server is which.
        self.remote_id: str = str(data.get("remote_id", "") or "")
        # True for a server this app made on a host, which means the copy of this app
        # over there is told about it and kept up to date. False for one that came the
        # other way: that record is the far app's, and writing over it would undo
        # settings it owns.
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
        """The id the host knows this server by, which is not always the local one."""
        return self.remote_id or self.id

    @property
    def host(self):
        """The machine this server lives on."""
        from niksnaks_hosting.shared.remote.hosts_manager import get_hosts_manager

        return get_hosts_manager().require(self.host_id)

    @property
    def server_dir(self) -> Path:
        """The server's folder, on whichever machine that is.

        For a remote server this is a RemotePath, which answers the same questions a
        Path does but over SFTP. That is what lets the code above this line stay the
        same for both kinds of server.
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
    """Enough of servers.json to tell whether anything has written to it."""
    try:
        stat = CONFIG_FILE.stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (0, 0)


def _disk_servers() -> list[dict]:
    """The entries in servers.json right now, whoever put them there."""
    try:
        with open(CONFIG_FILE) as f:
            data = json.load(f)
        entries = data["servers"]
    except Exception:
        return []
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def _adopt_fields(existing: ServerInfo, fresh: ServerInfo) -> None:
    """Take on what another copy of this app changed, in place.

    The object itself is kept rather than replaced: a server's process, its config and
    its row all hold a reference to it, and swapping it out would leave them pointed at
    a record nothing else updates. The id is never copied -- it is what makes these two
    the same server.
    """
    for field in fresh.to_dict():
        if field != "id":
            setattr(existing, field, getattr(fresh, field))


def _host_record(info: ServerInfo) -> dict:
    """The entry the machine a server lives on should keep for it in its own list."""
    record = info.to_dict()
    # Over there it is a server on this computer, run by the app that is reading this.
    record["id"] = info.unit_id
    record["host_id"] = ""
    record["remote_id"] = ""
    record.pop("mirrored", None)
    # Starting at boot is the unit's job, and it is already enabled for it. Asking the
    # far app to do it as well would have two things starting one world at once.
    record["autostart"] = False
    record["daily_restart"] = False
    record["daily_backup"] = "off"
    return record


@dataclass
class StartRefusal:
    """Why start_server did not start a server. *kind* is one of missing/busy/mods/port/closing."""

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
        # A server's picture lives in its folder, which for a remote one is an SFTP read
        # per look. The sidebar looks every time a row is rebuilt, so the answer is kept.
        self._icon_cache: dict[str, bytes] = {}
        # Held for the length of one sweep over the remote servers, so a slow host
        # cannot leave rounds of it running on top of each other.
        self._remote_refresh = threading.Semaphore(1)
        # What the servers.json on disk held when this app last read or wrote it, and
        # which ids it has deliberately deleted. Both are needed to tell a server
        # another copy of this app has just added from one this app has just removed:
        # on disk they look identical, and the two want opposite treatment.
        self._config_stamp: tuple[int, int] = (0, 0)
        self._disk_ids: set[str] = set()
        self._forgotten: set[str] = set()
        # The record each host has been given for the servers made on it, so a change
        # that did not touch anything the host cares about costs no round trips.
        self._mirrored: dict[str, str] = {}
        self._mirror_queue: set[str] = set()
        self._mirror_lock = threading.Lock()
        self._mirror_busy = False
        # get_process is called from the main thread and from the sweep above, and two
        # callers building the same server's process would leave one of them orphaned
        # with a console reader running against a process nothing points at any more.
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
        """Write the list out, keeping whatever else is in the file.

        This machine's server list stopped being this app's alone the moment a copy on
        another computer could make a server here: that copy adds an entry to this very
        file, and this app may not have read it yet. Rewriting from memory alone would
        delete it, so an entry with an id this app has never had is carried through
        untouched and picked up properly by the next sweep.
        """
        # Saves come from the window, the web panel's request threads and the scheduler,
        # and two at once used to tear the file: one moved the shared staging file into
        # place while the other was still writing it. One save at a time from here.
        with self._save_lock:
            # One snapshot for the whole write: a sweep on another thread can take a server
            # in or out while this runs, and half a list is worse than either version of it.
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
                # Written beside the real file and moved into place: another copy of this
                # app reads it whenever it changes, and a write caught halfway through
                # would read as every server on this machine having been deleted at once.
                replace_file(CONFIG_FILE, json.dumps({"servers": records}, indent=2))
                self._disk_ids = {str(r.get("id", "") or "") for r in records}
                # Normally this app has just written what it already knows, and re-reading
                # its own file would be work for nothing. Not when something came through
                # that it has not read yet: leaving the mark unset is what sends the next
                # sweep back to the file to pick that server up properly.
                self._config_stamp = (0, 0) if carried else _config_stamp()
            except Exception as e:
                print(f"Failed to save servers: {e}")

        self._mirror_to_hosts()

    def absorb_external_changes(self) -> bool:
        """Take in whatever another copy of this app has written to the server list.

        A copy on another computer adds an entry here when it makes a server on this
        machine, and takes it out again when the server is deleted. Reading the file
        back whenever it has changed underneath us is what makes a server made from over
        there appear in this window without anybody restarting anything.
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
            # An unreadable file says nothing about what exists. Treating it as an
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
                # Its own signal: a server that turned up because another copy of this
                # app made one here is not one somebody at this keyboard just asked
                # for, and the two want different treatment on screen.
                self._servers[server_id] = fresh
                self.emit_on_main_thread("server-appeared", server_id)
                changed = True
            elif existing.to_dict() != fresh.to_dict():
                _adopt_fields(existing, fresh)
                self._icon_cache.pop(server_id, None)
                self.emit_on_main_thread("server-changed", server_id)
                changed = True

        # Only entries that were in the file last time count as removed. One this app
        # has just added is missing for the opposite reason -- it has not been written
        # yet -- and dropping it would undo the thing that is in the middle of happening.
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
        """Tell each host's own copy of this app about the servers made on it from here.

        Off the thread that asked, always: this is an SSH round trip per host, and it
        happens on the back of ordinary things like renaming a server. A host that is
        asleep simply misses this round and is told on the next one.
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
                # Nothing here is worth interrupting the app for. The record is sent
                # again the next time anything changes or the next state sweep runs.
                continue

    def _withdraw_from_host(self, info: ServerInfo) -> None:
        """Take a deleted server out of the list its own machine keeps."""
        try:
            host, unit_id = info.host, info.unit_id
        except Exception:
            # The machine itself has been removed from this app, which takes its
            # servers with it. There is nothing left to tell.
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
            # Inside the far app's own data folder when there is one, so the copy of
            # this app over there can reach the server it is about to be told it has.
            # That matters most where it is least obvious: a Flatpak install can only
            # see its own data folder, and a server put in the login user's home would
            # appear in its list as a folder it is not allowed to open.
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
                # Made by this app on that machine, so the copy of this app over there
                # is told about it and kept up to date.
                "mirrored": bool(host_id),
            }
        )

        info.server_dir.mkdir(parents=True, exist_ok=True)

        self._servers[server_id] = info
        self._save()
        self.emit_on_main_thread("server-added", server_id)

        return info

    def attach_server(self, info: ServerInfo) -> ServerInfo:
        """Take an existing server folder into this app's list without touching it.

        add_server() makes a new server: it mints an id and creates the directory. This
        is the other case -- the folder is already there, on a host, with a world in it,
        put there by another copy of this app. Creating anything here would be wrong.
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
        """Give a server its picture, in its own folder, on whichever machine that is.

        The picture belongs with the server rather than in this app's own storage: that
        is what makes it show up in every copy of this app that can see the folder, and
        it is the same place Minecraft looks for the one it puts in the multiplayer list.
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

        # Minecraft's own copy is worth having but not worth failing over: a host that
        # took the first write will take this one, and a pack may overwrite it anyway.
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
        """A server's picture as bytes, read from its own folder wherever that is.

        The path written in servers.json is a path on the machine the server lives on,
        which for a server on another computer names a file this one has not got --
        reading the folder instead is the same code for both. Remembered once per
        server, because the sidebar asks again every time a player joins or leaves and
        the answer only changes when this app is the thing that changes it.
        """
        cached = self._icon_cache.get(info.id)
        if cached is not None:
            return cached

        try:
            picture = info.server_dir / USER_ICON_FILE
            data = picture.read_bytes() if picture.is_file() else b""
        except Exception:
            # The machine could not be asked, which is not the same as there being no
            # picture. Remembering "none" here would leave the row blank for the rest
            # of the run even once the computer came back.
            return b""

        if not data and info.icon_path and not info.is_remote:
            # An older release could put the picture outside the server folder.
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
            # For a server on another machine, autostart has to mean something stronger
            # than "when this app opens": the host may boot without anyone opening
            # anything. Its own service manager is asked to bring the server up.
            def apply_remote() -> None:
                try:
                    host = info.host
                    host.ops.service(host, info.unit_id, str(info.server_dir)).enable_autostart(
                        autostart, description=info.name
                    )
                except Exception:
                    # The switch is still saved; a host that was unreachable picks the
                    # setting up the next time its unit is written, which is at start.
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

        # A web panel job can have claimed the server since the check above.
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
            # Everything below runs on this computer: it downloads the installer here,
            # runs it with this machine's Java, and writes the result to this disk. Worse,
            # it moves the old loader out of the server folder -- which for a remote server
            # is the host's folder, while the new one is installed here. Refusing
            # up front is the only safe answer until this is routed through the host the
            # way the create-server wizard already routes a first install.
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
            existing_process.java_path = self.java_manager.get_java_path(info.java_version) or "java"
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
        """Install the new runtime in a folder of its own and only then swap it in.

        Returns (ok, error, loader version). The server is left as it was unless the
        swap itself fails and cannot be undone, which raises RuntimeSwapError.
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
        # Journaled so that quitting halfway still gets this folder deleted, at the next launch.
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
            # What could not be moved back is in work/old, so that folder stays.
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
        """Install the Bedrock server files; raises RuntimeSwapError if a failed swap could not be undone."""
        info = self._servers.get(server_id)
        if not info:
            return False, _("Server not found")

        if info.is_remote:
            # BedrockManager downloads and unpacks on this computer, which is the wrong
            # disk entirely. The host fetches its own zip, for its own platform, and
            # unpacks it itself -- the same path the create-server wizard uses.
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
        """Unpack the package in a folder of its own and only then move its files in.

        The server is left as it was unless the move fails and cannot be undone, which
        raises RuntimeSwapError.
        """

        def progress(frac: float, msg: str) -> None:
            if progress_callback:
                progress_callback(frac, msg)

        package = self.bedrock_manager.download_package(option, progress_callback=lambda f, m: progress(f * 0.7, m))
        if not package:
            return False, _("Failed to download Bedrock server {}").format(option.version)

        root.mkdir(parents=True, exist_ok=True)
        work = root / f"{UPDATE_WORK_PREFIX}{uuid.uuid4().hex}"
        # The package's paths run to 124 characters; inside the work folder they pass
        # Windows' 260-character limit.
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
            # What could not be moved back is in work/old, so that folder stays.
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

        # Backups are written to this computer's disk from this computer's disk, so
        # there is no backup to take for a server on another machine. Said in the result
        # rather than skipped quietly, and rather than refusing the update: the package
        # leaves worlds/ alone and the settings files are put back after it.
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

        # Worlds live under worlds/ and are untouched by the package; server.properties,
        # allowlist.json and permissions.json are kept so settings survive the update.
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
        """The Bedrock builds available for the machine this server lives on.

        Not this computer's: the version numbers match across platforms but the
        downloads do not, and handing a Windows host a Linux tarball's URL installs
        nothing it can run.
        """
        platform = ""
        if info.is_remote:
            try:
                platform = info.host.ops.platform
            except Exception:
                platform = ""
        return self.bedrock_manager.fetch_versions(platform)

    def bedrock_binary_name(self, info: ServerInfo) -> str:
        """What the machine this server lives on calls the Bedrock executable.

        Not this computer's answer: a Linux desktop looking after a Windows host is
        asking about a bedrock_server.exe, and the other way round.
        """
        if not info.is_remote:
            return BEDROCK_SERVER_BINARY
        try:
            return info.host.ops.bedrock_binary
        except Exception:
            return BEDROCK_SERVER_BINARY

    def bedrock_runtime_missing(self, server_id: str) -> bool:
        """Whether a Bedrock server has no executable the machine it lives on can run."""
        info = self._servers.get(server_id)
        if not info or not is_bedrock(info.edition):
            return False
        try:
            return not self.bedrock_manager.is_installed(info.server_dir, self.bedrock_binary_name(info))
        except Exception:
            # The machine could not be asked, which is not the same as the answer being
            # no. Reporting the files as missing would offer to reinstall a server that
            # is sitting there intact on a computer that happens to be switched off.
            return False

    def repair_bedrock_runtime(
        self,
        server_id: str,
        option: BedrockVersionOption | None = None,
        progress_callback=None,
    ) -> tuple[bool, str]:
        """Install the Bedrock executable for this computer, keeping worlds and settings.

        No backup is taken first: there is no working runtime here to preserve.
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
        """Delete something a version update moved aside."""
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
            # The unit or task outlives the folder, so it has to be withdrawn explicitly
            # or the host is left with a service pointing at nothing.
            try:
                host = info.host
                host.ops.service(host, info.unit_id, str(info.server_dir)).remove_unit()
            except Exception:
                pass
            if delete_files:
                self.delete_server_files(info)
        elif delete_files and info.server_dir.exists():
            # Journaled first: if a locked file wins this round, or the app dies
            # mid-delete, the next launch finishes the job.
            register_pending_deletion(info.server_dir)
            delete_registered(info.server_dir)

        del self._servers[server_id]
        # Remembered so the entry still on disk, or one written by another copy of this
        # app a moment ago, is not read back in as a server that has come back.
        self._forgotten.add(server_id)
        self._mirrored.pop(server_id, None)
        if info.is_remote and info.mirrored:
            self._withdraw_from_host(info)
        self._save()
        self.emit_on_main_thread("server-removed", server_id)

    def delete_server_files(self, info: ServerInfo) -> bool:
        """Delete a server's folder on whichever machine it is, and say whether it is gone.

        For a server delete_server has already taken off the list. Blocking; call it from
        a worker thread.
        """
        if not info.is_remote:
            return delete_registered(info.server_dir)
        try:
            info.host.ops.remove_tree(info.host, str(info.server_dir))
            return not info.server_dir.exists()
        except Exception:
            return False

    def servers_on_host(self, host_id: str) -> list[ServerInfo]:
        """Every server this app lists that lives on one particular machine."""
        wanted = str(host_id or "")
        return [info for info in self.servers if info.host_id == wanted]

    def forget_server(self, server_id: str) -> bool:
        """Drop this app's record of a server and leave the server itself alone.

        The other end of delete_server. Nothing is stopped, no folder is removed, the
        unit or task keeping the server alive on its own machine stays exactly as it
        is, and the list that machine's copy of this app keeps is not touched -- so a
        mirrored server is still a server over there, not an orphaned folder. All that
        happens is that this install stops knowing about it.
        """
        info = self._servers.get(server_id)
        if not info:
            return False

        if self.playit_manager.is_running_for(server_id):
            # The tunnel is a process on this computer, and once the server is gone from
            # here there is nothing left to own it or to switch it off later.
            self.playit_manager.stop_server(server_id)

        process = self._processes.pop(server_id, None)
        if process is not None:
            process.detach()

        del self._servers[server_id]
        # Remembered for the same reason delete_server remembers: the entry may still be
        # on disk, or be written back by another copy of this app a moment from now, and
        # it must not be read in again as a server that has just appeared.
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

                # Nothing here may talk to the far machine. This runs on the main thread
                # -- the window asks for a process while it is still building its first
                # server row -- so a host that is asleep would freeze the app for the
                # whole connect timeout before its window ever appeared. Everything that
                # needs an answer from the host happens on the thread started below.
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
                java_path = ""
                if not server_is_bedrock:
                    java_path = (
                        self.java_manager.get_java_path(info.java_version) or shutil.which("java") or "java"
                    )

                config = self.get_config(server_id)
                max_players = default_max_players
                if config:
                    config.load()
                    max_players = config.get_int("max-players", default_max_players)

                process = ServerProcess(
                    server_dir=str(info.server_dir),
                    java_path=java_path,
                    ram_mb=info.ram_mb,
                    max_players=max_players,
                    jvm_args=info.jvm_args,
                    loader_type=info.loader_type,
                    edition=info.edition,
                )
                self._processes[server_id] = process
                # This folder may already have a server running in it that this app did
                # not start -- another copy of it here, or a unit a copy on another
                # computer wrote onto this machine. Scanning the process table is not
                # main-thread work, and the row can catch up when the answer lands.
                threading.Thread(target=process.adopt_running_state, daemon=True).start()

        return self._processes[server_id]

    def _prepare_remote_process(self, server_id: str, process) -> None:
        """Everything about a remote server that only the far machine can answer.

        Whether it is running comes first: that is what the server list is waiting to
        find out, and a machine that has gone away then says so after one connect
        timeout instead of sitting through a second one for a player limit.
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
                # The player limit is a label on a status dot, not a reason to give up
                # on a server whose state has already been established.
                pass

    def refresh_server_states(self) -> None:
        """Ask every machine which of its servers are up, without holding up the app.

        A server's state is never something this app can simply remember. One on another
        computer keeps running while the app is closed and can be started from over
        there while it is open; one on this computer can just as easily have been started
        by another copy of this app, or by a unit that a copy on another computer wrote
        onto this machine over SSH. Either way the answer is asked for, and asked for
        again.

        One worker for the whole sweep, and never two at once: a host that has gone away
        holds each of its servers up for a connect timeout, and rounds that overlapped
        would pile threads up behind it for as long as it stayed away.
        """
        # Before asking what is running: a server another copy of this app has just
        # made on this machine is one this app has to know about before it can ask.
        self.absorb_external_changes()
        # And a host that was asleep when something changed here is told now.
        self._mirror_to_hosts()

        if not self._remote_refresh.acquire(blocking=False):
            return

        server_ids = [info.id for info in self.servers]
        if not server_ids:
            self._remote_refresh.release()
            return

        def worker() -> None:
            try:
                # One walk of this machine's processes for the whole sweep, rather than
                # one per local server; every refresh_state below reads the same answer.
                try:
                    running_server_pids(fresh=True)
                except Exception:
                    pass
                for server_id in server_ids:
                    process = self.get_existing_process(server_id)
                    try:
                        if process is None:
                            # Making the process is itself what asks, so there is
                            # nothing more to do for one that was not there yet.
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

    def server_id_of(self, process: ServerProcess) -> str:
        """The id of the server *process* runs, or "" when it belongs to none here."""
        return next((server_id for server_id, known in self._processes.items() if known is process), "")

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
        # The path object, not its text: for a remote server the object is what knows
        # which machine the file is on.
        return ConfigManager(info.server_dir)

    # The three lists below count a server that is still stopping as running. It is: it is
    # writing its world out. The window takes a server leaving this list as the moment to
    # back it up, and quitting takes a server missing from it as one it can close on.

    def is_any_server_running(self) -> bool:
        return any(p.is_active for p in self._processes.values())

    def get_running_server_ids(self) -> list[str]:
        return [sid for sid, p in self._processes.items() if p.is_active]

    def get_running_local_server_ids(self) -> list[str]:
        """Running servers whose world is on this computer, including any still stopping.

        The list closing the app works from. A server on a host is deliberately not in
        it: that machine keeps it running on its own, and the copy of this app over
        there is what saves and backs it up when the host is finished with it. See
        shutdown_all_gracefully.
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
        """The ports *info* claims once it starts, read from its own server.properties.

        A server on a machine this app is not talking to right now is left out rather
        than waited for. The answer is wanted while a window is being built, and dialling
        a computer that is asleep holds that window for the whole connect timeout to
        learn nothing; the file is read again the moment the machine is back.
        """
        default = default_port_for_edition(info.edition)
        try:
            if info.is_remote and not getattr(info.host, "is_connected", False):
                return set()
            cfg = ConfigManager(info.server_dir)
            cfg.load()
            port = cfg.get_int("server-port", default)
            # Bedrock's IPv6 port is configured separately, so read it rather than assume.
            ports = {port, cfg.get_int("server-portv6", port + 1)} if is_bedrock(info.edition) else {port}
        except Exception:
            return set()
        return {p for p in ports if MIN_SERVER_PORT <= p <= MAX_SERVER_PORT}

    def ports_in_use(self, exclude_server_id: str = "", host_id: str = "") -> dict[int, str]:
        """Ports the servers on one machine already claim, mapped to the server claiming each.

        One machine, because that is the only place a port can be contested: a server on
        this computer and one on a host can both sit on 25565 and never notice each
        other. Asking about every machine also meant reading server.properties over SFTP
        from whatever asked -- which is the window's own thread, and a host that is
        asleep holds it for the connect timeout before answering nothing.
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
        """Name of the server already holding *port* (or its Bedrock IPv6 partner), if any."""
        owners = self.ports_in_use(exclude_server_id, host_id)
        for candidate in sorted(ports_bound_by(port, edition)):
            if candidate in owners:
                return owners[candidate]
        return None

    def get_next_available_port(
        self, edition: str = EDITION_JAVA, exclude_server_id: str = "", host_id: str = ""
    ) -> int:
        """The first port from this edition's default upwards that no server has claimed.

        Bedrock steps in twos because it takes the next port for IPv6 as well.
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
            # Bedrock binds IPv6 separately; leaving it behind would collide with whichever
            # server the old pair belonged to.
            if is_bedrock(info.edition):
                cfg.set_value("server-portv6", port + 1)
            cfg.save()

    def get_bedrock_port(self, server_id: str) -> int:
        info = self._servers.get(server_id)
        if not info:
            return BEDROCK_DEFAULT_PORT
        # A Bedrock Edition server listens on this port itself; on a Java server the
        # Bedrock traffic goes to Geyser, which uses its own configured port.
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
        """The port stopping this server from starting, because a running one holds it."""
        info = self._servers.get(server_id)
        if not info:
            return None
        mine = self.server_bound_ports(info)
        if not mine:
            return None
        for sid, other in self._servers.items():
            # Same machine only: two servers on different computers share a port happily.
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

        The check and the claim happen under one lock, so two requests that arrive
        together cannot both get through. Start, the daily task and the web panel all
        refuse while the claim is held.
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
        """Start a server after the checks every front end has to make first.

        Returns None once the process has been asked to start, or a StartRefusal that
        says why it was not. The refusal carries the facts (which port, whose) as well
        as a finished sentence, so the GTK window can keep its own dialog wording and
        the web panel can show the sentence as it is.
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
        """Refuse every start from now on, once a start already under way has begun."""
        with self._start_lock:
            self._closing = True

    def restart_server(self, server_id: str) -> None:
        """Stop, wait for the world to be saved, then start again -- on a worker thread."""
        threading.Thread(
            target=self._restart_and_wait, args=(server_id,), daemon=True, name=f"restart-{server_id}"
        ).start()

    def _restart_and_wait(self, server_id: str) -> tuple[bool, str]:
        """restart_server's work, for a caller already on a worker thread. Says why when it fails."""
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
        # The server's own listening port lives in server.properties; the Bedrock and voice
        # chat ports belong to the tunnels, which are edited where the tunnels are managed.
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
        """Last-resort stop for teardown that cannot afford to wait.

        shutdown_all_gracefully is the one that gives a world as long as it needs;
        this runs from do_shutdown, where the main loop is already going away and
        nothing is left to report progress to, so the grace period is short.

        Servers on a host are left out of it, exactly as they are there: this app going
        away is not a thing that happened to another computer.
        """
        self.begin_closing()
        self.playit_manager.stop()
        for server_id in self.get_running_local_server_ids():
            process = self._processes.get(server_id)
            # One already stopping is left to finish. Waiting the short grace period here
            # and then killing it in the middle of its save is the one outcome worse
            # than leaving it alone.
            if process and process.is_running:
                process.stop_and_wait(timeout=EMERGENCY_STOP_SECONDS)

    def shutdown_all_gracefully(self, progress_callback: Callable[[float, str, str], None] | None = None) -> None:
        """Stop every server running *on this computer* properly, and back its world up.

        This is what quitting the app runs in place of stop_all. Each server is asked to
        save and exit and is only killed if it ignores that, and the auto backup a normal
        stop would trigger is taken here too -- the poll loop that normally takes those is
        tied to the window, which is on its way out by the time this matters.

        Which servers those are is the whole point of the list below. A server on a host
        is not one of them: it is kept alive by that machine's own service manager and
        was already running before this window opened, so closing a window here has no
        more business shutting it down than closing a browser tab has. It keeps running,
        and the copy of this app on the host stops and backs it up when that machine's
        app is closed -- including servers somebody started on it from over here, which
        are, from the host's point of view, servers running on the host with nobody
        local watching them.

        Blocking, and slow by design: callers run it on a worker thread and keep a
        progress dialog up, reporting (fraction, title, detail).
        """
        # A restart, daily task or web panel start landing after the list below was taken
        # would be killed by stop_all ten seconds later, with no backup.
        self.begin_closing()
        running = self.get_running_local_server_ids()
        self.playit_manager.stop()
        if not running:
            return

        want_backups = self.preferences.auto_backup_on_stop
        # Stopping is one step per server, backing up another, so the bar spends half its
        # length on each phase instead of jumping.
        steps = len(running) * (2 if want_backups else 1)
        step = 0

        def report(fraction: float, title: str, detail: str) -> None:
            if progress_callback:
                progress_callback(max(0.0, min(1.0, fraction)), title, detail)

        def name_of(server_id: str) -> str:
            info = self.get_server(server_id)
            return info.name if info else server_id

        # Everything comes down first and is only then backed up: if the machine is being
        # shut down behind us, the servers being off is the part that has to happen early.
        # A server that would not come down is remembered, because backing a world up
        # while it is still being written to is how a backup ends up unrestorable.
        down: list[str] = []
        for server_id in running:
            name = name_of(server_id)
            base = step / steps
            report(base, _("Stopping servers"), _("Saving and stopping {}...").format(name))

            # Nothing here says how far into its save a server is, so the elapsed seconds
            # are the only honest sign of life while the bar sits on one step.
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
                # A world with no folder yet just reports back that there was nothing to
                # take; the save above already did the part that matters.
                self.create_world_backup(server_id, auto=True, progress_callback=on_backup_progress)
                step += 1

        report(1.0, _("Closing"), "")

    def _why_files_are_busy(self, server_id: str) -> str:
        """Why the files of a server cannot be changed right now, or "" when they can."""
        if not self.get_server(server_id):
            return _("Server not found")
        process = self._processes.get(server_id)
        return _("Server is running") if process and process.is_active else ""

    def create_world_folder(self, server_id: str, seed: str = "", level_type: str = "") -> tuple[bool, str]:
        busy = self._why_files_are_busy(server_id)
        if busy:
            return False, busy
        return self._announce(server_id, world_files.reset_world(self._servers[server_id], seed, level_type))

    def import_world_folder(self, server_id: str, source: str | Path) -> tuple[bool, str]:
        """Import a world from a folder or from a .mcworld/.zip archive."""
        busy = self._why_files_are_busy(server_id)
        if busy:
            return False, busy
        return self._announce(server_id, world_files.import_world(self._servers[server_id], source))

    def _announce(self, server_id: str, result: tuple[bool, str]) -> tuple[bool, str]:
        """Tell the rest of the app that a server changed, if it did."""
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
        """Build a brand-new server out of a full backup, with no download needed."""

        def report(fraction: float, message: str) -> None:
            if progress_callback:
                progress_callback(fraction, message)

        src = Path(archive).expanduser()
        if not src.is_file():
            return False, _("Backup file not found"), None
        if src.suffix.lower() != ".zip":
            return False, _("Select a full backup .zip archive"), None

        source = self.get_server(source_server_id) if source_server_id else None

        # The archive is staged before it is copied into place, so the restore needs room
        # for both copies at once.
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
            mc_version = backups.backup_game_version(src) or (source.mc_version if source else "")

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
                    # The new server starts its own backup history rather than
                    # inheriting the source server's archives.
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
            # A clone arrives on its source server's port, so a port of its own is what
            # lets the original and the copy run side by side.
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

        self.emit_on_main_thread("server-changed", info.id)
        return True, info.id, info

    def restore_world_backup(self, server_id: str, zip_path: Path, progress_callback=None) -> tuple[bool, str]:
        """Put a backup back on disk, reporting (fraction, message) as it goes."""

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

            # The runtime download reports 0..1 of its own, so it lands in the tail here
            # rather than sending the bar back to the start.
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
