# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Notifications from apps. Silent unless you say otherwise.

Part of the search menu, which is always loaded. A card in the corner never takes the keyboard,
and the desktop hides it while something fills the whole screen. Notifications are only kept in
memory, so they are gone after logging out.
"""
import array
import html
import math
import re
import subprocess
import time
from pathlib import Path

from gi.repository import Gio, GLib, Gtk, Pango

NAME, PATH = "org.freedesktop.Notifications", "/org/freedesktop/Notifications"
INTERFACE = f"""<node><interface name="{NAME}">
<method name="GetCapabilities"><arg type="as" direction="out"/></method>
<method name="GetServerInformation"><arg type="s" direction="out"/><arg type="s" direction="out"/>
 <arg type="s" direction="out"/><arg type="s" direction="out"/></method>
<method name="Notify"><arg type="s" direction="in"/><arg type="u" direction="in"/><arg type="s" direction="in"/>
 <arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="as" direction="in"/>
 <arg type="a{{sv}}" direction="in"/><arg type="i" direction="in"/><arg type="u" direction="out"/></method>
<method name="CloseNotification"><arg type="u" direction="in"/></method>
<signal name="NotificationClosed"><arg type="u"/><arg type="u"/></signal>
<signal name="ActionInvoked"><arg type="u"/><arg type="s"/></signal>
</interface></node>"""
# Apps in a sandbox come in through this door instead. It tells who they are, because the name is
# read from their sandbox, not taken from the app.
PORTAL_NAME, PORTAL_PATH = "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"
PORTAL = "org.freedesktop.portal.Notification"
PORTAL_INTERFACE = f"""<node><interface name="{PORTAL}">
<method name="AddNotification"><arg type="s" direction="in"/><arg type="a{{sv}}" direction="in"/></method>
<method name="RemoveNotification"><arg type="s" direction="in"/></method>
<signal name="ActionInvoked"><arg type="s"/><arg type="s"/><arg type="av"/></signal>
<property name="version" type="u" access="read"/>
</interface></node>"""
LEVELS = {"less": "Less: only listed here", "silent": "Silent: a card, no sound",
          "more": "More: a card and a soft sound"}
SETTING = Path.home() / ".config/debloat/notifications"
KEEP, SECONDS = 20, 6
EXPIRED, DISMISSED, CLOSED = 1, 2, 3   # reasons, as the standard numbers them


def level():
    try:
        choice = SETTING.read_text(errors="replace")[:16].strip()
    except OSError:
        choice = ""
    return choice if choice in LEVELS else "silent"


def tidy(text, longest):
    """One short piece of plain text, whatever an app sent."""
    text = html.unescape(re.sub(r"</?(b|i|u|a|img)\b[^>]*>", "", text))
    text = " ".join("".join(c for c in text if c.isprintable() or c.isspace()).split())
    return text if len(text) <= longest else text[:longest - 3] + "..."


def play_sound():
    """Two soft notes, made on the spot."""
    rate, wave = 48000, array.array("h")
    for pitch, seconds in ((660, 0.12), (880, 0.35)):
        for i in range(int(rate * seconds)):
            fade = min(i / 400, 1) * math.exp(-9 * i / rate)
            wave.append(int(5000 * fade * math.sin(i * math.tau * pitch / rate)))
    player = subprocess.Popen(["pacat", "--raw", "--format=s16le", f"--rate={rate}", "--channels=1"],
                              stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        player.stdin.write(wave.tobytes())
        player.stdin.close()
    except BrokenPipeError:
        pass   # no sound on this computer
    GLib.child_watch_add(GLib.PRIORITY_DEFAULT, player.pid, lambda *_: None)


def label(text, *classes, lines=1):
    return Gtk.Label(label=text, xalign=0, css_classes=classes, wrap=lines > 1, lines=lines,
                     wrap_mode=Pango.WrapMode.WORD_CHAR, ellipsize=Pango.EllipsizeMode.END, max_width_chars=34)


class NoticePanel(Gtk.Box):
    """What came in, and how noticeable the next ones are."""

    def __init__(self, menu):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, visible=False,
                         halign=Gtk.Align.END, css_classes=["panel", "tight"])
        self.menu, self.notices, self.unread, self.last = menu, [], 0, 0
        self.card = self.timer = self.connection = None
        self.set_size_request(400, -1)
        self.append(Gtk.Label(label="Notifications", xalign=0, css_classes=["title"]))
        self.list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.append(Gtk.ScrolledWindow(child=self.list, vexpand=True,
                                       hscrollbar_policy=Gtk.PolicyType.NEVER))
        self.append(Gtk.Label(label="How noticeable should they be?", xalign=0))
        self.choices = {}
        for choice in LEVELS:
            self.choices[choice] = self.button("", lambda choice=choice: self.pick(choice))
        self.append(Gtk.Label(label="If an app still makes its own sound, turn that off in the app.",
                              xalign=0, wrap=True, max_width_chars=38, css_classes=["quiet"]))
        row = Gtk.Box(spacing=8, homogeneous=True)
        self.append(row)
        self.button("Clear", self.clear, row)
        self.button("Close", self.close, row)
        Gio.bus_own_name(Gio.BusType.SESSION, NAME, Gio.BusNameOwnerFlags.NONE, self.connected, None, None)
        Gio.bus_own_name(Gio.BusType.SESSION, PORTAL_NAME, Gio.BusNameOwnerFlags.NONE, self.portal_connected,
                         None, None)

    def button(self, text, action, place=None):
        button = Gtk.Button(label=text, can_focus=False)   # typing always goes to the search
        button.connect("clicked", lambda _: action())
        (place or self).append(button)
        return button

    # --- the panel ---

    def open(self):
        self.unread = 0
        self.hide_card()
        self.set_visible(True)
        self.refresh()

    def close(self):
        self.set_visible(False)

    def pick(self, choice):
        SETTING.parent.mkdir(parents=True, exist_ok=True)
        SETTING.write_text(choice + "\n")
        self.refresh()
        if choice == "more":
            play_sound()   # so it is clear what that means

    def clear(self):
        for notice in list(self.notices):
            self.forget(notice, DISMISSED)
        self.refresh()

    def refresh(self):
        self.menu.bell.set_visible(self.unread > 0)
        self.menu.bell.set_label(f"{self.unread} new")
        if not self.get_visible():
            return
        now = level()
        for choice, text in LEVELS.items():
            self.choices[choice].set_label(f"* {text} *" if choice == now else text)
        while child := self.list.get_first_child():
            self.list.remove(child)
        if not self.notices:
            self.list.append(label("Nothing. Peace and quiet.", "quiet"))
        for notice in reversed(self.notices):
            button = Gtk.Button(can_focus=False, child=self.describe(notice, 9 if notice["whole"] else 1))
            button.connect("clicked", lambda _, notice=notice: self.look_at(notice))
            self.list.append(button)

    def look_at(self, notice):
        if notice["opens"]:
            self.follow(notice)
        else:   # nothing to open, so show all of its text, or less of it again
            notice["whole"] = not notice["whole"]
            self.refresh()

    def describe(self, notice, lines):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.append(label(f"{notice['app']}  {notice['when']}", "quiet"))
        box.append(label(notice["title"], "strong"))
        if notice["body"]:
            box.append(label(notice["body"], lines=lines))
        return box

    # --- the card ---

    def show_card(self, notice):
        self.hide_card()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        main = Gtk.Button(can_focus=False, child=self.describe(notice, 3))
        main.connect("clicked", lambda _: self.follow(notice))
        box.append(main)
        change = Gtk.Button(label="Show me less, or more", can_focus=False, halign=Gtk.Align.END,
                            css_classes=["small", "quiet"])
        change.connect("clicked", lambda _: self.menu.show_panel(self))
        box.append(change)
        self.card = Gtk.Window(application=self.menu.get_application(), title="Notification", decorated=False,
                               resizable=False, child=box, css_classes=["card"])
        self.card.notice = notice
        self.card.set_size_request(360, -1)
        self.card.present()
        self.timer = GLib.timeout_add_seconds(SECONDS, self.time_up)

    def time_up(self):
        self.timer = None
        self.hide_card()
        return GLib.SOURCE_REMOVE

    def hide_card(self):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = None
        if self.card:
            self.card.destroy()
            self.card = None

    def follow(self, notice):
        """Someone clicked it: let the app know, or show the list if it has nothing to open."""
        self.hide_card()
        if not notice["opens"]:
            self.menu.show_panel(self)
            return
        if notice["portal"]:
            self.invoke(notice)
        else:
            self.tell(notice, "ActionInvoked", GLib.Variant("(us)", (notice["id"], "default")))
        self.unread = max(0, self.unread - 1)
        self.forget(notice, DISMISSED)
        self.refresh()

    # --- talking to apps ---

    def connected(self, connection, _name):
        self.connection = connection
        connection.register_object(PATH, Gio.DBusNodeInfo.new_for_xml(INTERFACE).interfaces[0],
                                   self.called, None, None)

    def tell(self, notice, signal, details):
        try:
            self.connection.emit_signal(notice["sender"], PATH, NAME, signal, details)
        except GLib.Error:
            pass   # the app is gone

    def forget(self, notice, reason):
        if notice in self.notices:
            self.notices.remove(notice)
            if not notice["portal"]:   # the portal has no way to say this
                self.tell(notice, "NotificationClosed", GLib.Variant("(uu)", (notice["id"], reason)))

    def withdraw(self, owner, number):
        """An app takes its own notification back."""
        for notice in [n for n in self.notices if n["id"] == number and n["owner"] == owner]:
            if self.card and self.card.notice is notice:
                self.hide_card()
            self.unread = max(0, self.unread - 1)
            self.forget(notice, CLOSED)
        self.refresh()

    def called(self, _connection, sender, _path, _interface, method, details, reply):
        if method == "GetCapabilities":
            reply.return_value(GLib.Variant("(as)", (["body", "actions", "persistence"],)))
        elif method == "GetServerInformation":
            reply.return_value(GLib.Variant("(ssss)", ("Debloat", "The Debloat Project", "1", "1.2")))
        elif method == "Notify":
            reply.return_value(GLib.Variant("(u)", (self.arrived(sender, details),)))
        elif method == "CloseNotification":
            self.withdraw(sender, details.get_child_value(0).get_uint32())
            reply.return_value(None)

    def arrived(self, sender, details):
        # One by one, because the hints can hold a whole picture.
        app, replaces, title, body = (details.get_child_value(n).unpack() for n in (0, 1, 3, 4))
        actions, hints = details.get_child_value(5).unpack(), details.get_child_value(6)
        silenced = hints.lookup_value("suppress-sound", GLib.VariantType("b"))
        number = replaces
        if not any(n["id"] == replaces and n["owner"] == sender for n in self.notices):
            self.last += 1
            number = self.last
        self.add({"id": number, "sender": sender, "owner": sender, "app": app, "title": title, "body": body,
                  "opens": "default" in actions[::2], "portal": None}, silenced and silenced.get_boolean())
        return number

    def add(self, notice, silenced):
        notice.update(app=tidy(notice["app"], 30) or "An app", title=tidy(notice["title"], 80),
                      body=tidy(notice["body"], 300), whole=False, when=time.strftime("%H:%M"))
        old = next((n for n in self.notices if (n["id"], n["owner"]) == (notice["id"], notice["owner"])), None)
        if old:
            self.notices.remove(old)
        else:
            self.unread += 1
        self.notices.append(notice)
        for extra in self.notices[:-KEEP]:
            self.forget(extra, EXPIRED)
        self.unread = min(self.unread, len(self.notices))
        now = level()
        if self.get_visible() and self.menu.is_active():
            self.unread = 0   # already looking at them
        elif now != "less":
            self.show_card(notice)
        if now == "more" and not old and not silenced:
            play_sound()
        self.refresh()

    # --- the portal, for apps in a sandbox ---

    def portal_connected(self, connection, _name):
        connection.register_object(PORTAL_PATH, Gio.DBusNodeInfo.new_for_xml(PORTAL_INTERFACE).interfaces[0],
                                   self.portal_called, lambda *_: GLib.Variant("u", 1), None)

    def portal_called(self, connection, sender, _path, _interface, method, details, reply):
        connection.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                        "GetConnectionUnixProcessID", GLib.Variant("(s)", (sender,)), None,
                        Gio.DBusCallFlags.NONE, 5000, None, self.portal_answer, (sender, method, details, reply))

    def portal_answer(self, connection, result, request):
        sender, method, details, reply = request
        app_id = ""
        try:
            pid = connection.call_finish(result).unpack()[0]
            about = Path(f"/proc/{pid}/root/.flatpak-info").read_text()
            app_id = re.search(r"^name=(.+)$", about, re.M)[1]
        except (GLib.Error, OSError, TypeError):
            pass   # not from a sandbox, or gone already
        owner, number = app_id or sender, details.get_child_value(0).get_string()
        if method == "RemoveNotification":
            self.withdraw(owner, number)
        else:
            about = details.get_child_value(1)

            def text(key):
                value = about.lookup_value(key, GLib.VariantType("s"))
                return value.get_string() if value else ""
            name = next((app["name"] for app in self.menu.apps if app["id"] == app_id), app_id)
            action = text("default-action")
            self.add({"id": number, "sender": sender, "owner": owner, "app": name, "title": text("title"),
                      "body": text("body") or text("markup-body"), "opens": bool(action),
                      "portal": (app_id, action, about.lookup_value("default-action-target", None))}, False)
        reply.return_value(None)

    def invoke(self, notice):
        app_id, action, target = notice["portal"]
        if action.startswith("app.") and app_id:   # the app wants to hear this one directly
            self.connection.call(app_id, "/" + app_id.replace(".", "/").replace("-", "_"),
                                 "org.freedesktop.Application", "ActivateAction",
                                 GLib.Variant("(sava{sv})", (action[4:], [target] if target else [], {})),
                                 None, Gio.DBusCallFlags.NONE, -1, None, None)
            return
        try:
            self.connection.emit_signal(notice["sender"], PORTAL_PATH, PORTAL, "ActionInvoked", GLib.Variant(
                "(ssav)", (notice["id"], action, [target] if target else [])))
        except GLib.Error:
            pass   # the app is gone

