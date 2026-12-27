"""The form for adding a host, shared by the Hosts dialog and the create-server wizard.

Both ask for the same six fields and then do the same steps. They add the host, check that it
can run a server, and remove it again if it cannot.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from niksnaks_hosting.shared.remote.hosts_manager import HostsManager

DEFAULT_SSH_PORT = 22


@dataclass
class HostDraft:
    """What the user typed, once it is complete enough to try."""

    name: str
    hostname: str
    port: int
    username: str
    password: str
    key_path: str


@dataclass
class HostForm:
    """The rows of one host form, kept together so callers can read them."""

    box: Gtk.Box
    name: Adw.EntryRow
    hostname: Adw.EntryRow
    port: Adw.EntryRow
    username: Adw.EntryRow
    password: Adw.PasswordEntryRow
    key_path: Adw.EntryRow


def build_host_form(show_name: bool = True) -> HostForm:
    """The address/username/password rows, plus the note about where a password goes."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

    listbox = Gtk.ListBox()
    listbox.add_css_class("boxed-list")
    listbox.set_selection_mode(Gtk.SelectionMode.NONE)

    name_row = Adw.EntryRow(title=_("Name"))
    hostname_row = Adw.EntryRow(title=_("Address"))
    port_row = Adw.EntryRow(title=_("Port"))
    port_row.set_text(str(DEFAULT_SSH_PORT))
    username_row = Adw.EntryRow(title=_("Username"))
    password_row = Adw.PasswordEntryRow(title=_("Password"))
    key_row = Adw.EntryRow(title=_("Private key file (optional)"))

    rows = [name_row] if show_name else []
    rows += [hostname_row, port_row, username_row, password_row, key_row]
    for row in rows:
        listbox.append(row)
    box.append(listbox)

    hint = Gtk.Label(
        label=_(
            "Leave the password empty to use a key or your SSH agent. A password is used "
            "once to set up a key for this app, and is never written to disk."
        )
    )
    hint.add_css_class("caption")
    hint.add_css_class("dim-label")
    hint.set_wrap(True)
    hint.set_xalign(0.0)
    hint.set_margin_top(6)
    box.append(hint)

    return HostForm(
        box=box,
        name=name_row,
        hostname=hostname_row,
        port=port_row,
        username=username_row,
        password=password_row,
        key_path=key_row,
    )


def host_form_rows(form: HostForm) -> list[Gtk.Widget]:
    return [form.name, form.hostname, form.port, form.username, form.password, form.key_path]


def connect_host_form_changed(form: HostForm, callback: Callable[[], None]) -> None:
    """Call *callback* whenever any field changes, so a caller can re-validate."""
    for row in host_form_rows(form):
        row.connect("changed", lambda _row: callback())


def set_host_form_editable(form: HostForm, editable: bool) -> None:
    """Freeze the form while a connection attempt is in flight."""
    for row in host_form_rows(form):
        row.set_sensitive(editable)


def host_draft(form: HostForm) -> HostDraft | None:
    """What was typed, or None when it is not enough to try connecting."""
    hostname = form.hostname.get_text().strip()
    username = form.username.get_text().strip()
    if not hostname or not username:
        return None

    try:
        port = int(form.port.get_text().strip() or str(DEFAULT_SSH_PORT))
    except ValueError:
        port = DEFAULT_SSH_PORT
    if not 1 <= port <= 65535:
        port = DEFAULT_SSH_PORT

    return HostDraft(
        name=form.name.get_text().strip(),
        hostname=hostname,
        port=port,
        username=username,
        password=form.password.get_text(),
        key_path=form.key_path.get_text().strip(),
    )


def host_form_error(form: HostForm) -> str:
    """Why host_draft() returned None, as a message for the user."""
    if not form.hostname.get_text().strip():
        return _("Enter the address of the computer to connect to.")
    if not form.username.get_text().strip():
        return _("Enter the username to log in as.")
    return ""


def add_host_and_verify(
    hosts: HostsManager,
    draft: HostDraft,
    on_step: Callable[[str], None],
    on_done: Callable[[object, str], None],
    still_wanted: Callable[[], bool] | None = None,
) -> None:
    """Add the host, check that it can run a server, and set up key login.

    Returns at once. The work runs on a daemon thread and both callbacks run on the main loop.
    *still_wanted* lets a caller drop a late answer, such as a wizard where the user pressed
    Back. A host that failed is removed even then, or it would stay in hosts.json with no
    password and no way to log in.

    on_done receives (host, detail). When host is None the host cannot be used, and detail
    says why. When host is set and detail is not empty, the host works but key login could not
    be set up.
    """

    def wanted() -> bool:
        return still_wanted() if still_wanted else True

    def to_main(fn: Callable[[], None]) -> None:
        def once() -> bool:
            if wanted():
                fn()
            return False

        GLib.idle_add(once)

    def report(text: str) -> None:
        to_main(lambda: on_step(text))

    def worker() -> None:
        report(_("Connecting to {}…").format(draft.hostname))

        host = hosts.add(
            name=draft.name,
            hostname=draft.hostname,
            username=draft.username,
            port=draft.port,
            password=draft.password,
            key_path=draft.key_path,
        )

        try:
            ok, detail = host.check_ready()
        except Exception as e:  # a broken key file or a bad address lands here
            ok, detail = False, str(e)

        if not ok:
            hosts.remove(host.id)
            to_main(lambda: on_done(None, detail))
            return

        # From here on this host must answer with the same key.
        hosts.trust_current_key(host.id)
        warning = _install_key(hosts, host, draft, report)
        to_main(lambda: on_done(host, warning))

    threading.Thread(target=worker, daemon=True).start()


def _install_key(hosts: HostsManager, host, draft: HostDraft, report: Callable[[str], None]) -> str:
    """Use the typed password to install a key, so no later launch has to ask for it.

    Returns "" when that worked, or a sentence that says why this host only works until the
    app closes.
    """
    from niksnaks_hosting.shared.remote.key_auth import ensure_key_auth

    # There is no password to replace. A host with a key file reconnects by itself, and one
    # with neither uses an SSH agent that will be there next time too.
    if draft.key_path or not draft.password:
        return ""

    try:
        result = ensure_key_auth(host, draft.password, progress=report)
    except Exception as e:
        installed, reason = False, str(e)
    else:
        installed, reason = result.installed, result.detail

    if installed:
        hosts.set_key_path(host.id, host.credentials.key_path)
        return ""

    # The host works now but cannot reconnect after a restart, so keep the password for this
    # session.
    hosts.set_password(host.id, draft.password)
    return _(
        "Servers on {} will work until you close the app. It could not be set up to "
        "reconnect on its own: {}"
    ).format(host.name, reason)
