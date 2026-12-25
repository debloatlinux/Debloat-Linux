#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Use the Debloat desktop the way a person would: type, click, drag, open Discord.

Downloads Discord and its runtime into a throwaway virtual disk.
usage: test_desktop.py ISO [SCREENSHOT_DIR]
"""
import json
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

from test import PROMPT, Machine
from test_sound import MAKE_TONE, RAW, Room
from test_storage import GIB, PASSWORD, USER, Report, log_in, new_disk, prepare

KEYS = {" ": "spc", "\n": "ret", ":": "shift-semicolon", "-": "minus", ".": "dot"}
STATE = ("kill -USR1 $(pidof debloat-desktop) && sleep 0.5 && "
         "awk '/^STATE/ {b=\"\"} {b=b $0 \"\\n\"} END {printf \"%s\", b}' /run/user/1000/desktop.log")


class Person:
    """Hands on the virtual machine's keyboard and mouse."""

    def __init__(self, machine):
        self.connection = socket.socket(socket.AF_UNIX)
        self.connection.connect(f"{machine.dir}/qmp")
        self.replies = self.connection.makefile()
        self.replies.readline()
        self.command("qmp_capabilities")
        self.width, self.height = 1280, 800

    def command(self, name, **arguments):
        self.connection.sendall(json.dumps({"execute": name, "arguments": arguments}).encode())
        while "event" in (reply := json.loads(self.replies.readline())):
            pass
        if "error" in reply:
            raise AssertionError(f"{name}: {reply['error']}")

    def press(self, combination):
        """Press keys together, for example meta_l-ret."""
        self.command("send-key", keys=[{"type": "qcode", "data": k} for k in combination.split("-")],
                     **{"hold-time": 40})
        time.sleep(0.12)

    def type(self, text):
        for letter in text:
            self.press(KEYS.get(letter, letter))

    def point(self, x, y):
        self.command("input-send-event", events=[
            {"type": "abs", "data": {"axis": axis, "value": int(value * 32767 / size)}}
            for axis, value, size in (("x", x, self.width), ("y", y, self.height))])
        time.sleep(0.05)

    def button(self, down, which="left"):
        self.command("input-send-event",
                     events=[{"type": "btn", "data": {"button": which, "down": down}}])
        time.sleep(0.05)

    def drag(self, start, end):
        self.point(*start)
        self.button(True)
        for step in range(1, 11):
            self.point(*(a + (b - a) * step / 10 for a, b in zip(start, end)))
        self.button(False)
        time.sleep(0.6)


def look(machine):
    """The desktop's own account of its windows."""
    text = machine.run(STATE)
    head = re.search(r"STATE workspace=(\d) menu=(\w+) windows=(\d+) volume=(\w+) notice=(\w+)", text)
    if not head:
        raise AssertionError("the desktop did not answer: " + text[-1500:])
    windows = [{"box": tuple(map(int, re.split("[,x]", w[0]))), "fill": int(w[1]),
                "focused": "focused" in w[2], "id": w[3]}
               for w in re.findall(r"box=(\S+) fill=(\d)(.*?) id=(.*)", text)]
    return {"menu": head[2], "workspace": int(head[1]), "windows": windows,
            "volume": head[4], "notice": head[5]}


def wait_until(machine, condition, seconds, what):
    end = time.time() + seconds
    while not condition(state := look(machine)):
        if time.time() > end:
            raise AssertionError(f"never saw {what}; last: {state}")
        time.sleep(1)
    return state


