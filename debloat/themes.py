# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""The theme menu, which Super+T opens. It takes the place of the search in the same window, so
it is there at once and costs next to nothing.
"""
import subprocess
from pathlib import Path

from gi.repository import GLib, Gtk

import theme

PICTURES = Path("/usr/share/debloat")

CSS = """
.themes button { background: #1a1d27; border: 2px solid #2a2e3a; padding: 8px; }
.themes button:hover { background: #2a2e3a; }
.themes button:focus { border-color: #d8dee9; }
.themes button.picked { border-color: #7aa2f7; }
.themes button.picked:focus { background: #2a2e3a; }
"""


def picture(name, width):
    shown = Gtk.Picture.new_for_filename(str(PICTURES / f"preview-{name}.png"))
    shown.set_content_fit(Gtk.ContentFit.COVER)
    shown.set_size_request(width, width * 9 // 16)
    return shown


class ThemeMenu(Gtk.Box):
    def __init__(self, menu):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12, css_classes=["themes"])
        self.menu, self.cards = menu, {}
        for side in ("top", "bottom", "start", "end"):
            getattr(self, f"set_margin_{side}")(16)

    def build(self):
        """Made the first time someone opens it."""
        header = Gtk.Box(spacing=12)
        header.append(Gtk.Label(label="Themes", xalign=0, hexpand=True, css_classes=["title"]))
        header.append(Gtk.Label(label="Arrows and Enter, or click. Esc closes.", css_classes=["quiet"]))
        self.append(header)
        grid = Gtk.Grid(row_spacing=10, column_spacing=10, halign=Gtk.Align.CENTER)
        self.append(grid)
        for number, key in enumerate(theme.CHOICES):
            card = self.cards[key] = self.card(theme.in_season() if key == "season" else key, key)
            grid.attach(card, number % 2, number // 2, 1, 1)

    def card(self, shown, key):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(picture(shown, 350))
        name = Gtk.Label(xalign=0)
        box.append(name)
        button = Gtk.Button(child=box)
        button.name = name
        button.connect("clicked", lambda _: self.pick(key))
        return button

    # --- opening and closing ---

    def is_open(self):
        return self.menu.pages.get_visible_child() is self

    def open(self):
        if not self.cards:
            self.build()
        self.refresh()
        self.menu.pages.set_visible_child(self)
        self.cards[theme.chosen(Path.home())].grab_focus()

    def close(self):
        self.menu.pages.set_visible_child_name("search")

    def refresh(self):
        picked = theme.chosen(Path.home())
        for key, card in self.cards.items():
            card.name.set_label(f"* {theme.CHOICES[key]} *" if key == picked else theme.CHOICES[key])
            (card.add_css_class if key == picked else card.remove_css_class)("picked")

    def pick(self, choice):
        theme.choose(choice)
        Path(GLib.get_user_runtime_dir(), "theme").write_text(theme.name(Path.home()) + "\n")
        subprocess.run(["pkill", "-USR2", "-x", "debloat-desktop"])
        self.refresh()
