#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""The Debloat start menu: every app looks installed, and clicking one makes it true."""
import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

import debloat  # noqa: E402
import notices  # noqa: E402
import themes  # noqa: E402

LOGO = Path(__file__).resolve().parent / "logo" / "debloat-128.png"
ON_DEBLOAT = os.environ.get("XDG_CURRENT_DESKTOP") == "Debloat"
MAX_TILES = 60
UPDATE = Path("/run/update.json")   # how updates of Debloat itself are doing
# Set by the desktop to keep this menu small. Apps started from here should not get it.
os.environ.pop("MALLOC_ARENA_MAX", None)
FAVOURITES = [
    "com.discordapp.Discord", "org.mozilla.firefox", "com.valvesoftware.Steam",
    "com.spotify.Client", "org.gimp.GIMP", "org.blender.Blender",
    "com.obsproject.Studio", "org.videolan.VLC", "org.libreoffice.LibreOffice",
    "com.vscodium.codium", "org.kde.krita", "org.inkscape.Inkscape",
]


GHOST = r"""
      _
     / )
 .--' /
(  o  |
 `--. /
    )/
"""
STEPS = [f"[{' ' * n}o{' ' * (8 - n)}]" for n in (*range(9), *range(7, 0, -1))]   # a ghost pacing


def builtin(name, summary, keywords, *command):
    return {"id": f"debloat.{name}", "name": name, "summary": summary,
            "keywords": keywords, "icon": "", "command": command}


# Part of Debloat itself, so these are never ghosts.
BUILTINS = [
    builtin("Terminal", "Type commands", ["console", "shell", "command"], "foot"),
    builtin("Power off", "Turn the computer off", ["shut down", "shutdown"], "power", "off"),
    builtin("Restart", "Restart the computer", ["reboot"], "power", "restart"),
    builtin("Log out", "Close everything and log out", ["sign out", "exit"],
            "pkill", "-TERM", "-x", "debloat-desktop"),
    *([builtin("Lock", "Lock the screen, and keep everything open", ["lock screen", "away"], "lock-screen")]
      if Path("/run/vault.sock").exists() else []),
    builtin("You own this", "What Debloat never does, and what you always can",
            ["privacy", "ownership", "rights", "about", "telemetry", "ads"],
            "foot", "--hold", "cat", "/usr/share/debloat/yours.txt"),
    *([builtin("Time zone", "Which city's time the clock shows", ["clock", "time", "date", "hour", "city"],
               "foot", "--hold", "su", "-c", "debloat-time")] if not Path("/run/try").exists() else []),
    # Without a command: these open in the menu itself.
    builtin("Themes", "For the holidays, or the usual (Super+T)",
            ["theme", "wallpaper", "christmas", "new year", "season"]),
    builtin("Notifications", "What came in, and how noticeable it should be",
            ["notices", "alerts", "sound", "silent", "quiet", "do not disturb"]),
    *([builtin("Update Debloat", "Look for a new version, or go back to the old one",
               ["upgrade", "version", "new"])] if UPDATE.exists() else []),
] if ON_DEBLOAT else []
if ON_DEBLOAT and Path("/run/try").exists():
    BUILTINS.insert(1, builtin("Install Debloat", "Keep Debloat on this computer", ["setup", "disk"],
                               "foot", "--hold", "su", "-c", "debloat-install"))
CSS = """
window { background: #11131a; color: #d8dee9; font-family: "JetBrains Mono", monospace; }
entry { background: #1a1d27; color: #d8dee9; border: 2px solid #7aa2f7;
        border-radius: 0; padding: 10px; font-size: 16px; }
button { background: transparent; color: #d8dee9; border: 2px solid transparent;
         border-radius: 0; padding: 10px; }
button:hover, button:focus { background: #1a1d27; border-color: #7aa2f7; }
button.small { padding: 2px 8px; }
.panel { background: #1a1d27; border: 2px solid #7aa2f7; padding: 14px; }
.panel .title { font-size: 18px; }
.panel button { background: #2a2e3a; }
.panel button:hover, .panel button:focus { background: #343a4a; }
.ghost { color: #7aa2f7; }
.tight button { padding: 5px 10px; }
.quiet { color: #8a92a6; }
.strong { font-weight: bold; }
.card { background: #1a1d27; }
scale trough { background: #2a2e3a; min-height: 6px; }
scale highlight { background: #7aa2f7; min-height: 6px; }
scale.muted highlight { background: #5a6075; }
"""


