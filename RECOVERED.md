# Debloat source, recovered from saved sessions

Everything both saved sessions still held has been read. The original is on the PC: do not overwrite it with this.
Files are rebuilt from the last full copy seen plus later edits, so small differences are possible.

## Checked on 25 December, on Ubuntu 26.04
- `os/desktop.c` compiles, and it runs with `debloat/menu.py` and `themes.py` on a virtual screen
- `os/init.c` compiles. Python files pass a lint, shell files a syntax check
- NOT done: building the system image, booting it, or running any of the test suites

## Still missing
- `os/kernel.config` (91 lines; pieces in `fragments/`)
- `os/test_apps.py` after line 75 (of about 106)
- `os/rootfs/etc/`: `nsswitch.conf`, `passwd`, `shadow`, `xdg/foot/foot.ini` (first lines in `fragments/`)
- Pictures: `os/boot.png`, `debloat/wallpaper/default.png`, the final `standard.png` (an older one is here),
  and every logo size except 256
- `HATE.txt` (a list of comments that are in the code itself)


Left out of this repository: the edit scripts and the Windows disk scripts, which were for one computer only.
