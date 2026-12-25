#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""The vault: keeps every app's own folder encrypted unless that app is open.

  vault.py serve           the service, started at boot
  vault.py create USER     make a vault; the password comes from standard input,
                           and the recovery code is printed
  vault.py login           ask for a name and password on this console, unlock that
                           person's vault, and print the name
  vault.py lock USER       that person logged out here

Each vault has one random secret. It is stored twice, scrambled with the login password and
with the recovery code. Every app's folder gets its own key, made from that secret, and the
kernel does the encrypting. The secret itself never leaves this service.
"""
import fcntl
import hashlib
import hmac
import json
import os
import pwd
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

DATA = Path("/data")
STORE = DATA / "vault"
SOCKET = "/run/vault.sock"
VERIFY = Path(__file__).resolve().parent / "verify.py"
LOCK = VERIFY.with_name("lockscreen.py")
APP_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+){2,}")
CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # none that look alike
# Look at these numbers. LOOK AT THEM. This is how you talk to the kernel: you shout hexadecimal
# into a hole and it says EINVAL.
ADD_KEY, REMOVE_KEY = 0xC0506617, 0xC0406619       # FS_IOC_..., from linux/fscrypt.h
SET_POLICY, GET_POLICY = 0x800C6613, 0xC0096616


# --- the secret on disk ------------------------------------------------------

def stretch(words, salt):
    # Takes 64 MB and a moment on purpose, so guessing passwords is slow.
    return hashlib.scrypt(words.encode(), salt=salt, n=1 << 16, r=8, p=1, maxmem=1 << 27, dklen=96)


def scramble(secret, words):
    salt = secrets.token_bytes(32)
    key = stretch(words, salt)
    hidden = bytes(a ^ b for a, b in zip(secret, key[:64]))
    return {"salt": salt.hex(), "secret": hidden.hex(),
            "check": hmac.digest(key[64:], hidden, "sha256").hex()}


def unscramble(saved, words):
    """The secret, or None if these are not the right words."""
    key, hidden = stretch(words, bytes.fromhex(saved["salt"])), bytes.fromhex(saved["secret"])
    if not hmac.compare_digest(hmac.digest(key[64:], hidden, "sha256"), bytes.fromhex(saved["check"])):
        return None
    return bytes(a ^ b for a, b in zip(hidden, key[:64]))


def new_code():
    letters = "".join(secrets.choice(CODE_LETTERS) for _ in range(30))
    return "-".join(letters[i:i + 5] for i in range(0, 30, 5))


def tidy_code(text):
    return "".join(c for c in text.upper() if c in CODE_LETTERS)


def save(path, content):
    fresh = path.with_suffix(".new")
    fresh.touch(0o600)
    fresh.chmod(0o600)
    with fresh.open("w") as file:
        json.dump(content, file)
        file.flush()
        os.fsync(file.fileno())
    fresh.replace(path)


def create(uid, password, store=STORE):
    store.mkdir(mode=0o700, exist_ok=True)
    path = store / f"{uid}.json"
    if path.exists():
        raise FileExistsError("There already is a vault for this person.")
    secret, code = secrets.token_bytes(64), new_code()
    save(path, {"password": scramble(secret, password), "code": scramble(secret, tidy_code(code)), "apps": {}})
    return code


# --- encrypted folders -------------------------------------------------------

def key_for(secret, app_id):
    return hmac.digest(secret, b"debloat app folder\0" + app_id.encode(), "sha512")


def add_key(key):
    """Give the kernel a key, and get back the name it goes by."""
    argument = bytearray(struct.pack("<II32xII32x", 2, 0, len(key), 0) + key)
    disk = os.open(DATA, os.O_RDONLY)
    try:
        fcntl.ioctl(disk, ADD_KEY, argument)
    finally:
        os.close(disk)
    return bytes(argument[8:24])


def remove_key(name):
    """Lock a folder again. Files still in use stay readable to the program using them."""
    os.sync()   # what was just written has to reach the disk first
    argument = bytearray(struct.pack("<II16s16xI20x", 2, 0, name, 0))
    disk = os.open(DATA, os.O_RDONLY)
    try:
        fcntl.ioctl(disk, REMOVE_KEY, argument)
    except OSError:
        return True   # it was not there any more
    finally:
        os.close(disk)
    return not struct.unpack_from("<I", argument, 40)[0] & 1


def policy_of(folder):
    """The name of the key a folder is encrypted with, or None."""
    argument = bytearray(struct.pack("<Q24x", 24))
    try:
        fcntl.ioctl(folder, GET_POLICY, argument)
    except OSError:
        return None
    return bytes(argument[16:32])


def open_folder(person, app_id):
    """Open ~/.var/app/ID, making it if needed. Links are refused at every step, so nobody can
    point this service, which may do anything, at a folder that is not theirs."""
    here = os.open(person.pw_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in (".var", "app", app_id):
            try:
                os.mkdir(name, 0o755, dir_fd=here)
                made = True
            except FileExistsError:
                made = False
            step = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=here)
            os.close(here)
            here = step
            if made:
                os.fchown(here, person.pw_uid, person.pw_gid)
            elif os.fstat(here).st_uid != person.pw_uid:
                raise PermissionError(f"{name} belongs to someone else")
        return here
    except BaseException:
        os.close(here)
        raise


# --- the service -------------------------------------------------------------

class Vault:
    def __init__(self):
        self.lock = threading.RLock()
        self.secrets = {}     # uid: the secret, while logged in
        self.logins = {}      # uid: how many consoles they are logged in on
        self.open_apps = {}   # (uid, app id): (key name, when)

    def path(self, uid):
        return STORE / f"{int(uid)}.json"

    def unlock(self, uid, password):
        with self.lock:
            saved = json.loads(self.path(uid).read_text())
            secret = unscramble(saved["password"], password)
            if not secret:
                return False
            self.secrets[uid] = secret
            self.logins[uid] = self.logins.get(uid, 0) + 1
            return True

    def recover(self, uid, words, password):
        """The password was changed: open with the old one or the code, and use the new one."""
        with self.lock:
            saved = json.loads(self.path(uid).read_text())
            secret = unscramble(saved["password"], words) or unscramble(saved["code"], tidy_code(words))
            if not secret:
                return False
            saved["password"] = scramble(secret, password)
            save(self.path(uid), saved)
            return self.unlock(uid, password)

    def log_out(self, uid):
        with self.lock:
            self.logins[uid] = self.logins.get(uid, 1) - 1
            if self.logins[uid] > 0:
                return
            self.logins.pop(uid)
            self.secrets.pop(uid, None)
            for owner, app_id in [key for key in self.open_apps if key[0] == uid]:
                self.close_app(owner, app_id)

    def close_app(self, uid, app_id):
        name, _ = self.open_apps.pop((uid, app_id))
        if not remove_key(name):
            self.open_apps[uid, app_id] = (name, time.monotonic())   # still in use; try again later

    def open_app(self, uid, app_id):
        """Unlock an app's folder, if the app is the real one. Returns what went wrong, or None."""
        if not APP_ID.fullmatch(app_id):
            return "That is not an app."
        if uid not in self.secrets:
            return "Your vault is locked. Log out and in again to unlock it."
        person = pwd.getpwuid(uid)
        known = json.loads(self.path(uid).read_text())["apps"].get(app_id, {})
        answer = subprocess.run([sys.executable, str(VERIFY), f"{person.pw_dir}/.local/share/flatpak",
                                 app_id, json.dumps(known)], capture_output=True, text=True)
        if answer.returncode:
            reason = (answer.stderr.strip().splitlines() or ["the check failed"])[-1]
            return f"Its sign-ins stay locked, because this is not the app Flathub signed: {reason}."
        with self.lock:
            if uid not in self.secrets:
                return "You logged out."
            saved = json.loads(self.path(uid).read_text())
            if saved["apps"].get(app_id) != (checked := json.loads(answer.stdout)):
                saved["apps"][app_id] = checked
                save(self.path(uid), saved)
            folder = open_folder(person, app_id)
            try:
                policy = policy_of(folder)
                if not policy and os.listdir(folder):
                    return None   # from before there was a vault: leave it as it is
                name = add_key(key_for(self.secrets[uid], app_id))
                self.open_apps[uid, app_id] = (name, time.monotonic())
                if not policy:
                    # AES-256: XTS for contents, CTS for names, with name lengths rounded up.
                    fcntl.ioctl(folder, SET_POLICY, struct.pack("<BBBBB3x16s", 2, 1, 4, 3, 0, name))
                elif policy != name:
                    return "Its folder was locked with a different vault."
            finally:
                os.close(folder)
        return None

    # Want to know which apps are open? Too bad! Crawl through every process on the machine and
    # read the label on its underwear.
    def running_apps(self):
        """Which apps are open, from what the kernel shows of each program's sandbox."""
        found = set()
        for process in Path("/proc").iterdir():
            if process.name.isdigit():
                try:
                    uid = process.stat().st_uid
                    text = (process / "root/.flatpak-info").read_text()
                except OSError:
                    continue
                if name := re.search(r"^name=(.+)$", text, re.M):
                    found.add((uid, name[1]))
        return found

    def watch(self):
        """Lock each folder again once its app is closed."""
        while True:
            time.sleep(3)
            if not self.open_apps:
                continue
            running = self.running_apps()
            with self.lock:
                for (uid, app_id), (_, since) in list(self.open_apps.items()):
                    if (uid, app_id) not in running and time.monotonic() - since > 15:
                        self.close_app(uid, app_id)

    def lock_screen(self, uid):
        """Start a guard for this person's screen. Returns what went wrong, or None."""
        guard = subprocess.Popen([sys.executable, str(LOCK), "guard", str(uid)], start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        said = guard.stdout.readline()   # an empty line once it is locked
        threading.Thread(target=guard.wait, daemon=True).start()
        return said.strip() or (None if said else "The screen could not be locked.")

    def answer(self, connection):
        with connection:
            connection.settimeout(10)
            _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            try:
                with connection.makefile("rw") as stream:
                    request = json.loads(stream.readline(4096))
                    reply = {"ok": True}
                    if request["do"] == "open":
                        problem = self.open_app(uid, request["app"])
                        reply = {"ok": not problem, "problem": problem}
                    elif request["do"] == "lock screen":   # only ever your own
                        problem = self.lock_screen(uid)
                        reply = {"ok": not problem, "problem": problem}
                    elif uid != 0:   # everything else is for the login screen
                        reply = {"ok": False, "problem": "Only for the system."}
                    elif request["do"] == "unlock":
                        reply = {"ok": self.unlock(request["uid"], request["password"])}
                    elif request["do"] == "recover":
                        reply = {"ok": self.recover(request["uid"], request["words"], request["password"])}
                    elif request["do"] == "log out":
                        self.log_out(request["uid"])
                    stream.write(json.dumps(reply) + "\n")
            except (OSError, ValueError, KeyError, TypeError) as error:
                print(f"vault: {type(error).__name__}: {error}", file=sys.stderr, flush=True)

    def serve(self):
        Path(SOCKET).unlink(missing_ok=True)
        server = socket.socket(socket.AF_UNIX)
        server.bind(SOCKET)
        os.chmod(SOCKET, 0o666)   # anyone may ask; who is asking comes from the kernel
        server.listen(16)
        threading.Thread(target=self.watch, daemon=True).start()
        while True:
            threading.Thread(target=self.answer, args=server.accept()[:1], daemon=True).start()


def ask(**request):
    """Ask the service. None means this computer has no vault."""
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(SOCKET)
            with connection.makefile("rw") as stream:
                stream.write(json.dumps(request) + "\n")
                stream.flush()
                return json.loads(stream.readline() or '{"ok": false, "problem": "The vault did not answer."}')
    except (FileNotFoundError, ConnectionRefusedError):
        return None


# --- logging in --------------------------------------------------------------

# BusyBox has no PAM. I hate that it has no PAM. I have seen PAM. I also hate PAM.
def right_password(user, password):
    saved = next((line.split(":")[1] for line in Path("/etc/shadow").read_text().splitlines()
                  if line.startswith(f"{user}:")), "")
    parts = saved.split("$")
    if len(parts) != 4 or parts[1] != "6":
        return False
    typed = subprocess.run(["cryptpw", "-m", "sha512", "-S", parts[2], "-P", "0"], input=password + "\n",
                           capture_output=True, text=True).stdout.strip()
    return hmac.compare_digest(typed.encode(), saved.encode())


def log_in():
    import theme
    from greeter import greeter, greeting, people
    known, look, screen = people(), "standard", greeter()
    tries = 0
    while screen.patient or tries < 5:
        tries += 1
        password = ""
        if len(known) == 1:
            look = theme.name(pwd.getpwnam(known[0]).pw_dir)
            screen = greeter(look)
        if screen.patient and len(known) == 1:   # no need to ask who it is
            user = known[0]
            screen.show("open", f"Hi, {user}!", *greeting(look))
            password = screen.secret("Password", "Someone else? Just press Enter.")
        if not password:
            user = ""
            while not user:
                screen.show("open", "Hi! Who's there?")
                user = screen.name()
            screen.show("open", f"Hi, {user[:30]}!")
            password = screen.secret("Password")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", user) or not right_password(user, password):
            screen.show("no", "Nope, that's not it." if screen.patient else "Login incorrect")
            time.sleep(3)
            continue
        uid, answers = pwd.getpwnam(user).pw_uid, []
        # The vault takes a moment to open, which is a good moment to say hello.
        unlocking = threading.Thread(target=lambda: answers.append(ask(do="unlock", uid=uid, password=password)))
        unlocking.start()
        screen.welcome(user)
        unlocking.join()
        if (STORE / f"{uid}.json").exists() and not (answers and answers[0] or {}).get("ok"):
            problem = ("Your password was changed,", "so your vault needs the old one", "or your recovery code.")
            for _ in range(3):
                screen.show("no", *problem)
                words = screen.secret("Old password or recovery code", "Enter: leave it locked. Apps won't open.")
                if not words or (ask(do="recover", uid=uid, words=words, password=password) or {}).get("ok"):
                    break
                problem = ("That is not it.",)
        print(user)
        return
    sys.exit(1)


def main():
    command, *rest = sys.argv[1:] or [""]
    if command == "serve":
        Vault().serve()
    elif command == "create" and rest:
        print(create(pwd.getpwnam(rest[0]).pw_uid, sys.stdin.readline().rstrip("\n")))
    elif command == "login":
        log_in()
    elif command == "lock" and rest:
        ask(do="log out", uid=pwd.getpwnam(rest[0]).pw_uid)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()

