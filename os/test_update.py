#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Update an installed Debloat: with a good version, broken ones, and ones from an impostor.

Uses throwaway signing keys and a web server that only this computer can reach.
usage: test_update.py ISO BUILD_FOLDER [SCREENSHOT_DIR]
"""
import functools
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import release
from test import PROMPT, Machine
from test_desktop import Person, read_screen, sign_in
from test_storage import GIB, PASSWORD, USER, Report, log_in, new_disk, prepare


def new_key(folder, name):
    """A throwaway signing key, in a gpg folder of its own."""
    home = folder / name
    home.mkdir(mode=0o700)
    environment = {**os.environ, "GNUPGHOME": str(home)}
    subprocess.run(["gpg", "--batch", "--quiet", "--passphrase", "", "--quick-generate-key", name, "ed25519",
                    "sign", "never"], env=environment, check=True, capture_output=True)
    public = subprocess.run(["gpg", "--export", name], env=environment, check=True, capture_output=True).stdout
    return home, public


def publish(site, build, version, home, sfs, security=False):
    os.environ["GNUPGHOME"] = str(home)
    shutil.rmtree(site / str(version), ignore_errors=True)
    release.make({"debloat.sfs": sfs, "kernel": build / "iso/boot/kernel",
                  "debloat.img": build / "iso/boot/debloat.img"}, version, site, home.name,
                 [f"Something new in version {version}"], security)


class Server(http.server.ThreadingHTTPServer):
    def __init__(self, folder):
        self.asked = asked = []

        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, _, *arguments):
                asked.append(arguments[0])
        super().__init__(("127.0.0.1", 0), functools.partial(Handler, directory=folder))
        threading.Thread(target=self.serve_forever, daemon=True).start()


def main(iso, build, shots):
    report, folder = Report("updating Debloat"), Path(tempfile.mkdtemp())
    expect, build = report.expect, Path(build)
    disk, settings = new_disk(size=12 * GIB), folder / "firmware-settings.fd"
    (site := folder / "site").mkdir()
    server = Server(site)
    # Version 2 is this version with another number.
    tree = folder / "tree"
    subprocess.run(["cp", "-al", build / "root", tree], check=True)
    (tree / "usr/share/debloat/version").unlink()
    (tree / "usr/share/debloat/version").write_text("2\n")
    subprocess.run(["mksquashfs", tree, folder / "two.sfs", "-all-root", "-no-xattrs", "-comp", "zstd",
                    "-Xcompression-level", "2", "-quiet", "-no-progress"], check=True, stdout=subprocess.DEVNULL)
    (folder / "broken.sfs").write_bytes(os.urandom(4 << 20))
    ours, public = new_key(folder, "ours")
    impostor, _ = new_key(folder, "impostor")
    (site / "key").write_bytes(public)

    def start(medium=None):
        machine = Machine(medium, "uefi", "virtio-net-pci", False, shots, disk, 2048,
                          ("-vga", "none", "-device", "virtio-vga,xres=1280,yres=800",
                           "-device", "virtio-tablet-pci"), settings=settings)
        machine.name = "update"
        return machine

    def admin(command, seconds=20):
        machine.send(f"su -c '{command}'")
        machine.wait_for("Password: ", 10)
        machine.send(PASSWORD)
        return machine.wait_for(PROMPT, seconds)

    def about():
        return json.loads(machine.run("debloat-update"))

    def ask(action, seconds=90):
        """Ask for something the way the menu does, and wait until it is finished."""
        machine.run("rm -f ~/seen; cp /run/update.json ~/seen")
        machine.run(f"debloat-update {action}", seconds)
        end = time.time() + seconds
        while time.time() < end:
            time.sleep(1)
            if machine.run("[ /run/update.json -nt ~/seen ] && echo new") and \
                    (now := about())["status"] not in ("looking", "fetching"):
                return now
        raise AssertionError(f"{action} never finished: {about()}")

    def enter(seconds=90):
        log_in(machine)
        machine.wait_for(PROMPT, seconds)
        machine.run("stty cols 1000")

    def restart():
        machine.send("sync; power restart")
        time.sleep(3)
        machine.text = ""
        machine.wait_for("login: ", 90)
        machine.text = "login: "
        enter()

    machine = start(iso)
    try:
        prepare(machine)
        machine.send("debloat-install")
        for question, reply in (("number? ", "1"), ("username: ", USER), ("Password: ", PASSWORD),
                                ("again: ", PASSWORD), ("(y/n) ", "y"), ("(y/n) ", "n"), ("City: ", ""), ("go ahead: ", "install")):
            machine.wait_for(question, 40)
            machine.send(reply)
        done = machine.wait_for(PROMPT, 120)
        expect("installs", "Done." in done, "" if "Done." in done else done[-400:])
        machine.send("poweroff")
        machine.process.wait(timeout=30)

        machine = start()
        enter()
        machine.run("echo 'still here' > note.txt")
        expect("starts version 1, and says no to weekly looks is remembered",
               ((a := about())["version"], a["check"], a["notice"]) == (1, "never", False), a)
        expect("without a server it says so", "No update server" in (a := ask("check"))["problem"], a["problem"])
        address = f"http://10.0.2.2:{server.server_port}"
        admin(f"wget -q -O /etc/debloat/updates.gpg {address}/key; "
              f"echo \"server = {address}\" >> /etc/debloat/updates.conf")
        server.asked.clear()
        admin("python3 /usr/lib/debloat/update.py weekly")
        expect("nothing is asked of the server when that was not allowed", not server.asked, server.asked)

        publish(site, build, 2, impostor, folder / "two.sfs")
        a = ask("check")
        expect("an update signed by someone else is refused",
               "without the right signature" in (a["problem"] or "") and not a["notice"] and not a["release"], a["problem"])
        publish(site, build, 2, ours, folder / "two.sfs")
        text = (site / "release.json").read_text()
        (site / "release.json").write_text(text.replace("Something new", "Something evil"))
        a = ask("check")
        expect("a changed description is refused", "without the right signature" in (a["problem"] or ""), a["problem"])
        (site / "release.json").write_text(text)
        a = ask("check")
        expect("a real one is offered, and nothing is downloaded yet",
               a["notice"] and a["release"]["version"] == 2 and not any("/2/" in line for line in server.asked), a)
        quiet = ask("later")["notice"]
        machine.run("sleep 1")
        admin("sed -i s/quiet_until/quiet_before/ /data/updates/state.json")
        expect("not now keeps it quiet, and so does skip", (quiet, ask("check")["notice"], ask("skip")["notice"]) ==
               (False, True, False))
        admin("sed -i s/skip/skipped_before/ /data/updates/state.json")

        file = site / "2/debloat.sfs"
        with file.open("r+b") as changed:
            changed.seek(5 << 20)
            byte = changed.read(1)
            changed.seek(5 << 20)
            changed.write(bytes([byte[0] ^ 1]))
        a = ask("fetch")
        expect("a file with one changed bit is thrown away", "damaged or changed" in (a["problem"] or "") and
               a["status"] == "idle", a["problem"])
        with file.open("r+b") as changed:
            changed.seek(5 << 20)
            changed.write(byte)
        restart()
        expect("this version still starts after that", ((a := about())["version"], a["went_back"] if "went_back" in a else None)
               == (1, None), a)

        server.asked.clear()
        a = ask("fetch")
        fetched = [line for line in server.asked if "/2/" in line]
        expect("the real one downloads, but only what changed", a["status"] == "waiting" and
               len(fetched) == 1 and "debloat.sfs" in fetched[0], fetched)
        restart()
        line = machine.run("cat /proc/cmdline")
        expect("the next start tries version 2", about()["version"] == 2 and "debloat.trial" in line, line[-120:])
        person = Person(machine)
        time.sleep(1)
        sign_in(machine, person)
        for _ in range(45):
            time.sleep(1)
            if machine.run("[ -e /run/update-trial ] || echo kept"):
                break
        expect("a working desktop is what makes it stay", machine.run("[ -e /run/update-trial ] || echo kept") == "kept")
        restart()
        line = machine.run("cat /proc/cmdline")
        expect("then it is the one that starts", (a := about())["version"] == 2 and "debloat.trial" not in line, a)
        time.sleep(2)
        screen = read_screen(machine)
        expect("the ghost says so at the login", "This is Debloat 2 now." in screen)
        machine.screenshot("1-updated")

        publish(site, build, 1, ours, build / "iso/debloat.sfs")
        a = ask("check")
        expect("an old version is never offered as an update", not a["notice"] and not a["release"], a)
        publish(site, build, 3, ours, folder / "broken.sfs", True)
        a = ask("check")
        expect("version 3 is offered", a["notice"] and a["release"]["security"], a)
        sign_in(machine, person)
        time.sleep(9)
        machine.screenshot("2-notice")
        person.type("update deb\n")
        time.sleep(2)
        machine.screenshot("3-panel")
        ask("fetch")
        machine.screenshot("4-waiting")
        restart()   # it can't start, so this is two restarts
        a = about()
        expect("a version that can't start is undone by itself", a["version"] == 2 and a["went_back"] == 3, a)
        time.sleep(2)
        expect("the ghost explains it", "so I put your old version back." in read_screen(machine))
        machine.screenshot("5-went-back")
        expect("and it isn't offered again", not a["notice"] and not ask("check")["notice"])

        # Fetching version 3 replaced version 1, so fetch a healthy version 4 to go back from.
        subprocess.run(["cp", folder / "two.sfs", folder / "four.sfs"], check=True)
        publish(site, build, 4, ours, folder / "four.sfs")
        ask("check")
        ask("fetch")
        a = ask("cancel")
        restart()
        expect("a cancelled update does not start", "debloat.trial" not in machine.run("cat /proc/cmdline"), a["status"])
        ask("back")
        slot = machine.run("grep -o 'slot=[ab]' /proc/cmdline")
        restart()
        after = machine.run("grep -o 'slot=[ab]' /proc/cmdline")
        expect("switching to the other version works", slot != after, f"{slot} -> {after}")
        machine.process.kill()   # someone pulls the plug before it proved itself
        machine.process.wait()
        machine = start()
        enter()
        expect("turning off at the login doesn't count against it",
               machine.run("grep -o 'slot=[ab]' /proc/cmdline") == after)
        expect("files survive all of it", (n := machine.run("cat note.txt")) == "still here", n)
    except (AssertionError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        expect("run", False, f"{type(error).__name__}: {error}")
        try:
            report.lines.append("INFO  update log: " + machine.run("cat /proc/cmdline /run/update.log; debloat-update")[-1500:])
            machine.screenshot("failure")
        except (AssertionError, OSError):
            pass
    finally:
        machine.process.kill()
        server.shutdown()
        for home in (ours, impostor):
            subprocess.run(["gpgconf", "--homedir", home, "--kill", "all"], capture_output=True)
        shutil.rmtree(folder, ignore_errors=True)
        disk.unlink()
    return report


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    result = main(*sys.argv[1:3], sys.argv[3] if len(sys.argv) == 4 else None)
    print("\n".join(result.lines))
    sys.exit(not result.ok)
