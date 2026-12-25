#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Check that an installed app is exactly what Flathub signed.

usage: verify.py FLATPAK_FOLDER APP_ID [KNOWN]
KNOWN is what an earlier check printed. If nothing was touched since, the slow part is skipped.
Prints JSON to pass as KNOWN next time, or explains on stderr what is wrong.

Flatpak names every version by a SHA-256 checksum. Flathub signs that version, which lists the
checksum of every file in it. So: signature, then version, then files.
"""
import hashlib
import json
import os
import re
import stat
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

FLATHUB_KEY = "/usr/share/debloat/flathub.gpg"
# What Flatpak itself adds when it installs something: places for the sandbox to fill in.
# Flathub signs 21,379 files. Then Flatpak drops in five of its own that nobody signed, and
# mentions it to no one. I found out by failing. That is the only way anyone finds out anything.
PLACEHOLDERS = {".ref": None, "etc/group": None, "etc/passwd": None, "etc/machine-id": None,
                "etc/resolv.conf": "/run/host/monitor/resolv.conf"}
APP_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+){2,}")


class Wrong(Exception):
    pass


def unpack(kind, data):
    from gi.repository import GLib   # only needed for the slow part
    return GLib.Variant.new_from_bytes(GLib.VariantType(kind), GLib.Bytes(data), False)


def read_object(repo, checksum, kind):
    data = (repo / "objects" / checksum[:2] / f"{checksum[2:]}.{kind}").read_bytes()
    if hashlib.sha256(data).hexdigest() != checksum:
        raise Wrong(f"its {kind} does not match its checksum")
    return data


def check_signature(commit, signatures):
    """Whether Flathub signed this version. gpg only gets to see these two files."""
    with tempfile.TemporaryDirectory() as folder:
        os.chmod(folder, 0o755)
        home = Path(folder, "gpg")
        home.mkdir(mode=0o700)
        as_nobody = {"user": 65534, "group": 65534, "extra_groups": []} if os.geteuid() == 0 else {}
        if as_nobody:
            os.chown(home, 65534, 65534)
        Path(folder, "commit").write_bytes(commit)
        for number, signature in enumerate(signatures):
            Path(folder, f"sig{number}").write_bytes(signature)
            answer = subprocess.run(
                ["gpg", "--homedir", str(home), "--batch", "--no-default-keyring", "--keyring", FLATHUB_KEY,
                 "--trust-model", "always", "--status-fd", "1", "--verify", f"{folder}/sig{number}",
                 f"{folder}/commit"], capture_output=True, text=True, **as_nobody)
            if answer.returncode == 0 and "[GNUPG:] VALIDSIG " in answer.stdout:
                return
    raise Wrong("it is not signed by Flathub")


# Not the checksum of the file. Oh no. The checksum of a header, with a length, in big-endian,
# with padding, THEN the file. Simple things are for the weak, apparently.
def file_checksum(path, info):
    """The checksum ostree gives a file: over its kind and permissions as well as its contents."""
    link = os.readlink(path).encode() if stat.S_ISLNK(info.st_mode) else b""
    if link:
        mode = 0o120777
    else:
        mode = 0o100755 if info.st_mode & 0o111 else 0o100644
    header = struct.pack(">IIII", 0, 0, mode, 0) + link + b"\0"
    header += bytes([len(header)]) if len(header) < 255 else struct.pack("<H", len(header))
    digest = hashlib.sha256(struct.pack(">II", len(header), 0) + header)
    if not link:
        with open(path, "rb") as file:
            while block := file.read(1 << 20):
                digest.update(block)
    return digest.hexdigest()


def signed_files(repo, tree, prefix=""):
    """Every file that belongs to a version, as {path: checksum}."""
    files, folders = unpack("(a(say)a(sayay))", read_object(repo, tree, "dirtree")).unpack()
    found = {prefix + name: bytes(checksum).hex() for name, checksum in files}
    for name, checksum, _ in folders:
        found |= signed_files(repo, bytes(checksum).hex(), f"{prefix}{name}/")
    return found


def files_here(top):
    for folder, folders, names in os.walk(top):
        for name in names + [n for n in folders if os.path.islink(os.path.join(folder, n))]:
            path = os.path.join(folder, name)
            yield os.path.relpath(path, top), path, os.lstat(path)


def glance(top):
    """A checksum of what the disk says about every file. An ordinary program cannot change a
    file without its change time moving, so if this is the same, so are the files."""
    digest = hashlib.sha256()
    for name, _, info in sorted(files_here(top)):
        digest.update(f"{name}\0{info.st_ino} {info.st_mode} {info.st_size} {info.st_ctime_ns}\n".encode())
    return digest.hexdigest()


def check(flatpak, ref, known):
    kind, app_id, arch, branch = ref.split("/")
    deployed = flatpak / ref / "active"
    commit = os.readlink(deployed)
    if not re.fullmatch(r"[0-9a-f]{64}", commit):
        raise Wrong("its version is not a checksum")
    top = flatpak / ref / commit / "files"
    seen = glance(top)
    if known and known["commit"] == commit and known["glance"] == seen:
        return known

    repo = flatpak / "repo"
    data = read_object(repo, commit, "commit")
    extra = repo / "objects" / commit[:2] / f"{commit[2:]}.commitmeta"
    try:
        signatures = unpack("a{sv}", extra.read_bytes()).unpack().get("ostree.gpgsigs", [])
    except FileNotFoundError:
        signatures = []
    check_signature(data, [bytes(s) for s in signatures])
    details = unpack("(a{sv}aya(say)sstayay)", data).unpack()
    if ref not in details[0].get("ostree.ref-binding", []) and details[0].get("xa.ref") != ref:
        raise Wrong("it is a different app under this name")

    signed = {name.removeprefix("files/"): checksum
              for name, checksum in signed_files(repo, bytes(details[6]).hex()).items()
              if name.startswith("files/")}
    added = hashlib.sha256()
    for name, path, info in sorted(files_here(top)):
        if name in PLACEHOLDERS and name not in signed:
            link = os.readlink(path) if stat.S_ISLNK(info.st_mode) else None
            if link != PLACEHOLDERS[name] or not link and info.st_size:
                raise Wrong(f"the file {name} was changed")
            continue
        checksum = file_checksum(path, info)
        if name in signed:
            if signed.pop(name) != checksum:
                raise Wrong(f"the file {name} was changed")
        elif name.startswith("extra/"):
            # Some makers do not let Flathub pass on their program, so it comes from them. Flathub
            # signs its checksum, but not the unpacked files: hold on to how they first arrived.
            added.update(f"{name}\0{checksum}\n".encode())
        else:
            raise Wrong(f"the file {name} does not belong to it")
    if signed:
        raise Wrong(f"the file {min(signed)} is missing")
    added = added.hexdigest()
    if known and known["commit"] == commit and known["added"] != added:
        raise Wrong("the part that comes from its maker was changed")
    return {"commit": commit, "glance": seen, "added": added}


def main(flatpak, app_id, known):
    if not APP_ID.fullmatch(app_id):
        raise Wrong("that is not an app's name")
    current = os.readlink(flatpak / "app" / app_id / "current")
    if not re.fullmatch(r"[\w-]+/[\w.-]+", current):
        raise Wrong("its version has a strange name")
    result = {}
    refs = [f"app/{app_id}/{current}"]
    metadata = (flatpak / refs[0] / "active/metadata").read_text()
    runtime = re.search(r"^runtime=([\w.-]+/[\w-]+/[\w.-]+)$", metadata, re.M)
    if not runtime:
        raise Wrong("it does not say what it runs on")
    refs.append(f"runtime/{runtime[1]}")   # the shared part it runs on sees everything it does
    for ref in refs:
        try:
            result[ref] = check(flatpak, ref, known.get(ref))
        except (Wrong, OSError, KeyError) as problem:
            what = "" if ref == refs[0] else f"{runtime[1].split('/')[0]}, which it runs on: "
            raise Wrong(f"{what}{problem}") from None
    return result


if __name__ == "__main__":
    try:
        before = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
        print(json.dumps(main(Path(sys.argv[1]), sys.argv[2], before)))
    except (Wrong, OSError) as error:
        sys.exit(str(error))
