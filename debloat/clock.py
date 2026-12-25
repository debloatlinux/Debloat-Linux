#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Local time: which city's time to show, and what the clock inside the computer means.

  clock.py ask              ask, and print the answer as ZONE MEANING
  clock.py set ZONE MEANING
  clock.py                  ask, then set it

That clock has no idea about time zones. Linux keeps it on UTC, and Windows on local time. On a
computer with both, one of them is hours off, so this asks what time it really is. Nothing here
uses the internet, and the computer's own clock is only read, never changed.
"""
import os
import subprocess
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ZONES = Path("/usr/share/zoneinfo")
INSIDE = Path("/sys/class/rtc/rtc0")
MEANINGS = ("utc", "local")


def plain(text):
    """Lower case, without accents, underscores or other decoration."""
    text = unicodedata.normalize("NFKD", text.lower().replace("_", " ").replace("-", " "))
    return " ".join("".join(c for c in text if c.isalnum() or c in " /").split())


def cities():
    """Every place with its own time: {zone: the names it goes by}."""
    countries = {}
    for line in (ZONES / "iso3166.tab").read_text().splitlines():
        if not line.startswith("#"):
            code, name = line.split("\t")
            countries[code] = plain(name)
    found = {}
    for line in (ZONES / "zone.tab").read_text().splitlines():
        if not line.startswith("#"):
            code, _, zone, *_ = line.split("\t")
            found[zone] = (plain(zone), plain(zone.rsplit("/", 1)[-1]), countries.get(code, ""))
    return found


def find(text):
    """The zones that fit what someone typed, or only the exact one if there is one."""
    wanted, known = plain(text), cities()
    if not wanted:
        return []
    exact = [zone for zone, names in known.items() if wanted in names]
    return exact or [zone for zone, names in known.items() if any(wanted in name for name in names)]


def say(text, end="\n"):
    print(text, end=end, file=sys.stderr, flush=True)


def answer(question):
    say(question, end="")
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.strip()


def inside():
    """What the clock inside the computer says, or None if it can't be read."""
    try:
        return datetime.fromisoformat(f"{(INSIDE / 'date').read_text().strip()} "
                                      f"{(INSIDE / 'time').read_text().strip()}")
    except (OSError, ValueError):
        return None


def ask():
    say("\nWhich city's time do you use? Try a big one near you, or a country. Enter alone means UTC.")
    while True:
        text = answer("City: ")
        if not text:
            return "UTC", "utc"
        zones = find(text)
        if len(zones) == 1:
            break
        if not zones:
            say("I don't know that one. Try a bigger city with the same time.")
        else:
            say("Which one? " + ", ".join(zone.rsplit("/", 1)[-1].replace("_", " ") for zone in zones[:12])
                + (", and more" if len(zones) > 12 else ""))
    zone = ZoneInfo(zones[0])
    raw = inside()
    if raw is None:
        return zones[0], "utc"
    choices = {meaning: moment.astimezone(zone) for meaning, moment in (
        ("utc", raw.replace(tzinfo=timezone.utc)), ("local", raw.replace(tzinfo=zone)))}
    if choices["utc"].utcoffset() == choices["local"].utcoffset() and choices["utc"] == choices["local"]:
        return zones[0], "utc"
    say(f"\nWhat time is it in {zones[0].rsplit('/', 1)[-1].replace('_', ' ')}?")
    for number, meaning in enumerate(MEANINGS, 1):
        say(f"  {number}  {choices[meaning]:%H:%M on %A %d %B}")
    say("  3  something else")
    while (number := answer("Which is right? ")) not in ("1", "2", "3"):
        pass
    if number == "3":
        say("Then the clock inside your computer is off. Set it in the computer's own setup screen,\n"
            "and search for Time zone afterwards.")
    return zones[0], MEANINGS[number == "2"]


def save(zone, meaning, etc=Path("/etc")):
    if meaning not in MEANINGS or zone not in ("UTC", *cities()):
        raise ValueError(f"unknown time: {zone} {meaning}")
    # Apps read the name of the city from where this link points.
    fresh = etc / "localtime.new"
    fresh.unlink(missing_ok=True)
    fresh.symlink_to(ZONES / zone)
    fresh.replace(etc / "localtime")
    (etc / "clock").write_text(meaning + "\n")


def main():
    command, *rest = sys.argv[1:] or [""]
    if command == "ask":
        print(*ask())
        return
    if command == "set" and len(rest) == 2:
        zone, meaning = rest
    elif not command:
        if os.geteuid():
            sys.exit("Run this as the administrator: type su first.")
        zone, meaning = ask()
    else:
        sys.exit(__doc__)
    save(zone, meaning)
    subprocess.run(["hwclock", "-s", "-l" if meaning == "local" else "-u"])   # only this system's time
    if not command:
        now = datetime.now(ZoneInfo(zone))
        say(f"\nDone. It is {now:%H:%M on %A %d %B}. Apps that are open show it after you reopen them.")


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nNothing was changed.")
