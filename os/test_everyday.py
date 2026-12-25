#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Local time, notifications, and a lock screen that nothing gets past.

usage: test_everyday.py ISO [SCREENSHOT_DIR]
"""
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from test import PROMPT
from test_desktop import look, read_screen, start_machine, wait_until
from test_sound import Room
from test_storage import GIB, PASSWORD, Report, boot, log_in, new_disk, prepare

BERLIN = ZoneInfo("Europe/Berlin")
# A pretend app: it sends one notification, and writes down what it hears back.
APP = r'''
import sys
from gi.repository import Gio, GLib
bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
place = ("org.freedesktop.Notifications", "/org/freedesktop/Notifications", "org.freedesktop.Notifications")
bus.signal_subscribe(None, place[2], None, place[1], None, 0,
                     lambda *a: print(a[4], *a[5].unpack(), file=open("heard", "a"), flush=True))
actions = ["default", "Open"] if "opens" in sys.argv else []
answer = bus.call_sync(*place, "Notify", GLib.Variant("(susssasa{sv}i)", (
    "Pretend app", 0, "", sys.argv[1], sys.argv[2], actions, {}, -1)), None, 0, 5000, None)
print("number", *answer.unpack(), file=open("heard", "a"), flush=True)
if "portal" in sys.argv:   # the way in for apps in a sandbox
    door = ("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop", "org.freedesktop.portal.Notification")
    bus.signal_subscribe(None, door[2], None, door[1], None, 0,
                         lambda *a: print("portal", a[4], *a[5].unpack(), file=open("heard", "a"), flush=True))
    bus.call_sync(*door, "AddNotification", GLib.Variant("(sa{sv})", ("one", {
        "title": GLib.Variant("s", "Through the portal"), "default-action": GLib.Variant("s", "open"),
        "default-action-target": GLib.Variant("s", "chat 7")})), None, 0, 5000, None)
    print("portal sent", file=open("heard", "a"), flush=True)
GLib.timeout_add_seconds(60, sys.exit)
GLib.MainLoop().run()
'''


def main(iso, shots):
    report, disk, room, machine = Report("time, notifications and the lock screen"), new_disk(size=4 * GIB), Room(), None
    expect = report.expect

    def admin(command, wait=PROMPT):
        machine.send(f"su -c '{command}'")
        machine.wait_for("Password: ", 10)
        machine.send(PASSWORD)
        return machine.wait_for(wait, 20)

    def off_by():
        """How far this computer's time is from the real one, in whole minutes."""
        return round((int(machine.run("date +%s")) - time.time()) / 60)

    def console():
        return machine.run("cat /sys/class/tty/tty0/active")

    def click(x, y):
        person.point(x, y)
        person.button(True)
        person.button(False)
        time.sleep(0.8)

    try:
        machine, person = start_machine(iso, disk, shots, "everyday", 2048, room.hardware)
        said = machine.run("date '+%H:%M %Z'")
        now = datetime.now(BERLIN)
        expect("the clock shows the city's time", said in {f"{now - timedelta(minutes=m):%H:%M %Z}" for m in (0, 1)}
               and off_by() == 0, said)

        # --- notifications ---
        machine.run("cat > app.py << 'EOF'" + APP + "EOF")
        person.press("meta_l")
        person.press("meta_l-ret")
        wait_until(machine, lambda s: len(s["windows"]) == 1, 10, "a terminal")

        def send(title, body, *more):
            # In brackets, or the shell mentions later that it is done, in the middle of something else.
            machine.run(f"(python3 app.py '{title}' '{body}' {' '.join(more)} >/dev/null 2>app.log &)")
            time.sleep(1.2)

        send("Lunch?", "I found a place with <b>good</b> noodles", "opens")
        state = look(machine)
        quiet, _ = room.hear(0.6)
        machine.screenshot("1-card")
        expect("a card shows, silently, and typing still goes to the window",
               state["notice"] == "shown" and state["windows"][0]["focused"] and quiet < 0.0005, f"{state} {quiet:.4f}")
        click(1100, 60)
        heard = machine.run("cat heard").split("\n")
        expect("clicking it tells the app", "ActionInvoked 1 default" in heard and look(machine)["notice"] == "hidden"
               and look(machine)["windows"][0]["focused"], heard)

        send("Second", "no hurry", "portal")
        machine.run("for i in $(seq 50); do grep -q 'portal sent' heard && break; sleep 0.2; done; sleep 0.5", 20)
        shown = look(machine)["notice"]
        click(1100, 60)
        heard = machine.run("cat heard").split("\n")
        expect("apps in a sandbox can use the portal", shown == "shown" and
               "portal ActionInvoked one open ['chat 7']" in heard, f"{shown} {heard}")
        send("Again", "no hurry")
        time.sleep(7)
        gone = look(machine)["notice"]
        person.press("meta_l-f")
        time.sleep(0.5)
        send("Third", "during a film")
        expect("it leaves by itself, and never covers a full screen",
               (gone, look(machine)["notice"]) == ("hidden", "hidden"))
        person.press("meta_l-f")
        time.sleep(0.5)
        send("Fourth", "a much longer story " * 30)
        state = look(machine)
        machine.screenshot("2-long")
        # "Show me less, or more" is the last line of the card, at its right.
        rows = machine.dump_screen("ppm").split(b"\n", 3)[3]
        bottom = max(y for y in range(30, 400) if rows[(y * 1280 + 1000) * 3:][:3] == bytes((0x2a, 0x2e, 0x3a)))
        click(1180, bottom - 22)
        expect("its button leads to the choices", (after := look(machine))["menu"] == "shown", (state, bottom, after))
        machine.screenshot("3-choices")
        click(834, 431)   # Less
        chosen = machine.run("cat ~/.config/debloat/notifications")
        click(928, 613)
        machine.run("rm -f heard")
        person.press("esc")
        time.sleep(0.5)

        send("Fifth", "only in the list")
        hidden = look(machine)["notice"]
        person.press("meta_l")
        time.sleep(0.8)
        machine.screenshot("4-new")
        person.press("esc")
        machine.run("echo more > ~/.config/debloat/notifications; volume 100")
        machine.run("( (sleep 1; python3 app.py Sixth ding) >/dev/null 2>&1 &)")
        loud, _ = room.hear(2.5)
        expect("choosing less means no card, and more means a sound", (chosen, hidden) == ("less", "hidden") and loud > 0.003
               and look(machine)["notice"] == "shown", f"{chosen} {hidden} {loud:.4f}")

        # --- the lock screen ---
        person.press("meta_l-l")
        time.sleep(2)
        machine.screenshot("5-locked")
        screen = read_screen(machine, 8)
        expect("Super+L puts the ghost in front", console() == "tty8" and "Locked. I'll keep watch" in screen, console())
        person.press("ctrl-alt-f1")
        time.sleep(0.5)
        first = console()
        admin("timeout 1 chvt 1")
        person.type("wrong\n")
        time.sleep(1)
        refused = read_screen(machine, 8)
        machine.screenshot("6-refused")
        time.sleep(3)
        expect("keys, other consoles and wrong passwords don't get past it",
               (first, console()) == ("tty8", "tty8") and "Nope" in refused)
        admin("pkill -f \"lockscreen.py ghost\"")
        time.sleep(2.5)
        back = read_screen(machine, 8)
        expect("if the ghost crashes, it stays locked and comes back",
               console() == "tty8" and "Locked." in back and "Nope" not in back)
        again = machine.run("lock-screen")
        expect("it can't be locked twice", "locked already" in again, again)
        person.type(PASSWORD + "\n")
        time.sleep(3)
        machine.screenshot("7-unlocked")
        state = look(machine)
        expect("the password opens it, with everything as it was", console() == "tty1" and len(state["windows"]) == 1
               and state["windows"][0]["focused"], f"{console()} {state}")
        person.type("touch typed.txt\n")
        time.sleep(0.8)
        expect("and the keyboard works again", machine.run("ls typed.txt") == "typed.txt")
        person.press("meta_l")
        person.type("lock\n")
        time.sleep(2)
        there = console()
        person.type(PASSWORD + "\n")
        time.sleep(3)
        state = look(machine)
        expect("Lock in search does the same, and the search is closed afterwards",
               (there, console(), state["menu"]) == ("tty8", "tty1", "hidden"), f"{there} {state}")
        machine.run("pkill -f app.py")

        # --- a computer whose clock is on local time, like Windows keeps it ---
        machine.send("su -c debloat-time")
        for question, reply in (("Password: ", PASSWORD), ("City: ", "nowhere at all"), ("City: ", "america"),
                                ("City: ", "germany"), ("City: ", "Sao Paulo"), ("Which is right? ", "2")):
            text = machine.wait_for(question, 20)
            machine.send(reply)
        machine.wait_for("Done.", 10)
        machine.wait_for(PROMPT, 10)
        wanted = -datetime.now(timezone.utc).astimezone(ZoneInfo("America/Sao_Paulo")).utcoffset() // timedelta(minutes=1)
        first = off_by(), machine.run("date +%z")
        admin("sync")
        machine.process.kill()
        machine.process.wait()
        machine = boot(iso, disk, "uefi")
        log_in(machine)
        prepare(machine)
        second = off_by(), machine.run("date +%z")
        expect("a clock on local time is read that way, also after a restart",
               first == second == (wanted, "-0300"), f"{first} {second}, wanted {wanted}; {text[-200:]!r}")
    except (AssertionError, OSError, ValueError, subprocess.SubprocessError) as error:
        expect("run", False, f"{type(error).__name__}: {error}")
        try:
            if machine:
                machine.screenshot("failure")
                report.lines.append("INFO  " + machine.run("tail -n 5 app.log; tail -n 15 /run/user/1000/desktop.log"))
        except (AssertionError, OSError):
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
