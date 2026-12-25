#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""How ascii.png was made from default.png: draw a picture in ASCII, with stars in its dark parts and the ghost in the middle.

usage: make_ascii.py PICTURE OUTPUT.png [THEME]
"""
import ctypes
import math
import random
import subprocess
import sys
from pathlib import Path

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib  # noqa: E402

here = Path(__file__).resolve().parent
sys.path.insert(0, str(here.parent))
from greeter import GHOST  # noqa: E402
from theme import THEMES  # noqa: E402

WIDTH, HEIGHT = 1920, 1080
CELL_W, CELL_H, BASELINE = 10, 18, 14
COLUMNS, ROWS = WIDTH // CELL_W, HEIGHT // CELL_H
RAMP = " .:-=+*#%@"
PAPER = (0x0a, 0x0c, 0x14)
INKS = {"red": (0xe0, 0x4f, 0x5f), "white": (0xe8, 0xec, 0xf4), "gold": (0xf2, 0xc1, 0x4e), "pink": (0xf4, 0x7a, 0xb4),
        "green": (0x4c, 0xb0, 0x6a), "blue": (0x7a, 0xa2, 0xf7), "brown": (0x9a, 0x6a, 0x42)}


freetype = ctypes.CDLL("libfreetype.so.6")
library, face = ctypes.c_void_p(), ctypes.c_void_p()
freetype.FT_Init_FreeType(ctypes.byref(library))
FONT = subprocess.run(["fc-match", "-f", "%{file}", "JetBrains Mono:bold"], capture_output=True, text=True).stdout
if "JetBrains" not in FONT or freetype.FT_New_Face(library, FONT.encode(), 0, ctypes.byref(face)):
    sys.exit("JetBrains Mono is needed for this")
freetype.FT_Set_Pixel_Sizes(face, 0, 16)


def draw(letter):
    """The pixels of a letter, measured from its left end on the line it stands on."""
    if freetype.FT_Load_Char(face, ctypes.c_ulong(ord(letter)), 4):   # 4: draw it too
        sys.exit(f"no {letter} in the font")
    slot = ctypes.c_void_p.from_address(face.value + 152).value   # where 64-bit FreeType keeps these
    rows, width, pitch = (ctypes.c_int * 3).from_address(slot + 152)
    ink = ctypes.string_at(ctypes.c_void_p.from_address(slot + 168).value, rows * pitch)
    left, top = (ctypes.c_int * 2).from_address(slot + 192)
    return [(left + x, y - top, ink[y * pitch + x]) for y in range(rows) for x in range(width)
            if ink[y * pitch + x] and 0 <= left + x < CELL_W]


def tree(chance):
    """A Christmas tree, as (row, column, letter, color), measured from its foot."""
    yield from ((-20, dx, letter, "gold") for dx, letter in ((-1, "\\"), (0, "*"), (1, "/")))
    row = -19
    for layer in (5, 6, 7):
        for step in range(layer):
            half = 1 + step * 2 + (layer - 5) * 2
            for dx in range(-half, half + 1):
                lamp = chance.random() < 0.09
                yield row, dx, chance.choice("oO@") if lamp else "/" if dx == -half else "\\" if dx == half else \
                    chance.choice("*#%+"), chance.choice(("red", "gold", "blue", "white")) if lamp else "green"
            row += 1
    for dx in range(-2, 3):
        yield row, dx, "#", "brown"


def firework(size, colors, chance):
    """A burst of sparks, as (row, column, letter, color), measured from its middle."""
    yield 0, 0, "@", "white"
    for ray in range(16):
        angle = ray * math.pi / 8
        for far in range(2, size + 1):
            letter = "#" if far < size * 0.35 else "*" if far < size * 0.6 else "+" if far < size * 0.85 else "."
            if far % 2 == ray % 2 or far < size * 0.5:
                sink = (far / size) ** 2 * size * 0.12   # they are falling already
                yield round(math.sin(angle) * far * 0.55 + sink), round(math.cos(angle) * far), letter, \
                    colors[ray % len(colors)]


def main(source, target, theme="standard"):
    theme_name, theme = theme, THEMES[theme]
    bubble = [theme["bubble"], "Press the Windows key to search."]
    picture = GdkPixbuf.Pixbuf.new_from_file(source)
    picture = picture.new_subpixbuf(4, 2, picture.get_width() - 8, picture.get_height() - 4)
    small = picture.scale_simple(COLUMNS, ROWS, GdkPixbuf.InterpType.HYPER)
    data, stride, step = small.get_pixels(), small.get_rowstride(), small.get_n_channels()
    chance = random.Random(4)   # the same sky every time
    grid = {}
    for row in range(ROWS):
        for column in range(COLUMNS):
            r, g, b = data[row * stride + column * step:][:3]
            light = max(0, (r * 3 + g * 5 + b * 2) / 10 - 16) / 200
            letter = RAMP[min(len(RAMP) - 1, int(light ** 0.75 * len(RAMP)))]
            if letter == " ":
                if chance.random() < (0.05 if theme_name == "christmas" else 0.022):
                    letter = chance.choice(theme["sky"])
                    color = {"*": (0xd8, 0xde, 0xe9), "o": (0xb8, 0xc4, 0xdc), "+": (0x7a, 0xa2, 0xf7)}.get(letter, (0x3f, 0x63, 0xb5))
                    grid[row, column] = letter, color
                continue
            most = max(r, g, b, 1)
            glow = (70 + 185 * min(1, light * 1.25)) / most
            grid[row, column] = letter, tuple(min(255, int(c * glow)) for c in (r, g, b))

    if theme_name == "christmas":
        for row, column, letter, ink in tree(chance):
            grid[ROWS - 4 + row, 27 + column] = letter, INKS[ink]
        for column in range(COLUMNS):   # snow on the ground
            deep = 3 + round(1.3 * math.sin(column / 17) + 0.8 * math.sin(column / 7))
            for row in range(ROWS - deep, ROWS):
                grid[row, column] = "~" if row == ROWS - deep else chance.choice("@%#%"), INKS["white"]
    if theme_name == "newyear":
        for row, column, size, colors in ((13, 30, 17, ("gold", "pink")), (9, 86, 12, ("blue", "white")),
                                          (11, 136, 16, ("pink", "gold")), (42, 24, 12, ("blue", "pink")),
                                          (46, 128, 14, ("gold", "white"))):
            for dy, dx, letter, ink in firework(size, colors, chance):
                if 0 <= row + dy < ROWS and 0 <= column + dx < COLUMNS:
                    grid[row + dy, column + dx] = letter, INKS[ink]

    # The ghost and its bubble, with some dark around them.
    inside = max(map(len, bubble)) + 4
    words = ["." + "-" * inside + "."]
    words += [("<" if n == 0 else "|") + "  " + text.ljust(inside - 2) + "|" for n, text in enumerate(bubble)]
    words += ["'" + "-" * inside + "'"]
    left = (COLUMNS - 32 - inside - 2) // 2
    top = (ROWS - len(GHOST)) // 2
    things = [(top + n, left, line, None) for n, line in enumerate(GHOST)]
    things += [(top + 6 + n, left + 32, line, (0xd8, 0xde, 0xe9)) for n, line in enumerate(words)]
    hat = [(top - len(theme["hat"]) + n, left + column, letters, INKS[ink])
           for n, parts in enumerate(theme["hat"]) for column, ink, letters in parts]
    things += hat
    for row, column, line, _ in things:
        start = len(line) - len(line.lstrip())
        for r in range(row - 1, row + 2):
            for c in range(column + start - 2, column + len(line) + 2):
                grid.pop((r, c), None)
    for row, column, line, color in things:
        for n, letter in enumerate(line):
            if letter != " ":
                shade = (0x3f, 0x63, 0xb5) if letter in ".:-=" else (0x7a, 0xa2, 0xf7)
                grid[row, column + n] = letter, color or shade

    pixels = bytearray(bytes(PAPER) * (WIDTH * HEIGHT))
    glyphs = {letter: draw(letter) for letter in {letter for letter, _ in grid.values()}}
    for (row, column), (letter, color) in grid.items():
        for x, y, ink in glyphs[letter]:
            at = ((row * CELL_H + BASELINE + y) * WIDTH + column * CELL_W + x) * 3
            pixels[at:at + 3] = bytes((c * ink + p * (255 - ink)) // 255 for c, p in zip(color, PAPER))
    result = GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(bytes(pixels)), GdkPixbuf.Colorspace.RGB,
                                             False, 8, WIDTH, HEIGHT, WIDTH * 3)
    result.savev(target, "png", ["compression"], ["9"])


main(*sys.argv[1:])
