import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from niksnaks_hosting.shared.utils.constants import APP_ID, APP_NAME, APP_VERSION, APP_WEBSITE


def show_about_dialog(parent):
    about = Adw.AboutDialog()
    about.set_application_name(APP_NAME)
    about.set_application_icon(APP_ID)
    about.set_version(APP_VERSION)
    about.set_developer_name("niksnaks3")
    about.set_license_type(Gtk.License.GPL_3_0)
    about.set_comments(
        _("Create, run and manage Minecraft servers.")
        + "\n\n"
        + _("A modified version of Hosty by Sugarycandybar, changed since August 2026.")
    )
    if APP_WEBSITE:
        about.set_website(APP_WEBSITE)
        about.set_issue_url(APP_WEBSITE + "/issues")
    about.add_acknowledgement_section(
        _("Acknowledgements"),
        [
            "Hosty https://github.com/sugarycandybar/Hosty",
            "Fabric https://fabricmc.net",
            "Modrinth https://modrinth.com",
            "Playit https://playit.gg",
        ],
    )
    about.present(parent)
