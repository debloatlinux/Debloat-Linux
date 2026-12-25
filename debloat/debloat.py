#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Debloat: every app looks installed, and is only fetched when you open it.

  debloat sync             refresh the app catalog
  debloat search WORDS     search every app
  debloat open APP         open an app, fetching it first if it is a ghost
  debloat ghost APP        remove an app's files, keep its icon and settings
  debloat list             show the apps that are really on disk
  debloat sweep [--days N] [--yes]
                           ghost apps not opened through Debloat in N days
"""
import argparse
import functools
import gzip
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import vault

REPO = "https://dl.flathub.org/repo"
CATALOG_URL = f"{REPO}/appstream/x86_64/appstream.xml.gz"
ICON_URL = f"{REPO}/appstream/x86_64/icons/128x128"
FLATHUB = f"{REPO}/flathub.flatpakrepo"

CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "debloat"
STATE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "debloat"
CATALOG = CACHE / "catalog.json"
OPENED = STATE / "opened.json"

XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
APP_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


class DebloatError(Exception):
    pass


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# Reading the trusted certificates takes time and memory, so do it once.
certificates = functools.lru_cache(maxsize=1)(ssl.create_default_context)


def download(url):
    request = urllib.request.Request(url, headers={"User-Agent": "debloat/0.1"})
    try:
        with urllib.request.urlopen(request, timeout=60, context=certificates()) as response:
            return response.read()
    except OSError as error:
        raise DebloatError(f"Could not download {url}: {error}") from error


# --- catalog ---------------------------------------------------------------

def untranslated(component, tag):
    for node in component.findall(tag):
        if XML_LANG not in node.attrib:
            return (node.text or "").strip()
    return ""


def parse_catalog(xml_bytes):
    apps = {}
    for component in ET.fromstring(xml_bytes).findall("component"):
        if component.get("type") not in ("desktop", "desktop-application", "console-application"):
            continue
        # The bundle ref (app/ID/arch/branch) is the ID flatpak itself uses.
        bundle = component.findtext("bundle[@type='flatpak']") or ""
        parts = bundle.strip().split("/")
        if len(parts) != 4 or parts[0] != "app" or not APP_ID.fullmatch(parts[1]):
            continue
        icon = ""
        for node in component.findall("icon"):
            if node.get("type") == "cached" and node.get("width") == "128":
                icon = (node.text or "").strip()
        apps[parts[1]] = {
            "id": parts[1],
            "name": untranslated(component, "name") or parts[1],
            "summary": untranslated(component, "summary"),
            "keywords": [k.text.strip() for k in component.findall("keywords/keyword")
                         if k.text and XML_LANG not in k.attrib],
            "icon": icon if re.fullmatch(r"[\w.+-]+\.png", icon) else "",
        }
    return sorted(apps.values(), key=lambda app: app["name"].casefold())


def sync():
    apps = parse_catalog(gzip.decompress(download(CATALOG_URL)))
    if not apps:
        raise DebloatError("The catalog came back empty; keeping the old one.")
    write_atomic(CATALOG, json.dumps(apps).encode())
    return apps


def load_catalog():
    try:
        return json.loads(CATALOG.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return sync()


def score(app, words):
    """Lower is better; None means no match."""
    name = app["name"].casefold()
    rest = " ".join([app["id"], app["summary"], *app["keywords"]]).casefold()
    total = 0
    for word in words:
        if name == word:
            total += 0
        elif name.startswith(word):
            total += 1
        elif word in name:
            total += 2
        elif word in rest:
            total += 5
        else:
            return None
    return total


def search(apps, query):
    words = query.casefold().split()
    if not words:
        return apps
    hits = [(s, app) for app in apps if (s := score(app, words)) is not None]
    hits.sort(key=lambda hit: (hit[0], len(hit[1]["name"])))
    return [app for _, app in hits]


def resolve(apps, text):
    wanted = text.casefold()
    for app in apps:
        if app["id"].casefold() == wanted:
            return app
    named = [app for app in apps if app["name"].casefold() == wanted]
    if len(named) == 1:
        return named[0]
    options = named or search(apps, text)[:5]
    if not options:
        raise DebloatError(f"No app called '{text}'.")
    listing = "\n".join(f"  {app['id']}  ({app['name']})" for app in options)
    raise DebloatError(f"'{text}' is not an exact match. Did you mean:\n{listing}")


def icon_file(app):
    """Path to the app's icon, downloading it the first time. None if unavailable."""
    if not app["icon"]:
        return None
    path = CACHE / "icons" / app["icon"]
    if not path.exists():
        try:
            write_atomic(path, download(f"{ICON_URL}/{app['icon']}"))
        except DebloatError:
            return None
    return path


