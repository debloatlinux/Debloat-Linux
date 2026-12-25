#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Install Debloat between two other systems on one virtual disk, then use it.

usage: test_install.py USB_FOLDER [nvme]
With nvme, the disk is an NVMe one with a gap in its partition numbers, as after deleting a system.
"""
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from test import PROMPT, Machine
from test_storage import PASSWORD, USER, Report, log_in, power_off, prepare

MIB = 1 << 20
SIZE = 16 * 1024                               # MiB. Sparse, so it takes little real space.
WINDOWS, STICK, FREE, OTHER = 1, 1025, 2049, 14 * 1024   # where each part starts, in MiB


def make_disk(folder, numbers):
    disk = Path(tempfile.mkdtemp()) / "disk.img"
    with disk.open("wb") as file:
        file.truncate(SIZE * MIB)
    subprocess.run(["/usr/sbin/sfdisk", "-q", str(disk)], text=True, check=True, input=(
        "label: gpt\n"
        f"{numbers[0]} : start={WINDOWS}MiB, size=1024MiB, type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7, name=\"Windows\"\n"
        f"{numbers[1]} : start={STICK}MiB, size=1024MiB, type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7, name=\"Stick\"\n"
        f"{numbers[2]} : start={OTHER}MiB, size=1024MiB, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4, name=\"Other\"\n"))
    with disk.open("r+b") as file:
        for start in (WINDOWS, OTHER):
            for offset in (start, start + 1022):    # the first and the last megabytes of each
                file.seek(offset * MIB)
                file.write(b"someone else's files " * 40000)
    place = f"{disk}@@{STICK}M"
    subprocess.run(["mformat", "-i", place, "-F", "-T", str(1024 * 2048), "-v", "DEBLOAT", "::"], check=True)
    subprocess.run(["mcopy", "-i", place, "-s", *map(str, Path(folder).iterdir()), "::/"], check=True)
    return disk


def others(disk):
    """Fingerprints of the other systems, and their lines in the partition table."""
    digest = hashlib.sha256()
    with disk.open("rb") as file:
        for start in (WINDOWS, OTHER):
            file.seek(start * MIB)
            for _ in range(1024):
                digest.update(file.read(MIB))
    parts = table(disk)
    return digest.hexdigest(), [p for p in parts if p.get("name") in ("Windows", "Stick", "Other")]


def table(disk):
    return json.loads(subprocess.run(["/usr/sbin/sfdisk", "--json", str(disk)], capture_output=True,
                                     text=True, check=True).stdout)["partitiontable"]["partitions"]


def start(disk, settings, device):
    return Machine(None, "uefi", "virtio-net-pci", False, None, None, 2048,
                   ("-drive", f"file={disk},format=raw,if=none,id=shared", "-device", device),
                   settings=settings)


def main(folder, nvme=False):
    report = Report("installing next to other systems")
    expect = report.expect
    disk = make_disk(folder, (1, 4, 5) if nvme else (1, 2, 3))
    name, device = ("nvme0n1", "nvme,drive=shared,serial=1") if nvme else ("sda", "ide-hd,drive=shared")
    before = others(disk)
    settings = disk.parent / "firmware-settings.fd"   # the firmware's memory, kept between starts
    machine = start(disk, settings, device)
    try:
        machine.wait_for("login: ", 60)
        machine.send("root")            # a guest session has no administrator password
        prepare(machine)
        machine.send("debloat-install")
        offer = machine.wait_for("Which number? ", 40)
        expect("offers only the free space", f"12 GB on {name}" in offer and "  2  " not in offer,
               [line for line in offer.splitlines() if " GB on " in line])
        machine.send("1")
        machine.wait_for("username: ", 10)
        machine.send(USER)
        for question in ("Password: ", "again: "):
            machine.wait_for(question, 10)
            machine.send(PASSWORD)
        machine.wait_for("(y/n) ", 10)
        machine.send("y")
        machine.wait_for("(y/n) ", 10)
        machine.send("n")
        machine.wait_for("City: ", 10)
        machine.send("")
        machine.wait_for("go ahead: ", 10)
        machine.send("no")
        answer = machine.wait_for(PROMPT, 20)
        expect("changes nothing without the word install",
               "Nothing was changed" in answer and len(table(disk)) == 3)

        machine.send("debloat-install")
        for question, reply in (("number? ", "1"), ("username: ", USER), ("Password: ", PASSWORD),
                                ("again: ", PASSWORD), ("(y/n) ", "y"), ("(y/n) ", "n"),
                                ("City: ", "new york"), ("Which is right? ", "2"), ("go ahead: ", "install")):
            machine.wait_for(question, 40)
            machine.send(reply)
        answer = machine.wait_for(PROMPT, 120)
        expect("installs, and gives a recovery code", "Done." in answer and "recovery code: " in answer, "" if "Done." in answer else answer.strip()[-600:])
        machine.send("poweroff")
        machine.process.wait(timeout=30)
        after = others(disk)
        expect("the other systems' files are unchanged", after[0] == before[0])
        expect("their partitions are unchanged", after[1] == before[1])
        expect("adds two partitions of its own", sorted(p["name"] for p in table(disk)) ==
               ["Debloat", "Debloat files", "Other", "Stick", "Windows"])

        for attempt in ("first", "second"):
            machine = start(disk, settings, device)
            machine.send("")
            log_in(machine)
            prepare(machine)
            line = machine.run("cat /proc/cmdline")
            expect(f"starts from the disk by itself, {attempt} time",
                   "debloat.system=" in line and "debloat.try" not in line, line[-110:])
            if attempt == "first":
                machine.run("echo 'still here' > note.txt")
                features = machine.run("grep ' /data ' /proc/mounts")
                expect("keeps files on its own partition", "ext4" in features, features)
                kept = machine.run("readlink /etc/localtime; cat /etc/clock").split()
                expect("remembers the city", kept == ["/usr/share/zoneinfo/America/New_York", "local"], kept)
                vault = machine.run("ls -ld /data/vault; ps | grep -c '[v]ault.py serve'")
                expect("the vault is running, and private", "drwx------" in vault and vault.endswith("1"), vault)
            else:
                expect("files survive a restart", (n := machine.run("cat note.txt")) == "still here", n)
            power_off(machine)
        expect("the other systems are still unchanged", others(disk) == before)
        end = next(p for p in table(disk) if p["name"] == "Debloat files")
        with disk.open("rb") as file:
            file.seek(end["start"] * 512 + 1024 + 0x60)     # which features the filesystem uses
            features = int.from_bytes(file.read(4), "little")
        expect("the disk is ready for the vault", features & 0x10000)
    except (AssertionError, OSError, StopIteration, subprocess.SubprocessError) as error:
        expect("run", False, error)
    finally:
        machine.process.kill()
        disk.unlink()
    return report


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3) or sys.argv[2:] not in ([], ["nvme"]):
        sys.exit(__doc__)
    result = main(sys.argv[1], len(sys.argv) == 3)
    print("\n".join(result.lines))
    sys.exit(not result.ok)
