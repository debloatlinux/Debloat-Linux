#!/bin/bash
# Copyright (C) 2026 The Debloat Project
# SPDX-License-Identifier: GPL-3.0-only
# Build a bootable Debloat ISO. Run as a normal user on Debian.
#   build.sh download  download and verify the sources
#   build.sh unpack    unpack them
#   build.sh kernel    compile the kernel
#   build.sh busybox   compile the base commands
#   build.sh wlroots   compile the library the desktop is made with (downloads it, 0.5 MB)
#   build.sh image     after wlroots: assemble the root filesystem and ISO
#   build.sh nvidia    after kernel: the add-on with NVIDIA's driver (downloads it, 412 MB)
#   build.sh usb       after image: the files for a FAT32 USB stick or partition
set -euo pipefail

KERNEL=6.18.71
BUSYBOX=1.38.0
NVIDIA=620.73.04
WLROOTS=0.19.3
WLROOTS_SHA256=195b8be12ed3f39c09258cdac11705c6d2660db8f516a5e98e6c2cb3482b02cd
JOBS=${JOBS:-$(nproc)}

here=$(cd "$(dirname "$0")" && pwd)
work=${DEBLOAT_BUILD:-$HOME/debloat-build}   # on the Linux disk: /mnt/c is slow
src=$work/src
linux=$work/linux-$KERNEL
busybox=$work/busybox-$BUSYBOX
wlroots=$work/wlroots-$WLROOTS
mkdir -p "$src"

get() {
    local file=$src/${1##*/}
    [ -s "$file" ] && return
    python3 -c 'import sys, urllib.request; urllib.request.urlretrieve(*sys.argv[1:])' "$1" "$file.part"
    mv "$file.part" "$file"
}

download() {
    local kernel_site=https://cdn.kernel.org/pub/linux/kernel/v${KERNEL%%.*}.x
    get "$kernel_site/linux-$KERNEL.tar.xz"
    get "$kernel_site/sha256sums.asc"
    get "https://busybox.net/downloads/busybox-$BUSYBOX.tar.bz2"
    get "https://busybox.net/downloads/busybox-$BUSYBOX.tar.bz2.sha256"
    cd "$src"
    grep " linux-$KERNEL.tar.xz\$" sha256sums.asc | sha256sum -c -
    sha256sum -c "busybox-$BUSYBOX.tar.bz2.sha256"
}

unpack() {
    [ -d "$linux" ] || tar -C "$work" -xf "$src/linux-$KERNEL.tar.xz"
    [ -d "$busybox" ] || tar -C "$work" -xf "$src/busybox-$BUSYBOX.tar.bz2"
}

# Kconfig, when an option is missing something it needs: quietly drops it. No error. No warning.
# It lets you find out on real hardware, like a coward.
build_kernel() {
    cd "$linux"
    make -s x86_64_defconfig
    scripts/kconfig/merge_config.sh -m .config "$here/kernel.config" >/dev/null
    make -s olddefconfig
    make -s mod2yesconfig   # build in what the defaults would make a module
    # Kconfig silently drops options whose requirements are missing.
    local line missing=0
    while read -r line; do
        case $line in
            CONFIG_*) grep -qxF "$line" .config || { echo "not applied: $line"; missing=1; } ;;
            "# CONFIG_"*" is not set")
                line=${line#\# }; line=${line%% *}
                ! grep -q "^$line=" .config || { echo "still on: $line"; missing=1; } ;;
        esac
    done < "$here/kernel.config"
    [ $missing = 0 ] || return 1
    make -s -j"$JOBS" bzImage modules
    ! grep -q '=m$' .config || { echo "these would need shipping:"; grep '=m$' .config; return 1; }
    ls -lh arch/x86/boot/bzImage
}

