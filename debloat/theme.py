# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Themes: what the ghost wears, what falls or flies in the sky, and what it says.

Each person picks their own in the theme menu. The choice is one word in ~/.config/debloat/theme.
"""
import os
import time
from pathlib import Path

CHOICES = {"standard": "Standard", "christmas": "Christmas", "newyear": "New Year",
           "season": "With the season"}

# Hats sit on the ghost: how far above its top they start, and their rows as (column, color, letters).
THEMES = {
    "standard": {"hat": [], "greetings": (), "welcome": "This computer is yours.", "sky": "....++*",
                 "bubble": "This computer is yours.", "twinkle": "..+*+.. "},
    "christmas": {
        "hat": [[(24, "red", ".=###=.")],
                [(22, "red", "=########*=")],
                [(21, "red", "+###########"), (34, "white", "@@")],
                [(19, "red", "*####%%%%##*+="), (33, "white", "@@@@")],
                [(18, "white", "@@@@@@@@@@@@@")],
                [(18, "white", "%@@@@@@@@@@@%")]],
        "greetings": ("Merry Christmas! No ads under the tree.", "All I wrapped for you is free space.",
                      "Merry Christmas, from your ghost."),
        "welcome": "Merry Christmas! This computer is yours.", "sky": "..oo**.", "bubble": "Merry Christmas!", "twinkle": "..o*o.. "},
    "newyear": {
        "hat": [[(24, "gold", "\\*/")],
                [(25, "pink", "^")],
                [(24, "pink", "/%\\")],
                [(23, "gold", "/@@@\\")],
                [(22, "pink", "/%%%%%\\")],
                [(21, "gold", "/@@@@@@@\\")]],
        "greetings": ("Happy New Year! Same ghost, no new bloat.", "My resolution: still no ads.",
                      "Happy New Year! It's still your computer."),
        "welcome": "Happy New Year! This computer is yours.", "sky": "....++*", "bubble": "Happy New Year!", "twinkle": ".+*+*+. "},
}


def in_season(now=None):
    """Christmas from the 1st to the 26th of December, New Year from the 27th to the 6th of January."""
    now = now or time.localtime()
    month, day = now.tm_mon, now.tm_mday
    if month == 12:
        return "christmas" if day <= 26 else "newyear"
    return "newyear" if month == 1 and day <= 6 else "standard"


def chosen(home):
    """What someone picked. The login screen asks as administrator, so this trusts nothing it reads."""
    try:
        file = os.open(os.path.join(home, ".config/debloat/theme"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            choice = os.read(file, 32).decode("ascii", "replace").strip()
        finally:
            os.close(file)
    except OSError:
        choice = ""
    return choice if choice in CHOICES else "standard"


def name(home):
    choice = chosen(home)
    return in_season() if choice == "season" else choice


def choose(choice):
    path = Path.home() / ".config/debloat/theme"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(choice + "\n")


if __name__ == "__main__":
    print(name(Path.home()))