def give_back_memory():
    """Return freed memory to the system, which the C library otherwise keeps."""
    ctypes.CDLL(None).malloc_trim(0)
    return GLib.SOURCE_REMOVE


def load_catalog():
    # Unpacking the catalog takes hundreds of MB, so a helper does it and then exits.
    if not debloat.CATALOG.exists():
        helper = subprocess.run([sys.executable, debloat.__file__, "sync"],
                                capture_output=True, text=True)
        if helper.returncode:
            raise debloat.DebloatError(helper.stderr.strip().removeprefix("debloat: "))
    return debloat.load_catalog()


class Tile(Gtk.Button):
    def __init__(self, menu, app):
        super().__init__(has_frame=False, tooltip_text=app["summary"])
        self.app = app
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.image = Gtk.Image(pixel_size=64)
        if "command" in app:
            self.image.set_from_file(str(LOGO))
        else:
            self.image.set_from_icon_name("application-x-executable")
        self.label = Gtk.Label(label=app["name"], max_width_chars=14,
                               ellipsize=Pango.EllipsizeMode.END)
        self.progress = Gtk.Label(visible=False, css_classes=["ghost"])
        for child in (self.image, self.label, self.progress):
            box.append(child)
        self.set_child(box)
        self.connect("clicked", lambda _: menu.open_app(app))
        if "command" not in app:
            right_click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
            right_click.connect("pressed", lambda *_: menu.panel.show_app(app, self.image))
            self.add_controller(right_click)

    def set_busy(self, doing):
        """Show what is being done to this app, or None when it is ready."""
        self.set_sensitive(not doing)
        self.progress.set_visible(bool(doing))
        self.label.set_label(doing or self.app["name"])


class Panel(Gtk.Box):
    """What right-clicking an app shows: whether it is really here, and a way to undo that."""

    def __init__(self, menu):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10, visible=False,
                         halign=Gtk.Align.END)
        self.menu, self.app, self.is_open = menu, None, False
        self.add_css_class("panel")
        self.set_size_request(280, -1)
        self.image = Gtk.Image(pixel_size=64)
        self.title = self.text("title")
        self.summary = self.text()
        self.picture = Gtk.Label(label=GHOST.strip("\n"), css_classes=["ghost"], xalign=0,
                                 halign=Gtk.Align.CENTER, visible=False)
        self.state = self.text()
        self.state.set_vexpand(True)
        self.state.set_valign(Gtk.Align.START)
        self.append(self.image)
        for child in (self.title, self.summary, self.picture, self.state):
            self.append(child)
        self.button("Back", self.close)
        self.button("Open", self.open)
        self.ghost = self.button("Re-ghost", self.make_ghost)

    def text(self, *classes):
        return Gtk.Label(wrap=True, xalign=0, max_width_chars=26, css_classes=classes)

    def button(self, label, action):
        # Typing always goes to the search, so no button takes the keyboard.
        button = Gtk.Button(label=label, can_focus=False)
        button.connect("clicked", lambda _: action())
        self.append(button)
        return button

    def close(self):
        self.app = None
        self.set_visible(False)

    def open(self):
        app = self.app
        self.close()
        self.menu.open_app(app)

    def show_app(self, app, image):
        self.app = app
        paintable = image.get_paintable()
        if paintable:
            self.image.set_from_paintable(paintable)
        else:
            self.image.set_from_icon_name("application-x-executable")
        self.title.set_label(app["name"])
        self.summary.set_label(app["summary"])
        self.state.set_label("Looking...")
        self.ghost.set_visible(False)
        self.picture.set_visible(False)
        self.set_visible(True)
        self.menu.in_background(
            lambda: (debloat.size_on_disk(app["id"]), app["id"] in debloat.running()),
            lambda answer, error: self.app is app and self.show_state(answer, error))

    def show_state(self, answer, error):
        if error:
            self.state.set_label(str(error))
            return
        size, self.is_open = answer
        self.picture.set_visible(not size)
        if not size:
            self.state.set_label("This is a ghost. None of it is on this computer until you open it.")
            return
        self.state.set_label(
            f"Installed, {size}.\n\n"
            + ("It is still running. Re-ghosting closes it, and anything unsaved in it is lost.\n\n"
               if self.is_open else "")
            + "Your settings and sign-ins are kept.")
        self.ghost.set_label("Close and re-ghost" if self.is_open else "Re-ghost")
        self.ghost.set_visible(True)

    def make_ghost(self):
        app, close_first = self.app, self.is_open
        self.close()
        self.menu.make_ghost(app, close_first)


