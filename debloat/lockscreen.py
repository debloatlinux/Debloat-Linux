#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""The lock screen: the login ghost, standing in front of a desktop that keeps running.

  lockscreen.py             lock the screen you are sitting at
  lockscreen.py guard UID   what the vault service starts for that, as the administrator
  lockscreen.py ghost UID   what the guard shows

It does not cover the desktop with a window, which an app could slip past. It switches the whole
screen and keyboard to another console and tells the kernel to refuse switching back. Only the
guard can lift that, after the right password. If the ghost crashes, the screen stays locked and
the guard sends a new one.
"""
import fcntl
import os
import pwd
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

CONSOLE = 8
GET_STATE, ACTIVATE, REFUSE_SWITCHING, ALLOW_SWITCHING = 0x5603, 0x5606, 0x560B, 0x560C   # linux/vt.h


def active(screen):
    return struct.unpack("3H", fcntl.ioctl(screen, GET_STATE, bytes(6)))[0]


def switch(screen, console):
    """Go to a console. The desktop has to let go of the screen first, which takes a moment."""
    fcntl.ioctl(screen, ACTIVATE, console)
    for _ in range(60):
        if active(screen) == console:
            return True
        time.sleep(0.05)
    return False


def guard(uid):
    """Prints what went wrong, or an empty line once the screen is locked."""
    def refuse(problem):
        print(problem, flush=True)
        sys.exit(1)

    name = pwd.getpwuid(uid).pw_name
    screen = os.open("/dev/tty0", os.O_RDWR | os.O_NOCTTY)
    before = active(screen)
    if before == CONSOLE:
        refuse("It is locked already.")
    if os.stat(f"/dev/tty{before}").st_uid != uid:
        refuse("Someone else is using the screen.")
    if not any(line.startswith(f"{name}:$6$") for line in Path("/etc/shadow").read_text().splitlines()):
        refuse("You have no password, so nothing could unlock it.")
    Path("/proc/self/oom_score_adj").write_text("-1000")   # the last to go when memory runs out

    def ghost():
        return subprocess.Popen([sys.executable, __file__, "ghost", str(uid)], start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    waiting = ghost()
    locked = switch(screen, CONSOLE)
    if locked:
        fcntl.ioctl(screen, REFUSE_SWITCHING, 0)
        locked = active(screen) == CONSOLE   # nobody switched away in between
    if not locked:
        fcntl.ioctl(screen, ALLOW_SWITCHING, 0)
        waiting.kill()
        fcntl.ioctl(screen, ACTIVATE, before)
        refuse("The desktop did not let go of the screen, so it is not locked.")
    print(flush=True)
    while waiting.wait() != 0:
        time.sleep(0.5)
        waiting = ghost()
    fcntl.ioctl(screen, ALLOW_SWITCHING, 0)
    switch(screen, before)


def ghost(uid):
    import theme
    from greeter import greeter
    from vault import right_password
    console = os.open(f"/dev/tty{CONSOLE}", os.O_RDWR)
    for number in range(3):
        os.dup2(console, number)
    # Ctrl+C and Ctrl+Z mean nothing here, and typing only shows as stars.
    settings = termios.tcgetattr(0)
    settings[3] &= ~(termios.ISIG | termios.ECHO)
    termios.tcsetattr(0, termios.TCSAFLUSH, settings)
    person = pwd.getpwuid(uid)
    screen = greeter(theme.name(person.pw_dir))
    screen.show("open", f"Locked. I'll keep watch, {person.pw_name}.", "Everything you had open is still here.")
    time.sleep(0.4)
    termios.tcflush(0, termios.TCIFLUSH)   # the L of Super+L, if it is still held down
    while True:
        typed = screen.secret("Password")
        if typed and right_password(person.pw_name, typed):
            screen.show("happy", f"Welcome back, {person.pw_name}!")
            return
        if typed:
            screen.show("no", "Nope, that's not it.")
            time.sleep(3)
            termios.tcflush(0, termios.TCIFLUSH)
        screen.show("open", f"Locked. I'll keep watch, {person.pw_name}.", "Everything you had open is still here.")


def main():
    if len(sys.argv) == 3 and sys.argv[1] in ("guard", "ghost"):
        {"guard": guard, "ghost": ghost}[sys.argv[1]](int(sys.argv[2]))
    elif len(sys.argv) == 1:
        import vault
        reply = vault.ask(do="lock screen")
        if not reply:
            sys.exit("There is no vault service here, so the screen can't be locked.")
        if not reply["ok"]:
            sys.exit(reply["problem"])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
