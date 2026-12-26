import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from niksnaks_hosting.gtk_ui.updater import AppUpdater
from niksnaks_hosting.gtk_ui.window import NiksnaksHostingWindow
from niksnaks_hosting.i18n import set_language, setup_gettext
from niksnaks_hosting.shared.backend.server_manager import ServerManager
from niksnaks_hosting.shared.core.events import set_main_thread_dispatcher
from niksnaks_hosting.shared.utils.constants import APP_ID
from niksnaks_hosting.shared.utils.decoration_layout import with_minimize
from niksnaks_hosting.shared.utils.deletion import (
    purge_pending_deletions,
    register_pending_deletion,
    unregister_pending_deletion,
)


class NiksnaksHostingApplication(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self._server_manager = None
        self._window = None
        self._web_panel = None
        self._scheduler = None
        self._activate_in_background = False
        self._is_held_for_background = False
        self._tray_manager = None
        self._shortcuts_dialog = None
        self._updater = None
        self._after_shutdown = []

    def do_command_line(self, command_line):
        args = command_line.get_arguments()
        self._activate_in_background = "--background" in args
        self.activate()
        return 0

    def do_startup(self):
        Adw.Application.do_startup(self)

        # GNOME's title bar is 'appmenu:close', so the window had no minimize button there;
        # put one beside close. Windows gets GTK's own 'menu:minimize,maximize,close' and is
        # left as it is. Only written when it changes something: a value the app sets
        # outranks the desktop's from then on.
        # ponytail: read once, so a title-bar layout changed in the desktop's settings while
        # the app runs applies after a restart.
        settings = Gtk.Settings.get_default()
        layout = settings.props.gtk_decoration_layout or ""
        wanted = with_minimize(layout)
        if wanted != layout:
            settings.props.gtk_decoration_layout = wanted

        set_main_thread_dispatcher(lambda callback, *args, **kwargs: GLib.idle_add(callback, *args, **kwargs))

        setup_gettext()

        self._load_css()
        self._register_packaged_icons()

        self._server_manager = ServerManager()

        set_language(self._server_manager.preferences.language)

        # The web panel, when it is switched on, lives on the application rather than
        # the window: hiding the window into the background must not take it down.
        from niksnaks_hosting.web.panel import WebPanel

        self._web_panel = WebPanel(self._server_manager)
        self.apply_web_panel_settings()

        from niksnaks_hosting.shared.backend.scheduler import DailyScheduler

        self._scheduler = DailyScheduler(self._server_manager)
        self._scheduler.start()

        # Deletions a previous run promised but never carried out -- quit inside an
        # undo window, or a file that stayed locked -- are finished here, before the
        # user can touch anything that could collide with them.
        threading.Thread(
            target=purge_pending_deletions,
            # This computer's servers only. The journal and the trash sweep are plain
            # local file operations, and a folder on another machine belongs to that
            # machine's own copy of the app -- handing one over here only produced a
            # path this computer cannot make sense of.
            args=([s.server_dir for s in self._server_manager.servers if not s.is_remote],),
            daemon=True,
        ).start()

        self._setup_actions()

        if sys.platform == "win32":

            try:
                import winreg

                key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
                app_name = "Niksnaks-Hosting"
                autostart = self._server_manager.preferences.open_on_startup
                if autostart:
                    if getattr(sys, "frozen", False):
                        cmd = f'"{sys.executable}" --background'
                    else:
                        cmd = f'"{sys.executable}" "{Path(sys.argv[0]).resolve()}" --background'
                    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE)
                    winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, cmd)
                    winreg.CloseKey(key)
                else:
                    try:
                        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE)
                        try:
                            winreg.DeleteValue(key, app_name)
                        except FileNotFoundError:
                            pass
                        winreg.CloseKey(key)
                    except Exception:
                        pass
            except Exception:
                pass

            from niksnaks_hosting.shared.utils.windows_instance import start_show_listener

            start_show_listener(self._on_instance_show_requested)

            from niksnaks_hosting.shared.utils.tray_windows import WindowsTrayManager

            self._tray_manager = WindowsTrayManager(self)
            try:
                self._tray_manager.start()
            except Exception:
                pass

    def do_activate(self):
        self._load_css()
        self._register_packaged_icons()

        if not hasattr(self, "_autostarted_once"):
            self._autostarted_once = True
            for autostart_server in self._server_manager.get_autostart_servers():
                proc = self._server_manager.get_process(autostart_server.id)
                if proc and not proc.is_running:
                    proc.start()

        if self._activate_in_background:
            self._activate_in_background = False
            if not self._is_held_for_background:
                self.hold()
                self._is_held_for_background = True

            if not self._window:
                self._window = NiksnaksHostingWindow(
                    server_manager=self._server_manager,
                    application=self,
                )
            self._start_updater()
            return

        if not self._window:
            self._window = NiksnaksHostingWindow(
                server_manager=self._server_manager,
                application=self,
            )

        self._window.present()
        self._start_updater()

    def _start_updater(self):
        if self._updater is None:
            self._updater = AppUpdater(self, lambda: self._window)
            self._updater.start()

    def run_after_shutdown(self, callback):
        self._after_shutdown.append(callback)

    def do_shutdown(self):
        if sys.platform == "win32":
            from niksnaks_hosting.shared.utils.windows_instance import cleanup as cleanup_instance

            cleanup_instance()

        if sys.platform == "win32" and hasattr(self, "_tray_manager") and self._tray_manager:
            self._tray_manager.stop()
            self._tray_manager = None

        if self._window:
            self._window.shutdown_background()
        if self._scheduler:
            self._scheduler.stop()
        if self._web_panel:
            self._web_panel.stop()
        if self._server_manager:
            self._server_manager.stop_all()
            # A delete whose undo toast the quit cut short gets one quick pass now
            # that the servers are down; whatever still resists waits for the next
            # launch rather than holding the exit open.
            purge_pending_deletions(
                [s.server_dir for s in self._server_manager.servers if not s.is_remote],
                max_attempts=1,
            )

        # Only now: stopping a remote server talks to it over SSH, so the connections
        # have to outlive stop_all(). Going through sys.modules keeps quitting from
        # being the thing that first imports the remote stack.
        hosts_module = sys.modules.get("niksnaks_hosting.shared.remote.hosts_manager")
        if hosts_module is not None:
            hosts_module.close_shared_hosts()

        set_main_thread_dispatcher(None)

        for callback in self._after_shutdown:
            try:
                callback()
            except Exception:
                pass

        Adw.Application.do_shutdown(self)

    def _load_css(self):
        # Called on startup and on every activate; the providers only need adding once.
        if getattr(self, "_css_loaded", False):
            return
        display = Gdk.Display.get_default()
        if not display:
            return
        self._css_loaded = True
        css_dir = Path(__file__).parent

        css_path = css_dir / "style.css"
        if css_path.exists():
            css_provider = Gtk.CssProvider()
            css_provider.load_from_path(str(css_path))
            Gtk.StyleContext.add_provider_for_display(
                display,
                css_provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

        # The dark greys follow libadwaita's own dark state rather than a CSS media query,
        # which does not track it on every platform (on Windows it never matched).
        dark_path = css_dir / "style-dark.css"
        if dark_path.exists():
            self._dark_css = Gtk.CssProvider()
            self._dark_css.load_from_path(str(dark_path))
            self._dark_css_added = False
            style_manager = Adw.StyleManager.get_default()
            style_manager.connect("notify::dark", lambda manager, _pspec: self._apply_dark_css(manager))
            self._apply_dark_css(style_manager)

    def _apply_dark_css(self, style_manager):
        display = Gdk.Display.get_default()
        if not display:
            return
        dark = style_manager.get_dark()
        if dark and not self._dark_css_added:
            Gtk.StyleContext.add_provider_for_display(
                display,
                self._dark_css,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1,
            )
            self._dark_css_added = True
        elif not dark and self._dark_css_added:
            Gtk.StyleContext.remove_provider_for_display(display, self._dark_css)
            self._dark_css_added = False

    def _register_packaged_icons(self):
        display = Gdk.Display.get_default()
        if not display:
            return

        icon_theme = Gtk.IconTheme.get_for_display(display)

        candidates = []
        if getattr(sys, "frozen", False):
            bundle_dir = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
            candidates.append(bundle_dir / "share" / "icons")
            candidates.append(bundle_dir / "icons")

        candidates.append(Path(__file__).resolve().parents[2] / "packaging" / "linux")

        for icon_dir in candidates:
            if icon_dir.exists():
                icon_theme.add_search_path(str(icon_dir))

    def _setup_actions(self):
        action_new = Gio.SimpleAction.new("new-server", None)
        action_new.connect("activate", self._on_new_server)
        self.add_action(action_new)

        action_about = Gio.SimpleAction.new("about", None)
        action_about.connect("activate", self._on_about)
        self.add_action(action_about)

        action_prefs = Gio.SimpleAction.new("preferences", None)
        action_prefs.connect("activate", self._on_preferences)
        self.add_action(action_prefs)

        action_hosts = Gio.SimpleAction.new("hosts", None)
        action_hosts.connect("activate", self._on_hosts)
        self.add_action(action_hosts)

        action_web = Gio.SimpleAction.new("web-panel", None)
        action_web.connect("activate", self._on_web_panel)
        self.add_action(action_web)

        action_shortcuts = Gio.SimpleAction.new("shortcuts", None)
        action_shortcuts.connect("activate", self._on_shortcuts)
        self.add_action(action_shortcuts)

        action_rename = Gio.SimpleAction.new("rename-server", GLib.VariantType.new("s"))
        action_rename.connect("activate", self._on_rename_server)
        self.add_action(action_rename)

        action_icon = Gio.SimpleAction.new("change-icon", GLib.VariantType.new("s"))
        action_icon.connect("activate", self._on_change_icon)
        self.add_action(action_icon)

        action_quit = Gio.SimpleAction.new("quit", None)
        action_quit.connect("activate", self._on_quit)
        self.add_action(action_quit)

        action_delete = Gio.SimpleAction.new("delete-server", GLib.VariantType.new("s"))
        action_delete.connect("activate", self._on_delete_server)
        self.add_action(action_delete)

        self.set_accels_for_action("app.new-server", ["<Primary>n"])
        self.set_accels_for_action("app.preferences", ["<Primary>comma"])
        self.set_accels_for_action("app.shortcuts", ["<Primary>question"])
        self.set_accels_for_action("app.quit", ["<Primary>q"])
        self.set_accels_for_action("win.close-window", ["<Primary>w"])

    def _on_new_server(self, action, param):
        from niksnaks_hosting.gtk_ui.dialogs.create_server import CreateServerDialog

        dialog = CreateServerDialog(self._server_manager)
        dialog.connect("server-created", self._on_server_created)
        dialog.present(self._window)

    def _on_server_created(self, dialog, server_id):
        if not self._window:
            return

        self._window.sidebar.select_server(server_id)
        info = self._server_manager.get_server(server_id)
        if info:
            self._window.detail_view.load_server(info)
        self._window.show_toast(_("Server created"))

    def _on_about(self, action, param):
        from niksnaks_hosting.gtk_ui.dialogs.about import show_about_dialog

        show_about_dialog(self._window)

    def _on_quit(self, action, param):
        if self._window:
            self._window._quit_requested = True
            self._window.close()
        else:
            self.quit()

    def _on_preferences(self, action, param):
        from niksnaks_hosting.gtk_ui.dialogs.preferences import show_preferences_window

        if self._window:
            show_preferences_window(self._window, self._server_manager.preferences, self._server_manager)

    def _on_web_panel(self, action, param):
        from niksnaks_hosting.gtk_ui.dialogs.web_panel import show_web_panel_dialog

        if self._window:
            show_web_panel_dialog(self._window, self, self._web_panel, self._server_manager)

    def apply_web_panel_settings(self) -> str:
        """Start, move or stop the web panel to match the preferences. Returns a problem, or ''."""
        prefs = self._server_manager.preferences
        if not prefs.web_panel_enabled:
            self._web_panel.stop()
            return ""
        if self._web_panel.is_running and self._web_panel.port == prefs.web_panel_port:
            return ""
        ok, message = self._web_panel.start(prefs.web_panel_port)
        return "" if ok else message

    def _on_hosts(self, action, param):
        from niksnaks_hosting.gtk_ui.dialogs.hosts import show_hosts_dialog
        from niksnaks_hosting.shared.remote.hosts_manager import get_hosts_manager

        if self._window:
            show_hosts_dialog(self._window, get_hosts_manager(), self._server_manager)

    def _on_shortcuts(self, action, param):
        if not self._window:
            return

        if self._shortcuts_dialog is None:
            from niksnaks_hosting.gtk_ui.dialogs.shortcuts import create_shortcuts_dialog

            self._shortcuts_dialog = create_shortcuts_dialog()

        self._shortcuts_dialog.present(self._window)

    def _on_rename_server(self, action, param):
        server_id = param.get_string()
        server_info = self._server_manager.get_server(server_id)
        if not server_info:
            return

        dialog = Adw.AlertDialog()
        dialog.set_heading(_("Rename Server"))
        dialog.set_body(_("Enter a new name for the server:"))
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("rename", _("Rename"))
        dialog.set_response_appearance("rename", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("rename")
        dialog.set_close_response("cancel")

        entry = Gtk.Entry()
        entry.set_text(server_info.name)
        entry.set_margin_start(24)
        entry.set_margin_end(24)
        entry.set_activates_default(True)
        dialog.set_extra_child(entry)

        def on_response(d, response):
            if response == "rename":
                new_name = entry.get_text().strip()
                if new_name:
                    self._server_manager.rename_server(server_id, new_name)

                    if self._window and self._window.current_server_id == server_id:
                        info = self._server_manager.get_server(server_id)
                        if info:
                            self._window.detail_view.load_server(info)
                    self._window.show_toast(_('Server renamed to "{}"').format(new_name))

        dialog.connect("response", on_response)
        dialog.present(self._window)

    def _on_change_icon(self, action, param):
        server_id = param.get_string()
        server_info = self._server_manager.get_server(server_id)
        if not server_info:
            return

        from niksnaks_hosting.gtk_ui.dialogs.icon_picker import IconPickerDialog

        dialog = IconPickerDialog(server_id)

        def on_icon_selected(d, icon_path):
            # For a server on another computer this is an upload, so it happens off the
            # main thread; the row picks the new picture up from server-changed.
            def worker() -> None:
                ok, detail = self._server_manager.set_server_icon(server_id, icon_path)

                def finish() -> bool:
                    self._window.show_toast(
                        _("Server icon updated") if ok else detail or _("Could not save the picture")
                    )
                    return False

                GLib.idle_add(finish)

            threading.Thread(target=worker, daemon=True).start()

        dialog.connect("icon-selected", on_icon_selected)
        dialog.present(self._window)

    def _on_delete_server(self, action, param):
        server_id = param.get_string()
        server_info = self._server_manager.get_server(server_id)
        if not server_info:
            return

        dialog = Adw.AlertDialog()
        dialog.set_heading(_("Delete Server?"))
        dialog.set_body(
            _('Are you sure you want to delete "{}"?\n\n{}').format(
                server_info.name, _("All server files will be permanently deleted.")
            )
        )
        dialog.add_response("cancel", _("No"))
        dialog.add_response("delete", _("Yes"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(d, response):
            if response == "delete":
                server_snapshot = server_info.to_dict()
                server_dir = server_info.server_dir
                state = {"undone": False}

                # Journaled before anything else: quitting inside the undo window --
                # or crashing during the delete -- must not orphan the files, so the
                # next launch inherits the promise to remove them. The journal holds
                # paths on this computer only, so a server on a host goes without.
                if not server_info.is_remote:
                    register_pending_deletion(server_dir)
                self._server_manager.delete_server(server_id, delete_files=False)

                def undo_delete():
                    if state["undone"]:
                        return
                    state["undone"] = True
                    if not server_info.is_remote:
                        unregister_pending_deletion(server_dir)
                    if self._server_manager.restore_server(server_snapshot):
                        self._window.sidebar.select_server(server_id)
                        info = self._server_manager.get_server(server_id)
                        if info:
                            self._window.detail_view.load_server(info)
                        self._window.show_toast(_('Server "{}" restored').format(server_info.name))
                    else:
                        self._window.show_toast(_("Could not restore deleted server"))

                def finalize_delete():
                    if state["undone"]:
                        return False

                    def erase():
                        if self._server_manager.delete_server_files(server_info) or not server_info.is_remote:
                            return
                        # Nothing tries again later for a host, so say what was left there.
                        text = _('The files of "{}" are still on {}').format(server_info.name, server_info.host.name)
                        GLib.idle_add(lambda: self._window.show_toast(text) and False)

                    # Off the main thread: deleting a big modded server takes long
                    # enough on Windows to freeze the interface visibly.
                    threading.Thread(target=erase, daemon=True).start()
                    return False

                self._window.show_toast(
                    _('Server "{}" deleted').format(server_info.name),
                    button_label=_("Undo"),
                    on_button=undo_delete,
                    timeout=6,
                )
                GLib.timeout_add_seconds(6, finalize_delete)

        dialog.connect("response", on_response)
        dialog.present(self._window)

    def _on_instance_show_requested(self):
        if not self._window:
            return
        if self._is_held_for_background:
            self.release()
            self._is_held_for_background = False
        self._window.set_visible(True)
        self._window.present()