class UpdatePanel(Gtk.Box):
    """Updates of Debloat itself. It only ever opens when someone clicks for it."""

    def __init__(self, menu):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10, visible=False,
                         halign=Gtk.Align.END, css_classes=["panel"])
        self.menu, self.about = menu, {}
        self.set_size_request(380, -1)
        self.title = Gtk.Label(xalign=0, css_classes=["title"])
        self.text = Gtk.Label(wrap=True, xalign=0, max_width_chars=36, vexpand=True, valign=Gtk.Align.START)
        self.buttons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for child in (self.title, self.text, self.buttons):
            self.append(child)
        self.monitor = Gio.File.new_for_path(str(UPDATE)).monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, None)
        self.monitor.connect("changed", lambda *_: self.refresh())
        self.refresh()

    def ask(self, action):
        subprocess.Popen(["debloat-update", action], start_new_session=True)

    def open(self):
        self.set_visible(True)
        if self.about.get("status") == "idle" and not self.about.get("notice"):
            self.ask("check")

    def refresh(self):
        try:
            about = self.about = json.loads(UPDATE.read_text())
        except (OSError, ValueError):
            return
        self.menu.notice.set_visible(about["notice"])
        release, status, version = about["release"], about["status"], about["version"]
        title, buttons = f"Debloat {version}", []
        if status == "looking":
            text = "Looking for a newer version..."
        elif status == "fetching":
            title = f"Debloat {release['version']}"
            text = f"Getting it: {about['percent']}%\n\nYou can keep working."
        elif status == "waiting":
            title = f"Debloat {about['next']} is ready"
            text = ("It starts the next time you restart, whenever that is.\n\n"
                    "If it doesn't work, your computer goes back to this version.")
            buttons = [("Restart now", lambda: subprocess.Popen(["power", "restart"])),
                       ("Never mind", lambda: self.ask("cancel"))]
        elif release:
            title = f"Debloat {release['version']}"
            text = "\n".join(f"* {line}" for line in release["news"])
            if release["security"]:
                text = "This one fixes a security problem.\n\n" + text
            text += f"\n\n{max(release['download'] / 1e6, 0.1):.1f} MB. The version you have now stays, so you can go back."
            buttons = [("Update", lambda: self.ask("fetch")),
                       ("Not now", lambda: (self.ask("later"), self.close())),
                       ("Skip this one", lambda: (self.ask("skip"), self.close()))]
        else:
            text = "You have the newest version."
        if status == "idle":
            if about.get("problem"):
                text = f"{about['problem']}\n\n{text if release else 'Nothing has changed.'}"
            if about.get("went_back"):
                text = f"Debloat {about['went_back']} didn't start properly, so this version was put back.\n\n{text}"
            if about.get("previous") and not about["notice"]:
                buttons.append((f"Use Debloat {about['previous']} instead", lambda: self.ask("back")))
            if not release:
                weekly = about["check"] == "weekly"
                buttons.append((f"Look once a week: {'yes' if weekly else 'no'}",
                                lambda: self.ask("never" if weekly else "always")))
        self.title.set_label(title)
        self.text.set_label(text)
        while child := self.buttons.get_first_child():
            self.buttons.remove(child)
        for label, action in [*buttons, ("Close", self.close)]:
            button = Gtk.Button(label=label, can_focus=False)
            button.connect("clicked", lambda _, action=action: action())
            self.buttons.append(button)

    def close(self):
        self.set_visible(False)