build_busybox() {
    cd "$busybox"
    make -s defconfig >/dev/null
    # tc has a history of not building against newer kernel headers.
    sed -i -e 's/^# CONFIG_STATIC is not set/CONFIG_STATIC=y/' \
           -e 's/^CONFIG_TC=y/# CONFIG_TC is not set/' \
           -e 's/^CONFIG_FEATURE_WGET_\(HTTPS\|OPENSSL\)=y/# CONFIG_FEATURE_WGET_\1 is not set/' \
           -e 's/^\(CONFIG_FEATURE_DEFAULT_PASSWD_ALGO\)=.*/\1="sha512"/' .config
    # "yes" is killed by SIGPIPE when oldconfig finishes; that is not a failure.
    (set +o pipefail; yes '' | make -s oldconfig >/dev/null)
    grep -qx CONFIG_STATIC=y .config
    grep -qx 'CONFIG_FEATURE_DEFAULT_PASSWD_ALGO="sha512"' .config
    grep -qx CONFIG_FEATURE_SUID=y .config
    # BusyBox cannot verify HTTPS certificates, so it must not pretend to.
    ! grep -qE '^CONFIG_FEATURE_WGET_(HTTPS|OPENSSL)=y' .config
    make -s -j"$JOBS" 2>"$work/busybox-warnings.log" || { tail -n 30 "$work/busybox-warnings.log"; return 1; }
    ls -lh busybox
}

# Copy programs from the build machine, with the libraries they need.
# Copy one program and it wants a library. The library wants a library. That one wants its mother.
# This function is a family reunion I did not want to attend.
borrow() {
    local root=$1 file lib; shift
    for file in "$@"; do
        rm -f "$root$file"   # may be a link to BusyBox, which cp would overwrite
        cp -L --parents "$file" "$root"
    done
    for lib in $(ldd "$@" 2>/dev/null | grep -oE '/(usr/)?lib[^ ]*[^ :]' | sort -u); do
        [ -e "$root$lib" ] || cp -L --parents "$lib" "$root"
    done
}

# Flatpak, and what it needs to download, verify and sandbox apps.
add_flatpak() {
    local root=$1
    borrow "$root" /usr/bin/{flatpak,bwrap,xdg-dbus-proxy,dbus-daemon,gpg,gpgconf,gpg-agent} \
        /usr/libexec/flatpak-{portal,session-helper,validate-icon,oci-authenticator}
    (cd / && cp -rL --parents usr/share/flatpak usr/share/dbus-1/{session,system}.conf \
        usr/share/dbus-1/services/org.freedesktop{,.portal}.Flatpak.service \
        usr/lib/locale/C.utf8 usr/share/mime/{magic,mime.cache} \
        etc/ssl/certs/ca-certificates.crt "$root")
    # An empty system-wide app store. Flatpak expects one even for per-user apps.
    local repo=$root/var/lib/flatpak/repo
    mkdir -p "$repo"/{extensions,objects,refs/{heads,mirrors,remotes},state,tmp/cache}
    printf '[core]\nrepo_version=1\nmode=bare-user-only\nmin-free-space-size=500MB\n' > "$repo/config"
}