def start_machine(iso, disk, shots, name, memory, extra=()):
    """Set up a new computer, log in on its screen, and watch over the serial port."""
    machine = Machine(iso, "uefi", "virtio-net-pci", False, shots, disk, memory,
                      ("-vga", "none", "-device", "virtio-vga,xres=1280,yres=800",
                       "-device", "virtio-tablet-pci", *extra))
    machine.name = name
    try:
        ready = time.time() + 10
        while not (machine.dir / "qmp").exists() and time.time() < ready:
            time.sleep(0.05)
        person = Person(machine)
        prepare(machine)
        machine.send("setup")
        for question, answer in (("keep your files? ", "vda"), ("username: ", USER),
                                 ("Password: ", PASSWORD), ("again: ", PASSWORD), ("(y/n) ", "n"),
                                 ("City: ", "berlin"), ("Which is right? ", "1")):
            machine.wait_for(question, 20)
            machine.send(answer)
        said = machine.wait_for("Done.", 60)
        machine.recovery_code = said.partition("recovery code: ")[2].split()[0]
        machine.wait_for(PROMPT, 10)
        machine.send("exit")
        log_in(machine)   # over the serial port, to watch from
        prepare(machine)

        # On the real screen: leave the setup shell, then log in.
        person.type("exit\n")
        time.sleep(3)
        if name == "desktop":
            machine.greeting = read_screen(machine)
            machine.screenshot("0-login")
            person.type("starsx")
            person.press("backspace")
            machine.screenshot("0-login-stars")
            time.sleep(2)   # the ones in the sky go out again
            machine.typing = read_screen(machine)
            person.press("ctrl-u")
            for answer in ("\n", USER + "\n", "wrong\n"):   # as someone else, by name
                person.type(answer)
                time.sleep(1)
            machine.refusal = read_screen(machine)
            machine.screenshot("0-login-wrong")
            time.sleep(4)
        machine.login_took = sign_in(machine, person)
    except BaseException:
        machine.process.kill()
        raise
    return machine, person


def read_screen(machine, console=1):
    """The letters on a console, which only the administrator may read."""
    machine.send(f"su -c 'cat /dev/vcs{console}; echo; echo END-OF-\"\"SCREEN'")
    machine.wait_for("Password: ", 10)
    machine.send(PASSWORD)
    text = machine.wait_for("END-OF-SCREEN", 10)
    machine.wait_for(PROMPT, 10)
    return text


def sign_in(machine, person):
    """Log in on the screen, which knows who the only person is, and return how long the
    desktop took to be ready."""
    person.type(PASSWORD + "\n")
    started = time.time()
    for _ in range(20):
        time.sleep(0.5)
        # Asking for its windows would end a desktop that isn't listening yet.
        if machine.run("pidof debloat-desktop && grep 'graphics card' /run/user/1000/desktop.log"):
            break
    wait_until(machine, lambda s: s["menu"] == "shown", 30, "the menu")
    return time.time() - started


