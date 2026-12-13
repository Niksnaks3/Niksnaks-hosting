from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gtk

from niksnaks_hosting.gtk_ui.background import read_then_show
from niksnaks_hosting.shared.backend.server_manager import ServerInfo, ServerManager
from niksnaks_hosting.shared.utils.constants import is_bedrock

PLAYIT_DASHBOARD_URL = "https://playit.gg/account/tunnels"

from .mixins import LocalIpMixin, PlayersMixin, PlayitMixin
from .utils import *

class ConnectView(Gtk.Box, LocalIpMixin, PlayersMixin, PlayitMixin):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._server_info: ServerInfo | None = None
        self._server_manager: ServerManager | None = None
        self._status_handler_id: int | None = None
        self._endpoint_handler_id: int | None = None
        self._manager_changed_id: int | None = None
        self._cfg = {}
        self._suppress_config_updates = False
        self._start_in_progress = False
        self._java_tunnel_in_progress = False
        self._bedrock_in_progress = False
        self._voicechat_in_progress = False
        self._local_ip_rows: list[Adw.ActionRow] = []
        self._local_ip_value = _("Not available")
        self._whitelist_status_rows: list[Adw.ActionRow] = []
        self._whitelist_toggle_rows: list[Adw.SwitchRow] = []
        self._suppress_whitelist_toggle = False
        self._whitelist_groups: list[Adw.PreferencesGroup] = []
        self._banned_groups: list[Adw.PreferencesGroup] = []
        self._player_rows_by_group: dict[Gtk.Widget, list[Gtk.Widget]] = {}
        self._whitelist_list_rows: list[Adw.ExpanderRow] = []
        self._banned_list_rows: list[Adw.ExpanderRow] = []
        # Bumped whenever a different server is shown, so an answer that arrives from a
        # slow machine after the user has moved on is dropped instead of drawn.
        self._server_files_generation = 0

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._mode_stack = Gtk.Stack()
        self._mode_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._mode_stack.set_transition_duration(180)

        self._mode_stack.add_named(self._build_setup_required_page(), "setup")
        self._mode_stack.add_named(self._build_ready_page(), "ready")

        scrolled.set_child(self._mode_stack)
        self.append(scrolled)

        self._refresh_local_ip_row()

    def _build_setup_required_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        page.add(self._make_local_network_group())

        setup_group = Adw.PreferencesGroup(
            title=_("Playit.gg"),
            description=_("Set up Playit to expose your server publicly"),
        )
        setup_row = Adw.ActionRow(
            title=_("Playit setup required"),
            subtitle=_("Install and claim Playit for this server"),
        )

        self._setup_btn = Gtk.Button(label=_("Set Up Playit"), valign=Gtk.Align.CENTER)
        self._setup_btn.add_css_class("suggested-action")
        self._setup_btn.set_valign(Gtk.Align.CENTER)
        self._setup_btn.connect("clicked", self._on_open_setup_dialog)
        setup_row.add_suffix(self._setup_btn)
        setup_group.add(setup_row)

        page.add(setup_group)
        self._append_players_groups(page)

        return page

    def _build_ready_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        page.add(self._make_local_network_group())

        group = Adw.PreferencesGroup(
            title=_("Playit.gg"),
            description=_("Share with friends"),
        )

        self._tunnel_row = Adw.ActionRow(title=_("Agent"), subtitle=_("Stopped"))
        self._tunnel_row.set_activatable(False)
        self._tunnel_btn = Gtk.Button(label=_("Start Agent"), valign=Gtk.Align.CENTER)
        self._tunnel_btn.add_css_class("suggested-action")
        self._tunnel_btn.add_css_class("playit-compact-button")
        self._tunnel_btn.connect("clicked", self._on_tunnel_toggle)
        self._tunnel_row.add_suffix(self._tunnel_btn)
        group.add(self._tunnel_row)

        self._tunnel_domain_row = Adw.ActionRow(title=_("Java tunnel domain"), subtitle=_("Not available"))
        self._tunnel_domain_row.set_activatable(False)
        self._tunnel_domain_row.connect("activated", self._on_java_domain_row_activated)
        self._copy_tunnel_domain_btn = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER)
        self._copy_tunnel_domain_btn.add_css_class("flat")
        self._copy_tunnel_domain_btn.set_tooltip_text(_("Copy Java tunnel domain"))
        self._copy_tunnel_domain_btn.set_sensitive(False)
        self._copy_tunnel_domain_btn.set_visible(False)
        self._copy_tunnel_domain_btn.connect("clicked", self._on_copy_tunnel_domain)
        self._tunnel_domain_row.add_suffix(self._copy_tunnel_domain_btn)
        self._java_tunnel_action_btn = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER)
        self._java_tunnel_action_btn.add_css_class("flat")
        self._java_tunnel_action_btn.set_tooltip_text(_("Add Java tunnel"))
        self._java_tunnel_action_btn.connect("clicked", self._on_manage_java_tunnel)
        self._java_tunnel_spinner = Gtk.Spinner(valign=Gtk.Align.CENTER)
        self._java_tunnel_spinner.set_visible(False)
        self._java_tunnel_spinner.set_spinning(False)
        self._java_tunnel_spinner.set_size_request(24, 24)
        self._tunnel_domain_row.add_suffix(self._java_tunnel_spinner)
        self._tunnel_domain_row.add_suffix(self._java_tunnel_action_btn)
        group.add(self._tunnel_domain_row)

        self._bedrock_domain_row = Adw.ActionRow(title=_("Bedrock tunnel domain"), subtitle=_("Not available"))
        self._bedrock_domain_row.set_activatable(False)
        self._bedrock_domain_row.connect("activated", self._on_bedrock_domain_row_activated)
        self._copy_bedrock_domain_btn = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER)
        self._copy_bedrock_domain_btn.add_css_class("flat")
        self._copy_bedrock_domain_btn.set_tooltip_text(_("Copy bedrock tunnel domain"))
        self._copy_bedrock_domain_btn.set_sensitive(False)
        self._copy_bedrock_domain_btn.set_visible(False)
        self._copy_bedrock_domain_btn.connect("clicked", self._on_copy_bedrock_domain)
        self._bedrock_domain_row.add_suffix(self._copy_bedrock_domain_btn)
        self._bedrock_tunnel_action_btn = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER)
        self._bedrock_tunnel_action_btn.add_css_class("flat")
        self._bedrock_tunnel_action_btn.set_tooltip_text(_("Add Bedrock tunnel"))
        self._bedrock_tunnel_action_btn.connect("clicked", self._on_manage_bedrock_tunnel)
        self._bedrock_tunnel_spinner = Gtk.Spinner(valign=Gtk.Align.CENTER)
        self._bedrock_tunnel_spinner.set_visible(False)
        self._bedrock_tunnel_spinner.set_spinning(False)
        self._bedrock_tunnel_spinner.set_size_request(24, 24)
        self._bedrock_domain_row.add_suffix(self._bedrock_tunnel_spinner)
        self._bedrock_domain_row.add_suffix(self._bedrock_tunnel_action_btn)
        group.add(self._bedrock_domain_row)

        self._voicechat_domain_row = Adw.ActionRow(title=_("Voice Chat tunnel domain"), subtitle=_("Not available"))
        self._voicechat_domain_row.set_activatable(False)
        self._voicechat_domain_row.connect("activated", self._on_voicechat_domain_row_activated)
        self._copy_voicechat_domain_btn = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER)
        self._copy_voicechat_domain_btn.add_css_class("flat")
        self._copy_voicechat_domain_btn.set_tooltip_text(_("Copy voice chat tunnel domain"))
        self._copy_voicechat_domain_btn.set_sensitive(False)
        self._copy_voicechat_domain_btn.set_visible(False)
        self._copy_voicechat_domain_btn.connect("clicked", self._on_copy_voicechat_domain)
        self._voicechat_domain_row.add_suffix(self._copy_voicechat_domain_btn)
        self._voicechat_tunnel_action_btn = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER)
        self._voicechat_tunnel_action_btn.add_css_class("flat")
        self._voicechat_tunnel_action_btn.set_tooltip_text(_("Add Voice Chat tunnel"))
        self._voicechat_tunnel_action_btn.connect("clicked", self._on_manage_voicechat_tunnel)
        self._voicechat_tunnel_spinner = Gtk.Spinner(valign=Gtk.Align.CENTER)
        self._voicechat_tunnel_spinner.set_visible(False)
        self._voicechat_tunnel_spinner.set_spinning(False)
        self._voicechat_tunnel_spinner.set_size_request(24, 24)
        self._voicechat_domain_row.add_suffix(self._voicechat_tunnel_spinner)
        self._voicechat_domain_row.add_suffix(self._voicechat_tunnel_action_btn)
        group.add(self._voicechat_domain_row)

        settings_row = Adw.ExpanderRow(
            title=_("Playit settings"),
        )

        self._auto_start_row = Adw.SwitchRow(
            title=_("Start with server"),
            subtitle=_("Automatically start and stop with this server"),
        )
        self._auto_start_row.connect("notify::active", self._on_auto_start_toggled)
        settings_row.add_row(self._auto_start_row)

        dashboard_row = Adw.ActionRow(title=_("Open playit dashboard"))
        dashboard_row.add_prefix(Gtk.Image.new_from_icon_name("video-display-symbolic"))
        dashboard_row.set_activatable(True)
        dashboard_row.connect("activated", self._on_open_dashboard)
        settings_row.add_row(dashboard_row)

        reset_row = Adw.ActionRow(title=_("Set Up Playit Again"))
        reset_row.add_prefix(Gtk.Image.new_from_icon_name("view-refresh-symbolic"))
        reset_row.set_activatable(True)
        reset_row.connect("activated", self._on_open_setup_dialog)
        settings_row.add_row(reset_row)

        group.add(settings_row)

        page.add(group)
        self._append_players_groups(page)
        return page

    def set_server(self, server_info: ServerInfo, server_manager: ServerManager):
        if self._server_manager and self._manager_changed_id is not None:
            try:
                self._server_manager.disconnect(self._manager_changed_id)
            except Exception:
                pass
            self._manager_changed_id = None

        self._server_info = server_info
        self._server_manager = server_manager
        self._server_files_generation += 1

        playit = self._server_manager.playit_manager
        if self._status_handler_id is not None:
            try:
                playit.disconnect(self._status_handler_id)
            except Exception:
                pass
            self._status_handler_id = None
        if self._endpoint_handler_id is not None:
            try:
                playit.disconnect(self._endpoint_handler_id)
            except Exception:
                pass
            self._endpoint_handler_id = None

        self._status_handler_id = playit.connect("status-changed", self._on_playit_status_changed)
        self._endpoint_handler_id = playit.connect("endpoint-changed", self._on_playit_endpoint_changed)
        self._manager_changed_id = self._server_manager.connect("server-changed", self._on_server_changed)
        self._apply_edition_layout()
        self._refresh_local_ip_row()
        self._load_server_config()
        self._refresh_whitelist_status()
        self._refresh_player_lists()
        self._refresh_mode()
        self._refresh_status_row()

    def _apply_edition_layout(self) -> None:
        bedrock = self._is_bedrock_server()

        # A Bedrock Edition server has no Java port to tunnel, and Simple Voice Chat is a
        # Java mod; only the Bedrock (UDP) tunnel applies.
        self._tunnel_domain_row.set_visible(not bedrock)
        self._voicechat_domain_row.set_visible(not bedrock)

        # Bedrock names it the allow list, and ships no ban list at all.
        for group in self._whitelist_groups:
            group.set_title(_("Allow List") if bedrock else _("Whitelist"))
        for row in self._whitelist_toggle_rows:
            row.set_title(_("Allow list enabled") if bedrock else _("Whitelist enabled"))
            row.set_subtitle(
                _("Only players in the allow list can join") if bedrock else _("Only whitelisted players can join")
            )
        for group in self._banned_groups:
            group.set_visible(not bedrock)

    def _on_server_changed(self, _manager, server_id):
        if not self._server_info or server_id != self._server_info.id:
            return
        self._refresh_whitelist_status()
        self._refresh_player_lists()

    def _server_dir(self):
        """The server's folder, on whichever machine that happens to be.

        Handed back as ServerInfo built it. Rebuilding it as a Path pointed this view at
        a folder of the same name on this computer, which for a server on another one is
        not there -- and raised before the tab had finished loading, so selecting a
        remote server left the whole detail view half-built.
        """
        if not self._server_info:
            return None
        return self._server_info.server_dir

    def _is_bedrock_server(self) -> bool:
        return bool(self._server_info and is_bedrock(self._server_info.edition))

    def _read_whitelist_enabled(self) -> bool:
        if not (self._server_manager and self._server_info):
            return False
        cfg = self._server_manager.get_config(self._server_info.id)
        if not cfg:
            return False
        cfg.load()
        return cfg.get_bool(self._whitelist_property(), False)

    def _refresh_whitelist_status(self):
        """Show whether the whitelist is on, reading it off whichever machine it is on.

        For a server on another computer that is a file over SFTP, which on a machine
        that is asleep answers with a connect timeout -- so the reading is done on a
        thread and only the switch is set back here.
        """
        self._read_server_files(self._read_whitelist_enabled, self._apply_whitelist_status, False)

    def _apply_whitelist_status(self, enabled: bool):
        self._suppress_whitelist_toggle = True
        for row in self._whitelist_toggle_rows:
            row.set_active(bool(enabled))
        self._suppress_whitelist_toggle = False

    def _read_server_files(self, read, show, fallback):
        """Read one thing out of the server's folder and show it when it arrives."""
        info = self._server_info
        generation = self._server_files_generation
        read_then_show(
            bool(info and info.is_remote),
            read,
            show,
            fallback,
            still_wanted=lambda: generation == self._server_files_generation,
        )

    def _on_whitelist_toggled(self, row, _pspec):
        if self._suppress_whitelist_toggle:
            return
        if not self._server_manager or not self._server_info:
            return

        enabled = row.get_active()
        cfg = self._server_manager.get_config(self._server_info.id)
        try:
            cfg.load()
            cfg.set_value(self._whitelist_property(), enabled)
            cfg.save()
        except Exception:
            # Nothing was written -- a server on a computer that is switched off ends up
            # here -- so the switch goes back to what the file still says.
            self._apply_whitelist_status(not enabled)
            self._toast(_("Could not save"))
            return

        # A running server reads the file only when it starts, so it is told as well:
        # the switch takes effect now instead of at the next restart.
        process = self._server_manager.get_process(self._server_info.id)
        if process and process.is_running:
            process.send_command(self._whitelist_switch_command(enabled))

        self._server_manager.emit_on_main_thread("server-changed", self._server_info.id)

    def _server_running(self) -> bool:
        if not self._server_manager or not self._server_info:
            return False
        process = self._server_manager.get_process(self._server_info.id)
        return bool(process and process.is_running)

    def _alert(self, title: str, body: str):
        d = Adw.AlertDialog()
        d.set_heading(title)
        d.set_body(body)
        d.add_response("ok", _("OK"))
        import re

        urls = re.findall(r"https?://[^\s]+", body)
        if urls:
            url = urls[0]
            label = Gtk.Label(
                label=f'<a href="{url}">Upgrade your account</a>',
                use_markup=True,
                halign=Gtk.Align.CENTER,
                margin_top=8,
            )
            label.connect("activate-link", lambda _l, uri: Gtk.show_uri(self.get_root(), uri, Gdk.CURRENT_TIME) or True)
            d.set_extra_child(label)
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
