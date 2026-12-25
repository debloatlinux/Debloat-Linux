#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Updates for Debloat itself. Nothing is installed unless someone at this computer asks for it.

The system partition has room for two versions, in folders a and b. A new one goes in the folder
that is not in use. GRUB tries it once. Only when its desktop has worked for a while does it become
the one that always starts, so a bad version is undone by restarting. The old one stays, too.

  update.py boot      at boot: see which version this is, and whether an update failed
  update.py trial     someone logs in on a version that is being tried
  update.py working   the desktop works, so keep this version
  update.py check     look for a newer version now
  update.py weekly    the same, if that was allowed and a week has passed
  update.py fetch     download the version that was found, and use it from the next start
  update.py cancel    don't use it after all
  update.py later | skip       be quiet about it for a week, or for good
  update.py back      use the version before this one from the next start
  update.py always | never     whether to look once a week
"""
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

STORE = Path("/data/updates")
SETTINGS = Path("/etc/debloat/updates.conf")     # belongs to whoever owns this computer
KEY = Path("/etc/debloat/updates.gpg")
PUBLIC = Path("/run/update.json")                # what the login screen and the menu may know
TRIAL = Path("/run/update-trial")
NAMES = {"debloat.sfs", "kernel", "debloat.img", "nvidia.sfs"}
BIGGEST = 900 << 20                              # for one version
DAY = 86400
COMMAND_LINE = Path("/proc/cmdline").read_text()


class Problem(Exception):
    pass


def from_command_line(name):
    found = re.search(rf"\bdebloat\.{name}=(\S+)", COMMAND_LINE)
    return found[1] if found else ""


HERE = from_command_line("slot")
OTHER = {"a": "b", "b": "a"}.get(HERE)


def this_version():
    return int(Path("/usr/share/debloat/version").read_text())


# --- what is remembered ------------------------------------------------------

def save(path, content, mode):
    fresh = path.with_suffix(".new")
    fresh.write_text(json.dumps(content))
    fresh.chmod(mode)
    fresh.replace(path)


def load():
    try:
        return json.loads((STORE / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def remember(state, store=STORE):
    store.mkdir(mode=0o700, exist_ok=True)
    save(store / "state.json", state, 0o600)


def choose(weekly, store=STORE):
    remember({**(load() if store == STORE else {}), "check": "weekly" if weekly else "never"}, store)


def publish(**changes):
    """Tell the login screen and the menu how things are."""
    if not OTHER:
        return   # started from a disc or stick, which can't update itself
    try:
        about = json.loads(PUBLIC.read_text())
    except (OSError, ValueError):
        about = {}
    state, version = load(), this_version()
    release = state.get("release")
    if release and release["version"] <= version:
        release = None
    about.update(version=version, check=state.get("check", "never"), release=release and {
        name: release[name] for name in ("version", "news", "security", "download")})
    about.update(changes)
    about["notice"] = bool(release and release["version"] not in (state.get("skip"), about.get("next"))
                           and time.time() >= state.get("quiet_until", 0))
    save(PUBLIC, about, 0o644)


# --- the system partition ----------------------------------------------------

@contextmanager
def system(write=False):
    """The partition Debloat starts from. It only accepts changes for as long as this takes."""
    if not OTHER:
        raise Problem("Only a Debloat that was put on a disk by its installer can update itself.")
    folder = Path("/run/update-system")
    folder.mkdir(mode=0o700, exist_ok=True)
    node = subprocess.run(["findfs", f"UUID={from_command_line('system')}"], capture_output=True, text=True).stdout
    commands = [["mount", "-t", "vfat", "-o", "ro", node.strip(), str(folder)]]
    if write:   # the running system has it open too, so it has to be asked nicely
        commands.append(["mount", "-o", "remount,rw", str(folder)])
    try:
        for command in commands:
            done = subprocess.run(command, capture_output=True, text=True)
            if done.returncode:
                raise Problem(f"The system partition could not be opened: {done.stderr.strip()}")
        yield folder
    finally:
        os.sync()
        if write:
            subprocess.run(["mount", "-o", "remount,ro", str(folder)], capture_output=True)
        subprocess.run(["umount", str(folder)], capture_output=True)


def read_env(folder):
    lines = (folder / "boot/grub/grubenv").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))


def write_env(folder, **changes):
    """GRUB's own notebook: a file of exactly 1024 letters, changed in place."""
    path = folder / "boot/grub/grubenv"
    values = {**(read_env(folder) if path.exists() else {}), **changes}
    text = "# GRUB Environment Block\n" + "".join(f"{k}={v}\n" for k, v in values.items() if v)
    with open(path, "r+b" if path.exists() else "wb") as file:
        file.write(text.ljust(1024, "#").encode())
        file.flush()
        os.fsync(file.fileno())


