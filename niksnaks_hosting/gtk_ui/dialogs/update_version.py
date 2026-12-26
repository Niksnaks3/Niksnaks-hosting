"""The dialogs that move a server to another Minecraft or Bedrock version.

Each is made for one server and stays with it. Escape closes a dialog, also while its
update is running, and another server can be on screen by the time that is done.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from niksnaks_hosting.gtk_ui.loader_version_row import (
    build_loader_version_row,
    selected_loader_version,
    set_loader_version_message,
    set_loader_versions,
    set_loader_versions_loading,
)
from niksnaks_hosting.shared.backend import component_updates
from niksnaks_hosting.shared.backend.download_manager import LoaderVersionOption
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from niksnaks_hosting.shared.utils.constants import (
    get_edition_display_name,
    get_loader_display_name,
    get_required_java_version,
    uses_installer,
)
from niksnaks_hosting.shared.utils.game_versions import is_version_after, is_version_at_least

# Called with the server and the text for its version row once an update has worked.
OnUpdated = Callable[[ServerInfo, str], None]


def _on_main_thread(callback: Callable, *args) -> None:
    GLib.idle_add(lambda: callback(*args) and False)


class _UpdateDialog(Adw.Dialog):
    """A cancel button, a button to go on, and an update that runs in the background."""

    def __init__(self, manager: ServerManager, info: ServerInfo, show_toast: Callable, on_updated: OnUpdated):
        super().__init__()
        self._manager = manager
        self._info = info
        self._show_toast = show_toast
        self._on_updated = on_updated

        self.set_content_width(520)
        header = Adw.HeaderBar()
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(False)
        self._cancel_btn = Gtk.Button(label=_("Cancel"))
        self._primary_btn = Gtk.Button()
        self._primary_btn.add_css_class("suggested-action")
        self._primary_btn.set_sensitive(False)
        header.pack_start(self._cancel_btn)
        header.pack_end(self._primary_btn)
        self._toolbar = Adw.ToolbarView()
        self._toolbar.add_top_bar(header)
        self.set_child(self._toolbar)

        self._progress_bar = Gtk.ProgressBar()
        self._progress_bar.set_margin_top(12)

    def _start(self, update: Callable[[Callable], tuple[bool, str]], version_text: str) -> bool:
        """Claim the server and run *update* on a thread. False when something else has it."""
        if not self._manager.try_begin_mod_operation(self._info.id):
            self._show_toast(_("Something else is running on this server. Try again when it is done."), timeout=5)
            return False

        def progress(fraction: float, message: str) -> None:
            _on_main_thread(self._show_progress, max(0.0, min(1.0, float(fraction))), str(message))

        def worker() -> None:
            try:
                ok, message = update(progress)
            except Exception as e:
                ok, message = False, str(e)
            finally:
                self._manager.end_mod_operation(self._info.id)
            _on_main_thread(self._finish, ok, message, version_text)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _show_progress(self, fraction: float, message: str) -> None:
        self._progress_bar.set_fraction(fraction)
        self._progress_row.set_subtitle(message)

    def _finish(self, ok: bool, message: str, version_text: str) -> None:
        if ok:
            self._on_updated(self._info, version_text)
            self._show_toast(message, timeout=4)
            self.close()
        else:
            self._allow_another_try()
            self._show_toast(message, timeout=5)


class JavaUpdateDialog(_UpdateDialog):
    """Choose a version, look at what happens to the mods, then update."""

    def __init__(self, manager: ServerManager, info: ServerInfo, show_toast: Callable, on_updated: OnUpdated):
        super().__init__(manager, info, show_toast, on_updated)
        self.set_title(_("Update Version"))
        self.set_content_height(420)
        self._primary_btn.set_label(_("Next"))

        self._mc_versions: list[str] = []
        self._loader_options: list[LoaderVersionOption] = []
        self._loader_options_for = ""
        # Counts the lookups of loader versions, so that a late answer to an earlier one
        # is not shown for the Minecraft version chosen since.
        self._loader_lookup = 0
        self._chosen_mc = ""
        self._chosen_loader = ""
        self._plan: component_updates.Plan = {}
        self._review_rows: list[Gtk.Widget] = []

        self._pages = Gtk.Stack()
        self._pages.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self._pages.add_named(self._build_version_page(), "version")
        self._pages.add_named(self._build_review_page(), "review")
        self._pages.add_named(self._build_progress_page(), "progress")
        self._toolbar.set_content(self._pages)

        self._mc_row.connect("notify::selected", self._on_mc_version_chosen)
        self._cancel_btn.connect("clicked", self._on_cancel)
        self._primary_btn.connect("clicked", self._on_primary)
        threading.Thread(target=self._fetch_mc_versions, daemon=True).start()

    # -- pages -------------------------------------------------------------------------

    def _build_version_page(self) -> Gtk.Widget:
        group = Adw.PreferencesGroup(title=_("Runtime"))
        self._mc_row = Adw.ComboRow(title=_("Minecraft version"), model=Gtk.StringList.new([_("Loading...")]))
        self._loader_row = build_loader_version_row()
        self._java_row = Adw.ActionRow(title=_("Java Runtime"), subtitle=_("Detecting..."))
        self._java_row.set_activatable(False)
        for row in (self._mc_row, self._loader_row, self._java_row):
            group.add(row)
        page = Adw.PreferencesPage()
        page.add(group)
        return page

    def _build_review_page(self) -> Gtk.Widget:
        self._review_group = Adw.PreferencesGroup(title=_("Mod Compatibility"))
        page = Adw.PreferencesPage()
        page.add(self._review_group)
        return page

    def _build_progress_page(self) -> Gtk.Widget:
        group = Adw.PreferencesGroup(title=_("Updating Server"))
        self._progress_row = Adw.ActionRow(title=_("Preparing update"), subtitle="")
        self._progress_spinner = Gtk.Spinner()
        self._progress_row.add_suffix(self._progress_spinner)
        group.add(self._progress_row)
        self._progress_bar.set_margin_bottom(12)
        group.add(self._progress_bar)
        page = Adw.PreferencesPage()
        page.add(group)
        return page

    def _on_cancel(self, *_args) -> None:
        page = self._pages.get_visible_child_name()
        if page == "version":
            self.close()
        elif page == "review":
            self._pages.set_visible_child_name("version")
            self._cancel_btn.set_label(_("Cancel"))
            self._primary_btn.set_label(_("Next"))
            self._allow_next()

    def _on_primary(self, *_args) -> None:
        if self._pages.get_visible_child_name() == "version":
            self._review()
        else:
            self._update()

    # -- choosing a version ------------------------------------------------------------

    def _fetch_mc_versions(self) -> None:
        versions = self._manager.download_manager.fetch_game_versions_for_loader(self._info.loader_type)
        _on_main_thread(self._show_mc_versions, versions)

    def _show_mc_versions(self, versions: list[str]) -> None:
        self._mc_versions = [v for v in versions if is_version_after(v, self._info.mc_version)]
        self._mc_row.set_model(Gtk.StringList.new(self._mc_versions or [_("No versions found")]))
        if self._mc_versions:
            self._mc_row.set_selected(0)
        self._on_mc_version_chosen()

    def _selected_mc_version(self) -> str:
        index = int(self._mc_row.get_selected())
        return self._mc_versions[index] if 0 <= index < len(self._mc_versions) else ""

    def _on_mc_version_chosen(self, *_args) -> None:
        mc_version = self._selected_mc_version()
        self._java_row.set_subtitle(self._java_text(mc_version))
        self._load_loader_versions(mc_version)

    def _java_text(self, mc_version: str) -> str:
        if not mc_version:
            return _("Select a Minecraft version")
        try:
            needed = get_required_java_version(mc_version)
        except Exception:
            needed = 21
        java = self._manager.java_manager
        if java.is_java_available(needed):
            return _("Java {} ✓ Available").format(needed)
        if java.system_java_version and java.system_java_version >= needed:
            return _("Java {} needed - system Java {} can be used").format(needed, java.system_java_version)
        return _("Java {} needed - will be downloaded automatically").format(needed)

    def _load_loader_versions(self, mc_version: str) -> None:
        if mc_version and mc_version == self._loader_options_for:
            return
        self._loader_options_for = mc_version
        self._loader_lookup += 1
        self._loader_options = []
        self._chosen_loader = ""
        self._primary_btn.set_sensitive(False)
        if not mc_version:
            set_loader_version_message(self._loader_row, _("No versions found"), _("Select a Minecraft version"))
            return

        set_loader_versions_loading(self._loader_row, mc_version)
        lookup = self._loader_lookup
        self._manager.download_manager.fetch_compatible_loader_versions_async(
            self._info.loader_type,
            mc_version,
            lambda options: _on_main_thread(self._show_loader_versions, lookup, mc_version, options),
        )

    def _show_loader_versions(self, lookup: int, mc_version: str, options: list[LoaderVersionOption]) -> None:
        if lookup != self._loader_lookup:
            return
        self._loader_options = self._newer_loaders(options)
        set_loader_versions(self._loader_row, self._loader_options, self._info.loader_type, mc_version)
        self._allow_next()

    def _newer_loaders(self, options: list[LoaderVersionOption]) -> list[LoaderVersionOption]:
        # Forge and NeoForge renumber their builds per Minecraft version, so "newer than
        # what is installed" is meaningless for them and every build stays on offer.
        installed = self._info.loader_version
        if uses_installer(self._info.loader_type) or not installed:
            return list(options)
        return [o for o in options if is_version_at_least(o.version, installed)] or list(options)

    def _allow_next(self) -> None:
        self._primary_btn.set_sensitive(bool(self._mc_versions) and bool(self._loader_options))

    # -- what happens to the mods ------------------------------------------------------

    def _review(self) -> None:
        self._chosen_mc = self._selected_mc_version()
        self._chosen_loader = selected_loader_version(self._loader_row, self._loader_options)
        if not self._chosen_mc or not self._chosen_loader:
            return

        self._primary_btn.set_sensitive(False)
        self._primary_btn.set_label(_("Update"))
        self._cancel_btn.set_label(_("Back"))
        self._pages.set_visible_child_name("review")
        self._clear_review()
        row = Adw.ActionRow(title=_("Checking installed mods and datapacks..."))
        spinner = Gtk.Spinner()
        spinner.start()
        row.add_suffix(spinner)
        self._add_review_row(row)

        mc_version = self._chosen_mc
        threading.Thread(
            target=lambda: _on_main_thread(self._show_plan, component_updates.scan(self._info, mc_version)),
            daemon=True,
        ).start()

    def _show_plan(self, plan: component_updates.Plan) -> None:
        self._plan = plan
        self._clear_review()
        self._add_review(_("Compatible and Will Be Updated"), "compatible", _("No tracked compatible items found"))
        self._add_review(_("Incompatible and Will Be Disabled"), "incompatible", _("No incompatible items found"))
        self._add_review(_("Could Not Check"), "unknown", "")
        self._primary_btn.set_label(_("Update"))
        self._primary_btn.set_sensitive(True)

    def _add_review(self, title: str, answer: str, when_empty: str) -> None:
        items = [item for kind in ("modpacks", "mods", "datapacks") for item in self._plan[answer][kind]]
        if not items:
            if when_empty:
                self._add_review_row(Adw.ActionRow(title=when_empty))
            return
        expander = Adw.ExpanderRow(title=title, subtitle=_("{} item(s)").format(len(items)))
        for item in items:
            label = str(item.get("title") or item.get("filename") or _("Unknown"))
            version = str(item.get("version_number") or item.get("version_id") or "").strip()
            filename = str(item.get("filename") or item.get("current_filename") or "").strip()
            subtitle = " · ".join([text for text in (version, filename) if text])
            expander.add_row(Adw.ActionRow(title=label, subtitle=subtitle))
        self._add_review_row(expander)

    def _add_review_row(self, row: Gtk.Widget) -> None:
        self._review_group.add(row)
        self._review_rows.append(row)

    def _clear_review(self) -> None:
        for row in self._review_rows:
            self._review_group.remove(row)
        self._review_rows.clear()

    # -- the update itself -------------------------------------------------------------

    def _update(self) -> None:
        mc_version, loader_version = self._chosen_mc, self._chosen_loader

        def update(progress) -> tuple[bool, str]:
            return self._manager.update_server_runtime(
                self._info.id,
                mc_version,
                loader_version,
                progress_callback=progress,
                compatibility_plan=self._plan,
                loader_type=self._info.loader_type,
            )

        loader_name = get_loader_display_name(self._info.loader_type)
        if not self._start(update, f"{loader_name} · {mc_version} ({loader_version})"):
            return
        self._primary_btn.set_sensitive(False)
        self._cancel_btn.set_sensitive(False)
        self._pages.set_visible_child_name("progress")
        self._progress_spinner.start()
        self._progress_bar.set_fraction(0.0)
        self._progress_row.set_title(_("Updating server"))
        self._progress_row.set_subtitle("")

    def _allow_another_try(self) -> None:
        self._cancel_btn.set_sensitive(True)
        self._primary_btn.set_sensitive(True)
        self._pages.set_visible_child_name("review")
        self._progress_spinner.stop()


class BedrockUpdateDialog(_UpdateDialog):
    """Choose a version and update, or put back server files that cannot run here."""

    def __init__(self, manager: ServerManager, info: ServerInfo, show_toast: Callable, on_updated: OnUpdated):
        super().__init__(manager, info, show_toast, on_updated)
        self._repairing = manager.bedrock_runtime_missing(info.id)
        self._options: list = []
        self.set_title(_("Install Server Files") if self._repairing else _("Update Version"))
        self.set_content_height(320)
        self._primary_btn.set_label(_("Install") if self._repairing else _("Update"))
        self._toolbar.set_content(self._build_page())

        self._cancel_btn.connect("clicked", lambda *_args: self.close())
        self._primary_btn.connect("clicked", self._on_update)
        # Asked for the machine the server is on: version numbers match across
        # platforms but the downloads do not, and a Windows host handed a Linux
        # build's URL ends up with a folder full of files it cannot run.
        threading.Thread(
            target=lambda: _on_main_thread(self._show_versions, manager.bedrock_versions(info)), daemon=True
        ).start()

    def _build_page(self) -> Gtk.Widget:
        group = Adw.PreferencesGroup(
            title=_("Runtime"),
            description=(
                _(
                    "This server's files came from a different operating system, so its "
                    "executable cannot run here. Worlds, server.properties and the allow list are kept."
                )
                if self._repairing
                else _("Worlds, server.properties and the allow list are kept. A full backup is made first.")
            ),
        )
        self._version_row = Adw.ComboRow(
            title=_("Bedrock version"),
            subtitle=_("Currently {}").format(self._info.mc_version or _("Unknown")),
            model=Gtk.StringList.new([_("Loading...")]),
        )
        self._version_row.set_sensitive(False)
        self._progress_row = Adw.ActionRow(
            title=_("Installing server files") if self._repairing else _("Updating server"), subtitle=""
        )
        self._show_busy(False)
        for row in (self._version_row, self._progress_row, self._progress_bar):
            group.add(row)
        page = Adw.PreferencesPage()
        page.add(group)
        return page

    def _show_busy(self, busy: bool) -> None:
        self._progress_row.set_visible(busy)
        self._progress_bar.set_visible(busy)

    def _show_versions(self, options: list) -> None:
        self._options = list(options)
        self._version_row.set_model(
            Gtk.StringList.new([option.label for option in self._options] or [_("No versions found")])
        )
        if self._options:
            self._version_row.set_sensitive(True)
            self._primary_btn.set_sensitive(True)

    def _on_update(self, *_args) -> None:
        index = int(self._version_row.get_selected())
        if not 0 <= index < len(self._options):
            return
        option = self._options[index]
        run = self._manager.repair_bedrock_runtime if self._repairing else self._manager.update_bedrock_server
        version_text = f"{get_edition_display_name(self._info.edition)} · {option.version}"
        if not self._start(lambda progress: run(self._info.id, option, progress_callback=progress), version_text):
            return
        for widget in (self._primary_btn, self._cancel_btn, self._version_row):
            widget.set_sensitive(False)
        self._show_busy(True)

    def _allow_another_try(self) -> None:
        for widget in (self._primary_btn, self._cancel_btn, self._version_row):
            widget.set_sensitive(True)
        self._show_busy(False)
