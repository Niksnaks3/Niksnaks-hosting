import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from niksnaks_hosting.gtk_ui.background import read_then_show
from niksnaks_hosting.gtk_ui.dialogs.update_version import BedrockUpdateDialog, JavaUpdateDialog
from niksnaks_hosting.shared.backend.config_manager import ConfigManager
from niksnaks_hosting.shared.backend.server_manager import DAILY_BACKUP_KINDS, ServerInfo, ServerManager
from niksnaks_hosting.shared.utils.constants import (
    BEDROCK_CHAT_RESTRICTIONS,
    BEDROCK_DEFAULT_PORT,
    BEDROCK_DEFAULT_PORT_V6,
    BEDROCK_GAMEMODES,
    BEDROCK_PERMISSION_LEVELS,
    DEFAULT_RAM_MB,
    DEFAULT_SERVER_PORT,
    DEFAULT_SERVER_PROPERTIES,
    DIFFICULTIES,
    GAMEMODES,
    MAX_RAM_MB,
    MAX_SERVER_PORT,
    MIN_RAM_MB,
    MIN_SERVER_PORT,
    default_port_for_edition,
    get_edition_display_name,
    get_loader_display_name,
    is_bedrock,
)
from niksnaks_hosting.shared.utils.game_versions import is_version_after

DIFFICULTY_MODES = [*DIFFICULTIES, "hardcore"]
COMMON_JAVA_VERSIONS = [8, 11, 16, 17, 21, 25]

