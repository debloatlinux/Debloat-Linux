#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Test the vault: does an app keep its sign-ins, and does nobody else get them?

Downloads GNOME Calculator into a throwaway virtual disk.
usage: test_vault.py ISO
"""
import subprocess
import sys
import time

from test import PROMPT
from test_desktop import start_machine
from test_storage import GIB, PASSWORD, USER, Report, boot, log_in, new_disk, prepare

APP = "org.gnome.Calculator"
FOLDER = f"~/.var/app/{APP}"
# I hunted a security leak across an entire disk. The leak was me. I typed the secret into a
# shell, and the shell wrote it in its little diary.
SECRET = "pretend-sign-in-7f3a9"       # exists only inside the test disk
OPEN = f"WAYLAND_DISPLAY=wayland-0 debloat open {APP} 2>&1 | tail -n 2"


def close(machine):
    machine.run(f"flatpak kill {APP}")
    for _ in range(40):
        time.sleep(1)
        if "sign-in" not in machine.run(f"ls {FOLDER}/config 2>&1"):
            return


def main(iso):
    report, disk, machine = Report("the vault"), new_disk(size=8 * GIB), None
    expect = report.expect
    try:
        machine, _ = start_machine(iso, disk, None, "vault", 3072)
        code = machine.recovery_code
        expect("setup gives a recovery code", len(code) == 35, f"{len(code)} characters")
        machine.run(OPEN, 200)
        time.sleep(8)
        # Typed in two halves, because the shell saves every command in its history file.
        machine.run(f"echo {SECRET[:9]}''{SECRET[9:]} > {FOLDER}/config/sign-in; sync")
        read = machine.run(f"cat {FOLDER}/config/sign-in")
        expect("an open app can use its folder", read == SECRET, read[-200:])
        close(machine)
        names = machine.run(f"ls -a {FOLDER} | tail -n +3 | xargs")
        expect("it locks when the app closes", names and "config" not in names and "data" not in names, names[:80])
        denied = machine.run(f"cat {FOLDER}/* 2>&1 | head -n 2; touch {FOLDER}/x 2>&1")
        expect("a locked folder can't be read or written", SECRET not in denied and "key" in denied.lower(),
               denied[-120:])

        machine.run(f"debloat ghost {APP}", 60)
        gone = machine.run("debloat list", 30)
        machine.run(OPEN, 200)
        time.sleep(5)
        read = machine.run(f"cat {FOLDER}/config/sign-in")
        expect("sign-ins survive a re-ghost", "ghosts" in gone and read == SECRET, read[-200:])
        close(machine)

        place = f"$(readlink -f ~/.local/share/flatpak/app/{APP}/current/active)/files/bin/gnome-calculator"
        machine.run(f"f={place}; cp -p $f ~/real; cat ~/real > ~/fake; echo x >> ~/fake; chmod 755 ~/fake; mv ~/fake $f")
        answer = machine.run(OPEN, 60)
        locked = machine.run(f"cat {FOLDER}/config/sign-in 2>&1")
        expect("a tampered app is refused", "not the app Flathub signed" in answer and SECRET not in locked, answer[-160:])
        machine.run(f"mv ~/real {place}")
        machine.run(OPEN, 60)
        time.sleep(4)
        expect("the real one works again", SECRET in machine.run(f"cat {FOLDER}/config/sign-in 2>&1"))

        # Another program asking for the secrets directly.
        machine.run("printf '%s\\n' 'import json,socket' 's=socket.socket(1);s.connect(\"/run/vault.sock\")' "
                    "'s.sendall(b\"{\\\"do\\\": \\\"unlock\\\", \\\"uid\\\": 1000, \\\"password\\\": \\\"x\\\"}\\n\")' "
                    "'print(s.recv(999).decode())' > ask.py")
        answer = machine.run("python3 ask.py; cat /data/vault/* 2>&1")
        expect("others can't talk to the vault or read it",
               "Only for the system" in answer and "denied" in answer.lower(), answer[-160:])
        machine.send("su -c 'grep -l . /proc/[0-9]*/cmdline | wc -l; dmesg | grep -ci fscrypt; echo; "
                     f"printf \"{USER}:new password 5\\nroot:{PASSWORD}\\n\" | chpasswd -c sha512'")
        machine.wait_for("Password: ", 10)
        machine.send(PASSWORD)
        machine.wait_for(PROMPT, 15)
        memory = machine.run("ps -o rss,args | grep '[v]ault.py serve' | awk '{print $1}'")
        report.lines.append(f"INFO  memory the vault uses: {memory}")
        machine.run("sync")
        machine.process.kill()    # someone pulls the plug and takes the disk
        machine.process.wait()
        found = subprocess.run(["grep", "-a", "-o", "-E", f".{{0,60}}{SECRET}.{{0,40}}", str(disk)],
                               capture_output=True, text=True, errors="replace").stdout.splitlines()
        expect("the sign-in is nowhere on the disk in plain text", not found, found or "")

        machine = boot(iso, disk, "uefi")
        log_in(machine, "new password 5")
        machine.wait_for("recovery code: ", 20)
        machine.send("not the code")
        machine.wait_for("That is not it", 20)
        machine.wait_for("recovery code: ", 20)
        machine.send(code.lower())
        prepare(machine)
        machine.run(OPEN, 60)
        read = machine.run(f"cat {FOLDER}/config/sign-in 2>&1")
        expect("the recovery code opens it after a password change", read == SECRET, read[-200:])
        machine.send("exit")
        log_in(machine, "new password 5")
        prepare(machine)
        expect("the new password works from then on", True)
    except (AssertionError, OSError, subprocess.SubprocessError) as error:
        expect("run", False, error)
    finally:
        if machine:
            machine.process.kill()
        disk.unlink()
    return report


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    result = main(sys.argv[1])
    print("\n".join(result.lines))
    sys.exit(not result.ok)