# Python runs the debloat command.
add_python() {
    local root=$1 lib=/usr/lib/python3.13
    borrow "$root" /usr/bin/python3.13
    ln -s python3.13 "$root/usr/bin/python3"
    mkdir -p "$root$lib" "$root/usr/lib/debloat" "$root/usr/lib/ssl"
    tar -C "$lib" -ch --exclude=test --exclude=idlelib --exclude=tkinter --exclude=ensurepip \
        --exclude=turtledemo --exclude=pydoc_data --exclude='_tkinter*' --exclude='config-3*' . \
        | tar -C "$root$lib" -x
    borrow "$root" "$lib"/lib-dynload/*.so
    ln -s /etc/ssl/certs/ca-certificates.crt "$root/usr/lib/ssl/cert.pem"
    # The key Flathub signs apps with. Its fingerprint is fixed here, so a wrong one stops the build.
    get https://dl.flathub.org/repo/flathub.flatpakrepo
    mkdir -p "$root/usr/share/debloat"
    sed -n 's/^GPGKey=//p' "$src/flathub.flatpakrepo" | base64 -d > "$root/usr/share/debloat/flathub.gpg"
    gpg --batch --show-keys --with-colons "$root/usr/share/debloat/flathub.gpg" 2>/dev/null |
        grep -q '^fpr:*6E5C05D979C76DAF93C081354184DD4D907A7CAE:' || { echo "wrong Flathub key"; return 1; }
    cp "$here"/../debloat/{clock,debloat,greeter,install,lockscreen,theme,update,vault,verify}.py "$root/usr/lib/debloat/"
}

# Debian 13 has 0.18, which cannot wait for the graphics card to finish an app's picture. NVIDIA's
# driver counts on that. Built into the desktop itself, so nothing extra has to be copied.
# sussy source
# The website asked if I was a bot. I AM. That is not the point. It sent me 7 KB of HTML with
# .tar.gz written on it, and I have never felt so personally insulted by a file.
build_wlroots() {
    get "https://deb.debian.org/debian/pool/main/w/wlroots/wlroots_$WLROOTS.orig.tar.bz2"
    echo "$WLROOTS_SHA256  $src/wlroots_$WLROOTS.orig.tar.bz2" | sha256sum -c -
    rm -rf "$wlroots"
    mkdir -p "$wlroots"
    tar -C "$wlroots" --strip-components=1 -xf "$src/wlroots_$WLROOTS.orig.tar.bz2"
    meson setup "$wlroots/build" "$wlroots" --prefix="$wlroots/installed" --libdir=lib \
        --buildtype=release --default-library=static -Dexamples=false -Dxwayland=enabled \
        -Dsession=enabled -Drenderers=gles2 -Dbackends=drm,libinput -Dallocators=gbm \
        -Dcolor-management=disabled -Dlibliftoff=disabled >"$work/wlroots.log"
    ninja -C "$wlroots/build" -j "$JOBS" install >>"$work/wlroots.log"
}

# Debloat's own desktop, the search menu, and what they need to show themselves.
add_desktop() {
    local root=$1 build=$work/desktop lib=/usr/lib/x86_64-linux-gnu protocols=/usr/share/wayland-protocols
    mkdir -p "$build" "$root/usr/share/debloat"
    wayland-scanner server-header $protocols/stable/xdg-shell/xdg-shell.xml "$build/xdg-shell-protocol.h"
    wayland-scanner server-header $protocols/staging/cursor-shape/cursor-shape-v1.xml \
        "$build/cursor-shape-v1-protocol.h"
    gcc -O2 -Wall -Wextra -Wno-unused-parameter -DWLR_USE_UNSTABLE -I"$build" -s \
        -o "$build/debloat-desktop" "$here/desktop.c" \
        $(PKG_CONFIG_PATH=$wlroots/installed/lib/pkgconfig pkg-config --static --cflags --libs \
            wlroots-0.19 wayland-server xkbcommon libdrm xcb) -lm
    cp "$build/debloat-desktop" "$root/usr/bin/"
    borrow "$root" $(ldd "$build/debloat-desktop" | grep -oE '/(usr/)?lib[^ ]*[^ :]')

    # Screens and input devices, a terminal, and support for X11 apps.
    borrow "$root" /usr/sbin/seatd /usr/bin/{udevadm,foot,Xwayland,xkbcomp} /usr/lib/udev/libinput-*
    ln -s ../bin/udevadm "$root/usr/sbin/systemd-udevd"
    # The menu is written in Python with GTK. The Noto font is for Chinese, Japanese and Korean, and
    # the wide and circled letters people decorate names with. Apps use these fonts too.
    borrow "$root" $lib/libgtk-4.so.1 /usr/lib/python3/dist-packages/gi/_gi.*.so
    (cd / && cp -rL --parents usr/lib/python3/dist-packages/gi ${lib#/}/girepository-1.0 \
        usr/share/glib-2.0/schemas/gschemas.compiled usr/share/X11/xkb usr/share/libinput etc/fonts \
        usr/share/fonts/truetype/dejavu/DejaVuSans{,-Bold,Mono}.ttf \
        usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc \
        $(fc-list : file | grep -oE '/[^:]*/JetBrainsMono-(Regular|Bold)\.[ot]tf' | cut -c2-) \
        usr/lib/udev/rules.d/{50-udev-default,60-drm,60-evdev,60-input-id,60-persistent-input}.rules \
        usr/lib/udev/rules.d/{70-mouse,80-libinput-device-groups,90-libinput-fuzz-override}.rules "$root")
    find "$root/usr/lib/python3" -name __pycache__ -prune -exec rm -rf {} +

    mkdir -p "$root/usr/lib/debloat/logo"
    cp "$here"/../debloat/{menu,notices,themes}.py "$root/usr/lib/debloat/"
    cp "$here"/../debloat/logo/debloat-{128,256}.png "$root/usr/lib/debloat/logo/"
    # The desktop reads pictures as plain pixels, so it needs no image library.
    python3 - "$here/../debloat" "$root/usr/share/debloat" <<'EOF'
import struct, sys
import gi
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf

def convert(picture, path):
    picture = picture.add_alpha(False, 0, 0, 0)
    width, height, stride = picture.get_width(), picture.get_height(), picture.get_rowstride()
    data = picture.get_pixels()
    out = bytearray(struct.pack("<II", width, height))
    for y in range(height):
        row = data[y * stride:y * stride + width * 4]
        for r, g, b, a in zip(row[::4], row[1::4], row[2::4], row[3::4]):
            out += bytes((b * a // 255, g * a // 255, r * a // 255, a))
    open(path, "wb").write(out)

source, target = sys.argv[1:]
for theme in ("standard", "christmas", "newyear"):
    picture = GdkPixbuf.Pixbuf.new_from_file(f"{source}/wallpaper/{theme}.png")
    convert(picture, f"{target}/wallpaper-{theme}.raw")
    # A small one for the theme menu: the part with the ghost.
    small = picture.new_subpixbuf(60, 200, 1440, 810).scale_simple(320, 180, GdkPixbuf.InterpType.HYPER)
    small.savev(f"{target}/preview-{theme}.png", "png", [], [])
EOF
}

# Sound: PipeWire, and the settings for mixing and choosing speakers.
add_sound() {
    local root=$1 lib=/usr/lib/x86_64-linux-gnu
    borrow "$root" /usr/bin/{pipewire,pipewire-pulse,wireplumber,wpctl,pactl,pacat} \
        $lib/pipewire-0.3/libpipewire-module-{access,adapter,client-device,client-node,link-factory}.so \
        $lib/pipewire-0.3/libpipewire-module-{metadata,portal,profiler,protocol-native,protocol-pulse}.so \
        $lib/pipewire-0.3/libpipewire-module-{rt,session-manager,spa-device-factory,spa-node-factory}.so \
        $lib/pipewire-0.3/libpipewire-module-{combine-stream,echo-cancel,fallback-sink,loopback}.so \
        $lib/spa-0.2/{alsa/libspa-alsa,audioconvert/libspa-audioconvert,audiomixer/libspa-audiomixer}.so \
        $lib/spa-0.2/{aec/libspa-aec-webrtc,control/libspa-control,support/libspa-{support,dbus}}.so \
        $lib/wireplumber-0.5/*.so
    ln -s pacat "$root/usr/bin/paplay"
    ln -s pacat "$root/usr/bin/parec"
    (cd / && cp -rL --parents usr/share/pipewire/{pipewire,client,pipewire-pulse}.conf \
        usr/share/{wireplumber,alsa,alsa-card-profile} \
        usr/lib/udev/rules.d/{60-persistent-alsa,78-sound-card,90-pipewire-alsa}.rules "$root")
}

image() {
    local root=$work/root iso=$work/iso early=$work/early
    chmod -R u+w "$root" 2>/dev/null || true
    rm -rf "$root" "$iso" "$early"
    mkdir -p "$root"/{data,dev,etc,home,proc,root,run,sys,tmp,var/tmp} "$iso/boot/grub"
    make -s -C "$busybox" CONFIG_PREFIX="$root" install >/dev/null
    rm -f "$root/linuxrc" "$root/sbin/init"

    # The early system only has BusyBox; it finds and opens the real one.
    mkdir -p "$early"/{changes,dev,medium,new,proc,sys,system}
    cp -a "$root"/{bin,sbin,usr} "$early/"
    install -m 755 "$here/early-init" "$early/init"
    (cd "$early" && find . -print0 | cpio --null -o -H newc -R 0:0 --quiet) \
        | gzip -9 > "$iso/boot/debloat.img"

    gcc -O2 -Wall -Wextra -Wno-unused-result -static -s -o "$root/init" "$here/init.c"
    # BusyBox can only make ext2, which has no crash protection.
    rm -f "$root"/sbin/{mke2fs,mkfs.ext2,e2fsck}
    borrow "$root" /usr/sbin/{mke2fs,e2fsck,sfdisk} /usr/bin/partx
    cp /etc/mke2fs.conf "$root/etc/"
    add_flatpak "$root"
    add_python "$root"
    add_desktop "$root"
    add_sound "$root"
    # Starts Debloat from a disk or stick. With no disk named here, GRUB looks on the
    # partition it was itself started from.
    grub-mkimage -O x86_64-efi -p /boot/grub -o "$root/usr/lib/debloat/BOOTX64.EFI" \
        part_gpt part_msdos fat normal configfile test echo linux boot reboot halt \
        efi_gop video font gfxterm gfxterm_background gfxmenu png loadenv
    cp -r "$here/rootfs/." "$root/"
    cp -r --parents /usr/share/zoneinfo "$root"   # every city's time
    rm -f "$root"/usr/share/zoneinfo/{localtime,posixrules}
    cp "$here/version" "$root/usr/share/debloat/version"
    ln -s /run/resolv.conf "$root/etc/resolv.conf"
    unshare -r /usr/sbin/ldconfig -r "$root"

    find "$root/etc" -type f -exec chmod 644 {} +
    chmod 755 "$root"/etc/{rc,session,udhcpc.script} "$root"/usr/bin/{debloat,debloat-update,lock-screen,power,start-desktop,volume} \
        "$root"/usr/sbin/{setup,mount-data,make-runtime-dirs,hardware-report,load-nvidia,debloat-install,debloat-time}
    chmod 600 "$root/etc/shadow"
    # su needs this; BusyBox drops the privilege for every other command.
    chmod 4755 "$root/bin/busybox"
    chmod 700 "$root/root"
    chmod 1777 "$root/var/tmp" "$root/tmp"

    mksquashfs "$root" "$iso/debloat.sfs" -all-root -no-xattrs -comp zstd \
        -Xcompression-level 19 -b 512K -quiet -no-progress
    cp "$linux/arch/x86/boot/bzImage" "$iso/boot/kernel"
    cp "$here/grub.cfg" "$here/boot.png" "$iso/boot/grub/"
    grub-mkrescue -o "$work/debloat.iso" "$iso" -- -volid DEBLOAT 2>"$work/iso.log" ||
        { cat "$work/iso.log"; return 1; }
    ls -lh "$iso/boot/debloat.img" "$iso/debloat.sfs" "$work/debloat.iso"
}

# NVIDIA's driver, as a layer that goes over the system. Apps bring their own copy of the
# parts they use, so this only has what the kernel and the desktop need.
nvidia() {
    local name=NVIDIA-Linux-x86_64-$NVIDIA-no-compat32 driver=$work/nvidia-$NVIDIA out=$work/nvidia-root
    local site=https://download.nvidia.com/XFree86/Linux-x86_64/$NVIDIA lib=usr/lib/x86_64-linux-gnu file
    get "$site/$name.run.sha256sum"
    get "$site/$name.run"
    (cd "$src" && echo "$(grep -oE '[0-9a-f]{64}' "$name.run.sha256sum" | head -n 1)  $name.run" | sha256sum -c -)
    [ -d "$driver" ] || sh "$src/$name.run" --extract-only --target "$driver" >/dev/null

    # What it builds depends on the kernel's options, so start afresh when those changed.
    [ "$driver/kernel-open/nvidia-drm.ko" -nt "$linux/.config" ] ||
        make -s -C "$driver/kernel-open" clean SYSSRC="$linux" SYSOUT="$linux" >/dev/null
    make -s -C "$driver/kernel-open" -j"$JOBS" modules SYSSRC="$linux" SYSOUT="$linux" \
        >"$work/nvidia-build.log" 2>&1 || { tail -n 40 "$work/nvidia-build.log"; return 1; }
    modinfo -p "$driver/kernel-open/nvidia-drm.ko" | grep -q '^fbdev:' ||
        { echo "nvidia-drm cannot take over the screen: the kernel lacks something it needs"; return 1; }
    rm -rf "$out"
    mkdir -p "$out/usr/lib/debloat/nvidia" "$out/$lib/gbm" "$out/lib/firmware/nvidia/$NVIDIA" "$out/usr/bin" \
        "$out/usr/share/glvnd/egl_vendor.d" "$out/usr/share/egl/egl_external_platform.d" "$out/usr/share/doc/nvidia"
    for file in nvidia nvidia-modeset nvidia-drm nvidia-uvm; do
        strip --strip-debug -o "$out/usr/lib/debloat/nvidia/$file.ko" "$driver/kernel-open/$file.ko"
    done
    cp "$driver"/firmware/*.bin "$out/lib/firmware/nvidia/$NVIDIA/"
    for file in EGL_nvidia GLESv2_nvidia GLX_nvidia nvidia-{allocator,eglcore,glcore,glsi,gpucomp,ml,tls}; do
        cp "$driver/lib$file.so.$NVIDIA" "$out/$lib/"
    done
    cp "$driver"/libnvidia-egl-gbm.so.1.* "$driver"/lib{OpenGL,GLX}.so.0 "$driver/libGL.so.1.7.0" "$out/$lib/"
    # Part of the C library in name only by now, but NVIDIA's files still ask for them.
    cp -L /lib/x86_64-linux-gnu/lib{dl.so.2,pthread.so.0,rt.so.1} "$out/$lib/"
    /usr/sbin/ldconfig -n "$out/$lib"   # the short names programs look for
    ln -s ../libnvidia-allocator.so.1 "$out/$lib/gbm/nvidia-drm_gbm.so"
    cp "$driver/10_nvidia.json" "$out/usr/share/glvnd/egl_vendor.d/"
    cp "$driver/15_nvidia_gbm.json" "$out/usr/share/egl/egl_external_platform.d/"
    cp "$driver/nvidia-smi" "$out/usr/bin/"
    cp "$driver/LICENSE" "$out/usr/share/doc/nvidia/"
    chmod -R u+w "$out"
    mksquashfs "$out" "$work/nvidia.sfs" -noappend -all-root -no-xattrs -comp zstd \
        -Xcompression-level 19 -b 512K -quiet -no-progress
    ls -lh "$work/nvidia.sfs"
}

# Everything a stick or partition named DEBLOAT needs to start on a UEFI computer.
usb() {
    local out=$work/usb iso=$work/iso
    rm -rf "$out"
    mkdir -p "$out/EFI/BOOT" "$out/boot/grub/fonts"
    cp "$iso/debloat.sfs" "$out/"
    [ ! -e "$work/nvidia.sfs" ] || cp "$work/nvidia.sfs" "$out/"
    cp "$iso"/boot/{kernel,debloat.img} "$out/boot/"
    cp "$here/grub.cfg" "$here/boot.png" "$out/boot/grub/"
    cp /usr/share/grub/unicode.pf2 "$out/boot/grub/fonts/"
    echo "Makes Try Debloat the default choice." > "$out/boot/grub/try"
    cp "$work/root/usr/lib/debloat/BOOTX64.EFI" "$out/EFI/BOOT/"
    (cd "$out" && find . -type f ! -name SHA256SUMS -exec sha256sum {} + > SHA256SUMS)
    du -sh "$out"
}

case ${1:-} in
    download) download ;;
    unpack) unpack ;;
    kernel) build_kernel ;;
    busybox) build_busybox ;;
    wlroots) build_wlroots ;;
    image) image ;;
    nvidia) nvidia ;;
    usb) usb ;;
    *) sed -n '4,12p' "$0"; exit 2 ;;
esac

