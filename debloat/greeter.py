# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""What the login looks like: on the computer's own screen, the Debloat ghost in ASCII greets
you. Anywhere else, such as a serial cable, it is plain questions."""
import getpass
import json
import os
import pwd
import random
import re
import select
import socket
import sys
import termios
import time
import tty

from theme import THEMES

# The logo, with a hole for its eye.
GHOST = r"""
                     #%#**+=
                   %@%#*+=--
                  %%#*+==--
                 ###**+=--
                 ##**+==--
                 #***+==--
          ########***+==--
     %%@@@@%##*******+==--
   @@@@@%###*********+==--
  @@@%%%#####*#******+==--
 %@%%%%%######   #***+=-::
%%%%%%%%%#####   #***+=-::
%%%%%%%%%%########**+=-:::
##%%%%%%%%%######**+=-:::
 ####%%%%%#####**+=-::..:
  ***********++=--:....:
    +++++===--:::....::
       +++=--:::::::-
        %#*+=-----=
        @#*+====
       #*++
      *""".strip("\n").split("\n")
EYE_AT = (10, 14)
EYES = {"open": ("   ", "   "), "happy": (" ^ ", "###"), "no": (" x ", "   ")}
# All of these have to be true.
GREETINGS = ("It's your computer. I just haunt it.", "You own this place. I'm only the ghost.",
             "Nothing was installed while you were gone.", "Nothing changed behind your back.",
             "No ads, no account. Just you.", "Your computer, your rules.")
WIDTH, LEFT = 72, 32   # of everything together, and where the words start

# Letters for names in big, row by row.
BIG = {
    "a": " ### |#   #|#####|#   #|#   #", "b": "#### |#   #|#### |#   #|#### ",
    "c": " ####|#    |#    |#    | ####", "d": "#### |#   #|#   #|#   #|#### ",
    "e": "#####|#    |#### |#    |#####", "f": "#####|#    |#### |#    |#    ",
    "g": " ####|#    |#  ##|#   #| ####", "h": "#   #|#   #|#####|#   #|#   #",
    "i": "###| # | # | # |###", "j": "  ###|   # |   # |#  # | ##  ",
    "k": "#   #|#  # |###  |#  # |#   #", "l": "#    |#    |#    |#    |#####",
    "m": "#   #|## ##|# # #|#   #|#   #", "n": "#   #|##  #|# # #|#  ##|#   #",
    "o": " ### |#   #|#   #|#   #| ### ", "p": "#### |#   #|#### |#    |#    ",
    "q": " ### |#   #|# # #|#  # | ## #", "r": "#### |#   #|#### |#  # |#   #",
    "s": " ####|#    | ### |    #|#### ", "t": "#####|  #  |  #  |  #  |  #  ",
    "u": "#   #|#   #|#   #|#   #| ### ", "v": "#   #|#   #|#   #| # # |  #  ",
    "w": "#   #|#   #|# # #|## ##|#   #", "x": "#   #| # # |  #  | # # |#   #",
    "y": "#   #| # # |  #  |  #  |  #  ", "z": "#####|   # |  #  | #   |#####",
    "0": " ### |#  ##|# # #|##  #| ### ", "1": " # |## | # | # |###",
    "2": "#### |    #| ### |#    |#####", "3": "#### |    #| ### |    #|#### ",
    "4": "#   #|#   #|#####|    #|    #", "5": "#####|#    |#### |    #|#### ",
    "6": " ### |#    |#### |#   #| ### ", "7": "#####|   # |  #  | #   | #   ",
    "8": " ### |#   #| ### |#   #| ### ", "9": " ### |#   #| ####|    #| ### ",
    "-": "   |   |###|   |   ", "_": "     |     |     |     |#####", " ": "  |  |  |  |  ",
}
# Two shades of the logo's blue, set as the console's own blue and bright blue, on the
# wallpaper's darkness, so the desktop appears without a flash.
COLORS = "\033]P00a0c14\033]P43f63b5\033]PC7aa2ff\033]P9e04f5f\033]PBf2c14e\033]PDf47ab4"
DARK, LIGHT, WHITE, GRAY, PLAIN = "\033[34m", "\033[94m", "\033[97m", "\033[37m", "\033[0m"


INKS = {"red": "\033[91m", "gold": "\033[93m", "pink": "\033[95m", "white": WHITE}


def write(text):
    print(text, end="", file=sys.stderr, flush=True)


def in_big(text):
    """Five rows of ASCII, brightest where the light comes from, like the logo."""
    rows = [" ".join(BIG[letter].split("|")[row] for letter in text.lower()) for row in range(5)]
    return ["".join(" " if dot == " " else "@%#*+"[row] for dot in line) for row, line in enumerate(rows)]


def people():
    return [person.pw_name for person in pwd.getpwall() if 1000 <= person.pw_uid <= 9999]


class Questions:
    """Plain text, for a serial cable or a tiny screen."""
    patient = False

    def show(self, eye, *words):
        if eye != "open":
            write("\n".join(words) + "\n")

    def name(self):
        write(f"\n{socket.gethostname()} login: ")
        return read_line()

    def welcome(self, user):
        pass

    def secret(self, label, hint=""):
        return getpass.getpass(f"{label}: ", sys.stderr)


class Ghost:
    """The ghost, with what it says in a bubble and the question below that."""
    patient = True

    def __init__(self, columns, rows, theme):
        self.theme = THEMES[theme]
        self.hat = self.theme["hat"] if rows >= len(GHOST) + 14 else []
        self.columns, self.rows = columns, rows
        self.x = (columns - WIDTH) // 2 + 1
        self.y = (rows - len(GHOST)) // 2 + 1

    def at(self, row, column, text):
        write(f"\033[{self.y + row};{self.x + column}H{text}{PLAIN}")

    def show(self, eye, *words):
        write(COLORS + PLAIN + "\033[2J")
        for number, line in enumerate(GHOST):
            row = number - EYE_AT[0]
            if row in (0, 1):
                line = line[:EYE_AT[1]] + EYES[eye][row] + line[EYE_AT[1] + 3:]
            shaded = "".join((DARK if letter in ".:-=" else LIGHT) + letter for letter in line)
            self.at(number, 0, shaded)
        for row, parts in enumerate(self.hat, -len(self.hat)):
            for column, ink, letters in parts:
                self.at(row, column, INKS[ink] + letters)
        self.below = 9 + len(words)
        if eye == "happy":
            write("".join(self.star(*self.sky(), random.choice(self.theme["sky"])) for _ in range(40)))
        if not words:
            return
        inside = max(map(len, words)) + 4
        self.at(6, LEFT, WHITE + "." + "-" * inside + ".")
        for number, text in enumerate(words):
            edge = "<" if number == 0 else "|"
            self.at(7 + number, LEFT, f"{WHITE}{edge}  {text.ljust(inside - 2)}|")
        self.at(7 + len(words), LEFT, WHITE + "'" + "-" * inside + "'")
        self.at(len(GHOST), 0, "")   # whatever comes next starts below the ghost

    def question(self, label, hint):
        self.at(self.below + 2, LEFT, GRAY + hint)
        self.at(self.below, LEFT, f"\033[K{LIGHT}{label}: ")

    def welcome(self, user):
        """Between the login and the desktop: big letters, drawn from left to right."""
        lines = in_big("welcome back") + ["", ""] + in_big(user)
        wide, room = max(map(len, lines)), self.columns - self.x - LEFT
        if wide > room:
            lines = in_big("welcome back") + ["", "", " ".join(user.upper())]
            wide = max(map(len, lines))
        self.show("happy", *([f"Welcome back, {user}!"] if wide > room else []))
        if wide > room:
            return
        top, steps = (len(GHOST) - len(lines)) // 2 + 1, 14
        write("\033[?25l")
        for step in range(steps):
            start, end = wide * step // steps, wide * (step + 1) // steps
            for sparkle in (True, False):   # each new part is white first
                frame = ""
                for row, line in enumerate(lines):
                    if part := line[start:end].rstrip():
                        color = WHITE if sparkle else LIGHT
                        frame += f"\033[{self.y + top + row};{self.x + LEFT + start}H{color}{part}{PLAIN}"
                write(frame)
                time.sleep(0.02)
        self.at(top + len(lines) + 1, LEFT, WHITE + self.theme["welcome"])
        time.sleep(0.5)
        write("\033[?25h")
        self.at(len(GHOST), 0, "")

    def name(self):
        self.question("Name", "")
        return read_line()

    def secret(self, label, hint=""):
        """Read a password. Every key adds a star to the line, and lights a few in the sky."""
        self.question(label, hint)
        start = LEFT + len(label) + 2
        room = self.columns - self.x - start
        twinkle, typed, stars = self.theme["twinkle"], b"", {}   # stars: where, and how far along each one is
        keyboard = sys.stdin.fileno()
        before = termios.tcgetattr(keyboard)
        try:
            tty.setraw(keyboard)
            while True:
                # With no star left to move, this sleeps until a key is pressed.
                if select.select([keyboard], [], [], 0.08 if stars else None)[0]:
                    keys = os.read(keyboard, 256)
                    if not keys:
                        sys.exit(1)
                    for key in re.sub(rb"\x1b(\[\[?[0-9;]*[A-Za-z~]?)?", b"", keys):   # no arrow keys
                        if key in b"\r\n":
                            return typed.decode(errors="replace")
                        if key in b"\x7f\x08":
                            typed = typed.decode(errors="ignore")[:-1].encode()
                        elif key == 0x15:   # Ctrl+U
                            typed = b""
                        elif key >= 32:
                            typed += bytes([key])
                            stars.update((self.sky(), 0) for _ in range(4))
                    count = min(len(typed.decode(errors="ignore")), room)
                    self.at(self.below, start, f"\033[K{WHITE}{'*' * count}")
                frame = "".join(self.star(*place, twinkle[age // 2]) for place, age in stars.items())
                stars = {place: age + 1 for place, age in stars.items() if age + 1 < 2 * len(twinkle)}
                write(f"\0337{frame}\0338")
        finally:
            termios.tcsetattr(keyboard, termios.TCSAFLUSH, before)

    def sky(self):
        """Somewhere dark: not on the ghost, its bubble or the question."""
        while True:
            row = random.randrange(1, self.rows) - self.y
            column = random.randrange(1, self.columns) - self.x
            ghost = 0 <= row < len(GHOST) and -2 < column < len(GHOST[row]) + 2
            words = 3 <= row <= max(self.below + 3, 19) and column > LEFT - 3
            hat = -len(self.hat) - 1 <= row <= 0 and 16 < column < 39
            if not ghost and not words and not hat:
                return row, column

    def star(self, row, column, shape):
        color = {"*": WHITE, "o": WHITE, "+": LIGHT}.get(shape, DARK)
        return f"\033[{self.y + row};{self.x + column}H{color}{shape}{PLAIN}"


def read_line():
    line = sys.stdin.readline()
    if not line:
        sys.exit(1)
    return line.strip()


def greeter(theme="standard"):
    try:
        columns, rows = os.get_terminal_size(2)
        if os.ttyname(2).startswith("/dev/tty") and os.ttyname(2)[8:].isdigit() \
                and columns >= WIDTH and rows >= len(GHOST) + 2:
            return Ghost(columns, rows, theme)
    except OSError:
        pass
    return Questions()


def greeting(theme="standard"):
    """What the ghost has to say: how an update went, that there is one, or just hello."""
    try:
        with open("/run/update.json") as file:
            about = json.load(file)
    except (OSError, ValueError):
        about = {}
    if about.get("went_back"):
        return f"Debloat {about['went_back']} didn't start properly,", "so I put your old version back."
    if about.get("fresh"):
        return f"This is Debloat {about['fresh']} now.", "The old one is still here, just in case."
    if about.get("notice"):
        return "A new Debloat is ready.", "No rush. It's your computer."
    return random.choice(THEMES[theme]["greetings"] or GREETINGS),
