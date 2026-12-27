<div align="center">

<img src="packaging/linux/io.github.niksnaks3.Niksnaks-hosting.svg" width="120" alt="Niksnaks-Hosting icon" />

# Niksnaks-Hosting

### Host your own Minecraft server. No command line required.

A desktop app that creates and runs Minecraft servers. It supports Java and Bedrock, on this
computer or on another one. Friends can control the servers you share through a web panel.

[![License](https://img.shields.io/badge/license-GPL--3.0--or--later-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-1.7.1-brightgreen.svg)](https://github.com/Niksnaks3/Niksnaks-hosting/releases)
[![Platform](https://img.shields.io/badge/platform-Linux%20%7C%20Windows-lightgrey.svg)](#installation)
[![Python](https://img.shields.io/badge/python-3.13%2B-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![GTK4](https://img.shields.io/badge/GTK-4%20%2F%20libadwaita-4A86CF.svg?logo=gnome&logoColor=white)](https://gtk.org/)
[![Built with Claude Code](https://img.shields.io/badge/built%20with-Claude%20Code-D97757.svg)](#development)

</div>

---

## What it does

Running a Minecraft server by hand means finding the right server `.jar`, installing a
matching Java, editing config files and remembering which port you used. Niksnaks-Hosting
does that for you in a GNOME-style window.

For a running server it has a live console, mod browsers, a properties editor, backups,
performance graphs and Playit tunnels. People you share a server with can use the web panel
in their browser.

## Screenshots

<div align="center">

| Console & logs | Install mods | Server properties |
| :---: | :---: | :---: |
| <img src="packaging/linux/screenshots/console.png" width="260" alt="Server console and logs" /> | <img src="packaging/linux/screenshots/mods.png" width="260" alt="Install and manage mods" /> | <img src="packaging/linux/screenshots/properties.png" width="260" alt="Edit server properties" /> |

| Performance | Backups | Connect |
| :---: | :---: | :---: |
| <img src="packaging/linux/screenshots/performance.png" width="260" alt="Monitor server performance" /> | <img src="packaging/linux/screenshots/backups.png" width="260" alt="Create and restore backups" /> | <img src="packaging/linux/screenshots/connect.png" width="260" alt="Share your server" /> |

</div>

## Features

### Creating a server

- **One-click setup.** The app downloads the server files and a matching Java runtime.
- **Java or Bedrock.** Bedrock uses Mojang's Bedrock Dedicated Server. It has the same
  console, backups, allow list and properties editor, with Bedrock's own settings.
- **Any version and loader.** Pick a Minecraft version, then a **Fabric**, **Forge** or
  **NeoForge** build published for it. The recommended build is selected for you.
- **Separate ports.** The app suggests the next free port for each server and warns when two
  servers use the same one.
- **Performance mods.** One switch installs them when you create the server.
- **Start from a backup.** Build a new server from a full backup. You can also use this to
  copy a server.
- **Another machine.** Run the server on another computer over SSH. See
  [Servers on other machines](#servers-on-other-machines).

### Mods, modpacks and worlds

- **Modrinth browser.** Search, filter and install mods, modpacks and datapacks. The app also
  installs the dependencies they need.
- **CurseForge modpacks.** Install Fabric, Forge and NeoForge packs with one click. The app
  uses the author's server pack when there is one. If a pack needs another loader, the app
  asks before it switches the server.
- **Updates.** Check every installed mod, modpack and datapack for newer builds and install
  them together.
- **Worlds.** Import existing worlds, browse world files and read the seed.
- **Mod setup.** The app configures Geyser, Floodgate and Simple Voice Chat when you install
  them.
- **Progress.** Long installs and restores show a progress bar with the current file.

### Running and sharing

- **Live console** with command input.
- **Performance.** CPU, memory, TPS and uptime.
- **Properties editor.** Edit `server.properties` as a form. Comments and unknown keys stay
  in the file.
- **Players.** Manage the whitelist and ban list, or the allow list on Bedrock.
- **Backups.** Back up the world or the whole server, and restore either one. The app can
  delete backups older than 30 days.
- **Daily restart and backup.** In Properties, under Daily Schedule, set a time for each
  server with a daily restart and a world or full backup. This runs while the app is open.
- **Playit.gg tunnels.** Share the server without changing your router.
- **Web panel.** Control servers from a browser. See [Web panel](#web-panel).
- **Java per server.** Pick a Java version and set JVM arguments.
- **Server icons** and **keyboard shortcuts**. The app has a dialog that lists the shortcuts.
- **Translations.** English and Polish so far. More are welcome.

### Quitting, resetting and data

- **Safe quit.** Closing the app stops every server on *this* computer and waits for each
  world to be saved. If auto backup is on, it then backs up the worlds. Servers on other
  machines keep running.
- **Reset.** In Preferences, under Reset, you can return the app to a new install. This
  deletes every local server with its world, mods and backups, and also the settings, Java
  runtimes and cache. Servers on SSH hosts are not deleted. The app only stops tracking them
  and removes its login key from each host it can reach.
- **Data folder.** Everything the app stores is in one folder. On Linux that is
  `~/.local/share/niksnaks-hosting`, or inside `~/.var/app/` for the Flatpak. On Windows it is
  `%LOCALAPPDATA%\Niksnaks-Hosting`.

## Installation

### Windows

Download `Niksnaks-Hosting-<version>-Setup.exe` from the
[Releases page](https://github.com/Niksnaks3/Niksnaks-hosting/releases) and run it.
From then on the app checks for new versions itself and offers to install them.

<details>
<summary>Building the Windows installer yourself</summary>

Windows builds use **PyInstaller** and **Inno Setup 6**. GTK4, libadwaita and PyGObject must
come from the same Python environment. Only the **MSYS2 UCRT64** shell is supported.

```bash
./packaging/windows/build.sh    # installer lands in dist/
```

</details>

### Linux: Flatpak (recommended)

Download `Niksnaks-Hosting-<version>.flatpak` from the
[Releases page](https://github.com/Niksnaks3/Niksnaks-hosting/releases) and install it:

```bash
flatpak install --user Niksnaks-Hosting-*.flatpak
```

It updates like any other Flatpak, through `flatpak update`, GNOME Software or the **Update**
button in the app. A copy from a bundle made before updates were added cannot update itself.
Install the new bundle once with `--reinstall`.

To build a bundle yourself:

```bash
./packaging/flatpak/build.sh
flatpak install --user dist/Niksnaks-Hosting-*.flatpak
```

`build.sh` pulls in the GNOME runtime and the Python modules and produces a bundle in
`dist/`. While developing, `./packaging/flatpak/dev-update.sh` rebuilds the installed
Flatpak in place.

#### Moving from the old app ID

Up to version 1.7.1 the Flatpak was called `com.niksnakshosting.NiksnaksHosting`. Now it is
`io.github.niksnaks3.Niksnaks-hosting`. Run this once to switch, and your servers and settings
move along:

```bash
flatpak update
```

Do this **before** you install the new version in another way, such as from a bundle or a
store. Those install it as a separate app, which cannot see your old servers. To move them by
hand, quit both apps, make sure the new one has not been opened yet, and run:

```bash
cd ~/.var/app
mv -nT com.niksnakshosting.NiksnaksHosting io.github.niksnaks3.Niksnaks-hosting &&
  ln -sT io.github.niksnaks3.Niksnaks-hosting com.niksnakshosting.NiksnaksHosting
```

The link keeps the old location working for other computers that control these servers over
SSH.

<details>
<summary>Linux: build from source with Meson</summary>

```bash
meson setup build
ninja -C build
meson install -C build      # installs to the configured prefix
```

This installs the `niksnaks-hosting` command, the desktop entry, icons, metainfo and the
compiled translations.

</details>

### Run from source

```bash
pip install requests psutil pillow tomlkit paramiko
python niksnaks_hosting.py
```

| | |
| --- | --- |
| **Python** | 3.13 or newer |
| **UI toolkit** | GTK 4, libadwaita, PyGObject |
| **Python packages** | `requests`, `psutil`, `Pillow`, `tomlkit`, `paramiko` |
| **Java** | downloaded and managed by the app, per server |

> [!NOTE]
> On Windows, use the Python from the MSYS2 UCRT64 environment, which has GTK4, libadwaita and
> PyGObject. The installed app has its own GTK runtime.

## Getting started

1. Open **Niksnaks-Hosting** and click **Create Server**.
2. Choose **Java** or **Bedrock**, then a Minecraft version and loader.
3. Accept the port the app suggests, or pick your own.
4. Press **Create**. The app downloads everything and tells you when the server is ready.

You can then install mods, edit properties, use the console and make backups. The **Connect**
view shows the address to give to friends, and can set up a Playit tunnel.

> [!TIP]
> **Bedrock is not Java.** Bedrock servers run Mojang's native Bedrock Dedicated Server. They
> have no loader, no heap size and no Modrinth mods, so the app hides those options. Bedrock
> players connect over **UDP** on the server's port, 19132 by default. IPv6 uses the next port
> up. The **Connect** view shows the exact address.

## Servers on other machines

You can add a Windows or Linux computer over SSH from the create-server wizard. You enter its
password once. The app then installs its own key and does not ask again.

- The app installs Java and the loader on the host and runs the server there. It uses a
  systemd user service on Linux and a Scheduled Task on Windows. The console is shown in the
  app. Closing the app does not stop a server on another machine.
- If Niksnaks-Hosting is already installed on that machine, the app offers to **adopt** the
  servers it manages.
- A server you create from here is also added to the server list of the app on the host. When
  you rename it, change its icon or delete it, the other app follows, and the other way round.
- Both apps can control a server, whichever one started it. The console is in the server's
  folder, so both can read the log, send commands and stop the server.
- Removing a host removes its servers from the local list and does not change the servers on
  that machine. **Clear all hosts** does this for every host. Both also remove the login key
  where the machine can be reached.

## Web panel

Open the main menu (☰), choose **Web panel…** and turn on **Host the web panel**. The app
listens on the port you choose, 8080 by default. It shows the address for other machines on
your network, with a copy button. In the same dialog you add a login for each person and tick
the servers they may control. An **Administrator** sees all of them.

The layout follows [Crafty Controller](https://gitlab.com/crafty-controller/crafty-4), in the
app's own colours:

- **Dashboard.** The host's CPU and memory, the number of servers and players online, and a
  table of all servers. Each row has start, stop and restart buttons, CPU and memory bars,
  players, port, version and status.
- **Server page.** A card with details such as status, uptime, TPS, version, port and memory
  limit, and four tabs:
  - **Terminal.** The live console with coloured log levels and a command box. The up and
    down keys go through earlier commands.
  - **Metrics.** Current figures, and graphs of the last two minutes for CPU, memory, TPS and
    players.
  - **Mods.** The installed mods, and Modrinth search filtered to the server's Minecraft
    version and loader. Removing a mod also removes dependencies that nothing else needs.
  - **Settings.** The server's picture and its message of the day. Administrators can also
    change the memory, make a world or full backup, set the daily schedule and update the
    server. An update makes a full backup, reinstalls the server and moves mods that do not
    fit aside, as the updater in the app does.

Some servers have fewer options:

- **Bedrock.** There is no Mods tab. The message of the day is the server name. The updater
  installs Mojang's newer build and keeps worlds, server.properties and the allow list.
- **Java on another machine.** You can change the picture and the message of the day, but not
  the version, because the install would run on the wrong computer.
- **Bedrock on another machine.** You can update it, because the host downloads its own
  build. No backup is made first.
- **Any server on another machine.** CPU, memory and uptime are not available.

Starting a server from the panel does the same checks as the Start button in the app. The page
follows the browser's light or dark setting and works on phones. After an update of the app, an
open page reloads the next time it contacts the app.

The panel runs inside the app. It keeps running when the window is closed to the background,
and stops when you quit.

> [!IMPORTANT]
> The panel uses plain HTTP and is meant for your own network. Before you open it to the
> internet, put a reverse proxy with HTTPS in front, such as Caddy or nginx, and forward only
> that. Anyone with access to a server can run any console command on it, so only give logins
> to people you trust. Logins are stored hashed in `web_users.json` in the data folder.
> Windows may ask to allow the app through the firewall the first time it starts.

## Development

**Ruff** (line length 120, `py313`) checks the code. The tests of `gtk_ui/` need a display and are
skipped without one:

```bash
ruff check .
python -m unittest
```

GitHub Actions runs both on every pull request ([`checks.yml`](.github/workflows/checks.yml)).

See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow before opening a patch.

### Releasing

Pushing a tag builds both versions on GitHub Actions
([`release.yml`](.github/workflows/release.yml)), publishes the GitHub Release with the
Windows installer and the Flatpak bundle, and updates the Flatpak repo on GitHub Pages
that installed copies update from.

The download page in [`website/`](website) is on the same Pages site, at
<https://niksnaks3.github.io/Niksnaks-hosting/>. It reads the latest release from GitHub, so
a new version needs no change there. Changes to the page go live through
[`website.yml`](.github/workflows/website.yml), which leaves the Flatpak repo in `repo/` alone.

1. Raise the version in all four places:
   - `__version__` in `niksnaks_hosting/version.py` (the builds and the tag check read it)
   - `version` in `pyproject.toml`
   - the version badge at the top of this README
   - a new `<release>` entry at the top of `<releases>` in
     `packaging/linux/io.github.niksnaks3.Niksnaks-hosting.metainfo.xml`
     (GNOME Software shows the newest entry as the update's version)
2. Commit, then tag and push:

   ```bash
   git tag Release-1.7.1 && git push origin Release-1.7.1
   ```

One-time setup:

- **GitHub Pages.** After the first release has run, go to *Settings*, then *Pages*, and
  publish from the `gh-pages` branch, folder `/ (root)`.
  Never delete that branch. GitHub then turns Pages off, and installed Flatpaks can no
  longer update. The release build stops when the repo does not come online.
- **Signing (required).** Create a GPG key without a passphrase and save its private
  key as the repository secret `FLATPAK_GPG_PRIVATE_KEY`. The release build stops
  without it, because the app's Update button only installs signed Flatpak updates:

  ```bash
  gpg --batch --passphrase '' --quick-gen-key "Niksnaks-Hosting Flatpak" ed25519 sign never
  gpg --armor --export-secret-keys "Niksnaks-Hosting Flatpak"
  ```

  Copies installed from an unsigned bundle have to install a signed one once by hand.

### Project layout

```
niksnaks_hosting.py        # Entry point; sets up the GTK environment for frozen builds
niksnaks_hosting/
├── factory.py             # App factory
├── i18n.py                # gettext setup and language switching
├── version.py             # Single source of the version number
├── gtk_ui/                # GTK4/libadwaita UI
│   ├── dialogs/           # create server, preferences, hosts, web panel, progress, …
│   └── views/             # console, performance, properties, files, connect, sidebar
├── web/                   # Browser control panel: stdlib HTTP server, auth, SSE,
│   └── static/            # and the single-page app it serves (vanilla HTML/CSS/JS)
└── shared/
    ├── backend/           # server_manager, server_process, backups, world_files,
    │                      # component_updates, stats, mod_installer,
    │                      # java_manager, modrinth_client, curseforge_client,
    │                      # download_manager, playit_manager, bedrock_manager, …
    ├── remote/            # SSH hosts: key auth, Windows/Linux ops, adoption
    └── core/              # event bus
tests/                     # unittest suite
po/                        # Translations (.pot, .po, LINGUAS, POTFILES)
packaging/                 # Flatpak, Linux desktop files, Windows installer
meson.build                # Build definition
```

### Built with the help of Claude Code

Parts of this project were developed with [**Claude Code**](https://claude.com/claude-code),
Anthropic's coding tool. It was used to write features and to find slow code. Every change was
reviewed and tested before it was merged.

## Translations

Strings are marked with `_("...")` and go through Python's standard `gettext`. To add or
update a language, generate the `.pot`, create or update a `.po`, add the locale to
`po/LINGUAS` and submit it. The steps are in [CONTRIBUTING.md](CONTRIBUTING.md).

## Contributing

Bug reports, translations and patches are all welcome. Please read
[CONTRIBUTING.md](CONTRIBUTING.md) first.

## License

Free software under **GPL-3.0-or-later**. See [LICENSE](LICENSE).

## Acknowledgements

Developed by **[niksnaks3](https://github.com/Niksnaks3)**.

Niksnaks-Hosting is a modified version of [**Hosty**](https://github.com/sugarycandybar/Hosty)
by [Sugarycandybar](https://github.com/sugarycandybar), and has been changed since August 2026.
Hosty is free software under GPL-3.0-or-later too.

Thanks to [Modrinth](https://modrinth.com), [CurseForge](https://www.curseforge.com) and
[Playit.gg](https://playit.gg) for their APIs, to
[Crafty Controller](https://gitlab.com/crafty-controller/crafty-4) for the layout that the web
panel follows, and to the GTK and GNOME projects for the toolkit.

Minecraft is a trademark of Mojang Studios. This project is not affiliated with or endorsed
by Mojang Studios or Microsoft.
