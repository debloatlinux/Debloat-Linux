#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Install Debloat next to whatever else is on this computer.

It only ever uses free space, or a disk that is completely empty. It never resizes, moves,
formats or removes a partition that already exists.
"""
import filecmp
import getpass
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import uuid
from pathlib import Path

import clock
import update
import vault

MIB = 1 << 20
GIB = 1 << 30
SYSTEM_SIZE = 2 * GIB      # room for two versions of Debloat, so an update can be undone
SMALLEST = 8 * GIB         # for the system and the user's files together
EFI_TYPE = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"
LINUX_TYPE = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"
FIRMWARE = Path("/sys/firmware/efi/efivars")
GLOBAL = "8be4df61-93ca-11d2-aa0d-00e098032b8c"
# Backslashes. In a path. On Linux. Because UEFI looked at fifty years of computing and picked the
# DOS way.
LOADER = "\\EFI\\BOOT\\BOOTX64.EFI"
WORK = Path("/run/install")


class Stop(Exception):
    pass


def run(*command, text=None):
    result = subprocess.run(command, input=text, capture_output=True, text=True)
    if result.returncode:
        raise Stop(f"{command[0]} failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout


# --- finding room ------------------------------------------------------------

def number(path):
    return int(Path(path).read_text())


def read_table(disk):
    """The partition table, or None if it is not a healthy GPT one."""
    result = subprocess.run(["sfdisk", "--json", f"/dev/{disk}"], capture_output=True, text=True)
    if result.returncode or result.stderr.strip():   # it warns there about damaged tables
        return None
    table = json.loads(result.stdout)["partitiontable"]
    return table if table["label"] == "gpt" else None


def is_blank(disk, size):
    """Whether a disk holds nothing at all where tables and filesystems leave their marks."""
    if list(Path(f"/sys/block/{disk}").glob(f"{disk}*/partition")):
        return False
    if subprocess.run(["blkid", f"/dev/{disk}"], capture_output=True, text=True).stdout.strip():
        return False
    with open(f"/dev/{disk}", "rb") as file:
        start = file.read(16 * MIB)
        file.seek(size - MIB)
        return not any(start) and not any(file.read(MIB))


# Free space is just the disk's way of saying 'guess'.
def gaps(table, sector):
    """Free stretches between partitions, as (start, size) in bytes, on whole megabytes."""
    taken = sorted((p["start"], p["start"] + p["size"]) for p in table.get("partitions", []))
    position, found = table["firstlba"], []
    for start, end in [*taken, (table["lastlba"] + 1, 0)]:
        first = -(-position * sector // MIB) * MIB
        last = start * sector // MIB * MIB
        if last - first >= SMALLEST:
            found.append((first, last - first))
        position = max(position, end)
    return found


def find_places():
    places = []
    for path in sorted(Path("/sys/block").iterdir()):
        disk = path.name
        if re.match(r"(loop|ram|zram|sr|fd|dm-|md)", disk) or number(path / "ro"):
            continue
        size, sector = number(path / "size") * 512, number(path / "queue/logical_block_size")
        try:
            model = (path / "device/model").read_text().strip()
        except OSError:
            model = ""
        about = {"disk": disk, "model": model, "sector": sector, "disk_size": size}
        table = read_table(disk)
        if table:
            places += [{**about, "start": start, "size": room, "table": table}
                       for start, room in gaps(table, sector)]
        elif size >= SMALLEST + 2 * MIB and is_blank(disk, size):
            places.append({**about, "start": MIB, "size": size // MIB * MIB - 2 * MIB, "table": None})
    return places


# --- questions ---------------------------------------------------------------

def choose_place():
    places = find_places()
    if not places:
        raise Stop(f"There is no free space of at least {SMALLEST // GIB} GB on any disk.\n"
                   "Make some first, for example by shrinking a drive in Windows' Disk Management.\n"
                   "Nothing was changed.")
    print("Debloat can go here:\n")
    for index, place in enumerate(places, 1):
        kind = "free space next to what is there" if place["table"] else "a completely empty disk"
        print(f"  {index}  {place['size'] / GIB:.0f} GB on {place['disk']}  {place['model']}  ({kind})")
    answer = input("\nWhich number? ").strip()
    if not answer.isdigit() or not 1 <= int(answer) <= len(places):
        raise Stop("Nothing was changed.")
    return places[int(answer) - 1]


def choose_account():
    used = {line.split(":")[0] for name in ("passwd", "group")
            for line in Path(f"/etc/{name}").read_text().splitlines()}
    while True:
        user = input("Your username: ").strip()
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", user):
            print("Use lowercase letters, numbers, - and _, starting with a letter.")
        elif user in used:
            print("That name is used by the system.")
        else:
            break
    while True:
        password = getpass.getpass("Password: ")
        if not password:
            print("The password cannot be empty.")
        elif password != getpass.getpass("Password again: "):
            print("Those did not match.")
        else:
            return user, password


# --- making the partitions ---------------------------------------------------

# This function is polite. It checks everything twice and puts the table back if anything smells
# wrong. Windows could never.
def add_partitions(place):
    """Add the two partitions, and make sure nothing else in the table changed."""
    disk, sector = f"/dev/{place['disk']}", place["sector"]
    if read_table(place["disk"]) != place["table"]:
        raise Stop("The disk changed in the meantime. Nothing was changed.")
    if not place["table"]:
        if not is_blank(place["disk"], place["disk_size"]):
            raise Stop("The disk is not empty any more. Nothing was changed.")
        run("sfdisk", "-q", "--no-reread", "--no-tell-kernel", disk, text="label: gpt\n")
    before = read_table(place["disk"])
    backup = run("sfdisk", "--dump", disk)

    start, middle, end = (n // sector for n in (
        place["start"], place["start"] + SYSTEM_SIZE, place["start"] + place["size"]))
    wanted = [(start, middle - start, EFI_TYPE), (middle, end - middle, LINUX_TYPE)]
    after = None
    try:
        run("sfdisk", "-q", "--append", "--no-reread", "--no-tell-kernel", "--wipe", "never",
            "--wipe-partitions", "never", disk, text="".join(
                f'start={first}, size={size}, type={kind}, name="{name}"\n'
                for (first, size, kind), name in zip(wanted, ("Debloat", "Debloat files"))))
        after = read_table(place["disk"])
    finally:
        old = before.get("partitions", [])
        now = after.get("partitions", []) if after else []
        new = [p for p in now if p not in old]
        if any(p not in now for p in old) or \
                sorted((p["start"], p["size"], p["type"]) for p in new) != wanted:
            run("sfdisk", "-q", "--no-reread", "--no-tell-kernel", "--wipe", "never", disk, text=backup)
            raise Stop("The partition table did not come out right, so the old one was put back.")
    new.sort(key=lambda p: p["start"])
    for part in new:
        part["number"] = int(re.search(r"\d+$", part["node"])[0])
        run("partx", "--add", "--nr", f"{part['number']}:{part['number']}", disk)
    # The table as it was, in case anyone ever needs it.
    return *new, backup


# --- filling them ------------------------------------------------------------

def disk_id(node):
    return re.search(r'\bUUID="([^"]+)"', run("blkid", node))[1]


def mount(node, name, *options):
    folder = WORK / name
    folder.mkdir(parents=True, exist_ok=True)
    run("mount", *options, node, str(folder))
    return folder


def copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    if not filecmp.cmp(source, target, shallow=False):
        raise Stop(f"{target.name} was not copied correctly.")


def fill_system(node, medium, data_id):
    target = mount(node, "system", "-t", "vfat")
    # This version goes in folder a. Folder b is for the next one.
    for name in ("debloat.sfs", "nvidia.sfs", "boot/kernel", "boot/debloat.img"):
        if name != "nvidia.sfs" or (medium / name).exists():
            copy(medium / name, target / "a" / Path(name).name)
    for name in ("boot/grub/grub.cfg", "boot/grub/boot.png", "boot/grub/fonts/unicode.pf2"):
        copy(medium / name, target / name)
    (target / "a/complete").write_text(f"{update.this_version()}\n")
    update.write_env(target, slot="a")
    copy(Path("/usr/lib/debloat/BOOTX64.EFI"), target / "EFI/BOOT/BOOTX64.EFI")
    (target / "boot/grub/disk.cfg").write_text(
        f'set disks="debloat.system={disk_id(node)} debloat.data={data_id}"\n')


def fill_data(node, user, password, backup, weekly, when):
    data = mount(node, "data", "-t", "ext4")
    # Through a pipe, so the password never shows in the list of running programs.
    secret = run("cryptpw", "-m", "sha512", "-P", "0", text=password + "\n").strip()
    if not secret.startswith("$6$"):
        raise Stop("The password could not be stored safely.")
    etc = data / "etc"
    etc.mkdir()

    def account_file(name, mode, extra):
        lines = [line for line in Path(f"/etc/{name}").read_text().splitlines()
                 if line.split(":")[0] not in ("guest", "root" if name == "shadow" else "")]
        lines = [re.sub(r"(?<=[:,])guest(,|$)", "", line).rstrip(",") for line in lines] \
            if name == "group" else lines
        path = etc / name
        path.touch(mode)
        path.chmod(mode)
        path.write_text("\n".join([*lines, *extra]) + "\n")

    account_file("passwd", 0o644, [f"{user}:x:1000:1000::/home/{user}:/bin/sh"])
    account_file("group", 0o644, [f"{user}:x:1000:"])
    # One password for both, so the first user can administer the computer with su.
    account_file("shadow", 0o600, [f"{name}:{secret}:20000:0:99999:7:::" for name in ("root", user)])
    home = data / "home" / user
    home.mkdir(parents=True)
    home.chmod(0o700)
    os.chown(home, 1000, 1000)
    (data / "root").mkdir(mode=0o700)
    (data / "root/partition-table-before-debloat.txt").write_text(backup)
    clock.save(*when, etc)
    update.choose(weekly, data / "updates")
    return vault.create(1000, password, data / "vault")


# --- the computer's own start list -------------------------------------------

def read_variable(name):
    try:
        return (FIRMWARE / f"{name}-{GLOBAL}").read_bytes()[4:]
    except FileNotFoundError:
        return b""


def write_variable(name, value):
    with open(FIRMWARE / f"{name}-{GLOBAL}", "wb", buffering=0) as file:
        file.write(struct.pack("<I", 7) + value)   # kept, for the firmware and the system


# Hand-packing binary structs into firmware variables, in UTF-16, with a magic 4-byte hat on top.
# Whoever designed this has never been happy, and wanted company.
def add_start_entry(part, first):
    """Add Debloat to the firmware's list, and start it once at the next restart."""
    taken = {int(p.name[4:8], 16) for p in FIRMWARE.glob(f"Boot[0-9A-F][0-9A-F][0-9A-F][0-9A-F]-{GLOBAL}")}
    slot = next(n for n in range(0x10000) if n not in taken)
    file_name = (LOADER + "\0").encode("utf-16-le")
    where = (struct.pack("<BBHIQQ", 4, 1, 42, part["number"], part["start"], part["size"])
             + uuid.UUID(part["uuid"]).bytes_le + b"\x02\x02"
             + struct.pack("<BBH", 4, 4, 4 + len(file_name)) + file_name + b"\x7f\xff\x04\x00")
    write_variable(f"Boot{slot:04X}", struct.pack("<IH", 1, len(where))
                   + "Debloat Linux\0".encode("utf-16-le") + where)
    slot = struct.pack("<H", slot)
    order = read_variable("BootOrder")
    write_variable("BootOrder", slot + order if first else order + slot)
    write_variable("BootNext", slot)


