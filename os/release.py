#!/usr/bin/env python3
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
"""Make a signed update out of a finished build, as a folder to put on a web server.

usage: release.py BUILD_FOLDER OUTPUT_FOLDER --key KEY --news "What changed" [--news ...] [--security]

Make a key once, on a computer you trust, and keep a copy of it offline. Whoever has it can
send updates to everyone:
    gpg --quick-generate-key "Debloat updates" ed25519 sign never
What computers need to recognise it, as /etc/debloat/updates.gpg, is only its public half:
    gpg --export "Debloat updates" > updates.gpg
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def make(files, version, output, key, news, security=False):
    """files: the name each file gets, and where it is now."""
    target = output / str(version)
    if target.exists():
        sys.exit(f"Version {version} was already made. Raise the number in os/version first.")
    target.mkdir(parents=True)
    about = {}
    for name, source in files.items():
        shutil.copyfile(source, target / name)
        with open(target / name, "rb") as file:
            about[name] = {"sha256": hashlib.file_digest(file, "sha256").hexdigest(),
                           "size": (target / name).stat().st_size}
    description = output / "release.new"
    description.write_text(json.dumps({"version": version, "news": news, "security": security, "files": about},
                                      indent=1) + "\n")
    signature = output / "release.new.sig"
    signature.unlink(missing_ok=True)
    subprocess.run(["gpg", "--batch", "--local-user", key, "--output", str(signature),
                    "--detach-sign", str(description)], check=True)
    # The files first, then the description that points at them.
    os.replace(signature, output / "release.json.sig")
    os.replace(description, output / "release.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(usage=__doc__.split("usage: ")[1])
    parser.add_argument("build", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--key", required=True)
    parser.add_argument("--news", action="append", required=True)
    parser.add_argument("--security", action="store_true")
    options = parser.parse_args()
    make({"debloat.sfs": options.build / "iso/debloat.sfs", "kernel": options.build / "iso/boot/kernel",
          "debloat.img": options.build / "iso/boot/debloat.img", "nvidia.sfs": options.build / "nvidia.sfs"},
         int((options.build / "root/usr/share/debloat/version").read_text()), options.output,
         options.key, options.news, options.security)
