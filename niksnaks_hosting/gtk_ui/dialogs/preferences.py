from __future__ import annotations

import os
import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

from niksnaks_hosting.gtk_ui.dialogs.progress_dialog import ProgressDialog
from niksnaks_hosting.i18n import LANGUAGES
from niksnaks_hosting.i18n import set_language as set_app_language
from niksnaks_hosting.shared.backend.preferences_manager import PreferencesManager
from niksnaks_hosting.shared.backend.server_manager import ServerManager
from niksnaks_hosting.shared.utils.constants import DATA_DIR
from niksnaks_hosting.shared.utils.storage import free_bytes, human_size


def _open_data_folder() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    if sys.platform == "win32":
        os.startfile(str(DATA_DIR))
        return

    Gio.AppInfo.launch_default_for_uri(DATA_DIR.as_uri())

def show_preferences_window(
    parent: Gtk.Window, preferences: PreferencesManager, server_manager: ServerManager | None = None
):
    win = Adw.PreferencesDialog()

    page = Adw.PreferencesPage(title=_("General"))
    group = Adw.PreferencesGroup(
        title=_("Application"),
    )
    data_row = Adw.ActionRow(
        title=_("Data folder"),
        subtitle=_("{path}\n{free} free for servers and modpacks").format(
            path=DATA_DIR, free=human_size(free_bytes(DATA_DIR))
        ),
    )
    data_button = Gtk.Button(valign=Gtk.Align.CENTER)
    data_image = Gtk.Image.new_from_icon_name("folder-open-symbolic")
    data_button.set_child(data_image)
    data_button.connect("clicked", lambda _: _open_data_folder())
    data_row.add_suffix(data_button)
    group.add(data_row)

    bg_row = Adw.SwitchRow(
        title=_("Run in background"),
    )
    bg_row.set_active(preferences.run_in_background_on_close)

    startup_row = Adw.SwitchRow(
        title=_("Open Niksnaks-Hosting on startup"),
    )
    startup_row.set_active(preferences.open_on_startup)
    startup_row.set_sensitive(preferences.run_in_background_on_close)

    def on_bg_toggled(row, _pspec):
        active = row.get_active()
        preferences.run_in_background_on_close = active
        startup_row.set_sensitive(active)

        if not active and startup_row.get_active():
            startup_row.set_active(False)

        if active:

            from niksnaks_hosting.shared.utils.portal import request_background

            def on_bg_response(success, bg, auto, err):
                if not success or not bg:
                    GLib.idle_add(row.set_active, False)
                    GLib.idle_add(preferences.__setattr__, "run_in_background_on_close", False)

            request_background(False, on_bg_response)

    bg_row.connect("notify::active", on_bg_toggled)

    def on_startup_toggled(row, _pspec):
        active = row.get_active()
        preferences.open_on_startup = active

        from niksnaks_hosting.shared.utils.portal import request_background

        def on_start_response(success, bg, auto, err):
            if active and (not success or not auto):
                GLib.idle_add(row.set_active, False)
                GLib.idle_add(preferences.__setattr__, "open_on_startup", False)

        request_background(active, on_start_response)

    startup_row.connect("notify::active", on_startup_toggled)

    group.add(bg_row)
    group.add(startup_row)

    autobackup_row = Adw.SwitchRow(
        title=_("Auto backup world on stop"),
    )
    autobackup_row.set_active(preferences.auto_backup_on_stop)

    def on_autobackup_toggled(row, _pspec):
        preferences.auto_backup_on_stop = row.get_active()

    autobackup_row.connect("notify::active", on_autobackup_toggled)
    group.add(autobackup_row)

    autodelete_row = Adw.SwitchRow(
        title=_("Auto-delete backups older than 30 days"),
        subtitle=_("The three newest of each kind (world, automatic, full) are always kept"),
    )
    autodelete_row.set_active(preferences.auto_delete_old_backups)

    def on_autodelete_toggled(row, _pspec):
        preferences.auto_delete_old_backups = row.get_active()

    autodelete_row.connect("notify::active", on_autodelete_toggled)
    group.add(autodelete_row)

    dep_row = Adw.SwitchRow(
        title=_("Auto resolve mod dependencies"),
    )
    dep_row.set_active(preferences.auto_resolve_mod_dependencies)

    def on_dep_toggled(row, _pspec):
        preferences.auto_resolve_mod_dependencies = row.get_active()

    dep_row.connect("notify::active", on_dep_toggled)
    group.add(dep_row)

    lang_keys = list(LANGUAGES.keys())
    lang_names = list(LANGUAGES.values())
    language_model = Gtk.StringList.new(lang_names)

    lang_row = Adw.ComboRow(
        title=_("Language"),
        subtitle=_("Requires restart for changes to take effect"),
        model=language_model,
    )
    current_lang = preferences.language
    lang_row.set_selected(lang_keys.index(current_lang) if current_lang in lang_keys else 0)

    def on_language_changed(row, _pspec):
        selected = row.get_selected()
        lang_code = lang_keys[selected]
        preferences.language = lang_code
        set_app_language(lang_code)

    lang_row.connect("notify::selected", on_language_changed)
    group.add(lang_row)

    page.add(group)

    # Without a manager nothing can delete a server properly, so the reset is not offered.
    if server_manager is not None:
        page.add(_reset_group(win, parent, preferences, server_manager))

    win.add(page)

    win.present(parent)