# --- all together ------------------------------------------------------------

def main():
    if os.geteuid():
        raise Stop("Run this as the administrator: type su first.")
    if " /data " in Path("/proc/mounts").read_text():
        raise Stop("This Debloat already keeps its files on a disk.")
    if not Path("/sys/firmware/efi").exists():
        raise Stop("Installing needs a computer that started in UEFI mode.")
    source = subprocess.run(["findfs", "LABEL=DEBLOAT"], capture_output=True, text=True).stdout.strip()
    if not source:
        raise Stop("The disc or stick Debloat started from is gone.")

    print("\nInstall Debloat. Nothing changes until you type install at the end.\n")
    place = choose_place()
    user, password = choose_account()
    first = input("Start Debloat by default when the computer turns on? (y/n) ").strip().lower() == "y"
    weekly = input("May Debloat ask once a week whether there is a new version? The update server then sees your\n"
                   "internet address. Either way, nothing is ever installed unless you say so. (y/n) "
                   ).strip().lower().startswith("y")
    when = clock.ask()
    print(f"\nDebloat will use {place['size'] / GIB:.0f} GB of free space on {place['disk']} "
          f"{place['model']}.\nWhatever was deleted from that space earlier can't be recovered afterwards.")
    count = len(place["table"].get("partitions", [])) if place["table"] else 0
    print(f"The {count} partition(s) already on that disk stay as they are.")
    if input("Type install to go ahead: ").strip() != "install":
        raise Stop("Nothing was changed.")

    try:
        medium = mount(source, "medium", "-o", "ro")
        print("Making room...")
        system, data, backup = add_partitions(place)
        # FAT32. Older than most of the people cursing at it. UEFI demands it, so here we are,
        # formatting like it's 1996. Rot in hell, 8.3 filenames.
        run("mkfs.vfat", "-n", "DEBLOATSYS", system["node"])
        # "encrypt" is for the vault, which keeps apps' sign-ins locked away.
        run("mke2fs", "-q", "-F", "-t", "ext4", "-O", "encrypt", "-L", "debloat-data", data["node"])
        print("Copying Debloat...")
        fill_system(system["node"], medium, disk_id(data["node"]))
        code = fill_data(data["node"], user, password, backup, weekly, when)
        os.sync()
    finally:
        for name in ("data", "system", "medium"):
            if (WORK / name).is_mount():
                subprocess.run(["umount", str(WORK / name)])
    print(f"\nYour recovery code: {code}\n"
          "Write it down. If you ever forget your password, only this code can bring back the\n"
          "sign-ins and settings of your apps.")
    if not FIRMWARE.is_mount():
        run("mount", "-t", "efivarfs", "efivarfs", str(FIRMWARE))
    try:
        add_start_entry(system, first)
    except OSError as error:
        raise Stop("Debloat is installed, but could not be added to this computer's start list "
                   f"({error}). Pick its disk in the start menu of your computer.") from None
    print(f"\nDone. This computer is yours, and Debloat works for you.\n"
          f"Restart, and Debloat starts from your disk. Log in as {user}.")
    if not first:
        print("After that one time, your computer starts what it always did. To start Debloat again,\n"
              "open the computer's own start menu as it turns on, and pick Debloat Linux.")


if __name__ == "__main__":
    try:
        main()
    except (Stop, OSError) as problem:
        sys.exit(f"\n{problem}")
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nStopped.")
