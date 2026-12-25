#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Test accounts and saved storage, using throwaway virtual disk files.

usage: test_storage.py ISO
"""
import hashlib
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from test import PROMPT, Machine

USER, PASSWORD = "tester", "correct horse: 9"   # exists only inside the test disks
GIB = 1 << 30


class Report:
    def __init__(self, title):
        self.lines, self.ok = [f"== {title}"], True

    def expect(self, label, condition, detail=""):
        self.ok &= bool(condition)
        self.lines.append(f"{'PASS' if condition else 'FAIL'}  {label}{': ' if detail else ''}{detail}")


def new_disk(contents=b"", offset=0, size=GIB):
    path = Path(tempfile.mkdtemp()) / "disk.img"
    with path.open("wb") as file:
        file.truncate(size)
        file.seek(offset)
        file.write(contents)
    return path


def boot(iso, disk, firmware="bios"):
    return Machine(iso, firmware, "none", False, None, disk)


def log_in(machine, password=PASSWORD):
    machine.wait_for("login: ", 40)
    machine.send(USER)
    machine.wait_for("Password: ", 10)
    machine.send(password)


def prepare(machine):
    """Wait for the prompt, then widen the terminal so commands do not wrap."""
    machine.wait_for(PROMPT, 40)
    machine.run("stty cols 1000")


def power_off(machine):
    machine.send("su -c poweroff")
    machine.wait_for("Password: ", 10)
    machine.send(PASSWORD)
    machine.process.wait(timeout=20)


def saving(iso):
    report, disk = Report("accounts and saving"), new_disk()
    expect = report.expect
    machine = boot(iso, disk)
    try:
        prepare(machine)
        machine.send("setup")
        listing = machine.wait_for("keep your files? ", 20)
        expect("setup offers the empty disk", "vda  1024 MB" in listing and "empty" in listing)
        machine.send("vda")
        machine.wait_for("username: ", 10)
        machine.send("Bad Name")
        machine.wait_for("Use lowercase", 10)
        machine.wait_for("username: ", 10)
        machine.send(USER)
        done = ""
        for answer in (PASSWORD, "different", PASSWORD, PASSWORD):
            done += machine.wait_for(": ", 10)
            machine.send(answer)
        machine.wait_for("(y/n) ", 10)
        machine.send("n")
        machine.wait_for("City: ", 10)
        machine.send("")
        done += machine.wait_for(PROMPT, 40)
        expect("setup finishes", "Done." in done and "did not match" in done,
               "" if "Done." in done else done.strip())
        machine.send("exit")
        log_in(machine, "wrong password")
        machine.wait_for("incorrect", 15)
        expect("wrong password is refused", True)
        log_in(machine)
        prepare(machine)
        expect("right password works", (who := machine.run("id -un")) == USER, who)
        machine.run("echo 'still here' > note.txt")
        denied = machine.run("cat /etc/shadow; touch /etc/x; echo test >> /etc/passwd; ls /root")
        expect("normal users cannot touch the system", denied.lower().count("denied") == 4,
               f"{denied.lower().count('denied')} of 4 attempts denied")
        machine.send("su")
        machine.wait_for("Password: ", 10)
        machine.send(PASSWORD)
        machine.wait_for(PROMPT, 10)
        admin = machine.run("id -u; echo changed-name > /etc/hostname; grep -c '^root:[$]6[$]' /etc/shadow")
        expect("su gives administrator access, passwords use SHA-512", admin.split() == ["0", "1"], admin)
        # Make this look like a disk from before the message bus account existed.
        machine.run("sed -i /^messagebus:/d /etc/passwd /etc/shadow /etc/group")
        machine.run("exit")
        power_off(machine)
        state = subprocess.run(["/usr/sbin/dumpe2fs", "-h", disk], capture_output=True, text=True).stdout
        clean = "needs_recovery" not in state and "has_journal" in state
        expect("disk is closed cleanly at power off", clean)

        machine = boot(iso, disk, "uefi")
        log_in(machine)
        prepare(machine)
        note = machine.run("cat note.txt")
        expect("file survives a restart", note == "still here", note)
        expect("settings survive a restart", (h := machine.run("hostname")) == "changed-name", h)
        merged = machine.run("grep -c ^messagebus: /etc/passwd; grep -c ^tester: /etc/passwd; "
                             "ps | grep -c '[d]bus-daemon --system'")
        expect("older data disks get new system accounts", merged.split() == ["1", "1", "1"],
               merged.split())
        machine.run("echo 'saved before the crash' > crash.txt; sync")
        machine.process.kill()   # like pulling the plug
        machine.process.wait()

        machine = boot(iso, disk)
        log_in(machine)
        prepare(machine)
        crash = machine.run("cat crash.txt note.txt").split("\n")
        expect("files survive a power cut", crash == ["saved before the crash", "still here"], crash)
        power_off(machine)
    except (AssertionError, OSError, subprocess.TimeoutExpired) as error:
        expect("run", False, error)
    finally:
        machine.process.kill()
    return report


def refusing(iso, title, disk):
    """setup must not change a disk that already holds something."""
    report = Report(f"disk safety: {title}")

    def digest():
        with disk.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest()

    before = digest()
    machine = boot(iso, disk)
    try:
        prepare(machine)
        answer = machine.run("setup", 30)
        report.expect("setup refuses it", "no empty disk" in answer, answer.split("\n")[-2].strip())
        machine.send("poweroff")
        machine.process.wait(timeout=20)
        report.expect("disk is unchanged", digest() == before)
    except (AssertionError, OSError, IndexError, subprocess.TimeoutExpired) as error:
        report.expect("run", False, error)
    finally:
        machine.process.kill()
    return report


def partitioned_disk():
    # One NTFS-type partition, like a small Windows drive.
    entry = bytes([0, 0, 2, 0, 7, 0, 0, 0]) + (2048).to_bytes(4, "little") + (1 << 20).to_bytes(4, "little")
    return new_disk(entry.ljust(64, b"\0") + b"\x55\xaa", 446)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    iso = sys.argv[1]
    with ThreadPoolExecutor() as pool:
        jobs = [pool.submit(saving, iso),
                pool.submit(refusing, iso, "Windows-style partitions", partitioned_disk()),
                pool.submit(refusing, iso, "unknown data near the end", new_disk(b"keep me", GIB - 4096))]
        reports = [job.result() for job in jobs]
    print("\n".join("\n".join(report.lines) for report in reports))
    sys.exit(not all(report.ok for report in reports))
