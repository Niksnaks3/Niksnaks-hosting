# Working on Niksnaks-Hosting

A GTK4 app that runs Minecraft servers on this computer and on other computers over
SSH, with a web panel in the same process. The README has the folder layout.

## Checks

```bash
ruff check .
python -m unittest
```

The tests cover `shared/` and `web/` well and `gtk_ui/` barely, so open the app and use
the screen you changed. Tests of widgets extend `GtkCase` from `tests/gtk_case.py`. `tests/__init__.py` gives the tests a throwaway data folder. To
run the app itself without touching real servers, set `NIKSNAKS_HOSTING_DATA_DIR` to an
empty folder first.

## Who owns what

| Data | Owner |
|---|---|
| The server list, `servers.json` | `ServerManager` in `shared/backend/server_manager.py` |
| `server.properties`, `eula.txt` | `ConfigManager` |
| Records of installed mods, modpacks and datapacks | `ModState` in `mod_installer.py` |
| Backups, and which old ones go | `backups.py` |
| Resetting, importing and exporting worlds | `world_files.py` |
| Mods and datapacks during a version change | `component_updates.py` |
| Tunnel settings of one server | `playit_config.py` |
| Which folders are worlds | `shared/utils/worlds.py` |
| Web panel logins | `web/auth.py` |

These modules do the work on disk. `ServerManager` decides whether a server may be
touched right now and tells the rest of the app when it changed, so call its methods from
the UI.

`gtk_ui/` and `web/` call `shared/`. `shared/` never imports either of them.

## Rules that are easy to break

**Servers on another computer**
- `info.server_dir` is a `Path` for a local server and a `RemotePath` for a remote one.
  Never pass a `RemotePath` through `str()` or `Path()` to code that opens files. It
  would read or write the same path on this computer.
- Reading from a host can take a whole connect timeout. In the UI, use `read_then_show`
  from `gtk_ui/background.py`, with `still_wanted`.
- Closing the app stops local servers only. Remote servers keep running.

**Threads**
- Only the main thread touches widgets. From a worker, use `GLib.idle_add`.
- Backend code announces changes with `emit_on_main_thread`. `emit` ignores exceptions
  from listeners, so a broken listener fails silently.
- Read `self._server_info` before a worker starts and pass it in. The user can switch
  servers while the worker runs.

**Changing a server's files**
- Check `is_active`, not `is_running`. A stopping server is still saving its world.
- Every `begin_mod_operation` or `try_begin_mod_operation` needs an `end_mod_operation`
  on every path, including failure and cancel. Start is refused until then.
- Register a local folder with `register_pending_deletion` before a slow delete, so the
  next launch can finish it. That list holds paths on this computer only.

**Imports and translations**
- `i18n.py` installs `_()` as a builtin. Import it before anything else from the app.
- Importing `shared/utils/constants.py` creates the data folder and moves data over from
  the app's old name, Hosty.
- List a new file that has translated strings in `po/POTFILES`, and take a deleted one out.

A comment that explains why something is done usually records a bug that was fixed. Keep
the behaviour it describes.
