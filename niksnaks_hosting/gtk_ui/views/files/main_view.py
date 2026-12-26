from __future__ import annotations

import itertools
import shutil
import threading
import uuid
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, GLib, Gtk

from niksnaks_hosting.gtk_ui.dialogs.progress_dialog import ProgressDialog
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from niksnaks_hosting.shared.remote.paths import is_remote
from niksnaks_hosting.shared.utils.constants import LOADER_NEOFORGE, get_loader_display_name, is_bedrock
from niksnaks_hosting.shared.utils.deletion import (
    TRASH_DIR_NAME,
    delete_registered,
    register_pending_deletion,
    unregister_pending_deletion,
)

from .mixins import BackupsMixin, CurseForgeMixin, ModrinthMixin, ModsMixin, WorldsMixin
from .utils import _format_size, _is_descendant_of, _open_path, _open_uri, _world_dimension_dirs, _world_dirs


def _by_title(entries: dict[str, dict]) -> list[tuple[str, dict]]:
    """Records of ModState in the order they are listed, by title or else by id."""
    return sorted(entries.items(), key=lambda item: (str(item[1].get("title", "")).strip() or item[0]).lower())


class FilesView(Gtk.Box, BackupsMixin, ModsMixin, ModrinthMixin, CurseForgeMixin, WorldsMixin):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_hexpand(True)
        self._server_info: ServerInfo | None = None
        self._server_manager: ServerManager | None = None
        self._root_page: Adw.NavigationPage | None = None
        self._push_fullscreen_page_cb = None
        self._modrinth_header = None
        self._curseforge_header = None
        self._curseforge_row: Adw.ActionRow | None = None
        self._neoforge_row: Adw.ActionRow | None = None
        # Empty means the modpack browser follows the server's own loader; a loader tab
        # pins it to one instead.
        self._curseforge_loader_override = ""

        self._worlds_group: Adw.PreferencesGroup | None = None
        self._mods_group: Adw.PreferencesGroup | None = None
        self._check_updates_row: Adw.ActionRow | None = None
        self._mods_update_busy = False
        self._modpack_version_enrich_busy = False
        self._active_mod_operation_tokens: dict[str, str] = {}
        self._mod_operation_lock = threading.Lock()
        self._world_rows: list[Gtk.Widget] = []
        self._mod_rows: list[Gtk.Widget] = []
        self._datapack_rows: list[Gtk.Widget] = []
        self._disabled_rows: list[Gtk.Widget] = []
        self._mods_expander: Adw.ExpanderRow | None = None
        self._datapacks_expander: Adw.ExpanderRow | None = None
        self._disabled_expander: Adw.ExpanderRow | None = None
        self._worlds_snapshot: tuple[tuple[str, tuple[str, ...]], ...] = tuple()
        self._disabled_snapshot: tuple[tuple[str, str, str], ...] = tuple()

        self._backups_group: Adw.PreferencesGroup | None = None
        self._backups_row: Adw.ActionRow | None = None
        self._backup_rows: list[Gtk.Widget] = []
        self._backup_busy = False
        self._create_backup_row: Adw.ActionRow | None = None

        self._nav = Adw.NavigationView()
        self._nav.set_vexpand(True)
        self._nav.set_hexpand(True)
        self.append(self._nav)

        root_content = self._build_root_content()
        self._root_page = Adw.NavigationPage(title=_("Files"), child=root_content)
        try:
            self._root_page.set_tag("niksnaks-hosting-files-root")
        except Exception:
            pass
        self._nav.push(self._root_page)

    def _build_root_content(self) -> Gtk.Widget:
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        page = Adw.PreferencesPage()

        self._worlds_group = Adw.PreferencesGroup(title=_("Worlds"))
        open_server_row = Adw.ActionRow(title=_("Open server folder"))
        open_server_row.add_prefix(Gtk.Image.new_from_icon_name("folder-open-symbolic"))
        open_server_row.set_activatable(True)
        open_server_row.connect("activated", self._on_open_server_folder)
        self._worlds_group.add(open_server_row)

        backups_row = Adw.ActionRow(
            title=_("Backups"),
            subtitle=_("0 backups"),
        )
        backups_row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        backups_row.set_activatable(True)
        backups_row.connect("activated", self._push_backups_page)
        self._backups_row = backups_row
        self._worlds_group.add(backups_row)

        page.add(self._worlds_group)

        self._mods_group = Adw.PreferencesGroup(title=_("Mods"))
        open_mods_row = Adw.ActionRow(title=_("Open mods folder"))
        open_mods_row.add_prefix(Gtk.Image.new_from_icon_name("application-x-addon-symbolic"))
        open_mods_row.set_activatable(True)
        open_mods_row.connect("activated", self._on_open_mods_folder)
        self._mods_group.add(open_mods_row)

        modrinth_row = Adw.ActionRow(
            title=_("Modrinth"),
        )
        modrinth_row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        modrinth_row.set_activatable(True)
        modrinth_row.connect("activated", self._push_modrinth_page)
        self._mods_group.add(modrinth_row)

        neoforge_row = Adw.ActionRow(
            title=_("NeoForge"),
            subtitle=_("NeoForge modpacks"),
        )
        neoforge_row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        neoforge_row.set_activatable(True)
        neoforge_row.connect("activated", self._push_neoforge_page)
        self._neoforge_row = neoforge_row
        self._mods_group.add(neoforge_row)

        curseforge_row = Adw.ActionRow(
            title=_("CurseForge"),
            subtitle=_("Modpacks for this server"),
        )
        curseforge_row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        curseforge_row.set_activatable(True)
        curseforge_row.connect("activated", self._push_curseforge_page)
        self._curseforge_row = curseforge_row
        self._mods_group.add(curseforge_row)

        check_updates_row = Adw.ActionRow(
            title=_("Check for updates"),
        )
        check_updates_row.add_prefix(Gtk.Image.new_from_icon_name("software-update-available-symbolic"))
        check_updates_row.set_activatable(True)
        check_updates_row.connect("activated", self._on_check_mod_updates)
        self._mods_group.add(check_updates_row)
        self._check_updates_row = check_updates_row

        mods_expander = Adw.ExpanderRow(title=_("Installed Mods"))
        mods_expander.set_expanded(False)
        self._mods_expander = mods_expander
        self._mods_group.add(mods_expander)

        datapacks_expander = Adw.ExpanderRow(title=_("Installed Datapacks"))
        datapacks_expander.set_expanded(False)
        self._datapacks_expander = datapacks_expander
        self._mods_group.add(datapacks_expander)

        disabled_expander = Adw.ExpanderRow(title=_("Disabled by Version Updates"))
        disabled_expander.set_expanded(False)
        self._disabled_expander = disabled_expander
        self._mods_group.add(disabled_expander)

        page.add(self._mods_group)

        scroll.set_child(page)
        return scroll

    def set_server(self, server_info: ServerInfo, server_manager: ServerManager):
        self._pop_to_root()
        self._server_info = server_info
        self._server_manager = server_manager
        # Any browser pinned to a loader belonged to the server just left behind.
        self._curseforge_loader_override = ""
        self._worlds_snapshot = tuple()
        self._disabled_snapshot = tuple()

        # Bedrock uses add-ons (behaviour/resource packs), not Java mods or datapacks,
        # and Modrinth does not serve Bedrock content.
        if self._mods_group:
            self._mods_group.set_visible(not is_bedrock(server_info.edition))

        self._refresh_modpack_row_subtitles()
        self._refresh_backups_row_subtitle()
        self._rebuild_lists()

    def _refresh_modpack_row_subtitles(self) -> None:
        """Say up front what each modpack browser will show.

        The CurseForge row follows the server, so it only ever lists packs that server
        can run. The NeoForge row is pinned to NeoForge whatever the server runs, so it
        names the loader it will offer to switch to rather than the one in use.
        """
        if not self._server_info:
            return

        mc_version = self._server_info.mc_version

        if self._curseforge_row:
            loader_name = get_loader_display_name(self._server_info.loader_type)
            self._curseforge_row.set_subtitle(
                _("Modpacks for Minecraft {} on {}").format(mc_version, loader_name)
                if mc_version
                else _("Modpacks for {}").format(loader_name)
            )

        if self._neoforge_row:
            neoforge_name = get_loader_display_name(LOADER_NEOFORGE)
            self._neoforge_row.set_subtitle(
                _("{} modpacks for Minecraft {}").format(neoforge_name, mc_version)
                if mc_version
                else _("{} modpacks").format(neoforge_name)
            )

    def refresh_worlds_if_changed(self, force: bool = False) -> None:
        if not self._server_info:
            return

        snapshot = self._build_worlds_snapshot()
        disabled_snapshot = self._build_disabled_snapshot()
        if force or snapshot != self._worlds_snapshot or disabled_snapshot != self._disabled_snapshot:
            self._rebuild_lists()

    def _pop_to_root(self) -> None:
        if not self._root_page:
            return
        try:
            self._nav.pop_to_tag("niksnaks-hosting-files-root")
        except Exception:
            for _ in range(24):
                if self._nav.get_visible_page() == self._root_page:
                    break
                self._nav.pop()

    def _server_dir(self):
        """The server's folder, on whichever machine that happens to be.

        Handed back as ServerInfo built it: a Path here, a RemotePath for a server on
        another computer. Rebuilding it as a Path raised before this tab had finished
        loading, which is what made a remote server's files unreachable.
        """
        if not self._server_info:
            return None
        return self._server_info.server_dir

    def _process(self):
        if not self._server_info or not self._server_manager:
            return None
        return self._server_manager.get_process(self._server_info.id)

    def _is_running(self) -> bool:
        # Every caller is about to touch the server's files, so a server that is still
        # stopping, and so still writing its world, counts as running.
        p = self._process()
        return p is not None and p.is_active

    def _clear_group_rows(self, group: Adw.PreferencesGroup, rows: list[Gtk.Widget]) -> None:
        for row in list(rows):
            try:
                if _is_descendant_of(row, group):
                    group.remove(row)
            except Exception:
                pass
        rows.clear()

    def _rebuild_lists(self) -> None:
        """Redraw the tab from the server's folder, wherever that folder is.

        Everything below reads that folder, so for a server on another computer this is
        a run of SFTP calls -- and a machine that is asleep answers with an error rather
        than with a file. Half a Files tab is a poor result; a selection that never
        finishes because of it is a worse one, so the failure stops here.
        """
        try:
            self._rebuild_lists_now()
        except Exception:
            pass

    def _rebuild_lists_now(self) -> None:
        if not self._worlds_group or not self._mods_group:
            return

        self._refresh_backups_row_subtitle()
        self._ensure_modpack_version_numbers_async()

        self._clear_group_rows(self._worlds_group, self._world_rows)
        self._clear_expander(self._mods_expander, self._mod_rows)
        self._clear_expander(self._datapacks_expander, self._datapack_rows)
        self._clear_expander(self._disabled_expander, self._disabled_rows)

        root = self._server_dir()
        if not root or not root.is_dir():
            self._world_rows.append(self._add_info_row(self._worlds_group, _("No server folder")))
            for expander, rows in (
                (self._mods_expander, self._mod_rows),
                (self._datapacks_expander, self._datapack_rows),
                (self._disabled_expander, self._disabled_rows),
            ):
                rows.append(self._add_info_row_to_expander(expander, _("No server folder")))
            self._worlds_snapshot = tuple()
            self._disabled_snapshot = tuple()
            return

        self._list_worlds(root)
        self._list_mods(root)
        self._list_datapacks()
        self._list_disabled_items()

        self._worlds_snapshot = self._build_worlds_snapshot()
        self._disabled_snapshot = self._build_disabled_snapshot()

    @staticmethod
    def _clear_expander(expander: Adw.ExpanderRow, rows: list[Gtk.Widget]) -> None:
        for row in rows:
            try:
                expander.remove(row)
            except Exception:
                pass
        rows.clear()

    def _list_worlds(self, root) -> None:
        for world in _world_dirs(root):
            row = self._make_world_row(world)
            self._worlds_group.add(row)
            self._world_rows.append(row)
        if not self._world_rows:
            self._world_rows.append(self._add_info_row(self._worlds_group, _("No worlds yet")))

    def _fill_expander(
        self,
        expander: Adw.ExpanderRow,
        rows: list[Gtk.Widget],
        new_rows: Iterable[Gtk.Widget],
        when_empty: str,
        summary_when_empty: str,
    ) -> None:
        """Show *new_rows*, and how many there are, or say that there is nothing.

        Each is shown before the next is made, so a file that cannot be read does not
        take the ones listed before it off the screen.
        """
        for row in new_rows:
            expander.add_row(row)
            rows.append(row)
        expander.set_subtitle(_("{} item(s)").format(len(rows)) if rows else summary_when_empty)
        if not rows:
            rows.append(self._add_info_row_to_expander(expander, when_empty))

    def _list_mods(self, root) -> None:
        """Modpacks first, then the mods that no modpack brought along."""
        mods_dir = root / "mods"
        mods_dir.mkdir(parents=True, exist_ok=True)
        from_packs = set(self._modpack_managed_mod_map()) | self._curseforge_managed_mod_names()
        jars = sorted(mods_dir.glob("*.jar"), key=lambda p: p.name.lower())
        rows = itertools.chain(
            (self._make_modpack_row(pid, entry) for pid, entry in _by_title(self._modpack_entries())),
            (self._make_curseforge_pack_row(pid, entry) for pid, entry in _by_title(self._curseforge_entries())),
            (self._make_mod_row(jar) for jar in jars if jar.name.lower() not in from_packs),
        )
        self._fill_expander(
            self._mods_expander, self._mod_rows, rows, _("No mods installed"), _("None installed")
        )

    def _list_datapacks(self) -> None:
        """The datapacks installed from Modrinth, then the other files in the folder."""
        tracked = self._read_datapack_state()["datapacks"]
        tracked_files = {meta["filename"].lower() for meta in tracked.values()}
        folder = self._datapacks_dir()
        files = sorted(folder.glob("*.zip"), key=lambda p: p.name.lower()) if folder and folder.is_dir() else []
        rows = itertools.chain(
            (self._make_datapack_row(project_id, meta) for project_id, meta in _by_title(tracked)),
            (self._make_untracked_datapack_row(path) for path in files if path.name.lower() not in tracked_files),
        )
        self._fill_expander(
            self._datapacks_expander, self._datapack_rows, rows, _("No datapacks installed"), _("None installed")
        )

    def _make_untracked_datapack_row(self, path) -> Adw.ActionRow:
        row = Adw.ActionRow(title=path.name, subtitle=_format_size(path.stat().st_size))
        row.set_activatable(False)
        row.add_suffix(
            self._icon_button(
                "user-trash-symbolic",
                _("Delete datapack file"),
                lambda *_args: self._soft_delete_with_undo(
                    path, _('datapack "{}"').format(path.name), on_refresh=self._rebuild_lists
                ),
                destructive=True,
            )
        )
        return row

    def _list_disabled_items(self) -> None:
        """What a version update moved aside because it had no release for the new version."""
        if not self._server_manager or not self._server_info:
            return
        moved_aside = self._mod_state().read_incompatible()
        rows = (
            self._make_disabled_row(kind, item)
            for kind, items in (
                ("modpack", moved_aside["modpacks"]),
                ("mod", moved_aside["mods"]),
                ("datapack", moved_aside["datapacks"]),
            )
            for item in items
        )
        self._fill_expander(
            self._disabled_expander, self._disabled_rows, rows, _("No disabled items"), _("None disabled")
        )

    def _make_disabled_row(self, kind: str, item: dict[str, str]) -> Adw.ActionRow:
        filename = str(item.get("filename") or "").strip()
        project_id = str(item.get("project_id") or "").strip()
        reason = str(item.get("reason") or "").strip()
        row = Adw.ActionRow(
            title=str(item.get("title") or item.get("filename") or _("Unknown")),
            subtitle=" · ".join([text for text in (kind.title(), filename, reason) if text]),
        )
        row.set_activatable(False)
        if project_id:
            row.add_suffix(
                self._icon_button(
                    "web-browser-symbolic",
                    _("Open Modrinth page"),
                    lambda *_args: _open_uri(f"https://modrinth.com/{kind}/{project_id}"),
                )
            )
        row.add_suffix(
            self._icon_button(
                "user-trash-symbolic",
                _("Delete disabled file"),
                lambda *_args: self._delete_disabled_component(kind, project_id, filename),
                destructive=True,
            )
        )
        return row

    def _refresh_backups_row_subtitle(self) -> None:
        if not self._backups_row:
            return

        try:
            bdir = self._backups_dir()
            count = sum(1 for _ in bdir.glob("*.zip")) if bdir else -1
        except Exception:
            # The machine this server lives on is not answering. Saying so is better
            # than the whole tab refusing to open over a count.
            self._backups_row.set_subtitle(_("Could not be read"))
            return

        if count < 0:
            self._backups_row.set_subtitle(_("No server selected"))
            return
        self._backups_row.set_subtitle(_("{} backup(s)").format(count))

    def _build_worlds_snapshot(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        try:
            return self._worlds_snapshot_now()
        except Exception:
            # This runs on the once-a-second poll, so an unreachable machine raising
            # here would stop that timer for the whole window, not just this tab.
            return tuple()

    def _worlds_snapshot_now(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        root = self._server_dir()
        if not root or not root.is_dir():
            return tuple()

        # This runs on the once-a-second poll while the Files tab is open, purely to spot
        # a world appearing or disappearing. Every dimension path is built from its world
        # dir, so relative_to needs no resolve() — and resolve() is what made this walk
        # cost a syscall per dimension per second.
        snapshot: list[tuple[str, tuple[str, ...]]] = []
        for world in _world_dirs(root):
            dim_keys: list[str] = []
            for _label, dim_path in _world_dimension_dirs(world):
                try:
                    rel = dim_path.relative_to(world)
                    key = str(rel) if str(rel) else "."
                except ValueError:
                    key = str(dim_path)
                dim_keys.append(key.lower())

            snapshot.append((world.name.lower(), tuple(sorted(dim_keys))))

        return tuple(snapshot)

    def _build_disabled_snapshot(self) -> tuple[tuple[str, str, str], ...]:
        # Asked every second, so not over the network. Only a version update moves things
        # aside, and this app does not do those for a server on another computer.
        if not self._server_manager or not self._server_info or self._server_info.is_remote:
            return tuple()
        try:
            data = self._mod_state().read_incompatible()
        except Exception:
            return tuple()
        items: list[tuple[str, str, str]] = []
        for key in ("modpacks", "mods", "datapacks"):
            for item in data.get(key, []):
                items.append(
                    (
                        key,
                        str(item.get("project_id") or ""),
                        str(item.get("filename") or ""),
                    )
                )
        return tuple(sorted(items))

    def _delete_disabled_component(self, kind: str, project_id: str, filename: str) -> None:
        if not self._server_manager or not self._server_info:
            return
        ok, msg = self._server_manager.delete_incompatible_component(
            self._server_info.id,
            kind,
            project_id=project_id,
            filename=filename,
        )
        if ok:
            self._toast(msg)
            self._rebuild_lists()
        else:
            self._alert(_("Could not delete disabled item"), msg)

    def _add_info_row(self, group: Adw.PreferencesGroup, title: str) -> Adw.ActionRow:
        row = Adw.ActionRow(title=title)
        row.set_activatable(False)
        group.add(row)
        return row

    def _add_info_row_to_expander(self, expander: Adw.ExpanderRow, title: str) -> Adw.ActionRow:
        row = Adw.ActionRow(title=title)
        row.set_activatable(False)
        expander.add_row(row)
        return row

    def _icon_button(
        self,
        icon_name: str,
        tooltip: str,
        handler,
        destructive: bool = False,
    ) -> Gtk.Button:
        b = Gtk.Button(icon_name=icon_name, valign=Gtk.Align.CENTER)
        b.add_css_class("flat")
        if destructive:
            b.add_css_class("destructive-action")
        b.set_tooltip_text(tooltip)
        b.connect("clicked", handler)
        return b

    def _on_open_server_folder(self, *_):
        root = self._server_dir()
        if root:
            self._open_target(root)

    def _on_open_mods_folder(self, *_):
        root = self._server_dir()
        if root:
            d = root / "mods"
            d.mkdir(parents=True, exist_ok=True)
            self._open_target(d)

    def _open_target(self, path: Path):
        if not _open_path(path):
            self._alert(_("Could not open path"), str(path))

    def _trash_dir(self) -> Path | None:
        root = self._server_dir()
        if not root:
            return None
        d = root / TRASH_DIR_NAME
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def _move_within_server(source, target) -> None:
        """Move a file or folder inside one server, wherever that server is.

        Both ends are under the same server folder, so on a host this is one SFTP
        rename rather than a copy. shutil would be the wrong tool there twice over: it
        cannot take a RemotePath at all, and turning one into a str would have it move
        whatever happens to sit at that path on *this* computer.
        """
        if is_remote(source):
            source.rename(target)
            return
        shutil.move(str(source), str(target))

    @staticmethod
    def _erase_for_good(info: ServerInfo, trashed) -> None:
        """Delete what the undo window has run out on, on whichever machine *info* is."""
        if info.is_remote:
            host = info.host
            host.ops.remove_tree(host, str(trashed))
            return
        delete_registered(trashed)

    def _soft_delete_with_undo(
        self,
        target: Path,
        label: str,
        on_refresh,
        on_finalize=None,
        toast_seconds: int = 6,
    ):
        trash_dir = self._trash_dir()
        if not trash_dir:
            self._alert(_("No server selected"), _("Select a server first."))
            return

        trash_name = f"{target.name}.{uuid.uuid4().hex}.trash"
        trashed = trash_dir / trash_name
        info = self._server_info
        remote = info.is_remote

        try:
            self._move_within_server(target, trashed)
        except Exception as e:
            self._alert(_("Could not delete"), str(e))
            return

        if not remote:
            # Journaled so that quitting during the undo window still ends in deletion,
            # on the way out or at the next launch. Only for this computer's disk: the
            # journal is a list of local paths, and a path on a host means nothing to it.
            register_pending_deletion(trashed)

        state = {"undone": False}

        def undo_delete():
            if state["undone"]:
                return
            state["undone"] = True
            if not remote:
                unregister_pending_deletion(trashed)
            try:
                restore_target = target
                restore_target.parent.mkdir(parents=True, exist_ok=True)
                if restore_target.exists():
                    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                    restore_target = restore_target.with_name(
                        f"{restore_target.stem}-restored-{stamp}{restore_target.suffix}"
                    )
                self._move_within_server(trashed, restore_target)
                on_refresh()
                self._toast(_("Restored {}").format(label))
            except Exception as e:
                self._alert(_("Could not undo"), str(e))

        def finalize_delete():
            if state["undone"]:
                return False

            # A world can be gigabytes; deleting it on the main thread would hang the
            # interface, and on a host it is a walk of the folder over SSH besides.
            def erase() -> None:
                try:
                    self._erase_for_good(info, trashed)
                except Exception:
                    pass

            threading.Thread(target=erase, daemon=True).start()

            if on_finalize:
                try:
                    on_finalize()
                except Exception:
                    pass

            return False

        on_refresh()
        self._toast(_("Deleted {}").format(label), button_label=_("Undo"), on_button=undo_delete, timeout=toast_seconds)
        GLib.timeout_add_seconds(toast_seconds, finalize_delete)

    def _show_install_progress(self, name: str, detail: str = "") -> ProgressDialog:
        """Put a progress bar on screen for an install and hand it back to the caller.

        Whoever opens one owns finishing it down every path, the failures included: the
        dialog will not close by itself, so that a half-written mods folder cannot be
        walked away from mid-download.
        """
        dialog = ProgressDialog(
            _("Installing {}").format(name) if name else _("Installing..."),
            detail=detail,
        )
        dialog.present(self.get_root())
        return dialog

    def _alert(self, title: str, body: str):
        d = Adw.AlertDialog()
        d.set_heading(title)
        d.set_body(body)
        d.add_response("ok", _("OK"))
        d.present(self.get_root())

    def _toast(
        self,
        message: str,
        button_label: str | None = None,
        on_button=None,
        timeout: int = 3,
    ):
        root = self.get_root()
        if root and hasattr(root, "show_toast"):
            root.show_toast(
                message,
                button_label=button_label,
                on_button=on_button,
                timeout=timeout,
            )
