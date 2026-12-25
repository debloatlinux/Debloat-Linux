#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Boot the Debloat ISO in QEMU under BIOS and UEFI, and check it over the serial port.

usage: test.py ISO [SCREENSHOT_DIR]
"""
import atexit
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Virtual disks go on the real disk. /tmp is often kept in memory, and a few disks full of apps
# there use up what the virtual machines need.
# /tmp is made of MEMORY. The virtual disks were in memory. The virtual machines were in memory.
# Linux ran out, murdered a VM in cold blood, and left me debugging a vault that had done NOTHING
# WRONG.
tempfile.tempdir = tempfile.mkdtemp(prefix="debloat-test-", dir="/var/tmp")
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

PROMPT = " > "
OVMF = "/usr/share/OVMF/OVMF_CODE_4M.fd"
OVMF_VARS = "/usr/share/OVMF/OVMF_VARS_4M.fd"


class Machine:
    def __init__(self, iso, firmware, nic, unplugged, shots, disk=None, memory=512, extra=(), settings=None):
        self.name, self.shots = f"{firmware}-{nic}", shots
        self.dir = Path(tempfile.mkdtemp())
        self.text = ""
        command = ["qemu-system-x86_64", "-machine", "q35,accel=kvm:tcg", "-cpu", "max",
                   "-m", str(memory), "-smp", "2", "-display", "none",
                   "-nic", "none" if nic == "none" else f"user,model={nic},id=net0", "-serial", "stdio",
                   "-monitor", f"unix:{self.dir}/monitor,server,nowait",
                   "-qmp", f"unix:{self.dir}/qmp,server,nowait", *extra]
        if iso:
            command += ["-cdrom", iso, "-boot", "d"]
        if disk:
            command += ["-drive", f"file={disk},format=raw,if=virtio"]
        if firmware == "uefi":
            settings = Path(settings or self.dir / "vars.fd")   # what the firmware remembers
            if not settings.exists():
                settings.write_bytes(Path(OVMF_VARS).read_bytes())
            command += ["-drive", f"if=pflash,format=raw,readonly=on,file={OVMF}",
                        "-drive", f"if=pflash,format=raw,file={settings}"]
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT)
        if unplugged:
            while not (self.dir / "monitor").exists():
                time.sleep(0.05)
            self.monitor("set_link net0 off")

    def wait_for(self, wanted, timeout):
        """Return the output up to and including `wanted`, and consume it."""
        end = time.time() + timeout
        while wanted not in self.text:
            ready, _, _ = select.select([self.process.stdout], [], [], max(0, end - time.time()))
            data = os.read(self.process.stdout.fileno(), 65536) if ready else b""
            if not data:
                raise AssertionError(f"never saw {wanted!r}; last output:\n{self.text[-1500:]}")
            self.text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "",
                               self.text + data.decode(errors="replace"))
        found, self.text = self.text.split(wanted, 1)
        return found + wanted

    def send(self, text):
        self.process.stdin.write(text.encode() + b"\n")
        self.process.stdin.flush()

    def run(self, command, timeout=15):
        self.send(command)
        self.wait_for("\n", timeout)  # the echoed command
        output = self.wait_for(PROMPT, timeout)
        return output[:output.rfind("\n") + 1].replace("\r", "").strip()  # drop the prompt line

    def monitor(self, command):
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(f"{self.dir}/monitor")
            connection.sendall(command.encode() + b"\n")
            time.sleep(1)

    def dump_screen(self, kind):
        path = self.dir / f"shot.{kind}"
        self.monitor(f"screendump {path} -f {kind}")
        return path.read_bytes()

    def screenshot(self, name):
        if self.shots:
            (Path(self.shots) / f"{self.name}-{name}.png").write_bytes(self.dump_screen("png"))

    def lit_pixels(self):
        """Count non-black pixels in the left and right halves of the screen."""
        _, size, _, pixels = self.dump_screen("ppm").split(b"\n", 3)
        width = int(size.split()[0])
        halves = [0, 0]
        for i in range(0, len(pixels), 3):
            if any(pixels[i:i + 3]):
                halves[(i // 3) % width >= width // 2] += 1
        return halves


def check(iso, firmware, nic, unplugged, shots):
    lines = [f"== {firmware}, network card: {nic}{', cable plugged in late' * unplugged}"]
    ok = True

    def expect(label, condition, detail):
        nonlocal ok
        ok &= bool(condition)
        lines.append(f"{'PASS' if condition else 'FAIL'}  {label}: {detail}")

    started = time.time()
    machine = Machine(iso, firmware, nic, unplugged, shots)
    try:
        # The boot menu waits 3 seconds; catch it on screen.
        time.sleep(2.5 if firmware == "bios" else 5)
        machine.screenshot("menu")
        machine.wait_for(PROMPT, 60)
        expect("boots to a prompt", True, f"{time.time() - started:.0f}s including the menu")
        machine.run("stty cols 1000")  # so long commands do not wrap in the echo
        kernel = machine.run("uname -r")
        expect("our kernel", kernel.endswith("-debloat"), kernel)
        expect("our init is process 1", (name := machine.run("cat /proc/1/comm")) == "init", name)
        expect("hostname", (host := machine.run("hostname")) == "debloat", host)
        efi = machine.run("test -d /sys/firmware/efi && echo uefi || echo bios")
        expect("firmware", efi == firmware, efi)
        failed = machine.run("for m in /proc /sys /dev /dev/pts /dev/shm /run /tmp; do "
                             "grep -q \" $m \" /proc/mounts || echo $m; done")
        expect("filesystems mounted", not failed, failed or "all")
        if unplugged:
            time.sleep(12)  # let the first round of requests fail
            address = machine.run("ip -4 -o addr show scope global")
            expect("no address without a cable", not address, address or "none")
            machine.monitor("set_link net0 on")
        if nic != "none":
            # QEMU's built-in network always hands out 10.0.2.15.
            waited = machine.run("n=0; until [ -s /etc/resolv.conf ] || [ $n = 40 ]; do "
                                 "sleep 1; n=$((n+1)); done; echo $n", 50)
            address = machine.run("ip -4 -o addr show scope global | awk '{print $2, $4}'")
            if unplugged:
                expect("asks again soon after the cable is plugged in", int(waited) <= 6, f"{waited}s")
            expect("gets an address", "10.0.2.15/24" in address, f"{address} (+{waited}s)")
            route = machine.run("ip route | grep ^default")
            expect("default route", "via 10.0.2.2" in route, route)
            http = machine.run("wget -T 15 -qO- http://example.com | grep -c 'Example Domain'", 40)
            expect("name lookup and HTTP", http.isdigit() and int(http) > 0, http)
            flathub = machine.run("python3 -c 'import urllib.request as u; print(u.urlopen("
                                  "\"https://dl.flathub.org/repo/flathub.flatpakrepo\")"
                                  ".read().decode())' | grep ^Url=", 40)
            expect("reaches Flathub with a verified certificate", flathub == "Url=https://dl.flathub.org/repo/", flathub)
        before = machine.run("echo $$")
        machine.process.stdin.write(b"exit\n")
        machine.process.stdin.flush()
        machine.wait_for("D E B L O A T", 15)
        machine.wait_for(PROMPT, 15)
        machine.run("stty cols 1000")  # closing the terminal reset it
        after =machine.run("echo $$")
        expect("shell comes back after exit", before != after, f"{before} -> {after}")
        zombies = machine.run("for i in 1 2 3; do (sleep 0 &); done; sleep 2; ps -o stat | grep -c Z")
        expect("orphans are cleaned up", zombies == "0", f"{zombies} zombies")
        lines.append("INFO  memory: " + machine.run("free -m | awk '/^Mem/ {print $3\" MB used\"}'"))
        errors = machine.run("dmesg -r | grep -E '^<[0-3]>' | head -n 5")
        lines.append("INFO  kernel errors: " + (errors or "none"))
        # The welcome text only covers the left side. A wrong pixel format smears it across.
        left, right = machine.lit_pixels()
        expect("screen draws correctly", left > 500 and right == 0,
               f"{left} lit pixels on the left, {right} on the right")
        machine.screenshot("prompt")
        machine.process.stdin.write(b"poweroff\n")
        machine.process.stdin.flush()
        machine.process.wait(timeout=20)
        expect("powers off", machine.process.returncode == 0, "clean exit")
    except (AssertionError, OSError, subprocess.TimeoutExpired) as error:
        expect("run", False, error)
    finally:
        machine.process.kill()
    return ok, "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    folder = sys.argv[2] if len(sys.argv) > 2 else None
    with ThreadPoolExecutor() as pool:
        results = list(pool.map(lambda setup: check(sys.argv[1], *setup, folder), (
            ("bios", "virtio-net-pci", False), ("uefi", "e1000e", False),
            ("uefi", "igb", True), ("bios", "none", False))))
    print("\n".join(text for _, text in results))
    sys.exit(not all(ok for ok, _ in results))