def _reset_group(
    win: Adw.PreferencesDialog,
    parent: Gtk.Window,
    preferences: PreferencesManager,
    server_manager: ServerManager,
) -> Adw.PreferencesGroup:
    """The group with the button that resets the app to a fresh install.

    A button and not a switch row, because it cannot be turned back. Every other setting
    changes how the app behaves. This one deletes data, so it has a warning in red.
    """
    group = Adw.PreferencesGroup(
        title=_("Reset"),
        description=_(
            "Start over with a copy of Niksnaks-Hosting that has never been used. "
            "Servers you run on another machine over SSH are left alone. They keep "
            "running there, and only this app stops keeping track of them."
        ),
    )

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    box.set_margin_top(4)

    button = Gtk.Button(label=_("Reset Niksnaks-Hosting…"), halign=Gtk.Align.CENTER)
    button.add_css_class("destructive-action")
    button.add_css_class("pill")
    button.connect("clicked", lambda _b: _confirm_reset(win, parent, preferences, server_manager))
    box.append(button)

    warning = Gtk.Label(
        label=_(
            "This permanently deletes everything on this computer: every server, with "
            "its world, its mods and all of its backups, and every setting you have "
            "changed. It cannot be undone."
        )
    )
    warning.add_css_class("error")
    warning.add_css_class("caption")
    warning.set_wrap(True)
    warning.set_justify(Gtk.Justification.CENTER)
    warning.set_max_width_chars(48)
    box.append(warning)

    group.add(box)
    return group

def _ssh_hosts_manager():
    """The registry of hosts, or None when the app has no SSH support.

    Asked for only when a reset is started, so opening Settings does not import the SSH
    modules. A build without paramiko can still reset this computer.
    """
    try:
        from niksnaks_hosting.shared.remote.hosts_manager import get_hosts_manager

        return get_hosts_manager()
    except Exception:
        return None