def main(iso, shots):
    report, disk, room, machine = Report("desktop"), new_disk(size=8 * GIB), Room(), None
    expect = report.expect
    try:
        machine, person = start_machine(iso, disk, shots, "desktop", 3072, room.hardware)
        expect("the ghost greets the only person by name", f"Hi, {USER}!" in machine.greeting
               and "%%%%%%%%%#####   #***+=-::" in machine.greeting)
        expect("typing shows stars, and never the password", "Password: ***** " in machine.typing
               and "stars" not in machine.typing and machine.typing.count(" * ") <= 1)
        expect("the ghost refuses a wrong password", "Nope, that's not it." in machine.refusal
               and " x " in machine.refusal)
        welcome = read_screen(machine)   # still there, behind the desktop
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "debloat"))
        from greeter import in_big
        expect("big letters welcome you by name on the way to the desktop",
               all(line.strip() in welcome for line in in_big("welcome back") + in_big(USER))
               and "This computer is yours." in welcome)
        expect("logging in opens the desktop with search ready", True, f"{machine.login_took:.0f}s")
        time.sleep(8)   # catalog and icons
        machine.screenshot("1-home")

        person.press("meta_l")
        time.sleep(0.4)
        hidden = look(machine)["menu"]
        machine.screenshot("2-empty")
        _, size, _, pixels = machine.dump_screen("ppm").split(b"\n", 3)
        width = int(size.split()[0])
        # How blue the wave on the right is, next to the night sky on the left.
        left, right = (sum(sum(pixels[(y * width + x) * 3 + 2:][:180 * 3:3]) for y in range(300, 600)) // 54000
                       for x in (0, 1080))
        expect("the wallpaper is shown", right > 40 and right > 1.5 * left,
               f"{left} on the left, {right} on the right")
        person.press("meta_l")
        time.sleep(0.4)
        shown = look(machine)["menu"]
        person.press("esc")
        time.sleep(0.4)
        expect("Super and Escape show and hide search",
               (hidden, shown, look(machine)["menu"]) == ("hidden", "shown", "hidden"))
        person.press("ctrl-spc")
        time.sleep(0.4)
        shown = look(machine)["menu"]
        person.press("ctrl-spc")
        person.point(60, 60)
        person.button(True)
        person.button(False)
        time.sleep(0.4)
        clicked = look(machine)["menu"]
        person.press("esc")
        time.sleep(0.4)
        expect("so do Ctrl+Space and clicking the background",
               (shown, clicked, look(machine)["menu"]) == ("shown", "shown", "hidden"))

        person.press("meta_l-t")
        time.sleep(1)
        opened = look(machine)["menu"]
        machine.screenshot("2-themes")
        person.press("meta_l-t")
        time.sleep(0.5)
        expect("Super+T opens and closes the theme menu", (opened, look(machine)["menu"]) == ("shown", "hidden"))

        def pick(x):
            """Click a theme, and count the red dots on the wallpaper it leaves behind."""
            person.press("meta_l-t")
            time.sleep(0.8)
            person.point(x, 250)
            person.button(True)
            person.button(False)
            time.sleep(0.8)
            machine.screenshot(f"2-theme-{x}")
            person.press("esc")
            time.sleep(0.6)
            pixels = machine.dump_screen("ppm").split(b"\n", 3)[3]
            return machine.run("cat /run/user/1000/theme; cat ~/.config/debloat/theme").split(), sum(
                r > 180 and g < 110 for r, g in zip(pixels[::3], pixels[1::3]))
        before, festive, after = pick(450), pick(830), pick(450)
        expect("Christmas can be picked, and put away again", before == after == (["standard"] * 2, 0) and
               festive[0] == ["christmas"] * 2 and festive[1] > 500, f"{before} {festive} {after}")

        person.press("meta_l")
        person.type("terminal\n")
        wait_until(machine, lambda s: len(s["windows"]) == 1, 10, "a terminal")
        person.press("meta_l-ret")
        state = wait_until(machine, lambda s: len(s["windows"]) == 2, 10, "a second terminal")
        first, second = state["windows"]
        time.sleep(1)
        machine.screenshot("3-terminals")
        expect("windows open at their own size, not tiled",
               first["box"][2:] == second["box"][2:] and first["box"][2] < 1100 and
               first["box"][:2] != second["box"][:2] and state["menu"] == "hidden",
               f"{first['box']} and {second['box']}")

        x, y, width, height = second["box"]
        person.drag((x + 200, y + 14), (x + 300, y + 74))
        moved = look(machine)["windows"][1]["box"]
        expect("dragging the title bar moves a window",
               abs(moved[0] - x - 100) < 4 and abs(moved[1] - y - 60) < 4 and moved[2:] == (width, height),
               f"{second['box']} -> {moved}")
        x, y, width, height = moved
        person.drag((x + width + 3, y + height + 3), (x + width - 117, y + height - 77))
        sized = look(machine)["windows"][1]["box"]
        expect("dragging a corner resizes a window",
               sized[:2] == (x, y) and abs(width - sized[2] - 120) < 12 and abs(height - sized[3] - 80) < 20,
               f"{moved} -> {sized}")
        person.drag((sized[0] + 200, sized[1] + 14), (0, 400))
        filled = look(machine)["windows"][1]
        expect("dropping it on the left edge fills half the screen",
               filled["box"] == (0, 0, 640, 800), filled["box"])
        person.press("meta_l-down")
        time.sleep(0.6)
        expect("Super+Down puts it back where it was", (b := look(machine)["windows"][1]["box"]) == sized, b)
        person.press("alt-tab")
        time.sleep(0.3)
        expect("Alt+Tab switches windows", look(machine)["windows"][0]["focused"])
        person.press("meta_l-2")
        time.sleep(0.3)
        away = look(machine)["workspace"]
        person.press("meta_l-1")
        person.press("meta_l-q")
        state = wait_until(machine, lambda s: len(s["windows"]) == 1, 10, "a window closing")
        expect("workspaces switch and Super+Q closes", away == 2 and state["workspace"] == 1)
        person.press("meta_l-q")
        wait_until(machine, lambda s: not s["windows"], 10, "no windows")
        used = int(machine.run("free -m | awk '/^Mem/ {print $3}'"))
        expect("an empty desktop stays under 150 MB", used < 150, f"{used} MB used")

        person.press("meta_l")
        person.type("disc")
        time.sleep(1)
        expect("Discord is still a ghost", "ghosts" in (o := machine.run("debloat list", 30)), o)
        started = time.time()
        person.type("\n")
        time.sleep(3)
        machine.screenshot("4-opening")
        state = wait_until(machine, lambda s: any("discord" in w["id"].lower() for w in s["windows"]),
                           240, "a Discord window")
        expect("Discord goes from ghost to open window", True, f"{time.time() - started:.0f}s")
        # People name their channels in circled letters, squared letters, and letters as wide as a
        # bus. Every one of them was a box. I hate boxes. I see them when I close my eyes.
        styles = {"wide": "ff21", "circled": "24b6", "squared": "1f130", "brackets": "300e", "Chinese": "4e2d",
                  "Japanese": "3042", "Korean": "d55c", "bold": "1d5d4", "script": "1d4d0", "emoji": "1f600"}
        boxes = [name for name, code in styles.items() if not machine.run(
            f"flatpak run --command=fc-list com.discordapp.Discord :charset={code} family 2>/dev/null", 30)]
        expect("apps have letters for every style, not boxes", not boxes, ", ".join(boxes))
        time.sleep(30)
        machine.screenshot("5-discord")
        report.lines.append(f"INFO  Discord: {look(machine)['windows']}")
        zone = machine.run("flatpak run --command=date com.discordapp.Discord +%Z", 30)
        expect("apps use your city's time", zone in ("CET", "CEST"), zone)
        # The way Discord sends them itself: through the library that picks the portal.
        said = machine.run("flatpak run --command=notify-send com.discordapp.Discord 'New message' 'hi' 2>&1", 30)
        state = look(machine)
        machine.screenshot("5-notification")
        expect("Discord's notifications show, and don't take the keyboard", state["notice"] == "shown"
               and any(w["focused"] for w in state["windows"]), f"{said} {state}")
        # From inside Discord's own sandbox, the way Discord itself plays sound.
        machine.run(MAKE_TONE, 30)
        machine.run("volume 100")
        machine.run("flatpak run --user --command=pacat com.discordapp.Discord "
                    f"{RAW} < tone.raw 2>pacat.log &")
        time.sleep(4)
        loudness, pitch = room.hear()
        expect("sound from inside Discord's sandbox reaches the speaker",
               loudness > 0.1 and abs(pitch - 1000) < 15,
               f"loudness {loudness:.3f}, {pitch:.0f} Hz {machine.run('cat pacat.log')}")
        report.lines.append("INFO  memory with Discord open: " +
                            machine.run("free -m | awk '/^Mem/ {print $3\" MB used\"}'"))
        report.lines.append("INFO  desktop log: " + (machine.run(
            "grep -vE '^(STATE|WINDOW|END)' /run/user/1000/desktop.log | sort | uniq -c | tail -n 8") or "empty"))

        # Right-click Discord in search, and click the button at the bottom of the panel.
        before = int(machine.run("df -m /home | awk 'END {print $3}'"))
        person.press("meta_l")
        time.sleep(1)
        person.type("disc")
        time.sleep(1.5)
        person.point(325, 230)
        person.button(True, "right")
        person.button(False, "right")
        time.sleep(3)
        machine.screenshot("6-panel")
        person.point(894, 612)
        person.button(True)
        person.button(False)
        started = time.time()
        while "ghosts" not in machine.run("debloat list", 30) and time.time() < started + 40:
            time.sleep(1)
        state, listed = look(machine), machine.run("debloat list", 30)
        time.sleep(6)
        machine.screenshot("7-ghost-again")
        expect("right-click closes Discord and makes it a ghost again",
               "ghosts" in listed and not state["windows"], f"{listed} {state['windows']}")
        expect("its settings are kept", "yes" in machine.run(
            "[ -d ~/.var/app/com.discordapp.Discord ] && echo yes"))
        left = machine.run("flatpak list --user --runtime --columns=application | tr '\\n' ' '", 30)
        after = int(machine.run("df -m /home | awk 'END {print $3}'"))
        expect("the parts only Discord used are gone too", before - after > 500,
               f"{before} MB -> {after} MB; still here: {left or 'nothing'}")
        person.point(100, 700)
        person.press("esc")
        time.sleep(0.5)

        person.press("meta_l")
        time.sleep(1)
        person.type("power off\n")
        machine.process.wait(timeout=25)
        expect("Power off from search turns the computer off", machine.process.returncode == 0)
    except (AssertionError, OSError, subprocess.TimeoutExpired) as error:
        expect("run", False, error)
        try:
            if machine:
                machine.screenshot("failure")
        except OSError:
            pass
    finally:
        if machine:
            machine.process.kill()
        disk.unlink()
        room.close()
    return report


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    result = main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
    print("\n".join(result.lines))
    sys.exit(not result.ok)