class PropertiesView(Gtk.Box):
    def __init__(self, toast_overlay=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self._config: ConfigManager | None = None
        # The config whose values the fields hold. Behind _config while a server on
        # another computer has not answered yet, and until then nothing may be saved.
        self._shown_config: ConfigManager | None = None
        self._server_manager: ServerManager | None = None
        self._server_info: ServerInfo | None = None
        self._java_widgets: dict = {}
        self._bedrock_widgets: dict = {}
        self._widgets: dict = self._java_widgets
        self._java_only_widgets: list[Gtk.Widget] = []
        self._bedrock_only_widgets: list[Gtk.Widget] = []
        self._ram_row: Adw.SpinRow | None = None
        self._suppress_changes = False
        # The port as it stands on disk, so only a change to it is worth warning about.
        self._saved_port = 0
        self._app_toast_overlay = toast_overlay

        self._banner = Adw.Banner()
        self._banner.set_title(_("Restart the server to apply changes"))
        self._banner.set_button_label(_("Dismiss"))
        self._banner.set_revealed(False)
        self._banner.connect("button-clicked", lambda b: b.set_revealed(False))
        self.append(self._banner)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        page = Adw.PreferencesPage()

        general = Adw.PreferencesGroup(title=_("General"))

        self._autostart_row = Adw.SwitchRow(
            title=_("Start on Launch"),
            subtitle=_("Start this server automatically when Niksnaks-Hosting opens"),
        )
        general.add(self._autostart_row)

        self._version_row = Adw.ActionRow(title=_("Minecraft Version"), subtitle=_("Unknown"))

        self._change_version_btn = Gtk.Button(icon_name="software-update-available-symbolic", valign=Gtk.Align.CENTER)
        self._change_version_btn.add_css_class("flat")
        self._change_version_btn.set_tooltip_text(_("Upgrade server version"))
        self._change_version_btn.set_sensitive(False)
        self._change_version_btn.connect("clicked", self._on_change_version_clicked)
        self._version_row.add_suffix(self._change_version_btn)
        general.add(self._version_row)

        self._java_widgets["motd"] = self._add_entry_row(
            general, _("Message of the Day"), "motd", _("a Niksnaks-Hosting server")
        )

        self._java_widgets["max-players"] = self._add_spin_row(general, _("Max Players"), "max-players", 1, 1000, 20)
        default_difficulty_mode = (
            "hardcore"
            if str(DEFAULT_SERVER_PROPERTIES.get("hardcore", "false")).lower() == "true"
            else str(DEFAULT_SERVER_PROPERTIES.get("difficulty", "easy"))
        )
        self._java_widgets["difficulty"] = self._add_combo_row(
            general, _("Difficulty"), "difficulty", DIFFICULTY_MODES, default_difficulty_mode
        )
        self._java_widgets["gamemode"] = self._add_combo_row(
            general, _("Default Gamemode"), "gamemode", GAMEMODES, "survival"
        )

        page.add(general)

        resources = Adw.PreferencesGroup(title=_("Resources"))
        ram_adj = Gtk.Adjustment(
            value=DEFAULT_RAM_MB,
            lower=MIN_RAM_MB,
            upper=MAX_RAM_MB,
            step_increment=256,
            page_increment=1024,
        )
        self._ram_row = Adw.SpinRow(
            title=_("Allocated RAM (MB)"),
            adjustment=ram_adj,
        )
        self._ram_row.set_tooltip_text(_("Megabytes for the Java heap. Range {}–{}.").format(MIN_RAM_MB, MAX_RAM_MB))
        resources.add(self._ram_row)
        page.add(resources)
        self._resources_group = resources

        schedule = Adw.PreferencesGroup(
            title=_("Daily Schedule"),
            description=_("Runs every day at the chosen time while Niksnaks-Hosting is open"),
        )
        self._daily_restart_row = Adw.SwitchRow(
            title=_("Daily Restart"),
            subtitle=_("Restart the server if it is running"),
        )
        schedule.add(self._daily_restart_row)
        self._daily_backup_row = Adw.ComboRow(
            title=_("Daily Backup"),
            subtitle=_("The server is stopped for the backup and started again"),
            model=Gtk.StringList.new([_("Off"), _("World"), _("Full")]),
        )
        schedule.add(self._daily_backup_row)
        self._daily_hour = Gtk.SpinButton.new_with_range(0, 23, 1)
        self._daily_minute = Gtk.SpinButton.new_with_range(0, 59, 1)
        time_box = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        for spin in (self._daily_hour, self._daily_minute):
            spin.set_numeric(True)
            spin.set_wrap(True)
            spin.connect("output", self._on_time_spin_output)
        time_box.append(self._daily_hour)
        time_box.append(Gtk.Label(label=":"))
        time_box.append(self._daily_minute)
        self._daily_time_row = Adw.ActionRow(title=_("Time"))
        self._daily_time_row.add_suffix(time_box)
        schedule.add(self._daily_time_row)
        page.add(schedule)

        java_group = Adw.PreferencesGroup(title=_("Java Runtime"))

        java_labels = [f"Java {v}" for v in COMMON_JAVA_VERSIONS]
        self._java_version_row = Adw.ComboRow(
            title=_("Java Version"),
            model=Gtk.StringList.new(java_labels),
        )
        self._java_version_row.connect("notify::selected", self._on_java_version_changed)
        java_group.add(self._java_version_row)

        self._jvm_args_row = Adw.EntryRow(title=_("JVM Arguments"))
        self._jvm_args_row.set_show_apply_button(True)
        self._jvm_args_row.set_tooltip_text(_("Additional arguments passed to the JVM (e.g. -XX:+UseG1GC)"))
        self._jvm_args_row.connect("apply", self._on_jvm_args_applied)
        java_group.add(self._jvm_args_row)

        page.add(java_group)

        world = Adw.PreferencesGroup(title=_("World"))

        self._java_widgets["view-distance"] = self._add_spin_row(world, _("View Distance"), "view-distance", 2, 32, 10)
        self._java_widgets["simulation-distance"] = self._add_spin_row(
            world, _("Simulation Distance"), "simulation-distance", 2, 32, 10
        )
        self._java_widgets["spawn-protection"] = self._add_spin_row(
            world, _("Spawn Protection Radius"), "spawn-protection", 0, 256, 16
        )
        self._java_widgets["max-world-size"] = self._add_spin_row(
            world, _("Max World Size"), "max-world-size", 1000, 29999984, 29999984
        )

        page.add(world)

        network = Adw.PreferencesGroup(title=_("Network"))

        self._java_widgets["server-port"] = self._add_spin_row(
            network, _("Port"), "server-port", MIN_SERVER_PORT, MAX_SERVER_PORT, DEFAULT_SERVER_PORT
        )
        self._java_widgets["server-port"].set_subtitle(_("Players connect on this port. Each server needs its own."))
        self._java_widgets["enable-query"] = self._add_switch_row(network, _("Enable Query"), "enable-query", False, "")

        page.add(network)

        players = Adw.PreferencesGroup(title=_("Players"))

        self._java_widgets["pvp"] = self._add_switch_row(players, _("PvP"), "pvp", True, "")
        self._java_widgets["allow-flight"] = self._add_switch_row(players, _("Allow Flight"), "allow-flight", False, "")
        self._java_widgets["keep-inventory"] = self._add_switch_row(
            players, _("Keep Inventory"), "keep-inventory", False, ""
        )

        page.add(players)

        advanced = Adw.PreferencesGroup(title=_("Advanced"))

        self._java_widgets["enable-command-block"] = self._add_switch_row(
            advanced, _("Command Blocks"), "enable-command-block", False, ""
        )
        self._java_widgets["allow-nether"] = self._add_switch_row(advanced, _("Allow Nether"), "allow-nether", True, "")

        self._java_widgets["online-mode"] = self._add_switch_row(advanced, _("Online Mode"), "online-mode", True, "")

        page.add(advanced)

        self._java_only_widgets = [
            self._java_widgets["motd"],
            self._java_widgets["max-players"],
            self._java_widgets["difficulty"],
            self._java_widgets["gamemode"],
            java_group,
            world,
            network,
            players,
            advanced,
        ]

        self._build_bedrock_groups(page, general)

        scrolled.set_child(page)
        self.append(scrolled)

        self._connect_auto_save_signals()

    def _build_bedrock_groups(self, page: Adw.PreferencesPage, general: Adw.PreferencesGroup) -> None:

        widgets = self._bedrock_widgets

        # These sit in the shared General group, below the version row, and are
        # shown only while a Bedrock server is selected.
        widgets["server-name"] = self._add_entry_row(
            general, _("Server Name"), "server-name", _("a Niksnaks-Hosting server")
        )
        widgets["max-players"] = self._add_spin_row(general, _("Max Players"), "max-players", 1, 1000, 10)
        widgets["difficulty"] = self._add_combo_row(general, _("Difficulty"), "difficulty", DIFFICULTIES, "easy")
        widgets["gamemode"] = self._add_combo_row(
            general, _("Default Gamemode"), "gamemode", BEDROCK_GAMEMODES, "survival"
        )
        widgets["force-gamemode"] = self._add_switch_row(general, _("Force Gamemode"), "force-gamemode", False, "")

        world = Adw.PreferencesGroup(title=_("World"))
        widgets["level-name"] = self._add_entry_row(world, _("World Name"), "level-name", "Bedrock level")
        widgets["view-distance"] = self._add_spin_row(world, _("View Distance"), "view-distance", 4, 64, 32)
        widgets["tick-distance"] = self._add_spin_row(world, _("Tick Distance"), "tick-distance", 4, 12, 4)
        widgets["player-idle-timeout"] = self._add_spin_row(
            world, _("Player Idle Timeout (minutes)"), "player-idle-timeout", 0, 600, 30
        )
        page.add(world)

        network = Adw.PreferencesGroup(title=_("Network"))
        widgets["server-port"] = self._add_spin_row(
            network, _("Port (IPv4)"), "server-port", 1024, 65535, BEDROCK_DEFAULT_PORT
        )
        widgets["server-portv6"] = self._add_spin_row(
            network, _("Port (IPv6)"), "server-portv6", 1024, 65535, BEDROCK_DEFAULT_PORT_V6
        )
        widgets["enable-lan-visibility"] = self._add_switch_row(
            network, _("Visible on LAN"), "enable-lan-visibility", True, ""
        )
        page.add(network)

        players = Adw.PreferencesGroup(title=_("Players"))
        widgets["allow-cheats"] = self._add_switch_row(players, _("Allow Cheats"), "allow-cheats", False, "")
        widgets["online-mode"] = self._add_switch_row(players, _("Online Mode"), "online-mode", True, "")
        widgets["allow-list"] = self._add_switch_row(
            players, _("Allow List"), "allow-list", False, _("Only players in allowlist.json can join")
        )
        widgets["default-player-permission-level"] = self._add_combo_row(
            players,
            _("Default Permission Level"),
            "default-player-permission-level",
            BEDROCK_PERMISSION_LEVELS,
            "member",
        )
        widgets["texturepack-required"] = self._add_switch_row(
            players, _("Require Resource Pack"), "texturepack-required", False, ""
        )
        page.add(players)

        advanced = Adw.PreferencesGroup(title=_("Advanced"))
        widgets["max-threads"] = self._add_spin_row(advanced, _("Max Threads"), "max-threads", 0, 32, 8)
        widgets["chat-restriction"] = self._add_combo_row(
            advanced, _("Chat Restriction"), "chat-restriction", BEDROCK_CHAT_RESTRICTIONS, "None"
        )
        widgets["disable-player-interaction"] = self._add_switch_row(
            advanced, _("Disable Player Interaction"), "disable-player-interaction", False, ""
        )
        widgets["disable-custom-skins"] = self._add_switch_row(
            advanced, _("Disable Custom Skins"), "disable-custom-skins", False, ""
        )
        page.add(advanced)

        self._bedrock_only_widgets = [
            widgets["server-name"],
            widgets["max-players"],
            widgets["difficulty"],
            widgets["gamemode"],
            widgets["force-gamemode"],
            world,
            network,
            players,
            advanced,
        ]

    def _is_bedrock_server(self) -> bool:
        return bool(self._server_info and is_bedrock(self._server_info.edition))

    def _apply_edition_layout(self) -> None:

        bedrock = self._is_bedrock_server()
        self._widgets = self._bedrock_widgets if bedrock else self._java_widgets

        for widget in self._java_only_widgets:
            widget.set_visible(not bedrock)
        for widget in self._bedrock_only_widgets:
            widget.set_visible(bedrock)

        # Bedrock has no heap to allocate, so the same number becomes an OS-enforced ceiling.
        if self._ram_row:
            self._ram_row.set_title(_("Memory Limit (MB)") if bedrock else _("Allocated RAM (MB)"))
            self._ram_row.set_subtitle(
                _("Hard ceiling enforced by the system; the server stops if it is exceeded") if bedrock else ""
            )
            self._ram_row.set_tooltip_text(
                _("Bedrock Dedicated Server has no heap setting, so this limit is applied by the operating system.")
                if bedrock
                else _("Megabytes for the Java heap. Range {}–{}.").format(MIN_RAM_MB, MAX_RAM_MB)
            )

    def _on_java_version_changed(self, *_args) -> None:
        if self._suppress_changes or not self._server_manager or not self._server_info:
            return
        idx = self._java_version_row.get_selected()
        java_ver = COMMON_JAVA_VERSIONS[idx] if idx < len(COMMON_JAVA_VERSIONS) else 21
        self._server_manager.set_java_version(self._server_info.id, java_ver)
        self._check_restart_banner()

    def _check_restart_banner(self) -> None:
        if not self._server_manager or not self._server_info:
            return
        process = self._server_manager.get_existing_process(self._server_info.id)
        if process and process.is_running:
            self._banner.set_revealed(True)

    def _on_jvm_args_applied(self, *_args) -> None:
        self._save_jvm_args()

    def _save_jvm_args(self) -> None:
        if self._suppress_changes or not self._server_manager or not self._server_info:
            return
        self._server_manager.set_jvm_args(self._server_info.id, self._jvm_args_row.get_text().strip())
        self._check_restart_banner()

    def _connect_auto_save_signals(self):
        for widget in [*self._java_widgets.values(), *self._bedrock_widgets.values()]:
            if isinstance(widget, Adw.SpinRow):
                widget.connect("notify::value", self._on_widget_changed)
            elif isinstance(widget, Adw.EntryRow):
                widget.connect("changed", self._on_widget_changed)
            elif isinstance(widget, Adw.SwitchRow):
                widget.connect("notify::active", self._on_widget_changed)
            elif isinstance(widget, Adw.ComboRow):
                widget.connect("notify::selected", self._on_widget_changed)

        if self._ram_row:
            self._ram_row.connect("notify::value", self._on_widget_changed)

        if self._autostart_row:
            self._autostart_row.connect("notify::active", self._on_autostart_toggled)

        self._daily_restart_row.connect("notify::active", self._on_schedule_changed)
        self._daily_backup_row.connect("notify::selected", self._on_schedule_changed)
        self._daily_hour.connect("value-changed", self._on_schedule_changed)
        self._daily_minute.connect("value-changed", self._on_schedule_changed)

        if hasattr(self, "_jvm_args_row"):
            self._jvm_args_row.connect("changed", self._on_jvm_args_changed)

    def _on_jvm_args_changed(self, *_args) -> None:
        self._save_jvm_args()

    def _on_autostart_toggled(self, row, _pspec):
        if self._suppress_changes or not self._server_manager or not self._server_info:
            return

        active = row.get_active()
        success, err = self._server_manager.set_server_autostart(self._server_info.id, active)

        if not success:

            self._suppress_changes = True
            row.set_active(not active)
            self._suppress_changes = False

            self._banner.set_title(err)
            self._banner.set_revealed(True)

    @staticmethod
    def _on_time_spin_output(spin):
        spin.set_text(f"{int(spin.get_value()):02d}")
        return True

    def _on_schedule_changed(self, *_args):
        if self._suppress_changes or not self._server_manager or not self._server_info:
            return
        backup = DAILY_BACKUP_KINDS[self._daily_backup_row.get_selected()]
        at = f"{int(self._daily_hour.get_value()):02d}:{int(self._daily_minute.get_value()):02d}"
        ok, err = self._server_manager.set_server_schedule(
            self._server_info.id, self._daily_restart_row.get_active(), backup, at
        )
        if not ok:
            self._show_toast(err)

    def _on_entry_apply(self, row, title):
        self._show_toast(_("Property updated"))

    def _show_toast(self, message: str, timeout: int = 2):
        if not self._app_toast_overlay:
            return
        toast = Adw.Toast(title=message)
        toast.set_timeout(timeout)
        self._app_toast_overlay.add_toast(toast)

    def _add_entry_row(self, group, title, key, default):
        row = Adw.EntryRow(title=title)
        row.set_show_apply_button(True)
        row.set_text(default)
        row._prop_key = key
        row.connect("apply", self._on_entry_apply, title)
        group.add(row)
        return row

    def _add_spin_row(self, group, title, key, min_val, max_val, default):
        adj = Gtk.Adjustment(value=default, lower=min_val, upper=max_val, step_increment=1, page_increment=10)
        row = Adw.SpinRow(title=title, adjustment=adj)
        row._prop_key = key
        row._prop_default = default
        group.add(row)
        return row

    def _add_switch_row(self, group, title, key, default, subtitle=""):
        row = Adw.SwitchRow(title=title)
        if subtitle:
            row.set_subtitle(subtitle)
        row.set_active(default)
        row._prop_key = key
        row._prop_default = default
        group.add(row)
        return row

    def _add_combo_row(self, group, title, key, options, default):
        string_list = Gtk.StringList.new(options)
        row = Adw.ComboRow(title=title, model=string_list)
        row._prop_key = key
        row._options = options

        try:
            idx = options.index(default)
            row.set_selected(idx)
        except ValueError:
            row.set_selected(0)

        group.add(row)
        return row

    def set_config(
        self,
        config: ConfigManager,
        server_manager: ServerManager | None = None,
        server_info: ServerInfo | None = None,
    ):

        self._config = config
        self._server_manager = server_manager
        self._server_info = server_info

        self._apply_edition_layout()

        if self._server_info and hasattr(self, "_version_row"):
            if is_bedrock(self._server_info.edition):
                edition_display = get_edition_display_name(self._server_info.edition)
                version_text = f"{edition_display} · {self._server_info.mc_version or _('Unknown')}"
                # Whether the runtime is actually there is a look at the server's folder,
                # which for one on another computer is a whole connect timeout away when
                # that computer is off. Shown when it is known, not waited for here.
                self._note_missing_bedrock_files(version_text)
            else:
                loader_display = get_loader_display_name(self._server_info.loader_type)
                version_text = f"{loader_display} · {self._server_info.mc_version or _('Unknown')}"
                if self._server_info.loader_version:
                    version_text += f" ({self._server_info.loader_version})"
            self._version_row.set_subtitle(version_text)

        self._populate_server_record()
        if self._shown_config is not config:
            self._set_property_fields_sensitive(False)
        self._load_config_then_populate(config)
        self._populate_java_settings()
        self._refresh_upgrade_button()

    def _refresh_upgrade_button(self):
        if not self._server_manager or not self._server_info or not self._change_version_btn:
            return
        self._change_version_btn.set_sensitive(False)
        self._change_version_btn.set_tooltip_text(_("Checking for newer Minecraft versions..."))
        bedrock = self._is_bedrock_server()
        info = self._server_info

        def showing_same_server() -> bool:
            return self._server_info is info

        def worker():
            # Whether the Bedrock program is even in the folder is a look at that
            # folder, which for a server on another computer is an SFTP call and, on a
            # computer that is switched off, a whole connect timeout. It belongs on this
            # thread beside the version lookup, not in front of it on the main one.
            if bedrock and self._server_manager.bedrock_runtime_missing(info.id):

                def offer_install():
                    if showing_same_server():
                        self._change_version_btn.set_sensitive(True)
                        self._change_version_btn.set_tooltip_text(
                            _("Install the Bedrock server files for this computer")
                        )
                    return False

                GLib.idle_add(offer_install)
                return

            current = info.mc_version
            if bedrock:
                versions = [option.version for option in self._server_manager.bedrock_versions(info)]
            else:
                versions = self._server_manager.download_manager.fetch_game_versions()
            has_upgrade = any(is_version_after(v, current) for v in versions)

            def done():
                if not showing_same_server():
                    return False
                self._change_version_btn.set_sensitive(has_upgrade)
                if has_upgrade:
                    self._change_version_btn.set_tooltip_text(_("Upgrade server version"))
                else:
                    self._change_version_btn.set_tooltip_text(_("No newer Minecraft versions available"))
                return False

            GLib.idle_add(done)

        threading.Thread(target=worker, daemon=True).start()

    def _on_change_version_clicked(self, button):
        if not self._server_manager or not self._server_info:
            self._show_toast(_("Select a server first"), timeout=3)
            return

        dialog = BedrockUpdateDialog if self._is_bedrock_server() else JavaUpdateDialog
        dialog(self._server_manager, self._server_info, self._show_toast, self._on_version_updated).present(
            self.get_root()
        )

    def _on_version_updated(self, info: ServerInfo, version_text: str) -> None:
        if self._server_info is info:
            self._version_row.set_subtitle(version_text)
            self._refresh_upgrade_button()

    def reload_from_disk(self):
        self._load_config_then_populate(self._config)

    def _note_missing_bedrock_files(self, version_text: str) -> None:
        """Say on the version row if the Bedrock program is not in the server's folder."""
        info = self._server_info
        manager = self._server_manager
        if not (info and manager):
            return
        read_then_show(
            info.is_remote,
            lambda: manager.bedrock_runtime_missing(info.id),
            lambda missing: self._version_row.set_subtitle(
                version_text + " · " + _("server files missing") if missing else version_text
            ),
            False,
            still_wanted=lambda: self._server_info is info,
        )

    def _load_config_then_populate(self, config):
        """Read server.properties, then fill the page in with what it said.

        Off the main thread for a server on another computer, and never at the cost of
        the page: a machine that is not answering leaves the fields as they were rather
        than blanking every one of them. Fields that still hold another server's values
        stay locked until this one has answered.
        """
        if not config:
            return
        read_then_show(
            bool(self._server_info and self._server_info.is_remote),
            config.try_load,
            lambda loaded: self._populate() if loaded else None,
            False,
            still_wanted=lambda: self._config is config,
        )

    def _populate_java_settings(self):
        if not self._server_info or self._is_bedrock_server():
            return
        self._suppress_changes = True

        java_ver = self._server_info.java_version
        closest = min(COMMON_JAVA_VERSIONS, key=lambda v: abs(v - java_ver))
        self._java_version_row.set_selected(COMMON_JAVA_VERSIONS.index(closest))
        self._jvm_args_row.set_text(self._server_info.jvm_args)

        self._suppress_changes = False

    def _set_property_fields_sensitive(self, sensitive: bool) -> None:
        for widget in self._widgets.values():
            widget.set_sensitive(sensitive)

    def _populate_server_record(self) -> None:
        """Show what this app keeps about the server itself, which needs no answer from its host."""
        self._suppress_changes = True

        if self._ram_row and self._server_info:
            self._ram_row.set_value(float(self._server_info.ram_mb))
        elif self._ram_row:
            self._ram_row.set_value(float(DEFAULT_RAM_MB))

        if hasattr(self, "_autostart_row") and self._server_info:
            self._autostart_row.set_active(getattr(self._server_info, "autostart", False))

        if self._server_info:
            info = self._server_info
            self._daily_restart_row.set_active(info.daily_restart)
            self._daily_backup_row.set_selected(DAILY_BACKUP_KINDS.index(info.daily_backup))
            hour, minute = info.daily_time.split(":")
            self._daily_hour.set_value(int(hour))
            self._daily_minute.set_value(int(minute))
            self._daily_backup_row.set_sensitive(not info.is_remote)

        self._suppress_changes = False

    def _populate(self):
        if not self._config:
            return

        self._populate_server_record()
        self._suppress_changes = True

        for key, widget in self._widgets.items():
            if isinstance(widget, Adw.EntryRow):
                val = self._config.get(key, "")
                widget.set_text(val)
            elif isinstance(widget, Adw.SpinRow):
                val = self._config.get_int(key, widget._prop_default)
                widget.set_value(val)
            elif isinstance(widget, Adw.SwitchRow):
                val = self._config.get_bool(key, widget._prop_default)
                widget.set_active(val)
            elif isinstance(widget, Adw.ComboRow):
                options = widget._options
                if key == "difficulty" and not self._is_bedrock_server():

                    val = "hardcore" if self._config.get_bool("hardcore", False) else self._config.get("difficulty", "")
                    try:
                        idx = options.index(val)
                        widget.set_selected(idx)
                    except ValueError:
                        widget.set_selected(0)

                else:
                    val = self._config.get(key, "")
                    try:
                        idx = options.index(val)
                        widget.set_selected(idx)
                    except ValueError:
                        widget.set_selected(0)

        self._saved_port = self._config.get_int("server-port", self._default_port())
        self._shown_config = self._config
        self._set_property_fields_sensitive(True)

        self._suppress_changes = False

    def _default_port(self) -> int:
        return default_port_for_edition(self._server_info.edition if self._server_info else None)

    def _warn_on_port_conflict(self) -> None:
        """A port another server holds means only one of the two will ever start."""
        if not self._config or not self._server_manager or not self._server_info:
            return

        port = self._config.get_int("server-port", self._default_port())
        if port == self._saved_port:
            return
        self._saved_port = port

        owner = self._server_manager.find_port_conflict(
            port,
            self._server_info.edition,
            exclude_server_id=self._server_info.id,
            host_id=self._server_info.host_id,
        )
        if owner:
            self._show_toast(_('Port {} is also used by "{}"').format(port, owner), timeout=4)

    def _on_widget_changed(self, *_args):
        if self._suppress_changes:
            return

        if _args and getattr(_args[0], "_prop_key", None) == "online-mode" and not _args[0].get_active():
            self._confirm_disable_online_mode(_args[0])
            return

        self._save_properties()

    def _confirm_disable_online_mode(self, row):
        dialog = Adw.AlertDialog.new(
            _("Disable Online Mode?"),
            _(
                "With online mode disabled, anyone can join your server "
                "without a Minecraft account. This makes your server "
                "vulnerable to unauthorized access.\n\n"
                "Only disable this for LAN parties or testing."
            ),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("disable", _("Disable"))
        dialog.set_response_appearance("disable", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(d, response):
            if response == "disable":
                self._save_properties()
                self._show_toast(_("Online mode disabled"), timeout=3)
            else:
                self._suppress_changes = True
                row.set_active(True)
                self._suppress_changes = False

        dialog.connect("response", on_response)
        dialog.present(self.get_root())

    def _save_properties(self):
        if not self._config:
            return

        properties_shown = self._shown_config is self._config
        if properties_shown:
            self._write_property_fields()
            self._warn_on_port_conflict()

        running = False
        if self._server_manager and self._server_info and self._ram_row:
            ram_mb = int(self._ram_row.get_value())
            if ram_mb != int(self._server_info.ram_mb):
                self._server_manager.update_server_ram(self._server_info.id, ram_mb)

            process = self._server_manager.get_process(self._server_info.id)
            if process:
                if properties_shown:
                    process.set_max_players(self._config.get_int("max-players", 20))
                running = bool(process.is_running)

        if self._server_manager and self._server_info:
            self._server_manager.emit_on_main_thread("server-changed", self._server_info.id)

        self._banner.set_revealed(running)

    def _write_property_fields(self) -> None:
        for key, widget in self._widgets.items():
            if isinstance(widget, Adw.EntryRow):
                self._config.set_value(key, widget.get_text())
            elif isinstance(widget, Adw.SpinRow):
                self._config.set_value(key, int(widget.get_value()))
            elif isinstance(widget, Adw.SwitchRow):
                self._config.set_value(key, widget.get_active())
            elif isinstance(widget, Adw.ComboRow):
                idx = widget.get_selected()
                options = widget._options
                if key == "difficulty" and not self._is_bedrock_server():
                    val = options[idx] if idx < len(options) else options[0]
                    if val == "hardcore":
                        self._config.set_value("difficulty", "hard")
                        self._config.set_value("hardcore", True)
                    else:
                        self._config.set_value("difficulty", val)
                        self._config.set_value("hardcore", False)

                else:
                    val = options[idx] if idx < len(options) else options[0]
                    self._config.set_value(key, val)

        self._config.save()
