#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Start Debloat from a small partition on a disk shared with other systems.

The virtual computer resembles a real one: a SATA disk, USB keyboard and mouse,
and a graphics card Debloat has no driver for.
usage: test_try.py USB_FOLDER [SCREENSHOT_DIR]
"""
import hashlib
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from test import Machine
from test_desktop import Person
from test_storage import Report

MIB = 1 << 20
SIZE, START, LENGTH = 2048, 1024, 1000   # MiB: the disk, and the partition Debloat gets


def everything_else(disk):
    """A fingerprint of the whole disk apart from Debloat's partition."""
    digest = hashlib.sha256()
    with disk.open("rb") as file:
        digest.update(file.read(START * MIB))
        file.seek((START + LENGTH) * MIB)
        digest.update(file.read())
    return digest.hexdigest()


def make_disk(folder):
    disk = Path(tempfile.mkdtemp()) / "disk.img"
    with disk.open("wb") as file:
        file.truncate(SIZE * MIB)
    # Stand-ins for Windows and another Linux, on either side of Debloat.
    subprocess.run(["/usr/sbin/sfdisk", "-q", str(disk)], text=True, check=True, input=(
        "label: gpt\n"
        f"start=1MiB, size={START - 1}MiB, type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7\n"
        f"start={START}MiB, size={LENGTH}MiB, type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7\n"
        f"start={START + LENGTH}MiB, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4\n"))
    with disk.open("r+b") as file:
        for offset in (1, START + LENGTH):
            file.seek(offset * MIB)
            file.write(b"someone else's files " * 40000)
    place = f"{disk}@@{START}M"
    subprocess.run(["mformat", "-i", place, "-F", "-T", str(LENGTH * 2048), "-v", "DEBLOAT", "::"], check=True)
    subprocess.run(["mcopy", "-i", place, "-s", *map(str, Path(folder).iterdir()), "::/"], check=True)
    return disk, place


def main(folder, shots):
    report = Report("trying it from a partition")
    expect = report.expect
    disk, place = make_disk(folder)
    before = everything_else(disk)
    machine = Machine(None, "uefi", "e1000e", True, shots, None, 4096, (
        "-drive", f"file={disk},format=raw,if=none,id=shared", "-device", "ide-hd,drive=shared",
        "-vga", "none", "-device", "VGA,edid=on,xres=1920,yres=1080",
        "-device", "qemu-xhci", "-device", "usb-kbd", "-device", "usb-tablet",
        "-audiodev", "none,id=silent", "-device", "ich9-intel-hda", "-device", "hda-micro,audiodev=silent",
        *os.environ.get("TRY_EXTRA_DEVICES", "").split()))
    machine.name = "try"
    try:
        while not (machine.dir / "qmp").exists():
            time.sleep(0.05)
        person = Person(machine)
        # Nobody touches anything: it should reach the desktop by itself, and go online
        # even though the network only connects once the desktop is already waiting for it.
        time.sleep(18)
        machine.screenshot("0-offline")
        machine.monitor("set_link net0 on")
        time.sleep(15)
        machine.screenshot("1-desktop")
        person.press("ctrl-spc")
        time.sleep(1)
        machine.screenshot("1b-wallpaper")
        person.press("ctrl-spc")
        time.sleep(1)
        person.type("terminal\n")
        time.sleep(3)
        person.type("setup\n")
        time.sleep(2)
        machine.screenshot("2-setup")
        person.press("ctrl-spc")
        time.sleep(1)
        person.type("power off\n")
        machine.process.wait(timeout=25)
        expect("Power off works", machine.process.returncode == 0)

        text = subprocess.run(["mtype", "-i", place, "::/report.txt"], capture_output=True,
                              text=True, errors="replace").stdout
        if shots:
            (Path(shots) / "try-report.txt").write_text(text)
        expect("writes a hardware report", "## Kernel messages" in text, f"{len(text)} characters")
        expect("reaches the desktop by itself, as a guest",
               "debloat-desktop" in text and "menu.py" in text and "guest" in text)
        expect("draws without a graphics driver", "simple-framebuffer" in text or "simpledrm" in text)
        expect("the report covers sound and network", "alsa_output" in text and "10.0.2.15" in text)
        expect("loads the app list once the network connects", "catalog.json" in text)
        expect("no other part of the disk was changed", everything_else(disk) == before)
    except (AssertionError, OSError, subprocess.SubprocessError) as error:
        expect("run", False, error)
        try:
            machine.screenshot("failure")
        except OSError:
            pass
    finally:
        machine.process.kill()
        disk.unlink()
    return report


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    result = main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
    print("\n".join(result.lines))
    sys.exit(not result.ok)

