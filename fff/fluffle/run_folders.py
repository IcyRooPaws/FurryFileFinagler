"""Folders for one ``fff fluffle search`` run, overriding config.yaml without changing it.

``--folder`` picks what to search instead of ``search.image_directories``; the destination
options below redirect where that run puts files. Only the run's copy of the config changes.
The Manager's "Search one folder" dialog is built from the same table.
"""
from __future__ import annotations

import argparse
import copy
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Destination:
    flag: str
    label: str
    keys: tuple[tuple[str, str], ...]   # (section, key) in the fluffle config; the first is shown

    @property
    def dest(self) -> str:
        return self.flag.lstrip("-").replace("-", "_")


DESTINATIONS = (
    Destination("--e621-downloads", "Downloaded e621 posts", (("e621", "download_directory"),)),
    Destination("--fa-downloads", "Downloaded FurAffinity posts", (("furaffinity", "download_directory"),)),
    Destination("--e621-originals", "Originals matched on e621", (("e621", "source_found_directory"),)),
    Destination("--fa-originals", "Originals matched on FurAffinity", (("furaffinity", "source_found_directory"),)),
    Destination("--other-sourced", "Sourced on another site (renamed)", (("search", "other_sourced_directory"),)),
    Destination("--not-found", "No source found", (("search", "not_found_directory"),)),
    Destination("--deleted-source", "Source was deleted", (("search", "deleted_source_directory"),)),
    # FA matches use furaffinity.blacklisted_directory when set, else e621's: redirect both
    Destination("--blacklisted", "Blacklisted",
                (("e621", "blacklisted_directory"), ("furaffinity", "blacklisted_directory"))),
)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    run = parser.add_argument_group("this run only (config.yaml is not changed)")
    run.add_argument("--folder", action="append", metavar="PATH",
                     help="Search this folder instead of search.image_directories (repeatable)")
    run.add_argument("--recursive", action=argparse.BooleanOptionalAction, default=None,
                     help="Include subfolders (default: search.recursive_search)")
    run.add_argument("--reprocess", action=argparse.BooleanOptionalAction, default=None,
                     help="Search files that were searched before (default: search.allow_reprocessing)")
    for destination in DESTINATIONS:
        run.add_argument(destination.flag, metavar="PATH",
                         help=f"Folder for: {destination.label}")


def current_values(config: dict) -> dict:
    """What a run would use now: destination folders by flag, plus --recursive/--reprocess."""
    values = {}
    for destination in DESTINATIONS:
        section, key = destination.keys[0]
        values[destination.flag] = str((config.get(section) or {}).get(key) or "")
    search = config.get("search") or {}
    values["--recursive"] = bool(search.get("recursive_search", False))
    values["--reprocess"] = bool(search.get("allow_reprocessing", False))
    return values


def _same_folder(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def apply(config: dict, args, reroute=lambda path: path) -> tuple[dict, list[str]]:
    """The config for this run, and a line per thing changed. Raises ValueError for bad folders.

    ``reroute`` maps a chosen path the way configured ones are mapped (the test environment
    moves them under the test root), so a test run never touches production folders."""
    run = copy.deepcopy(config)
    search = run.setdefault("search", {})
    changes = []
    folders = []
    for chosen in args.folder or []:
        folder = reroute(str(Path(chosen)))
        if not Path(folder).is_dir():
            if not _same_folder(folder, chosen):
                raise ValueError(f"--folder: {chosen} maps to {folder} in the test environment, "
                                 "and that folder doesn't exist. Create it, or run in prod.")
            raise ValueError(f"--folder: not a folder: {folder}")
        folders.append(folder)
    if folders:
        search["image_directories"] = folders
        search.pop("image_directory", None)
        changes.append(f"Search: {', '.join(folders)}")
    if args.recursive is not None:
        search["recursive_search"] = args.recursive
        changes.append(f"Include subfolders: {'yes' if args.recursive else 'no'}")
    if args.reprocess is not None:
        search["allow_reprocessing"] = args.reprocess
        changes.append(f"Search files searched before: {'yes' if args.reprocess else 'no'}")

    searched = folders or search.get("image_directories") or []
    searched = [searched] if isinstance(searched, str) else searched
    for destination in DESTINATIONS:
        value = getattr(args, destination.dest, None)
        if not value:
            continue
        if not Path(value).is_absolute():
            raise ValueError(f"{destination.flag}: use a full path, not {value!r}")
        value = reroute(value)
        if any(_same_folder(value, s) for s in searched):
            raise ValueError(f"{destination.flag}: can't be a folder being searched ({value})")
        for section, key in destination.keys:
            run.setdefault(section, {})[key] = value
        changes.append(f"{destination.label}: {value}")
    return run, changes