class Menu(Gtk.ApplicationWindow):
    def __init__(self, application):
        super().__init__(application=application, title="Debloat",
                         default_width=820, default_height=620, decorated=False)
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS + themes.CSS, -1)
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.apps = list(BUILTINS)
        self.tiles = {}
        self.searched = ""
        self.busy = {}  # app id: what is being done to it
        self.icon_pool = ThreadPoolExecutor(max_workers=8)

        self.entry = Gtk.SearchEntry(placeholder_text="Search your apps")
        self.entry.connect("search-changed", lambda _: self.search())
        self.entry.connect("activate", lambda _: self.open_first())
        # Escape closes the menu, unless an app is still being fetched.
        # On Debloat the menu stays loaded, and the desktop hides it.
        self.entry.connect("stop-search", lambda _: ON_DEBLOAT or self.busy or self.close())
        self.flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
                                min_children_per_line=3, max_children_per_line=6,
                                valign=Gtk.Align.START)
        self.status = Gtk.Label(label="Loading...", wrap=True, xalign=0, hexpand=True)
        self.clock = Gtk.Label(visible=ON_DEBLOAT)
        # Neither takes the keyboard, so typing always goes to the search.
        self.mute = Gtk.Button(label="Volume", visible=ON_DEBLOAT, can_focus=False,
                               valign=Gtk.Align.CENTER, tooltip_text="Mute or unmute")
        self.mute.add_css_class("small")
        self.mute.connect("clicked", lambda _: self.change_volume("mute"))
        self.volume = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 5)
        self.volume.set_visible(ON_DEBLOAT)
        self.volume.set_can_focus(False)
        self.volume.set_size_request(140, -1)
        self.volume.connect("change-value", self.volume_dragged)
        self.volume_wanted = None
        self.volume_busy = 0
        # The volume command notes every change here, including the ones made with keys.
        self.volume_file = Gio.File.new_for_path(os.path.join(GLib.get_user_runtime_dir(), "volume"))
        self.volume_monitor = self.volume_file.monitor_file(Gio.FileMonitorFlags.NONE, None)
        self.volume_monitor.connect("changed", self.volume_noted)
        self.volume_pool = ThreadPoolExecutor(max_workers=1)  # one change at a time, in order

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(16)
        header = Gtk.Box(spacing=12)
        header.append(Gtk.Image(file=str(LOGO), pixel_size=48))
        self.entry.set_hexpand(True)
        header.append(self.entry)
        box.append(header)
        self.panel = Panel(self)
        overlay = Gtk.Overlay(child=Gtk.ScrolledWindow(child=self.flow, vexpand=True))
        self.nothing = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, visible=False,
                               halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.nothing.append(Gtk.Label(label=GHOST.strip("\n"), css_classes=["ghost"], xalign=0,
                                      halign=Gtk.Align.CENTER))
        self.nothing.append(Gtk.Label(label="Nobody here by that name."))
        overlay.add_overlay(self.nothing)
        overlay.add_overlay(self.panel)
        self.notice = Gtk.Button(label="Update ready", visible=False, can_focus=False, valign=Gtk.Align.CENTER,
                                 css_classes=["small"], tooltip_text="A new version of Debloat. No rush.")
        self.updates = UpdatePanel(self)
        self.notice.connect("clicked", lambda _: self.updates.open())
        overlay.add_overlay(self.updates)
        self.bell = Gtk.Button(visible=False, can_focus=False, valign=Gtk.Align.CENTER, css_classes=["small"],
                               tooltip_text="Notifications")
        self.notices, self.wanted = None, None
        if ON_DEBLOAT:
            self.notices = notices.NoticePanel(self)
            self.bell.connect("clicked", lambda _: self.show_panel(self.notices))
            overlay.add_overlay(self.notices)
        box.append(overlay)
        footer = Gtk.Box(spacing=12)
        footer.append(self.status)
        for child in (self.bell, self.notice, self.mute, self.volume, self.clock):
            footer.append(child)
        box.append(footer)
        self.pages = Gtk.Stack()
        self.pages.add_named(box, "search")
        self.themes = themes.ThemeMenu(self)
        self.pages.add_named(self.themes, "themes")
        self.set_child(self.pages)
        if ON_DEBLOAT:   # the desktop sends this for Super+T
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, self.theme_key)

        GLib.timeout_add(120, self.pulse)
        self.tick()
        GLib.timeout_add_seconds(5, self.tick)
        if ON_DEBLOAT:
            self.connect("notify::is-active", lambda *_: self.start_over())
            if Path("/run/update-trial").exists():   # a new version that has to prove itself
                GLib.timeout_add_seconds(20, lambda: self.updates.ask("working"))
        self.refresh()
        self.load_catalog()

    def load_catalog(self):
        self.in_background(load_catalog, self.catalog_ready)
        return GLib.SOURCE_REMOVE

    def search(self):
        # This comes a moment after typing. By then Enter may have opened a panel already.
        if self.entry.get_text() != self.searched:
            self.searched = self.entry.get_text()
            self.close_panels()
        self.refresh()

    def close_panels(self):
        self.panel.close()
        self.updates.close()
        self.themes.close()
        if self.notices:
            self.notices.close()

    def theme_key(self):
        if self.is_active() and self.themes.is_open():
            subprocess.run(["pkill", f"-{int(signal.SIGRTMIN) + 1}", "-x", "debloat-desktop"])   # hides this
        else:
            self.show_panel(self.themes)
        return GLib.SOURCE_CONTINUE

    def show_panel(self, panel):
        """Open a panel, and ask the desktop to show the search first if it is hidden."""
        if self.is_active():
            self.close_panels()
            panel.open()
            return
        self.wanted = panel
        subprocess.run(["pkill", f"-{int(signal.SIGRTMIN)}", "-x", "debloat-desktop"])

    def tick(self):
        self.clock.set_label(time.strftime("%a %d %b  %H:%M"))
        return GLib.SOURCE_CONTINUE

    def start_over(self):
        """Have an empty search ready every time the menu is shown."""
        self.tick()
        self.close_panels()
        self.entry.set_text("")
        self.entry.grab_focus()
        self.change_volume()
        if self.is_active() and self.wanted:
            self.wanted.open()
            self.wanted = None
        GLib.timeout_add_seconds(2, give_back_memory)

    def volume_dragged(self, _scale, _scroll, value):
        self.change_volume(str(round(min(max(value, 0), 100))))
        return False  # let the slider move

    def volume_noted(self, _monitor, file, _other, event):
        if event == Gio.FileMonitorEvent.CHANGES_DONE_HINT and not self.volume_busy:
            self.show_volume(Path(file.get_path()).read_text().split())

    def show_volume(self, answer):
        self.volume.set_sensitive(bool(answer))
        if answer:
            self.volume.set_value(int(answer[0]))
            self.mute.set_label("Muted" if "muted" in answer else "Volume")
            (self.volume.add_css_class if "muted" in answer
             else self.volume.remove_css_class)("muted")

    def change_volume(self, *change):
        """Run the volume command, then show what it says the volume is."""
        latest = self.volume_wanted = object()
        self.volume_busy += 1

        def work():
            answer = ""
            if self.volume_wanted is latest:  # otherwise the slider has moved on
                answer = subprocess.run(["volume", *change], capture_output=True, text=True).stdout
            GLib.idle_add(done, answer.split())

        def done(answer):
            self.volume_busy -= 1
            if self.volume_wanted is latest:
                self.show_volume(answer)
            return GLib.SOURCE_REMOVE

        self.volume_pool.submit(work)

    def in_background(self, work, done):
        """Run work() off the UI thread, then done(result, error) back on it."""
        def finish(result, error):
            done(result, error)
            return GLib.SOURCE_REMOVE

        def run():
            result = error = None
            try:
                result = work()
            except Exception as caught:  # shown in the status line
                error = caught
            GLib.idle_add(finish, result, error)

        threading.Thread(target=run, daemon=True).start()

    def catalog_ready(self, apps, error):
        if error:
            self.status.set_label(f"Waiting for the internet to load your apps. {error}")
            GLib.timeout_add_seconds(2, self.load_catalog)  # the network may still be starting
            return
        self.apps = BUILTINS + apps
        self.status.set_label(f"{len(apps):,} apps")
        self.refresh()

    def refresh(self):
        query = self.entry.get_text().strip()
        if query:
            shown = debloat.search(self.apps, query)[:MAX_TILES]
        else:
            by_id = {app["id"]: app for app in self.apps}
            favourites = [by_id[i] for i in FAVOURITES if i in by_id]
            others = [app for app in self.apps if app["id"] not in FAVOURITES and "command" not in app]
            shown = (BUILTINS[:1] + favourites + BUILTINS[1:] + others)[:MAX_TILES]

        self.nothing.set_visible(not shown)
        while child := self.flow.get_first_child():
            self.flow.remove(child)
        self.tiles = {}
        for app in shown:
            tile = Tile(self, app)
            tile.set_busy(self.busy.get(app["id"]))
            self.tiles[app["id"]] = tile
            self.flow.append(tile)
            if "command" not in app:
                self.icon_pool.submit(self.load_icon, tile)

    def load_icon(self, tile):
        if self.tiles.get(tile.app["id"]) is not tile:
            return  # the search moved on before this icon was needed
        path = debloat.icon_file(tile.app)
        if path:
            GLib.idle_add(self.show_icon, tile, str(path))

    def show_icon(self, tile, path):
        try:
            tile.image.set_from_paintable(Gdk.Texture.new_from_filename(path))
        except GLib.Error:
            pass  # keep the generic icon
        return GLib.SOURCE_REMOVE

    def pulse(self):
        step = STEPS[time.monotonic_ns() // 120_000_000 % len(STEPS)]
        for app_id in self.busy:
            if app_id in self.tiles:
                self.tiles[app_id].progress.set_label(step)
        return GLib.SOURCE_CONTINUE

    def open_first(self):
        if self.entry.get_text().strip():
            hits = debloat.search(self.apps, self.entry.get_text())
            if hits:
                self.open_app(hits[0])

    def open_app(self, app):
        if app["id"] in self.busy:
            return
        if "command" in app and not app["command"]:
            self.searched = self.entry.get_text()
            self.close_panels()
            {"Themes": self.themes, "Notifications": self.notices}.get(app["name"], self.updates).open()
            return
        if "command" in app:
            subprocess.Popen(app["command"], start_new_session=True)
            return
        self.set_busy(app, "Opening...")

        def work():
            if app["id"] not in debloat.installed():
                debloat.fetch(app, capture=True)
            debloat.launch(app)

        def done(_, error):
            self.set_busy(app, None)
            self.status.set_label(f"{app['name']} could not open. {error}" if error
                                  else f"{len(self.apps) - len(BUILTINS):,} apps")

        self.in_background(work, done)

    def make_ghost(self, app, close_first):
        if app["id"] in self.busy:
            return
        self.set_busy(app, "Ghosting...")

        def work():
            if close_first and app["id"] in debloat.running():
                debloat.close(app["id"])
            debloat.make_ghost(app["id"], capture=True)
            if not self.busy.keys() - {app["id"]}:  # another app may be arriving with shared parts
                debloat.drop_leftovers(capture=True)

        def done(_, error):
            self.set_busy(app, None)
            self.status.set_label(f"{app['name']} is still here. {error}" if error
                                  else f"{app['name']} is a ghost again.")

        self.in_background(work, done)

    def set_busy(self, app, doing):
        if doing:
            self.busy[app["id"]] = doing
        else:
            self.busy.pop(app["id"], None)
        if app["id"] in self.tiles:
            self.tiles[app["id"]].set_busy(doing)


if __name__ == "__main__":
    application = Gtk.Application(application_id="io.github.debloat.Menu")
    application.connect("activate", lambda app: Menu(app).present())
    application.run()

