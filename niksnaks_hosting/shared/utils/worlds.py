"""Which folders in a server folder are its worlds.

The Files tab, backups, resets, imports and restores all use this rule. If they had separate
copies and one changed, something that is not a world could be deleted.

A folder with a level.dat is a world, because Java and Bedrock both write one into every
world. Folders such as data/, stats/ or region/ do not count. A modpack's kubejs/ and
openloader/ also have a data/ folder, and a world reset used to delete them.
"""

from __future__ import annotations

DEFAULT_LEVEL_NAME = "world"

WORLD_MARKERS = ("level.dat", "level.dat_old")


def level_folder_name(level_name: str | None) -> str:
    """*level_name* as the name of one folder inside the server, or "world" if it is not valid.

    server.properties is free text. Callers join this name to the server folder, and some
    delete the result. "", ".", ".." or a name with a slash would point somewhere else.
    """
    name = (level_name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        return DEFAULT_LEVEL_NAME
    return name


def is_world_dir(item, level_name: str) -> bool:
    """Whether *item* is a Minecraft world.

    That is a folder with a level.dat, or the folder that server.properties names. A server
    that has not saved yet may not have written a level.dat there.
    """
    if not item.is_dir():
        return False
    if any((item / marker).is_file() for marker in WORLD_MARKERS):
        return True
    return item.name.casefold() == level_name.casefold()


def pick_world_dir(container, level_name: str) -> list:
    """The world in *container*, as a list with one folder or none.

    The folder that server.properties names comes first. Without it, this is the first folder
    with a level.dat. A world backup is read that way, because it has no server.properties.
    """
    preferred = container / level_name
    if is_world_dir(preferred, level_name):
        return [preferred]
    try:
        worlds = [item for item in container.iterdir() if is_world_dir(item, level_name)]
    except OSError:
        return []
    if not worlds:
        return []
    return [sorted(worlds, key=lambda p: p.name.lower())[0]]