def complete(folder, slot):
    """The version in a folder, or None if it is not all there."""
    try:
        return int((folder / slot / "complete").read_text())
    except (OSError, ValueError):
        return None


def digest(path):
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


# --- the server --------------------------------------------------------------

def server():
    try:
        found = re.search(r"^\s*server\s*=\s*(https?://\S+)", SETTINGS.read_text(), re.M)
    except OSError:
        found = None
    if not found or not KEY.exists():
        raise Problem("No update server has been set up yet.")
    return found[1].rstrip("/")


def fetch(address, limit):
    """Yield what is at an address, piece by piece, and never more than expected."""
    request = urllib.request.Request(address, headers={"User-Agent": "debloat"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            while piece := response.read(1 << 20):
                limit -= len(piece)
                if limit < 0:
                    raise Problem("The server sent more than it should have.")
                yield piece
    except OSError as error:
        raise Problem(f"The update server could not be reached: {error}") from error


def signed(text, signature):
    """Whether the key on this computer signed this."""
    with tempfile.TemporaryDirectory(dir="/run") as folder:
        home = Path(folder, "gpg")
        home.mkdir(mode=0o700)
        Path(folder, "text").write_bytes(text)
        Path(folder, "signature").write_bytes(signature)
        answer = subprocess.run(
            ["gpg", "--homedir", str(home), "--batch", "--no-default-keyring", "--keyring", str(KEY),
             "--trust-model", "always", "--status-fd", "1", "--verify", f"{folder}/signature", f"{folder}/text"],
            capture_output=True, text=True)
    return not answer.returncode and "\n[GNUPG:] VALIDSIG " in "\n" + answer.stdout


def read_release(text):
    """A signed description of a version, checked for sense anyway."""
    raw = json.loads(text)
    files = {name: {"sha256": str(about["sha256"]), "size": int(about["size"])}
             for name, about in raw["files"].items() if name in NAMES}
    if not NAMES - {"nvidia.sfs"} <= files.keys() or min(f["size"] for f in files.values()) <= 0 \
            or sum(f["size"] for f in files.values()) > BIGGEST \
            or not all(re.fullmatch("[0-9a-f]{64}", f["sha256"]) for f in files.values()):
        raise ValueError("strange files")
    return {"version": int(raw["version"]), "news": [str(line)[:200] for line in raw["news"]][:8],
            "security": raw.get("security") is True, "files": files}


def wanted(folder, release):
    """The files this computer needs, and which of them it already has."""
    names = NAMES if (folder / HERE / "nvidia.sfs").exists() else NAMES - {"nvidia.sfs"}
    if not names <= release["files"].keys():
        raise Problem("That version has no driver for your graphics card.")
    have = set()
    for name in names:
        mine = folder / HERE / name
        about = release["files"][name]
        if mine.stat().st_size == about["size"] and digest(mine) == about["sha256"]:
            have.add(name)
    return sorted(names), have


# --- doing it ----------------------------------------------------------------

def check():
    publish(status="looking", problem=None)
    address = server()
    text = b"".join(fetch(f"{address}/release.json", 1 << 16))
    signature = b"".join(fetch(f"{address}/release.json.sig", 1 << 16))
    if not signed(text, signature):
        raise Problem("The server offered an update without the right signature, so it was refused.")
    try:
        release = read_release(text)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise Problem("The server's description of the update makes no sense.") from error
    state = load()
    state["last_check"] = time.time()
    known = (state.get("release") or {}).get("version", 0)
    # Someone in between could show an old, signed version again. Never go back to one that way.
    if release["version"] > max(this_version(), known - 1):
        with system() as folder:
            names, have = wanted(folder, release)
        release["download"] = sum(release["files"][name]["size"] for name in names if name not in have)
        if release["version"] > known:
            state.pop("quiet_until", None)
        state["release"] = release
    remember(state)


def weekly():
    state = load()
    if state.get("check") == "weekly" and time.time() - state.get("last_check", 0) > 7 * DAY:
        check()


def install():
    release = load().get("release")
    if not release or release["version"] <= this_version():
        raise Problem("There is no newer version to get. Look for one first.")
    address = f"{server()}/{release['version']}"
    publish(status="fetching", percent=0, problem=None, previous=None)
    with system(write=True) as folder:
        # From here on, the other folder is not something GRUB may start.
        write_env(folder, slot=HERE, trying="", tried="")
        target = folder / OTHER
        (target / "complete").unlink(missing_ok=True)
        os.sync()
        shutil.rmtree(target, ignore_errors=True)
        names, have = wanted(folder, release)
        if shutil.disk_usage(folder).free < sum(release["files"][name]["size"] for name in names) + (8 << 20):
            raise Problem("There is not enough room on the system partition.")
        target.mkdir()
        done, shown = 0, 0
        for name in names:
            about, seen = release["files"][name], hashlib.sha256()
            with open(target / name, "wb") as file:
                if name in have:
                    with open(folder / HERE / name, "rb") as mine:
                        shutil.copyfileobj(mine, file, 1 << 20)
                else:
                    for piece in fetch(f"{address}/{name}", about["size"]):
                        seen.update(piece)
                        file.write(piece)
                        done += len(piece)
                        percent = done * 100 // max(release["download"], 1)
                        if percent >= shown + 2:
                            shown = percent
                            publish(percent=min(percent, 99))
                file.flush()
                os.fsync(file.fileno())
                # What was written has to come back from the disk itself.
                os.posix_fadvise(file.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            if name not in have and seen.hexdigest() != about["sha256"] or digest(target / name) != about["sha256"]:
                shutil.rmtree(target, ignore_errors=True)
                raise Problem("A file arrived damaged or changed, so all of it was thrown away.")
        (target / "complete").write_text(f"{release['version']}\n")
        os.sync()
        write_env(folder, trying=OTHER)
    publish(status="waiting", next=release["version"], previous=release["version"])


def boot():
    """Runs before anyone can log in. Getting this far is a good sign, but not good enough."""
    state, news = load(), {}
    with system(write=True) as folder:
        env = read_env(folder)
        if env.get("trying") == HERE:
            write_env(folder, tried="")   # turning the computer off now is no failure
            TRIAL.touch()
        elif env.get("trying") and env.get("tried"):
            news["went_back"] = state["skip"] = complete(folder, OTHER)
            write_env(folder, trying="", tried="")
        news["previous"] = complete(folder, OTHER)
        news["next"] = news["previous"] if env.get("trying") and not env.get("tried") and not TRIAL.exists() else None
    news["fresh"] = state.pop("fresh", None)
    remember(state)
    publish(status="waiting" if news["next"] else "idle", problem=None, **news)


def trial():
    if TRIAL.exists():   # from here, it has to reach a working desktop
        with system(write=True) as folder:
            write_env(folder, tried="1")


def working():
    if TRIAL.exists():
        with system(write=True) as folder:
            write_env(folder, slot=HERE, trying="", tried="")
        TRIAL.unlink()
        remember({**load(), "fresh": this_version()})


def back():
    with system(write=True) as folder:
        version = complete(folder, OTHER)
        if not version:
            raise Problem("There is no other version on this computer.")
        if version > this_version():   # it may never have run here, so only try it
            write_env(folder, slot=HERE, trying=OTHER, tried="")
        else:
            write_env(folder, slot=OTHER, trying="", tried="")
    TRIAL.unlink(missing_ok=True)
    remember({**load(), "skip": max(version, this_version())})   # and don't offer it again right away
    publish(status="waiting", next=version)


def cancel():
    with system(write=True) as folder:
        write_env(folder, slot=HERE, trying="", tried="")
    publish(status="idle", next=None)


def later():
    state = load()
    urgent = (state.get("release") or {}).get("security")
    remember({**state, "quiet_until": time.time() + (1 if urgent else 7) * DAY})


def skip():
    state = load()
    remember({**state, "skip": (state.get("release") or {}).get("version")})


ACTIONS = {"boot": boot, "trial": trial, "working": working, "check": check, "weekly": weekly, "fetch": install,
           "cancel": cancel, "later": later, "skip": skip, "back": back,
           "always": lambda: choose(True), "never": lambda: choose(False)}


def main():
    action = sys.argv[1] if len(sys.argv) == 2 else ""
    if action not in ACTIONS:
        sys.exit(__doc__)
    if action == "trial":   # someone is waiting to log in, so don't queue behind a download
        return trial()
    with open("/run/update.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            ACTIONS[action]()
            if action in ("check", "weekly"):
                publish(status="idle")
            else:
                publish()
        except (Problem, OSError) as problem:
            quiet = action == "weekly"   # nobody asked, so nobody needs to hear that it failed
            publish(status="idle", problem=None if quiet else str(problem))
            sys.exit(str(problem))


if __name__ == "__main__":
    main()