# --- apps on disk ----------------------------------------------------------

def flatpak(*args, capture=False):
    try:
        result = subprocess.run(["flatpak", *args], text=True,
                                stdout=subprocess.PIPE if capture else None,
                                stderr=subprocess.PIPE if capture else None)
    except FileNotFoundError:
        raise DebloatError("flatpak is not installed.") from None
    if result.returncode:
        detail = (result.stderr or "").strip()
        raise DebloatError(detail or f"flatpak {args[0]} failed.")
    return result.stdout or ""


def installed():
    return set(flatpak("list", "--user", "--app", "--columns=application", capture=True).split())


def fetch(app, capture=False):
    flatpak("remote-add", "--user", "--if-not-exists", "flathub", FLATHUB, capture=capture)
    flatpak("install", "--user", "--noninteractive", "flathub", app["id"], capture=capture)


def load_opened():
    try:
        return json.loads(OPENED.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def launch(app):
    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        raise DebloatError(f"{app['name']} is ready, but it needs a desktop to open.")
    # Its folder with sign-ins and settings only opens for the app Flathub signed.
    answer = vault.ask(do="open", app=app["id"])
    if answer and not answer["ok"]:
        raise DebloatError(answer["problem"])
    opened = load_opened()
    opened[app["id"]] = time.time()
    write_atomic(OPENED, json.dumps(opened).encode())
    return subprocess.Popen(["flatpak", "run", "--user", app["id"]], start_new_session=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def running():
    return set(flatpak("ps", "--columns=application", capture=True).split())


def size_on_disk(app_id):
    """How much an app takes up, such as "312.4 MB", or None if it is a ghost."""
    for line in flatpak("list", "--user", "--app", "--columns=application,size",
                        capture=True).splitlines():
        found, _, size = line.partition("\t")
        if found.strip() == app_id:
            return " ".join(size.split())
    return None


def close(app_id):
    """Stop an app, including one that kept running after its window was closed."""
    flatpak("kill", app_id, capture=True)
    for _ in range(50):
        if app_id not in running():
            return
        time.sleep(0.1)
    raise DebloatError(f"{app_id} did not close.")


def drop_leftovers(capture=False):
    """Remove shared parts that no app here needs any more."""
    flatpak("uninstall", "--user", "--unused", "--noninteractive", capture=capture)


def make_ghost(app_id, capture=False):
    if app_id in running():
        raise DebloatError(f"{app_id} is open. Close it first.")
    # Without --delete-data, flatpak leaves the app's settings in ~/.var/app.
    flatpak("uninstall", "--user", "--noninteractive", app_id, capture=capture)


def sweep(days, really):
    cutoff = time.time() - days * 86400
    opened = load_opened()
    # Apps Debloat never opened have no known age, so they are left alone.
    stale = [a for a in sorted(installed() - running()) if a in opened and opened[a] < cutoff]
    for app_id in stale:
        print(("Ghosting " if really else "Would ghost ") + app_id)
        if really:
            make_ghost(app_id)
    if not stale:
        print(f"Nothing unused for {days} days.")
    elif really:
        drop_leftovers()
    else:
        print("Run again with --yes to do it.")


# --- command line ----------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(prog="debloat", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sync")
    commands.add_parser("list")
    commands.add_parser("search").add_argument("words", nargs="+")
    commands.add_parser("open").add_argument("app")
    commands.add_parser("ghost").add_argument("app")
    sweeper = commands.add_parser("sweep")
    sweeper.add_argument("--days", type=int, default=30)
    sweeper.add_argument("--yes", action="store_true")
    args = parser.parse_args()

    if args.command == "sync":
        print(f"{len(sync())} apps in the catalog.")
    elif args.command == "list":
        print("\n".join(sorted(installed())) or "Nothing. It's all ghosts.")
    elif args.command == "search":
        for app in search(load_catalog(), " ".join(args.words))[:20]:
            print(f"{app['name']}  [{app['id']}]\n    {app['summary']}")
    elif args.command == "open":
        app = resolve(load_catalog(), args.app)
        if app["id"] not in installed():
            print(f"Getting {app['name']} ready...")
            fetch(app)
        launch(app)
    elif args.command == "ghost":
        app = resolve(load_catalog(), args.app)
        make_ghost(app["id"])
        drop_leftovers()
        print(f"{app['name']} is a ghost again.")
    elif args.command == "sweep":
        sweep(args.days, args.yes)


if __name__ == "__main__":
    try:
        main()
    except DebloatError as error:
        sys.exit(f"debloat: {error}")
    except KeyboardInterrupt:
        sys.exit(130)