def _confirm_reset(
    win: Adw.PreferencesDialog,
    parent: Gtk.Window,
    preferences: PreferencesManager,
    manager: ServerManager,
) -> None:
    """List what will be deleted and what will not, before anything happens.

    Deleting one server shows an undo toast for six seconds. A reset has no undo, so this
    dialog is the only warning.
    """
    hosts = _ssh_hosts_manager()
    local = [info for info in manager.servers if not info.is_remote]
    remote = [info for info in manager.servers if info.is_remote]
    host_list = hosts.ssh_hosts() if hosts is not None else []

    dialog = Adw.AlertDialog()
    dialog.set_heading(_("Delete everything and start over?"))

    lines = []
    if len(local) == 1:
        lines.append(
            _(
                "The 1 server on this computer is deleted for good, with its world, its "
                "mods and every backup of it."
            )
        )
    elif local:
        lines.append(
            _(
                "All {} servers on this computer are deleted for good, with their "
                "worlds, their mods and every backup of them."
            ).format(len(local))
        )
    else:
        lines.append(_("There are no servers on this computer to delete."))

    lines.append(
        _(
            "Every setting, every Java runtime the app downloaded and everything in its "
            "cache is deleted too. This cannot be undone, and no backup is left to "
            "restore from."
        )
    )

    if len(remote) == 1:
        lines.append(
            _(
                "The 1 server you run on a machine over SSH is not deleted. It keeps "
                "running, nothing on that machine is changed, and that machine's own copy of "
                "Niksnaks-Hosting still has it."
            )
        )
    elif remote:
        lines.append(
            _(
                "The {} servers you run on machines over SSH are not deleted. They keep "
                "running, nothing on those machines is changed, and each machine's own copy "
                "of Niksnaks-Hosting still has them."
            ).format(len(remote))
        )

    if len(host_list) == 1:
        lines.append(
            _(
                "The host listed here is forgotten too, and this app's login key is "
                "taken back off it if it can still be reached. Add the machine again "
                "later and its servers come back."
            )
        )
    elif host_list:
        lines.append(
            _(
                "All {} hosts listed here are forgotten too, and this app's login key is "
                "taken back off every machine it can still reach. Add a machine again "
                "later and its servers come back."
            ).format(len(host_list))
        )

    lines.append(
        _("Niksnaks-Hosting closes when it is done. The next time you open it, it is like a new install.")
    )
    dialog.set_body("\n\n".join(lines))

    dialog.add_response("cancel", _("Cancel"))
    dialog.add_response("reset", _("Delete everything"))
    dialog.set_response_appearance("reset", Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.set_default_response("cancel")
    dialog.set_close_response("cancel")

    def start() -> bool:
        _run_reset(win, parent, preferences, manager, hosts)
        return False

    def on_response(_d, response):
        if response == "reset":
            # Queued, so this dialog is dismissed before the settings page it was opened from
            # closes.
            GLib.idle_add(start)

    dialog.connect("response", on_response)
    dialog.present(win)

def _run_reset(
    win: Adw.PreferencesDialog,
    parent: Gtk.Window,
    preferences: PreferencesManager,
    manager: ServerManager,
    hosts,
) -> None:
    """Reset the app, with a progress dialog on screen."""
    from niksnaks_hosting.shared.utils import factory_reset

    # This page shows settings that are about to be deleted, so the progress dialog belongs to
    # the window.
    win.close()

    # Stop the window's polls before anything is killed. Otherwise the runtime poll sees every
    # server stop at once and starts an auto backup of each, into the folders the worker is
    # about to delete.
    parent.shutdown_background()

    progress = ProgressDialog(
        _("Resetting Niksnaks-Hosting"),
        detail=_("Deleting servers, settings and downloads..."),
        icon_name="user-trash-symbolic",
    )
    progress.present(parent)

    def worker(plan) -> None:
        report = factory_reset.run(plan, hosts, progress=progress.update)

        def done() -> bool:
            progress.finish()
            _finish_reset(parent, report)
            return False

        GLib.idle_add(done)

    def begin() -> bool:
        # Queued so the dialog above is on screen first. The records are removed on this
        # thread, because that is quick and nothing can then read a server whose folder is
        # about to be deleted.
        plan = factory_reset.prepare(manager, preferences)
        threading.Thread(target=worker, args=(plan,), daemon=True).start()
        return False

    GLib.idle_add(begin)

def _finish_reset(parent: Gtk.Window, report) -> None:
    """Report what the reset could not delete, then close the app.

    It always closes. The managers in this process still hold servers, settings and hosts that
    are gone from disk, and only a new launch reads everything again.
    """

    def quit_app(*_args) -> None:
        app = parent.get_application()
        if app is not None:
            app.activate_action("quit", None)

    if report.clean:
        quit_app()
        return

    from niksnaks_hosting.shared.utils.factory_reset import describe_leftovers

    lines = []
    if report.kept_keys:
        # The dialog said the keys would be removed, so name the hosts where that failed. A
        # key left behind still gives access.
        lines.append(
            _(
                "These machines could not be reached, so this app's login key is still "
                "on them: {}. It is harmless on its own, but if you want it gone, "
                "remove it by hand."
            ).format(", ".join(report.kept_keys))
        )
    if report.leftovers:
        lines.append(
            _(
                "These were still in use and would not delete: {}. Niksnaks-Hosting "
                "clears them the next time it opens."
            ).format(describe_leftovers(report.leftovers))
        )

    dialog = Adw.AlertDialog()
    dialog.set_heading(_("Reset, with a couple of leftovers"))
    dialog.set_body("\n\n".join(lines))
    dialog.add_response("ok", _("Close the app"))
    dialog.connect("response", quit_app)
    dialog.present(parent)
