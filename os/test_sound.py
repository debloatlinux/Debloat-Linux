#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Test Debloat's sound with a pretend speaker and microphone.

They belong to a private sound server that has no real devices, so nothing is
heard on, or recorded from, the computer running the test.
usage: test_sound.py ISO [SCREENSHOT_DIR]
"""
import array
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from test_storage import PASSWORD, USER, Report, new_disk

RATE = 48000
RAW = f"--raw --format=s16le --rate={RATE} --channels=1"
MAKE_TONE = ("python3 -c 'import array,math; open(\"tone.raw\",\"wb\").write(array.array(\"h\","
             "(int(16000*math.sin(i*math.tau*1000/48000)) for i in range(48000))).tobytes()*40)'")
MEASURE = ("python3 -c 'import array; a=array.array(\"h\",open(\"mic.raw\",\"rb\").read()[-96000:]); "
           "print(len(a), max(a), sum(x<0<=y for x,y in zip(a,a[1:])))'")


class Room:
    """What the virtual machine's sound card is plugged into."""

    def __init__(self):
        self.dir = tempfile.mkdtemp()
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("PULSE", "PIPEWIRE", "DBUS"))}
        self.server = f"unix:{self.dir}/pulse/native"
        self.env = {**keep, "XDG_RUNTIME_DIR": self.dir, "XDG_STATE_HOME": self.dir,
                    "XDG_CONFIG_HOME": self.dir, "PULSE_SERVER": self.server}
        self.process = subprocess.Popen(
            ["dbus-run-session", "--", "sh", "-c",
             "pipewire & until [ -S $XDG_RUNTIME_DIR/pipewire-0 ]; do sleep 0.1; done; "
             "wireplumber & pipewire-pulse & wait"],
            env=self.env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.time() + 10
        while self.pulse("pactl", "info").returncode:
            if time.time() > end:
                raise AssertionError("the pretend sound server did not start")
            time.sleep(0.2)
        for name in ("speakers", "microphone"):
            self.pulse("pactl", "load-module", "module-null-sink", f"sink_name={name}", check=True)
        self.hardware = ("-audiodev", f"pa,id=sound,server={self.server},out.name=speakers,"
                         "in.name=microphone.monitor",
                         "-device", "ich9-intel-hda", "-device", "hda-micro,audiodev=sound")

    def pulse(self, *command, **options):
        return subprocess.run(command, env=self.env, capture_output=True, timeout=20, **options)

    def hear(self, seconds=1.0):
        """Listen to the speaker: how loud it is (0 to 1), and its pitch in Hz."""
        recorder = subprocess.Popen(["parec", "--device=speakers.monitor", *RAW.split()],
                                    env=self.env, stdout=subprocess.PIPE)
        recorder.stdout.read(RATE)   # the first half second may be cut short
        heard = array.array("h", recorder.stdout.read(int(RATE * seconds) * 2))
        recorder.kill()
        recorder.wait()
        recorder.stdout.close()
        loudness = math.sqrt(sum(x * x for x in heard) / len(heard)) / 32768
        return loudness, sum(a < 0 <= b for a, b in zip(heard, heard[1:])) / seconds

    def speak(self, pitch):
        """Play a tone into the microphone until the returned process is killed."""
        tone = array.array("h", (int(16000 * math.sin(i * math.tau * pitch / RATE)) for i in range(RATE)))
        path = Path(self.dir) / "voice.raw"
        path.write_bytes(tone.tobytes() * 60)
        return subprocess.Popen(["pacat", "--device=microphone", *RAW.split(), str(path)], env=self.env)

    def close(self):
        os.killpg(self.process.pid, signal.SIGTERM)
        self.process.wait(timeout=10)
        shutil.rmtree(self.dir, ignore_errors=True)


def main(iso, shots):
    from test_desktop import look, sign_in, start_machine

    report, disk, room, machine = Report("sound"), new_disk(), Room(), None
    expect = report.expect
    try:
        machine, person = start_machine(iso, disk, shots, "sound", 1024, room.hardware)
        time.sleep(3)
        servers = "for p in pipewire wireplumber pipewire-pulse; do pgrep -x $p | wc -l; done | xargs"
        expect("the sound programs are running", (n := machine.run(servers)) == "1 1 1", n)
        sinks = machine.run("pactl list short sinks; pactl list short sources | grep -v monitor")
        expect("finds the speaker and microphone", "alsa_output" in sinks and "alsa_input" in sinks, sinks)
        expect("sound may run ahead of apps, and apps may not",
               (o := machine.run("grep -h 'realtime priority' /proc/$(pidof pipewire | awk '{print $NF}')/limits "
                                 "/proc/$(pidof debloat-desktop)/limits | awk '{print $4}' | xargs")) == "88 0", o)

        machine.run(MAKE_TONE, 30)
        machine.run("volume 100")
        quiet, _ = room.hear()
        expect("silent when nothing is playing", quiet < 0.0005, f"{quiet:.4f}")
        machine.run(f"pacat {RAW} tone.raw 2>/dev/null &")
        time.sleep(1.5)
        full, pitch = room.hear()
        expect("a 1000 Hz tone comes out of the speaker", full > 0.1 and abs(pitch - 1000) < 15,
               f"loudness {full:.3f}, {pitch:.0f} Hz")
        machine.run("volume 50")
        time.sleep(0.5)
        half, _ = room.hear()
        expect("volume 50 is quieter", 0.02 < half / full < 0.5, f"{half:.3f}")

        # The keys on the keyboard, starting from 50.
        person.press("volumeup")
        time.sleep(0.4)
        state = look(machine)
        up = machine.run("volume")
        person.press("volumedown")
        person.press("volumedown")
        time.sleep(0.5)
        down = machine.run("volume")
        person.press("audiomute")
        time.sleep(0.5)
        machine.screenshot("1-muted")
        muted = machine.run("volume")
        silent, _ = room.hear()
        person.press("audiomute")
        time.sleep(0.5)
        back, _ = room.hear()
        expect("volume keys work and show a bar", (up, down, muted, state["volume"]) ==
               ("55", "45", "45 muted", "shown"), f"{up}, {down}, {muted}, bar {state['volume']}")
        expect("mute silences it, and unmute brings it back", silent < 0.0005 and back > 0.005,
               f"{silent:.4f}, {back:.4f}")
        person.command("input-send-event", events=[
            {"type": "key", "data": {"down": True, "key": {"type": "qcode", "data": "volumeup"}}}])
        time.sleep(1.5)
        person.command("input-send-event", events=[
            {"type": "key", "data": {"down": False, "key": {"type": "qcode", "data": "volumeup"}}}])
        time.sleep(0.5)
        held = machine.run("volume")
        time.sleep(1.5)
        state = look(machine)
        expect("holding the key keeps going, and the bar goes away",
               int(held) >= 70 and machine.run("volume") == held and state["volume"] == "hidden", held)
        limit = machine.run("volume 100; volume up").split()
        expect("volume stops at 100", limit == ["100", "100"], limit)

        # The slider beside the clock in the search menu.
        person.point(*SLIDER)
        person.button(True)
        person.button(False)
        time.sleep(1)
        slid = machine.run("volume")
        machine.screenshot("2-menu")
        expect("the slider in search sets the volume", 20 < int(slid.split()[0]) < 80, slid)
        machine.run("pkill pacat")

        voice = room.speak(700)
        time.sleep(0.5)
        machine.run(f"timeout 4 parec {RAW} > mic.raw", 20)
        voice.kill()
        voice.wait()
        samples, peak, pitch = map(int, machine.run(MEASURE).split())
        expect("the microphone hears a 700 Hz tone", samples == RATE and peak > 1000 and abs(pitch - 700) < 15,
               f"peak {peak}, {pitch} Hz")

        machine.run("volume 35")
        time.sleep(2)
        person.press("meta_l-shift-e")
        time.sleep(3)
        gone = machine.run(servers)
        sign_in(machine, person)
        time.sleep(3)
        again = machine.run("volume")
        expect("logging out stops sound, and the volume is remembered", (gone, again) == ("0 0 0", "35"),
               f"{gone}, {again}")
        report.lines.append("INFO  sound uses: " + machine.run(
            "for p in $(pgrep -x 'pipewire|wireplumber|pipewire-pulse'); do awk '/^Pss:/ {print $2}' "
            "/proc/$p/smaps_rollup; done | awk '{s+=$1} END {print int(s/1024)\" MB\"}'"))
        report.lines.append("INFO  sound log: " + (machine.run(
            "sort /run/user/1000/sound.log | uniq -c | tail -n 15") or "empty"))
    except (AssertionError, OSError, ValueError, subprocess.SubprocessError) as error:
        expect("run", False, error)
        if machine:
            try:
                machine.screenshot("failure")
                report.lines.append(machine.run("tail -n 20 /run/user/1000/sound.log"))
            except (AssertionError, OSError):
                pass
    finally:
        if machine:
            machine.process.kill()
        disk.unlink()
        room.close()
    return report


SLIDER = (850, 685)

if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    result = main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
    print("\n".join(result.lines))
    sys.exit(not result.ok)
