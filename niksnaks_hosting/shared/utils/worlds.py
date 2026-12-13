"""Which folders in a server folder are its worlds.

One answer for everything that asks: the Files tab listing worlds, a backup choosing
what to take, and a reset, import or restore choosing what to replace. When two copies
of this rule drift apart, something gets deleted that was never a world.

level.dat is the evidence. Java and Bedrock both write one into every world. Folders
such as data/, stats/ or region/ are not evidence: a modpack's kubejs/ and openloader/
have a data/ folder as well, and treating them as worlds is how a world reset used to
delete them.
"""

from __future__ import annotations

DEFAULT_LEVEL_NAME = "world"

WORLD_MARKERS = ("level.dat", "level.dat_old")


def level_folder_name(level_name: str | None) -> str:
    """*level_name* as the name of one folder inside the server, or "world" if it is not one.

    server.properties is free text, and every caller joins this onto the server folder,
    some of them to delete what is there. "", ".", ".." or a name with a slash in it
    would point somewhere other than a world folder of its own.
    """
    name = (level_name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        return DEFAULT_LEVEL_NAME
    return name


def is_world_dir(item, level_name: str) -> bool:
    """Whether *item* is a Minecraft world.

    A world is a folder with a level.dat in it, or the folder server.properties names. A
    server that has not saved yet may not have written that folder's level.dat.
    """
    if not item.is_dir():
        return False
    if any((item / marker).is_file() for marker in WORLD_MARKERS):
        return True
    return item.name.casefold() == level_name.casefold()


def pick_world_dir(container, level_name: str) -> list:
    """The world in *container*, as a list of zero or one folder.

    The folder server.properties names comes first. Without it, the first folder that is
    a world by its level.dat is used. A world backup is read this way: it has no
    server.properties of its own to name the folder.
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
