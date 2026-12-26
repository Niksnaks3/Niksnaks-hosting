"""What a Minecraft version change does to the mods, modpacks and datapacks of a server.

ServerManager.update_server_runtime goes through these in order: scan says what has a
release for the new version, update_compatible installs those releases, and
move_incompatible_aside takes out what has none, so that it cannot stop the server
from starting. Only what ModState has a record of is touched.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from niksnaks_hosting.shared.backend import modrinth_client
from niksnaks_hosting.shared.backend.config_manager import configured_level_name
from niksnaks_hosting.shared.backend.mod_installer import COMPONENT_KINDS, ModState, mods_dir
from niksnaks_hosting.shared.backend.modrinth_client import ModrinthVersion
from niksnaks_hosting.shared.utils.constants import normalize_loader

if TYPE_CHECKING:
    from niksnaks_hosting.shared.backend.server_manager import ServerInfo

# {"compatible" | "incompatible" | "unknown": {one of COMPONENT_KINDS: [entry, ...]}}
Plan = dict[str, dict[str, list[dict[str, Any]]]]


def datapacks_dir(root: Path) -> Path:
    return root / configured_level_name(root) / "datapacks"


def disabled_dir(root: Path, kind: str) -> Path:
    """Where items of one of COMPONENT_KINDS go when they are moved aside."""
    return root / ("datapacks_incompatible" if kind == "datapacks" else "mods_incompatible")


# -- finding out what can move along -------------------------------------------------------


def scan(info: ServerInfo, target_mc_version: str, loader_type: str | None = None) -> Plan:
    """Sort everything on record by whether Modrinth has a release for the new version."""
    loader = normalize_loader(loader_type) if loader_type else info.loader_type
    records = ModState(info.server_dir)
    answers = ("compatible", "incompatible", "unknown")
    plan: Plan = {answer: {kind: [] for kind in COMPONENT_KINDS} for answer in answers}

    for kind, label, tracked in (
        ("modpacks", "modpack", records.read_modpacks()["installed_projects"]),
        ("mods", "mod", records.read_mods()["mods"]),
        ("datapacks", "datapack", records.read_datapacks()["datapacks"]),
    ):
        for project_id, meta in tracked.items():
            version = _best_version(project_id, kind, target_mc_version, loader)
            if version:
                entry = _update_entry(project_id, meta, version)
                if kind == "modpacks":
                    entry["previous_mods"] = list(meta["mods"])
                plan["compatible"][kind].append(entry)
                continue
            entry = {
                "title": meta["title"] or project_id,
                "filename": meta.get("filename", ""),
                "project_id": project_id,
                "reason": _("No Modrinth {} release for Minecraft {}").format(label, target_mc_version),
            }
            if version is None:
                plan["unknown"][kind].append(entry)
            else:
                if kind == "modpacks":
                    entry["filename"] = ", ".join(meta["mods"])
                plan["incompatible"][kind].append(entry)
    return plan


def _best_version(project_id: str, kind: str, mc_version: str, loader: str) -> ModrinthVersion | bool | None:
    """The release to update to, False when there is none, None when Modrinth did not say."""
    try:
        versions = modrinth_client.get_project_versions(project_id)
    except Exception:
        return None
    if not versions:
        return None
    if kind == "datapacks":
        candidates = [v for v in versions if not v.loaders]
    else:
        candidates = [v for v in versions if loader in [name.lower() for name in v.loaders]]
        if kind == "modpacks" and not candidates:
            candidates = versions
    return next((v for v in candidates if mc_version in v.game_versions), False)


def _update_entry(project_id: str, meta: dict, version: ModrinthVersion) -> dict[str, Any]:
    return {
        "title": meta["title"] or project_id,
        "project_id": project_id,
        "current_filename": meta.get("filename", ""),
        "filename": version.filename,
        "version_id": version.version_id,
        "version_number": version.version_number,
        "download_url": version.download_url,
    }


# -- updating what can ---------------------------------------------------------------------


def update_compatible(
    info: ServerInfo, target_mc_version: str, plan: Plan, loader_type: str | None = None
) -> tuple[int, int]:
    """Install the releases scan found. Returns how many updates worked and how many failed."""
    root = info.server_dir
    records = ModState(root)
    loader = normalize_loader(loader_type) if loader_type else info.loader_type
    mods_dir(root).mkdir(parents=True, exist_ok=True)
    datapacks_dir(root).mkdir(parents=True, exist_ok=True)

    # What is on record is read once per kind and kept up to date here. Updating one item
    # can take the file name of another out of the record on disk, and an item that lost
    # its record that way would no longer be moved aside when it has to be.
    packs = records.read_modpacks()["installed_projects"]
    mods = datapacks = managed_mods = None

    applied = failed = 0
    for kind, update in (
        ("modpacks", lambda entry: _update_modpack(root, records, packs, entry)),
        ("mods", lambda entry: _update_mod(root, records, mods, entry, target_mc_version, loader, managed_mods)),
        ("datapacks", lambda entry: _update_datapack(root, records, datapacks, entry)),
    ):
        if kind == "mods":
            # Only now: a modpack that was just updated can own other jars than before.
            managed_mods = set(records.modpack_managed_mods())
            mods = records.read_mods()["mods"]
        elif kind == "datapacks":
            datapacks = records.read_datapacks()["datapacks"]
        for entry in plan["compatible"][kind]:
            if not entry["version_id"] or (kind != "modpacks" and not (entry["filename"] and entry["download_url"])):
                continue
            try:
                update(entry)
                applied += 1
            except Exception:
                failed += 1
    return applied, failed


def _must_be_saved(saved: bool) -> None:
    """An update whose record could not be written has to count as failed."""
    if not saved:
        raise OSError(_("The record of installed mods could not be saved."))


def _record_of(entry: dict, filename: str) -> dict[str, str]:
    return {
        "title": entry["title"],
        "version_id": entry["version_id"],
        "version_number": entry["version_number"],
        "filename": filename,
    }


def _update_modpack(root: Path, records: ModState, packs: dict, entry: dict) -> None:
    result = modrinth_client.install_modpack(entry["version_id"], root)
    new_mods = {Path(name).name.lower() for name in result.managed_mod_files if name.strip().lower().endswith(".jar")}
    for removed in set(entry["previous_mods"]) - new_mods:
        old = _find_file(mods_dir(root), removed)
        if old:
            old.unlink(missing_ok=True)
        _forget_filename(records, removed)
    packs[entry["project_id"]] = {
        "version_id": entry["version_id"],
        "version_number": entry["version_number"],
        "title": entry["title"],
        "mods": sorted(new_mods),
    }
    _must_be_saved(records.write_modpacks({"installed_projects": packs}))


def _update_mod(
    root: Path, records: ModState, mods: dict, entry: dict, mc_version: str, loader: str, managed_mods: set[str]
) -> None:
    folder = mods_dir(root)
    filename = Path(entry["filename"]).name
    deps = [
        dep
        for dep in modrinth_client.resolve_required_dependencies(entry["version_id"], mc_version, loader)
        if Path(dep.filename).name.lower() not in managed_mods
    ]
    own_deps = [dep for dep in deps if Path(dep.filename).name.lower() != filename.lower()]
    for dep in own_deps:
        modrinth_client.download_to(dep.download_url, folder / Path(dep.filename).name)
        if dep.project_id:
            mods[dep.project_id] = {
                "title": dep.title or dep.name or dep.project_id,
                "version_id": dep.version_id,
                "version_number": dep.version_number,
                "filename": Path(dep.filename).name,
            }
    modrinth_client.download_to(entry["download_url"], folder / filename)

    old_filename = entry["current_filename"]
    dropped_deps = _replace_dependency_parent(records, old_filename, filename, own_deps)
    if old_filename and Path(old_filename).name.lower() != filename.lower():
        old = _find_file(folder, old_filename)
        if old:
            old.unlink(missing_ok=True)
        _forget_filename(records, old_filename)
    _delete_unneeded(root, records, dropped_deps)

    mods[entry["project_id"]] = _record_of(entry, filename)
    _must_be_saved(records.write_mods({"mods": mods}))


def _update_datapack(root: Path, records: ModState, datapacks: dict, entry: dict) -> None:
    folder = datapacks_dir(root)
    filename = Path(entry["filename"]).name
    modrinth_client.download_to(entry["download_url"], folder / filename)
    old_filename = entry["current_filename"]
    if old_filename and Path(old_filename).name.lower() != filename.lower():
        old = _find_file(folder, old_filename)
        if old:
            old.unlink(missing_ok=True)
    datapacks[entry["project_id"]] = _record_of(entry, filename)
    _must_be_saved(records.write_datapacks({"datapacks": datapacks}))


def _replace_dependency_parent(records: ModState, old: str, new: str, deps: list[ModrinthVersion]) -> set[str]:
    """Record that *new* needs *deps* now, instead of *old*. Returns what only *old* listed."""
    old_parent, new_parent = Path(old).name.lower(), Path(new).name.lower()
    required_by = records.read_dependencies()["required_by"]
    old_deps = {dep for dep, parents in required_by.items() if old_parent and old_parent in parents}
    kept = {dep: [p for p in parents if p != old_parent] for dep, parents in required_by.items()}
    new_deps = {Path(dep.filename).name.lower() for dep in deps}
    for dep in new_deps:
        kept[dep] = sorted({*kept.get(dep, []), new_parent})
    _must_be_saved(records.write_dependencies({"required_by": {dep: p for dep, p in kept.items() if p}}))
    return old_deps - new_deps


def _delete_unneeded(root: Path, records: ModState, dependencies: set[str]) -> None:
    """Delete the jars of *dependencies* that no other mod asks for."""
    required_by = records.read_dependencies()["required_by"]
    for name in dependencies:
        jar = None if required_by.get(name) else _find_file(mods_dir(root), name)
        if jar:
            try:
                jar.unlink(missing_ok=True)
            except Exception:
                pass


def _forget_filename(records: ModState, filename: str) -> None:
    """Take a jar out of the mods and modpacks. What it depended on is left to the caller."""
    name = Path(filename).name.lower()
    mods = records.read_mods()["mods"]
    kept = {pid: meta for pid, meta in mods.items() if Path(meta["filename"]).name.lower() != name}
    if kept != mods:
        _must_be_saved(records.write_mods({"mods": kept}))

    packs = records.read_modpacks()["installed_projects"]
    if any(name in pack["mods"] for pack in packs.values()):
        for pack in packs.values():
            pack["mods"] = [mod for mod in pack["mods"] if mod != name]
        _must_be_saved(records.write_modpacks({"installed_projects": packs}))


def _find_file(folder: Path, filename: str) -> Path | None:
    """The file called *filename*, matched without regard to case."""
    name = Path(filename).name
    if not name or not folder.is_dir():
        return None
    direct = folder / name
    if direct.exists():
        return direct
    return next((item for item in folder.iterdir() if item.name.lower() == name.lower()), None)


# -- moving aside what cannot --------------------------------------------------------------


def move_incompatible_aside(info: ServerInfo, plan: Plan) -> dict[str, list[dict[str, Any]]]:
    """Move what has no release for the new version out of the way, and record what went."""
    root = info.server_dir
    records = ModState(root)
    moved: dict[str, list[dict[str, Any]]] = {kind: [] for kind in COMPONENT_KINDS}

    def move_single_files(kind: str, folder: Path, tracked: dict) -> None:
        for entry in plan["incompatible"][kind]:
            meta = tracked.get(entry["project_id"])
            target = _move_file(folder, meta["filename"], disabled_dir(root, kind)) if meta else None
            if target:
                del tracked[entry["project_id"]]
                moved[kind].append({**entry, "filename": target.name})

    # Each kind is recorded before the next is touched, so that a file that will not move
    # does not leave the ones before it unaccounted for.
    mods = records.read_mods()["mods"]
    move_single_files("mods", mods_dir(root), mods)
    if moved["mods"]:
        _must_be_saved(records.write_mods({"mods": mods}))

    packs = records.read_modpacks()["installed_projects"]
    for entry in plan["incompatible"]["modpacks"]:
        names = packs.get(entry["project_id"], {}).get("mods", [])
        targets = [_move_file(mods_dir(root), name, disabled_dir(root, "modpacks")) for name in names]
        if any(targets):
            del packs[entry["project_id"]]
            moved["modpacks"].append(dict(entry))
    if moved["modpacks"]:
        _must_be_saved(records.write_modpacks({"installed_projects": packs}))

    datapacks = records.read_datapacks()["datapacks"]
    move_single_files("datapacks", datapacks_dir(root), datapacks)
    if moved["datapacks"]:
        _must_be_saved(records.write_datapacks({"datapacks": datapacks}))

    if any(moved.values()):
        earlier = records.read_incompatible()
        _must_be_saved(records.write_incompatible({kind: earlier[kind] + moved[kind] for kind in COMPONENT_KINDS}))
    return moved


def _move_file(folder: Path, filename: str, dest: Path) -> Path | None:
    """Move a file into *dest*, under a free name when something is there already."""
    source = _find_file(folder, filename)
    if not source or not source.is_file():
        return None
    dest.mkdir(parents=True, exist_ok=True)
    target, copy = dest / source.name, 1
    while target.exists():
        copy += 1
        target = dest / f"{source.stem}-{copy}{source.suffix}"
    shutil.move(str(source), str(target))
    return target


def delete_moved_aside(root: Any, kind: str, project_id: str = "", filename: str = "") -> tuple[bool, str]:
    """Delete an item that was moved aside, found by its project or its file name."""
    kind = str(kind or "").strip().lower()
    kind = kind if kind.endswith("s") else f"{kind}s"
    if kind not in COMPONENT_KINDS:
        return False, _("Unknown disabled item type")

    records = ModState(root)
    data = records.read_incompatible()
    project_id, filename = str(project_id or "").strip(), str(filename or "").strip()

    def matches(record: dict) -> bool:
        return bool(
            (project_id and str(record.get("project_id") or "").strip() == project_id)
            or (filename and str(record.get("filename") or "").strip() == filename)
        )

    removed = [record for record in data[kind] if matches(record)]
    if not removed:
        return False, _("Disabled item not found")

    # A modpack's record names all of its files, separated by commas.
    names = [filename, *(name for record in removed for name in str(record.get("filename") or "").split(","))]
    deleted_files = 0
    for name in {Path(name.strip()).name for name in names if name.strip()}:
        target = _find_file(disabled_dir(root, kind), name)
        if target:
            target.unlink(missing_ok=True)
            deleted_files += 1

    data[kind] = [record for record in data[kind] if not matches(record)]
    _must_be_saved(records.write_incompatible(data))
    if deleted_files:
        return True, _("Deleted {} disabled file(s).").format(deleted_files)
    return True, _("Removed disabled item record.")
