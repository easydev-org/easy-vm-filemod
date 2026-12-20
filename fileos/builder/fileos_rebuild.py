#!/usr/bin/env python3
"""easyfsmod — REBUILD THE FileOS APPLIANCE DISK FOR ONE OS.

The whole pipeline, driven from the OLD FileOS appliance (the "builder" that already boots and runs
the agent), exactly as validated interactively:

  1. fetch the mature distro rootfs (Alpine minirootfs, NetBSD sets, FreeBSD sets, OpenBSD base+bsd,
     DragonFly image, OmniOS cloud image, Solaris official anyvm image)
  2. slim it (drop docs/locales/compilers/daemons/package manager, keep agent + fs tools)
  3. build a fresh disk image with the unified geometry:
         GPT + 64 MiB ESP + 1 GiB root partition (Solaris: 3 GiB)
  4. inside the OLD FileOS appliance (firmware-booted, native tools), create the filesystem on the
     target, import the slimmed tree, write the boot config (fstab/loader.conf/boot.conf/SMF),
     install the NEW self-built kernel and the Rust easy-hypervisor-agent, install the bootloader
     (GRUB / loader.efi / bootx64.efi / installboot / bootadm update-archive)
  5. zstd -19 -> `fileos-<os>.raw.zst`

`build_<os>(work, old_disk, kernel_path)` returns the packed `.zst` path. The old disk is copied to
a private scratch copy before booting, so it is never modified.
"""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import time

from .fileos_agent import fetch as fetch_agent

ESP_MIB = 64
ROOT_GIB = 1


def say(msg: str) -> None:
    print("fileos_rebuild: %s" % msg, flush=True)


def _run(argv: list[str], *, cwd: pathlib.Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    say("$ %s" % " ".join(argv[:6]))
    r = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise SystemExit("command failed (%d): %s\n%s" % (r.returncode, " ".join(argv[:8]),
                                                          ((r.stdout or "") + (r.stderr or ""))[-1200:]))
    return r


def _fetch(url: str, dest: pathlib.Path) -> pathlib.Path:
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    say("fetch %s" % url)
    r = subprocess.run(["curl", "-fsSL", "--retry", "5", "--retry-all-errors", "--retry-delay", "3",
                        "-C", "-", "-o", str(part), url])
    if r.returncode != 0:
        part.unlink(missing_ok=True)
        raise SystemExit("fetch failed: %s" % url)
    part.rename(dest)
    return dest


def _appliance(work: pathlib.Path, old_disk: pathlib.Path, *, usb: str = "qemu-xhci", nic: str | None = None,
               mem_mib: int = 2048):
    from ..launch import Appliance
    scratch = work / "old.raw"
    if not scratch.exists():
        subprocess.run(["cp", "--sparse=always", str(old_disk), str(scratch)], check=True)
    kw = {"nic": nic} if nic else {}
    return Appliance(work / "vm", kernel=None, appliance_disk=str(scratch), target=None,
                     machine="q35,accel=kvm,vmport=off", boot_mode="firmware", hotplug_usb=True,
                     usb_ctrl=usb, mem_mib=mem_mib, smp=1,
                     accel=os.environ.get("EASYFSMOD_ACCEL", "kvm"),
                     # vendor-neutral CPU: the CI runner may be Intel or AMD; `host` on AMD makes
                     # the old DragonFly appliance trap on wrmsr (PMU) during boot.
                     cpu=os.environ.get("EASYFSMOD_CPU", "qemu64"),
                     ovmf_code=os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd"),
                     ovmf_vars=os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd"), **kw)


def _make_gpt(disk: pathlib.Path, *, root_gib: int = ROOT_GIB, esp_sectors: int = ESP_MIB * 2048,
              align: int = 2048, root_type: str = "8300", esp_type: str = "ef00",
              esp_name: str = "EFI", root_name: str = "root", extra_boot: bool = False) -> None:
    """Create an empty disk with GPT: p1=ESP 64 MiB, p2=root (rest minus optional 8 MiB p9 boot)."""
    total = root_gib * 1024 * 1024 * 1024 // 512
    if align == 2048:
        p1s = 2048
    else:
        p1s = align
    p1e = p1s + esp_sectors - 1
    if align == 2048:
        p2s = (p1e + 1 + 2047) // 2048 * 2048
    else:
        p2s = p1e + 1
    if extra_boot:
        p9e = total - 34
        p9s = p9e - 16384 + 1
        p2e = p9s - 1
    else:
        p2e = total - 34
    if disk.exists():
        disk.unlink()
    subprocess.run(["truncate", "-s", "%d" % (root_gib * 1024 * 1024 * 1024), str(disk)], check=True)
    subprocess.run(["sgdisk", "-o", str(disk)], check=True, capture_output=True)
    cmds = [["--set-alignment=1" if align != 2048 else "--set-alignment=2048",
             "-n", "1:%d:%d" % (p1s, p1e), "-t", "1:" + esp_type, "-c", "1:" + esp_name],
            ["--set-alignment=1" if align != 2048 else "--set-alignment=2048",
             "-n", "2:%d:%d" % (p2s, p2e), "-t", "2:" + root_type, "-c", "2:" + root_name]]
    if extra_boot:
        cmds.append(["--set-alignment=1", "-n", "9:%d:%d" % (p9s, p9e), "-t", "9:bf07", "-c", "9:boot"])
    for c in cmds:
        subprocess.run(["sgdisk"] + c + [str(disk)], check=True, capture_output=True)



# --- tiny local replacements for the easyvm.rootfs helpers (no external dependency) --------------
def _unpack_tar(img: pathlib.Path, tree: pathlib.Path) -> None:
    tree.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["tar", "xzf", str(img), "-C", str(tree)], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("untar %s failed: %s" % (img.name, r.stderr[-300:]))


def _device_nodes(tree: pathlib.Path) -> None:
    """Create the /dev nodes a chrooted package manager expects (needs MKNOD / root)."""
    dev = tree / "dev"
    dev.mkdir(parents=True, exist_ok=True)
    # (name, major, minor, mode, block?) — loop-control + loop0..7 are needed by `mount -o loop`
    # (busybox mount opens /dev/loop-control to pick a free loop device; without it: EINVAL).
    nodes = [("null", 1, 3, 0o666, False), ("zero", 1, 5, 0o666, False), ("full", 1, 7, 0o666, False),
             ("random", 1, 8, 0o666, False), ("urandom", 1, 9, 0o666, False), ("tty", 1, 0, 0o666, False),
             ("loop-control", 10, 237, 0o600, False)]
    nodes += [("loop%d" % i, 7, i, 0o600, True) for i in range(8)]
    for name, major, minor, mode, blk in nodes:
        p = dev / name
        if p.exists():
            continue
        kind = 0o060000 if blk else 0o020000
        try:
            os.mknod(str(p), kind | mode, os.makedev(major, minor))
        except OSError:
            subprocess.run(["sudo", "mknod", "-m", oct(mode)[2:], str(p), "b" if blk else "c",
                            str(major), str(minor)], capture_output=True)


def _chroot(tree: pathlib.Path, argv: list[str], step: str) -> None:
    """Run argv inside the tree (its own package manager); needs root + binfmt for the tree's libc."""
    # pass proxy settings through (apk uses http_proxy/https_proxy); a no-op on a direct runner.
    env = dict(os.environ)
    # on a GitHub runner we are not root: chroot needs sudo (passwordless); on a root host it is a no-op
    pre = [] if os.geteuid() == 0 else ["sudo"]
    r = subprocess.run(pre + ["chroot", str(tree)] + argv, capture_output=True, text=True, env=env)
    if os.geteuid() != 0:
        # the root chroot created root-owned dirs/files (e.g. /etc/init.d); give them back to the
        # runner user so the later plain-file writes (rcS, fstab, agent) succeed.
        subprocess.run(["sudo", "chown", "-R", "%d:%d" % (os.getuid(), os.getgid()), str(tree)],
                       capture_output=True)
    if r.returncode != 0:
        raise SystemExit("%s failed (%d): %s" % (step, r.returncode, ((r.stdout or "") + (r.stderr or ""))[-1200:]))


def _mke2fs(tree: pathlib.Path, out: pathlib.Path, *, size_mb: int) -> None:
    subprocess.run(["truncate", "-s", "%dM" % size_mb, str(out)], check=True)
    pre = [] if os.geteuid() == 0 else ["sudo"]
    r = subprocess.run(pre + ["mke2fs", "-q", "-t", "ext4", "-F", "-L", "rootfs", "-d", str(tree), str(out)],
                       capture_output=True, text=True)
    if r.returncode == 0 and os.geteuid() != 0:
        subprocess.run(["sudo", "chown", "%d:%d" % (os.getuid(), os.getgid()), str(out)], capture_output=True)
    if r.returncode != 0:
        raise SystemExit("mke2fs failed: %s" % ((r.stdout or "") + (r.stderr or ""))[-1200:])



def _find_makefs(work: pathlib.Path) -> str | None:
    roots = []
    if os.environ.get("EASYFSMOD_FREEBSD_OBJ"):
        roots.append(pathlib.Path(os.environ["EASYFSMOD_FREEBSD_OBJ"]))
    work = pathlib.Path(work)
    roots += [work / "freebsd-obj", work.parent / "freebsd-obj"]
    for root in roots:
        for cand in sorted(root.glob("**/legacy/bin/makefs")):
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    return None


def _configure_bsd(root: pathlib.Path, kind: str) -> None:
    """Write the account/rc basics a BSD base set lacks (root password-less, vmuser, motd)."""
    etc = root / "etc"
    etc.mkdir(parents=True, exist_ok=True)
    if kind == "netbsd":
        (etc / "passwd").write_text("root::0:0:root:/root:/bin/sh\nvmuser::1000:1000:vmuser:/home/vmuser:/bin/sh\n"
                                    "nobody:*:32767:32767:nobody:/nonexistent:/sbin/nologin\n")
        (etc / "shadow").write_text("root:*:0:0:::::\n")
        (etc / "group").write_text("wheel:*:0:root\nvmuser:*:1000:\nnobody:*:32767:\n")
        (etc / "motd").write_text("\nFileOS 1.0 (NetBSD VM Appliance)\n\n")
        (etc / "os-release").write_text('NAME="FileOS"\nID=fileos\nPRETTY_NAME="FileOS 1.0 (NetBSD VM Appliance)"\nVERSION_ID=1.0\n')
    else:
        (etc / "passwd").write_text("root::0:0:root:/root:/bin/sh\nvmuser::1000:1000:vmuser:/home/vmuser:/bin/sh\n"
                                    "nobody:*:65534:65534:nobody:/nonexistent:/usr/sbin/nologin\n")
        (etc / "master.passwd").write_text("root::0:0::0:0:root:/root:/bin/sh\nvmuser::1000:1000::0:0:vmuser:/home/vmuser:/bin/sh\n"
                                           "nobody:*:65534:65534::0:0:nobody:/nonexistent:/usr/sbin/nologin\n")
        (etc / "shadow").write_text("root:*:0:0:::::\n")
        (etc / "group").write_text("wheel:*:0:root\nvmuser:*:1000:\nnobody:*:65534:\n")
        (etc / "motd").write_text("\nFileOS 1.0 (FreeBSD VM Appliance)\n\n")
        (etc / "os-release").write_text('NAME="FileOS"\nID=fileos\nPRETTY_NAME="FileOS 1.0 (FreeBSD VM Appliance)"\nVERSION_ID=1.0\n')
    for d in ("root", "home/vmuser"):
        (root / d).mkdir(parents=True, exist_ok=True)


def _zst(raw: pathlib.Path) -> pathlib.Path:
    out = raw.with_name(raw.name.replace(".raw", "") + ".raw.zst")
    say("zstd %s" % raw.name)
    # ultra-22 + 128 MiB window: ~10% smaller than -19 on the trimmed Solaris/illumos images and
    # still decodable by stock `zstd -d` (default window limit is 128 MiB).
    r = subprocess.run(["zstd", "-T4", "--ultra", "-22", "--long=27", "-q", "-f", "--sparse",
                        "-o", str(out), str(raw)])
    if r.returncode != 0:
        raise SystemExit("zstd failed")
    return out


# =====================================================================================
# Linux (Alpine 3.25 minirootfs + apk fs tools, slim, ext4 root, GRUB ESP)
# =====================================================================================
def build_linux(work: pathlib.Path, old_disk: pathlib.Path, kernel_vmlinux: pathlib.Path | None = None,
                kernel_bzimage: pathlib.Path | None = None) -> pathlib.Path:
    from .appliance_alpine import ALPINE_VER, ALPINE_MIRROR, MINIROOTFS, PACKAGES, _put
    from .agent_inject import inject_alpine
    from ..slim import slim_and_report

    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    tree = work / "root"
    if not (tree / "etc/alpine-release").exists():
        img = _fetch("%s/v%s/releases/x86_64/%s" % (ALPINE_MIRROR, ALPINE_VER, MINIROOTFS), work / MINIROOTFS)
        _unpack_tar(img, tree)
        _device_nodes(tree)
        base = "%s/v%s" % (ALPINE_MIRROR, ALPINE_VER)
        _put(tree / "etc/apk/repositories", "%s/main\n%s/community\n" % (base, base))
        # use the host's resolver inside the chroot (the build host can resolve mirrors; the guest
        # gets its own resolv.conf at boot from udhcpc).
        _put(tree / "etc/resolv.conf", pathlib.Path("/etc/resolv.conf").read_text() if pathlib.Path("/etc/resolv.conf").exists() else "nameserver 1.1.1.1\n")
        _chroot(tree, ["/sbin/apk", "update"], "apk update")
        _chroot(tree, ["/sbin/apk", "add", "--no-cache"] + PACKAGES, "apk add fs tools")
    _put(tree / "etc/hostname", "FileOS\n")
    _put(tree / "etc/hosts", "127.0.0.1 localhost\n::1 localhost\n127.0.1.1 FileOS\n")
    _put(tree / "etc/os-release",
         'NAME="FileOS"\nID=fileos\nID_LIKE=alpine\nPRETTY_NAME="FileOS 1.0 (VM Appliance)"\n'
         'VERSION="1.0"\nVERSION_ID=1.0\n')
    _put(tree / "etc/fileos-release", "1.0\n")
    (tree / "etc/alpine-release").unlink(missing_ok=True)
    _put(tree / "etc/fstab", "/dev/vda2 / ext4 rw,relatime 0 1\nproc /proc proc defaults 0 0\n"
         "sysfs /sys sysfs defaults 0 0\ndevtmpfs /dev devtmpfs defaults 0 0\ntmpfs /tmp tmpfs defaults 0 0\n")
    # busybox applet symlinks + serial login (run INSIDE the chroot: the tree's busybox is linked
    # against the tree's musl loader at /lib/ld-musl-x86_64.so.1, which only exists there).
    # IMPORTANT: apk installed util-linux's /bin/mount (+ setuid) and sbin/losetup; do NOT run
    # `busybox --install -s` unconditionally, it overwrites those real binaries with busybox
    # symlinks (busybox mount -o loop needs /dev/loop-control and fails EINVAL in devtmpfs).
    # Only create applet symlinks for directories where the applet does not exist yet.
    if (tree / "bin/busybox").exists():
        _pre = [] if os.geteuid() == 0 else ["sudo"]
        applets = subprocess.run(_pre + ["chroot", str(tree), "/bin/busybox", "--list"],
                                 capture_output=True, text=True).stdout.split()
        for d in ("bin", "sbin", "usr/bin", "usr/sbin"):
            dirp = tree / d
            dirp.mkdir(parents=True, exist_ok=True)
            for a in applets:
                if a in ("mount", "umount", "losetup"):
                    continue  # keep util-linux's real binaries from apk
                tgt = dirp / a
                if not tgt.exists() and not tgt.is_symlink():
                    tgt.symlink_to("/bin/busybox")
    _put(tree / "etc/passwd", "root:x:0:0:root:/root:/bin/sh\nbin:x:1:1:bin:/bin:/sbin/nologin\n"
         "daemon:x:2:2:daemon:/sbin:/sbin/nologin\nnobody:x:65534:65534:nobody:/:/sbin/nologin\n")
    _put(tree / "etc/shadow", "root::19000:0:::::\nbin:!::0:::::\ndaemon:!::0:::::\nnobody:!::0:::::\n", 0o640)
    _put(tree / "etc/securetty", "ttyS0\ntty1\n")
    _put(tree / "etc/inittab", "::sysinit:/etc/init.d/rcS\nttyS0::respawn:/sbin/getty -L 115200 ttyS0 vt100\n"
         "tty1::respawn:/sbin/getty -L 38400 tty1\n::ctrlaltdel:/sbin/reboot\n::shutdown:/bin/umount -a -r\n")
    _put(tree / "etc/udhcpc.script", "#!/bin/busybox sh\ncase \"$1\" in\n  bound|renew)\n"
         "    ip addr flush dev $interface\n    ip addr add $ip/$mask dev $interface\n"
         "    [ -n \"$router\" ] && ip route add default via $router\n"
         "    [ -n \"$dns\" ] && { echo \"nameserver $dns\" > /etc/resolv.conf; }\n    ;;\nesac\n", 0o755)
    _put(tree / "etc/init.d/rcS",
         "#!/bin/busybox sh\nBB=/bin/busybox\n$BB mount -t proc proc /proc 2>/dev/null\n"
         "$BB mount -t sysfs sysfs /sys 2>/dev/null\n$BB mount -t devtmpfs devtmpfs /dev 2>/dev/null\n"
         "$BB mount -t tmpfs tmpfs /tmp 2>/dev/null\n$BB mkdir -p /dev/pts; $BB mount -t devpts devpts /dev/pts 2>/dev/null\n"
         # devtmpfs does not create /dev/loop-control; busybox `mount -o loop` needs it (EINVAL otherwise)
         "[ -e /dev/loop-control ] || $BB mknod /dev/loop-control c 10 237 2>/dev/null\n"
         "for i in 0 1 2 3 4 5 6 7; do [ -e /dev/loop$i ] || $BB mknod /dev/loop$i b 7 $i 2>/dev/null; done\n"
         "$BB hostname -F /etc/hostname 2>/dev/null\n"
         "IF=$($BB ls /sys/class/net | $BB grep -E '^(eth|ens|enp)' | $BB head -1)\n"
         "if [ -n \"$IF\" ]; then\n  $BB ip link set \"$IF\" up 2>/dev/null\n"
         "  $BB timeout 8 udhcpc -i \"$IF\" -q -n -s /etc/udhcpc.script 2>/dev/null\n"
         "  $BB ip -4 addr show \"$IF\" 2>/dev/null | $BB grep -q inet || {\n"
         "    $BB ip addr add 10.0.2.15/24 dev \"$IF\" 2>/dev/null\n"
         "    $BB ip route add default via 10.0.2.2 2>/dev/null\n  }\nfi\n"
         "/usr/local/bin/easy-hypervisor-agent -connect 10.0.2.2:47590 >/var/log/easyvm-agent.log 2>&1 &\n"
         "$BB echo \"FileOS 1.0 booted (kernel $($BB uname -r)) net=$IF\" > /dev/console\n", 0o755)
    # Rust agent (new, replaces old Go one)
    agent = fetch_agent(work, "linux")
    dst = tree / "usr/local/bin/easy-hypervisor-agent"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, dst)
    dst.chmod(0o755)
    # slim + purge package manager
    slim_and_report(tree, "linux")
    for rel in ("sbin/apk", "usr/bin/ssl_client", "bin/kmod", "usr/sbin/kmod", "lib/apk", "etc/apk",
                "usr/share/apk", "var/cache/apk", "var/lib/apk", "usr/lib/libapk.so.3.0.0", "usr/lib/libapk.so.3"):
        p = tree / rel
        if p.is_symlink() or p.is_file():
            p.unlink(missing_ok=True)
        elif p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
    for pat in ("usr/lib/libcrypto.so*", "usr/lib/libssl.so*"):
        for p in tree.glob(pat):
            p.unlink(missing_ok=True)
    # userland trim (Alpine setup-* / lbu / installer helpers; fs tools are kept)
    from .fileos_trim import closure_trim
    _freed, _rem = closure_trim(tree, "linux")
    say("linux: closure trim removed %d path(s), %.1f MiB" % (len(_rem), _freed / 1048576))
    # kernel: the FileOS appliance boots via UEFI/GRUB, so ONLY the bzImage goes on the disk.
    # The PVH ELF vmlinux (XEN_ELFNOTE_PHYS32_ENTRY) is a separate release asset for direct
    # microvm/PVH boot, not shipped inside the FileOS rootfs.
    boot = tree / "boot"
    boot.mkdir(parents=True, exist_ok=True)
    bz = kernel_bzimage or kernel_vmlinux
    if bz is not None and pathlib.Path(bz).exists():
        shutil.copy2(bz, boot / "vmlinuz-linux-fileos")
    (boot / "vmlinux-linux-fileos").unlink(missing_ok=True)
    # ext4 root image via mke2fs -d, then write into the 1 GiB disk p2
    disk = work / "linux.raw"
    _make_gpt(disk, root_gib=ROOT_GIB, root_type="8300")
    rootimg = work / "root.img"
    if rootimg.exists():
        rootimg.unlink()
    # root partition is 981,999 sectors = 479.5 MiB? No: (2097118-133120+1)=1963999 sectors = 959.0 MiB.
    # mke2fs size must not exceed the partition; 958 MiB leaves 1 MiB for the backup superblock area.
    _mke2fs(tree, rootimg, size_mb=958)
    p2_off = 133120 * 512
    with open(disk, "r+b") as d, open(rootimg, "rb") as r:
        d.seek(p2_off)
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            d.write(b)
    # ESP: GRUB standalone + grub.cfg
    esp = work / "esp.img"
    if esp.exists():
        esp.unlink()
    subprocess.run(["truncate", "-s", "%d" % (ESP_MIB * 1048576), str(esp)], check=True)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "EFI", str(esp)], check=True, capture_output=True)
    grubcfg = work / "grub.cfg"
    grubcfg.write_text('set timeout=0\nset default=0\nsearch --no-floppy --label rootfs --set=root\n'
                       'menuentry "FileOS 1.0" {\n'
                       '    linux /boot/vmlinuz-linux-fileos root=/dev/vda2 rootfstype=ext4 rw console=ttyS0,115200\n}\n')
    bootx64 = work / "BOOTX64.EFI"
    subprocess.run(["grub-mkstandalone", "-O", "x86_64-efi", "-o", str(bootx64),
                    "--modules=part_gpt part_msdos ext2 linux normal echo search search_label",
                    "boot/grub/grub.cfg=%s" % grubcfg], check=True, capture_output=True)
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    subprocess.run(["mmd", "-i", str(esp), "::/EFI", "::/EFI/BOOT"], check=True, env=env, capture_output=True)
    subprocess.run(["mcopy", "-o", "-i", str(esp), str(bootx64), "::/EFI/BOOT/BOOTX64.EFI"], check=True, env=env)
    with open(disk, "r+b") as d, open(esp, "rb") as e:
        d.seek(2048 * 512)
        d.write(e.read())
    return _zst(disk)


# =====================================================================================
# NetBSD (base+etc sets -> FFSv2 root via FreeBSD makefs, ESP with bootx64.efi + boot.cfg)
# =====================================================================================
def build_netbsd(work: pathlib.Path, old_disk: pathlib.Path, kernel: pathlib.Path) -> pathlib.Path:
    from .agent_inject import inject_netbsd
    from ..slim import slim_and_report
    VERSION = os.environ.get("NETBSD_VERSION", "11.1")
    MIRROR = os.environ.get("NETBSD_MIRROR", "https://ftp.netbsd.org/pub/NetBSD")

    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    root = work / "root"
    root.mkdir(parents=True, exist_ok=True)
    if not (root / "sbin/init").exists():
        base = "%s/NetBSD-%s/amd64/binary" % (MIRROR, VERSION)
        for name in ("base", "etc"):
            tar = _fetch("%s/sets/%s.tar.xz" % (base, name), work / (name + ".tar.xz"))
            r = subprocess.run(["tar", "xJf", str(tar), "-C", str(root)], capture_output=True, text=True)
            if r.returncode != 0:
                raise SystemExit("untar %s: %s" % (name, r.stderr[-400:]))
    _configure_bsd(root, "netbsd")
    # Rust agent + rc.d
    agent = fetch_agent(work, "netbsd")
    dst = root / "usr/local/bin/easy-hypervisor-agent"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, dst)
    dst.chmod(0o755)
    (root / "usr/local/bin/easyvm-agent").unlink(missing_ok=True)
    # rc.d script pointing at the Rust agent (reverse channel)
    rcd = root / "etc/rc.d/easyvm_agent"
    rcd.parent.mkdir(parents=True, exist_ok=True)
    rcd.write_text(
        "#!/bin/sh\n#\n# PROVIDE: easyvm_agent\n# REQUIRE: NETWORKING dhcpcd\n#\n"
        ". /etc/rc.subr\nname=\"easyvm_agent\"\nrcvar=$name\n"
        ": ${easyvm_agent:=NO}\n: ${easyvm_agent_connect:=\"10.0.2.2:47590\"}\n"
        "command=\"/usr/local/bin/easy-hypervisor-agent\"\n"
        "start_cmd=\"easyvm_agent_start\"\n"
        "easyvm_agent_start()\n{\n"
        "    echo \"easy-hypervisor-agent: connecting ${easyvm_agent_connect}\" > /dev/console\n"
        "    /usr/local/bin/easy-hypervisor-agent -connect ${easyvm_agent_connect} "
        ">/var/log/easyvm-agent.log 2>&1 &\n}\n"
        "load_rc_config $name\nrun_rc_command \"$1\"\n")
    rcd.chmod(0o755)
    rcc = root / "etc/rc.conf"
    t = rcc.read_text() if rcc.exists() else ""
    # replace existing keys (the etc set ships rc_configured=NO) instead of only appending missing ones
    want = {'hostname': 'hostname=FileOS', 'dhcpcd': 'dhcpcd=YES',
            'dhcpcd_flags': 'dhcpcd_flags="-qM vioif0"', 'auto_ifconfig': 'auto_ifconfig=YES',
            'sshd': 'sshd=NO', 'sendmail': 'sendmail=NO', 'rc_configured': 'rc_configured=YES',
            'easyvm_agent': 'easyvm_agent=YES'}
    out = []
    for l in t.splitlines():
        k = l.split("=")[0].strip() if "=" in l and not l.lstrip().startswith("#") else None
        if k in want:
            out.append(want.pop(k))
        else:
            out.append(l)
    out += list(want.values())
    rcc.write_text("\n".join(out) + "\n")
    (root / "etc/myname").write_text("FileOS\n")
    (root / "etc/fstab").write_text("NAME=root / ffs rw,log 1 1\n")
    # kernel at the ROOT of the root partition (like the old disk): the NetBSD loader loads
    # /netbsd from the root wedge and then finds /stand/.../modules there. Putting netbsd on the
    # ESP instead makes the loader pick the ESP as root -> modules fail to load and boot hangs.
    shutil.copy2(kernel, root / "netbsd")
    (root / "boot.cfg").write_text("timeout=1\ndefault=0\nconsdev=com0\nmenu=FileOS NetBSD:boot\n")
    # slim
    slim_and_report(root, "netbsd")
    from .fileos_trim import closure_trim
    _freed, _rem = closure_trim(root, "netbsd")
    say("netbsd: closure trim removed %d path(s), %.1f MiB" % (len(_rem), _freed / 1048576))
    # NetBSD sets carry root-only dirs (var/spool/ftp/hidden etc.); make the tree readable for
    # a non-root makefs on CI.
    subprocess.run(["chmod", "-R", "a+rX", str(root)], capture_output=True)
    # makefs UFS2 image -> write into p2
    disk = work / "netbsd.raw"
    _make_gpt(disk, root_gib=ROOT_GIB, root_type="49F48D5A-B10E-11DC-B99B-0019D1879648")
    makefs = _find_makefs(work)
    if makefs is None:
        raise SystemExit("no FreeBSD toolchain makefs under %s (needed to build NetBSD UFS2)" % work)
    rootimg = work / "root.ufs"
    rootimg.unlink(missing_ok=True)
    _run([makefs, "-t", "ffs", "-s", "959m", "-f", "80000", "-o", "version=2", str(rootimg), str(root)])
    with open(disk, "r+b") as d, open(rootimg, "rb") as r:
        d.seek(133120 * 512)
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            d.write(b)
    # ESP: FAT32 with EFI/boot/bootx64.efi (from base tree /usr/mdec) + boot.cfg + netbsd
    esp = work / "esp.img"
    esp.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "%d" % (ESP_MIB * 1048576), str(esp)], check=True)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "EFI", str(esp)], check=True, capture_output=True)
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    subprocess.run(["mmd", "-i", str(esp), "::/EFI", "::/EFI/boot"], check=True, env=env)
    b64 = root / "usr/mdec/bootx64.efi"
    if b64.exists():
        subprocess.run(["mcopy", "-o", "-i", str(esp), str(b64), "::/EFI/boot/bootx64.efi"], check=True, env=env)
    bc = work / "boot.cfg"
    bc.write_text("timeout=1\ndefault=0\nconsdev=com0\nmenu=FileOS NetBSD:boot\n")
    subprocess.run(["mcopy", "-o", "-i", str(esp), str(bc), "::/boot.cfg"], check=True, env=env)
    with open(disk, "r+b") as d, open(esp, "rb") as e:
        d.seek(2048 * 512)
        d.write(e.read())
    return _zst(disk)


# =====================================================================================
# FreeBSD (base.txz -> UFS2 root, ESP with loader.efi + loader.conf + kernel)
# =====================================================================================
def build_freebsd(work: pathlib.Path, old_disk: pathlib.Path, kernel: pathlib.Path) -> pathlib.Path:
    from .agent_inject import inject_freebsd
    from ..slim import slim_and_report
    VERSION = os.environ.get("FREEBSD_VERSION", "15.2-RELEASE")
    MIRROR = os.environ.get("FREEBSD_MIRROR", "https://download.freebsd.org/releases")

    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    root = work / "root"
    root.mkdir(parents=True, exist_ok=True)
    if not (root / "sbin/init").exists():
        tar = _fetch("%s/amd64/amd64/%s/base.txz" % (MIRROR, VERSION), work / "base.txz")
        r = subprocess.run(["tar", "xJf", str(tar), "-C", str(root)], capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit("untar base.txz: %s" % r.stderr[-400:])
    _configure_bsd(root, "freebsd")
    # Rust agent
    agent = fetch_agent(work, "freebsd")
    dst = root / "usr/local/bin/easy-hypervisor-agent"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, dst)
    dst.chmod(0o755)
    (root / "usr/local/bin/easyvm-agent").unlink(missing_ok=True)
    (root / "etc/rc.local").write_text(
        "#!/bin/sh\n/usr/local/bin/easy-hypervisor-agent -connect 10.0.2.2:47590 >/var/log/easyvm-agent.log 2>&1 &\n")
    (root / "etc/rc.local").chmod(0o755)
    rcc = root / "etc/rc.conf"
    t = rcc.read_text() if rcc.exists() else ""
    for line in ('hostname="FileOS"', 'ifconfig_vtnet0="DHCP"', 'sshd_enable="NO"',
                 'sendmail_enable="NONE"', 'dumpdev="NO"', 'easyvm_agent_enable="YES"'):
        k = line.split("=")[0]
        if k not in t:
            t += line + "\n"
    rcc.write_text(t)
    (root / "etc/fstab").write_text("/dev/vtbd0p2 / ufs rw 1 1\n")
    (root / "boot/kernel").mkdir(parents=True, exist_ok=True)
    shutil.copy2(kernel, root / "boot/kernel/kernel")
    (root / "boot/loader.conf").write_text(
        'console="comconsole"\nboot_serial="YES"\ncomconsole_speed="115200"\nautoboot_delay="1"\n'
        'kernels="kernel"\nvfs.root.mountfrom="ufs:/dev/vtbd0p2"\n')
    slim_and_report(root, "freebsd")
    from .fileos_trim import closure_trim
    _freed, _rem = closure_trim(root, "freebsd")
    say("freebsd: closure trim removed %d path(s), %.1f MiB" % (len(_rem), _freed / 1048576))
    subprocess.run(["chmod", "-R", "a+rX", str(root)], capture_output=True)
    disk = work / "freebsd.raw"
    _make_gpt(disk, root_gib=ROOT_GIB, root_type="a503")
    makefs = _find_makefs(work)
    if makefs is None:
        raise SystemExit("no FreeBSD toolchain makefs under %s" % work)
    rootimg = work / "root.ufs"
    rootimg.unlink(missing_ok=True)
    _run([makefs, "-t", "ffs", "-s", "959m", "-f", "80000", "-o", "version=2", str(rootimg), str(root)])
    with open(disk, "r+b") as d, open(rootimg, "rb") as r:
        d.seek(133120 * 512)
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            d.write(b)
    # ESP: loader.efi as EFI/BOOT/BOOTX64.EFI + loader.conf + kernel
    esp = work / "esp.img"
    esp.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "%d" % (ESP_MIB * 1048576), str(esp)], check=True)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "EFI", str(esp)], check=True, capture_output=True)
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    subprocess.run(["mmd", "-i", str(esp), "::/EFI", "::/EFI/BOOT"], check=True, env=env)
    loader = root / "boot/loader.efi"
    if loader.exists():
        subprocess.run(["mcopy", "-o", "-i", str(esp), str(loader), "::/EFI/BOOT/BOOTX64.EFI"], check=True, env=env)
    lc = work / "loader.conf"
    lc.write_text('console="comconsole"\nboot_serial="YES"\ncomconsole_speed="115200"\nautoboot_delay="1"\n'
                  'kernels="kernel"\nvfs.root.mountfrom="ufs:/dev/vtbd0p2"\n')
    subprocess.run(["mmd", "-i", str(esp), "::/boot"], check=True, env=env)
    subprocess.run(["mcopy", "-o", "-i", str(esp), str(lc), "::/boot/loader.conf"], check=True, env=env)
    with open(disk, "r+b") as d, open(esp, "rb") as e:
        d.seek(2048 * 512)
        d.write(e.read())
    return _zst(disk)


# =====================================================================================
# OpenBSD / DragonFly / illumos / Solaris: native tools inside the OLD FileOS appliance
# =====================================================================================
def _boot_old(work: pathlib.Path, old_disk: pathlib.Path, *, usb: str, nic: str | None = None, mem_mib: int = 2048):
    a = _appliance(work, old_disk, usb=usb, nic=nic, mem_mib=mem_mib)
    a.start(agent_timeout=300)
    return a


def build_openbsd(work: pathlib.Path, old_disk: pathlib.Path, kernel: pathlib.Path) -> pathlib.Path:
    """Build an OpenBSD 8.0 FileOS disk using the OLD OpenBSD FileOS appliance's native tools."""
    OB_VERSION = os.environ.get("OPENBSD_VERSION", "8.0")
    OB_MIRROR = os.environ.get("OPENBSD_MIRROR", "https://cdn.openbsd.org/pub/OpenBSD")
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    sets = OB_VERSION.replace(".", "")
    base = _fetch("%s/%s/amd64/base%s.tgz" % (OB_MIRROR, OB_VERSION, sets), work / ("base%s.tgz" % sets))
    disk = work / "openbsd.raw"
    _make_gpt(disk, root_gib=ROOT_GIB, align=2048, root_type="a600",
              esp_name="EFI system partition", root_name="OpenBSD disklabel")
    # prepare a slim tree on the host from base.tgz (the old appliance mounts it via vdb and copies)
    tree = work / "tree"
    if not (tree / "sbin/init").exists():
        tree.mkdir(parents=True, exist_ok=True)
        subprocess.run(["tar", "xzf", str(base), "-C", str(tree)], check=True)
    # SLIM the tree host-side using the same curated removal lists as openbsd.py (drops the 378 MiB
    # kernel relink cache, clang/LLVM, perl module tree, man/dict/locale/zoneinfo and the network
    # daemons; keeps sh/ksh/tar/newfs/mount/disklabel/fsck_ffs/ifconfig/route/MAKEDEV + agent).
    from .openbsd import _SLIM_DIRS, _SLIM_FILES
    for d in _SLIM_DIRS:
        p = tree / d
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
    for f in _SLIM_FILES:
        (tree / f).unlink(missing_ok=True)
    from .fileos_trim import closure_trim
    _freed, _rem = closure_trim(tree, "openbsd")
    say("openbsd: closure trim removed %d path(s), %.1f MiB" % (len(_rem), _freed / 1048576))
    # overlay FileOS config + agent + kernel
    (tree / "etc").mkdir(exist_ok=True)
    (tree / "etc/rc.conf.local").write_text("sshd_flags=NO\n")
    (tree / "etc/rc.local").write_text(
        "#!/bin/sh\n/usr/local/bin/easy-hypervisor-agent -connect 10.0.2.2:47590 >/var/log/easyvm-agent.log 2>&1 &\n")
    (tree / "etc/rc.local").chmod(0o755)
    (tree / "etc/myname").write_text("FileOS\n")
    (tree / "etc/boot.conf").write_text("stty com0 9600\nset tty com0\n")
    (tree / "etc/fstab").write_text("/dev/sd0a / ffs rw,wxallowed 1 1\n/dev/sd0b none swap sw\n")
    (tree / "etc/hostname.vio0").write_text("inet autoconf\n")
    (tree / "etc/os-release").write_text('NAME="FileOS"\nID=fileos\nPRETTY_NAME="FileOS 1.0 (OpenBSD VM Appliance)"\nVERSION_ID=1.0\n')
    (tree / "etc/motd").write_text("\nFileOS 1.0 (OpenBSD VM Appliance)\n\n")
    shutil.copy2(kernel, tree / "bsd")
    (tree / "bsd").chmod(0o755)
    agent = fetch_agent(work, "openbsd")
    dst = tree / "usr/local/bin/easy-hypervisor-agent"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, dst)
    dst.chmod(0o755)
    # rc_configured=YES + hostname in rc.conf
    rcc = tree / "etc/rc.conf"
    t = rcc.read_text() if rcc.exists() else ""
    if "rc_configured=YES" not in t:
        t += "\nrc_configured=YES\n"
    rcc.write_text(t)
    # The slimmed OpenBSD appliance has neither a working `ftp` (libedit removed) nor `nc`
    # (libtls removed), so the tree is delivered on a small FAT32 "feed" disk hot-plugged as a
    # second USB disk: the guest mounts it with mount_msdos and untars tree.tgz into /mnt/nb.
    tar = work / "tree.tgz"
    # always repack: the tree was just modified (trim/config/agent/kernel) and a stale tar would
    # ship the pre-trim tree (observed: openbsd.raw.zst stayed 86 MiB instead of ~22 MiB).
    tar.unlink(missing_ok=True)
    # some base80 files are mode 000 / root-owned (var/www/bin/ping*, var/spool/ftp/hidden);
    # make the tree readable so a non-root tar can pack it.
    subprocess.run(["chmod", "-R", "a+rX", str(tree)], check=True)
    subprocess.run(["tar", "czf", str(tar), "-C", str(tree), "."], check=True)
    feed = work / "feed.img"
    if feed.exists():
        feed.unlink()
    feed_mb = max(64, (tar.stat().st_size // 1048576) + 32)
    subprocess.run(["truncate", "-s", "%dM" % feed_mb, str(feed)], check=True)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "FEED", str(feed)], check=True, capture_output=True)
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    subprocess.run(["mcopy", "-o", "-i", str(feed), str(tar), "::/tree.tgz"], check=True, env=env)
    a = _boot_old(work, old_disk, usb="qemu-xhci")
    try:
        ag = a.agent()
        rid = a.hotplug_disk(disk, fmt="raw", node="hp0")
        time.sleep(10)
        rid2 = a.hotplug_disk(feed, fmt="raw", node="hp1")
        time.sleep(10)
        ag.exec("sysctl hw.disknames", timeout=60)
        # native disklabel + newfs + mount
        rc, o = ag.exec("printf '/ *\\n' > /tmp/dl; disklabel -w -A -T /tmp/dl /dev/rsd1c auto 2>&1; "
                        "newfs /dev/rsd1a 2>&1 | tail -1; mkdir -p /mnt/nb && mount /dev/sd1a /mnt/nb && echo MOUNT_OK",
                        timeout=600)
        if "MOUNT_OK" not in (o or ""):
            raise SystemExit("openbsd rebuild: mount target failed: %s" % (o or "")[-500:])
        # mount the FAT feed disk (sd2) and untar into the target
        rc, o = ag.exec("mkdir -p /mnt/feed; mount -t msdos /dev/sd2i /mnt/feed 2>/dev/null || "
                        "mount -t msdos /dev/sd2c /mnt/feed 2>/dev/null || mount -t msdos /dev/sd2 /mnt/feed; "
                        "ls -la /mnt/feed; echo FEED_MOUNTED", timeout=120)
        if "TGZ" not in (o or "").upper():
            raise SystemExit("openbsd rebuild: feed disk not mounted: %s" % (o or "")[-400:])
        # FAT/mtools stores the name uppercase (8.3): TREE.TGZ
        rc, o = ag.exec("cd /mnt/nb && tar xzf /mnt/feed/TREE.TGZ 2>&1 | tail -2; echo UNTAR_DONE", timeout=2400)
        # base80.tgz carries no account/group databases or /etc default files (the installer copies
        # them from its ramdisk); seed them explicitly from the running appliance's /etc (only files
        # that do not exist yet), then re-apply our FileOS config so old values never win.
        ag.exec("for f in passwd master.passwd group pwd.db spwd.db shells login.conf protocols services "
                "netstart pf.conf dhcpleased.conf resolv.conf hosts hosts.equiv ftpusers gettytab "
                "ksh.kshrc mail.rc mailer.conf newsyslog.conf syslog.conf ttys fbtab wsconsctl.conf "
                "locate.rc monthly weekly daily security; do "
                "[ -e /mnt/nb/etc/$f ] || cp -p /etc/$f /mnt/nb/etc/$f 2>/dev/null; done; "
                "mkdir -p /mnt/nb/etc/login.conf.d /mnt/nb/etc/mtree /mnt/nb/etc/skel; "
                "cp -p /etc/login.conf.d/* /mnt/nb/etc/login.conf.d/ 2>/dev/null; "
                "cp -p /etc/mtree/* /mnt/nb/etc/mtree/ 2>/dev/null; "
                "ls -la /mnt/nb/etc/passwd /mnt/nb/etc/master.passwd /mnt/nb/etc/group /mnt/nb/etc/pwd.db; "
                "echo SEEDED", timeout=300)
        for rel, text in (
            ("etc/rc.conf.local", "sshd_flags=NO\n"),
            ("etc/rc.local", "#!/bin/sh\n/usr/local/bin/easy-hypervisor-agent -connect 10.0.2.2:47590 >/var/log/easyvm-agent.log 2>&1 &\n"),
            ("etc/myname", "FileOS\n"),
            ("etc/boot.conf", "stty com0 9600\nset tty com0\n"),
            ("etc/fstab", "/dev/sd0a / ffs rw,wxallowed 1 1\n/dev/sd0b none swap sw\n"),
            ("etc/hostname.vio0", "inet autoconf\n"),
        ):
            ag.write("/mnt/nb/" + rel, text.encode())
        ag.exec("chmod 755 /mnt/nb/etc/rc.local; chmod 644 /mnt/nb/etc/hostname.vio0 /mnt/nb/etc/myname "
                "/mnt/nb/etc/boot.conf /mnt/nb/etc/fstab /mnt/nb/etc/rc.conf.local; "
                "grep -q '^rc_configured=YES' /mnt/nb/etc/rc.conf || echo rc_configured=YES >> /mnt/nb/etc/rc.conf; "
                "ls -la /mnt/nb/etc/passwd /mnt/nb/etc/master.passwd /mnt/nb/etc/group /mnt/nb/etc/pwd.db; "
                "ls /mnt/nb/sbin/init /mnt/nb/bsd /mnt/nb/usr/local/bin/easy-hypervisor-agent; "
                "umount /mnt/feed; sync", timeout=120)
        # base80.tgz ships an empty /dev (MAKEDEV creates the nodes); init needs /dev/console.
        rc, o = ag.exec("cd /mnt/nb/dev && sh MAKEDEV all 2>&1 | tail -1; ls -l /mnt/nb/dev/console; echo MAKEDEV_DONE",
                        timeout=600)
        # ESP + installboot
        rc, o = ag.exec("umount /mnt/nb; newfs_msdos -F 32 -c 1 -L EFI /dev/rsd1i 2>&1 | tail -1; "
                        "mkdir -p /mnt/esp && mount -t msdos /dev/sd1i /mnt/esp && mkdir -p /mnt/esp/efi/BOOT && "
                        "cp /usr/mdec/BOOTX64.EFI /mnt/esp/efi/BOOT/BOOTX64.EFI && sync && umount /mnt/esp && "
                        "installboot -v -r /mnt/nb sd1 2>&1 | tail -4; echo ESP_DONE", timeout=600)
        ag.exec("sync", timeout=120)
    finally:
        a.stop()
    return _zst(disk)


def build_dragonfly(work: pathlib.Path, old_disk: pathlib.Path, kernel: pathlib.Path) -> pathlib.Path:
    """Build a DragonFly 6.4.2 FileOS disk using the OLD DragonFly FileOS appliance's native tools.

    The target is attached as the second virtio-blk disk (vbd1) because DragonFly's virtio driver
    enumerates it as vbd1s1/vbd1s0 (the old appliance boots from vbd0). The rootfs source is the
    old appliance's own slimmed DragonFly 6.4.2 userland (the mature distro tree), copied with
    cp -Rp; the new kernel and the Rust agent are written into it.
    """
    from ..launch import Appliance
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    disk = work / "dragonfly.raw"
    _make_gpt(disk, root_gib=ROOT_GIB, align=2048, root_type="FFFF", esp_type="ef00", esp_name="", root_name="")
    scratch = work / "old.raw"
    if not scratch.exists():
        subprocess.run(["cp", "--sparse=always", str(old_disk), str(scratch)], check=True)
    a = Appliance(work / "vm", kernel=None, appliance_disk=str(scratch), target=str(disk),
                  target_format="raw", machine="q35,accel=kvm,vmport=off", boot_mode="firmware",
                  hotplug_usb=False, mem_mib=2048, smp=1,
                  accel=os.environ.get("EASYFSMOD_ACCEL", "kvm"),
                  cpu=os.environ.get("EASYFSMOD_CPU", "qemu64"),
                  ovmf_code=os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd"),
                  ovmf_vars=os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd"))
    a.start(agent_timeout=300)
    try:
        ag = a.agent()

        def sh(c: str, t: float = 600, tag: str = "") -> tuple[int, str]:
            rc, o = ag.exec(c, timeout=t)
            say("[%s] rc=%d %s" % (tag, rc, (o or "").strip()[-200:]))
            return rc, o or ""

        # NOTE: the old DragonFly appliance's `ls` is broken (missing libprivate_ncurses.so.60);
        # use shell `test`/builtins for checks.
        rc, o = sh("test -e /dev/vbd1s1 && echo VBD1S1_OK; test -e /dev/vbd1s0 && echo VBD1S0_OK", 60, "disks")
        if "VBD1S1_OK" not in o:
            raise SystemExit("dragonfly rebuild: target vbd1 not visible: %s" % o[-300:])
        sh("newfs /dev/vbd1s1 2>&1 | tail -1; mkdir -p /new && mount /dev/vbd1s1 /new && echo M=0", 600, "newfs")
        rc, o = sh("mount | grep -q 'vbd1s1 on /new' && echo MOUNTED || echo NOTMOUNTED", 60, "mount")
        if "MOUNTED" not in o:
            raise SystemExit("dragonfly rebuild: mount /new failed: %s" % o[-300:])
        rc, o = sh("cd / && for d in *; do case \"$d\" in new|dev|proc|tmp|mnt) continue;; esac; "
                   "cp -Rp \"$d\" /new/ 2>/dev/null; done; "
                   "for f in .cshrc .profile; do [ -e \"$f\" ] && cp -p \"$f\" /new/; done; "
                   "test -f /new/sbin/init && test -f /new/boot/kernel/kernel && echo COPY_OK || echo COPY_FAIL",
                   2400, "copy")
        if "COPY_OK" not in o:
            raise SystemExit("dragonfly rebuild: copy failed: %s" % o[-300:])
        # Guard against chained-trim regression: an old disk that already lost the private libs
        # (dangling /usr/lib/priv/libprivate_*.so symlinks) would silently produce a broken
        # appliance whose `ls`/`hammer2` fail with "Shared object ... not found".
        rc, o = sh("for f in /new/lib/libprivate_crypto.so.50 /new/lib/libprivate_ssl.so.53 "
                   "/new/lib/priv/libprivate_ncurses.so.60 /new/lib/priv/libprivate_panel.so.60 "
                   "/new/lib/priv/libprivate_zstd.so.3 /new/usr/lib/libprivate_ldns.so.3 "
                   "/new/usr/lib/libprivate_ssh.so.5; do "
                   "test -e \"$f\" || echo MISSING $f; done; echo LIBS_CHECKED", 60, "libs")
        if "MISSING" in o:
            raise SystemExit("dragonfly rebuild: old disk is missing private libs: %s" % o[-400:])
        sh("mkdir -p /new/dev /new/proc /new/tmp /new/var/run; chmod 1777 /new/tmp; "
           "printf 'FileOS\\n' > /new/etc/hostname; "
           "printf '\\nFileOS 1.0 (DragonFly VM Appliance)\\n\\n' > /new/etc/motd; "
           "printf 'NAME=\"FileOS\"\\nID=fileos\\nPRETTY_NAME=\"FileOS 1.0 (DragonFly VM Appliance)\"\\nVERSION_ID=1.0\\n' > /new/etc/os-release; "
           "printf '/dev/vbd0s1 / ufs rw 1 1\\ntmpfs /tmp tmpfs rw 0 0\\nproc /proc procfs rw 0 0\\n' > /new/etc/fstab",
           300, "cfg")
        # Rust agent
        agent = fetch_agent(work, "dragonfly")
        ag.write("/tmp/agent.new", agent.read_bytes())
        sh("mkdir -p /new/usr/local/bin; cp /tmp/agent.new /new/usr/local/bin/easy-hypervisor-agent; "
           "chmod 755 /new/usr/local/bin/easy-hypervisor-agent; rm -f /tmp/agent.new; "
           "rm -f /new/usr/local/bin/easyvm-agent", 300, "agent")
        # new kernel
        ag.write("/tmp/kernel.new", pathlib.Path(kernel).read_bytes())
        sh("mkdir -p /new/boot/kernel; cp /tmp/kernel.new /new/boot/kernel/kernel; chmod 755 /new/boot/kernel/kernel; "
           "rm -f /tmp/kernel.new", 300, "kernel")
        sh("printf 'vfs.root.mountfrom=\"ufs:vbd0s1\"\\nconsole=\"comconsole\"\\n' > /new/boot/loader.conf",
           120, "loader.conf")
        # rc.local brings up the first ether iface with DHCP first (the rc.d agent service runs
        # after rc.local in the old image; without DHCP the agent cannot dial out).
        sh("grep -q easyvm_agent_enable /new/etc/rc.conf || echo 'easyvm_agent_enable=\"YES\"' >> /new/etc/rc.conf; "
           "printf '#!/bin/sh\\nIF=\"\"\\nfor i in `ifconfig -l`; do case \"$i\" in lo*) ;; *) if ifconfig \"$i\" 2>/dev/null | grep -q ether; then IF=\"$i\"; break; fi ;; esac; done\\n"
           "[ -n \"$IF\" ] && dhclient \"$IF\"\\n/usr/local/bin/easy-hypervisor-agent -connect 10.0.2.2:47590 >/var/log/easyvm-agent.log 2>&1 &\\n' > /new/etc/rc.local; "
           "chmod 755 /new/etc/rc.local", 120, "rc")
        sh("sync; umount /new; echo UMOUNT", 300, "umount")
        # ESP: FAT32 + BOOTX64.EFI copied from the old appliance's ESP (vbd0s0)
        sh("newfs_msdos -F 32 -c 1 /dev/vbd1s0 2>&1 | tail -1; mkdir -p /es /esrc; "
           "mount -t msdos /dev/vbd1s0 /es && mount -t msdos /dev/vbd0s0 /esrc && "
           "mkdir -p /es/EFI/Boot && cp /esrc/EFI/Boot/BOOTX64.EFI /es/EFI/Boot/ && sync && "
           "umount /es /esrc && echo ESP_DONE", 300, "esp")
        sh("sync", 120, "sync")
    finally:
        a.stop()
    return _zst(disk)


# =====================================================================================
# Solaris/illumos conservative trim + zero-fill (runs inside the rebuilt disk's guest)
# =====================================================================================
def _trim_solaris_family(work: pathlib.Path, disk: pathlib.Path, osname: str) -> None:
    """Boot the freshly copied Solaris/illumos disk and remove unused userland binaries.

    Conservative mode: only usr/bin, usr/sbin and their amd64/i86 subdirs are candidates; every
    library, kernel module, /etc file and any binary reachable from kept executables (ELF
    DT_NEEDED closure) stays. After trimming, the root fs is zero-filled so the sparse raw image
    compresses well. Finally the guest is shut down cleanly.
    """
    trim_bin = os.environ.get("EASYFSMOD_TRIM_BIN")
    if not trim_bin:
        cand = pathlib.Path(work).parent / ("fileos-trim-%s" % osname)
        if cand.exists():
            trim_bin = str(cand)
        else:
            cand2 = pathlib.Path(__file__).resolve().parent / ("fileos-trim-%s" % osname)
            if cand2.exists():
                trim_bin = str(cand2)
    if not trim_bin or not pathlib.Path(trim_bin).exists():
        say("%s: no EASYFSMOD_TRIM_BIN, skipping trim" % osname)
        return
    from ..launch import Appliance
    data = pathlib.Path(__file__).resolve().parent / "fileos_trimdata"
    a = Appliance(work / "vmtrim", kernel=None, appliance_disk=str(disk), target=None,
                  machine="q35,accel=kvm,vmport=off", boot_mode="firmware", hotplug_usb=True,
                  usb_ctrl="qemu-xhci", nic="e1000" if osname == "solaris" else None,
                  mem_mib=2048, smp=1,
                  accel=os.environ.get("EASYFSMOD_ACCEL", "kvm"),
                  cpu=os.environ.get("EASYFSMOD_CPU", "qemu64"),
                  ovmf_code=os.environ.get("EASYFSMOD_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd"),
                  ovmf_vars=os.environ.get("EASYFSMOD_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd"))
    a.start(agent_timeout=600)
    try:
        ag = a.agent()
        ag.write("/tmp/fileos-trim", pathlib.Path(trim_bin).read_bytes())
        for name in ("keep_solaris_illumos.txt", "always_solaris_illumos.txt", "junk_solaris_illumos.txt"):
            ag.write("/tmp/" + name, (data / name).read_bytes())
        rc, o = ag.exec(
            "chmod 755 /tmp/fileos-trim; /tmp/fileos-trim -root / "
            "-keep /tmp/keep_solaris_illumos.txt -always /tmp/always_solaris_illumos.txt "
            "-junk /tmp/junk_solaris_illumos.txt "
            "-cand usr/bin,usr/sbin,usr/lib,lib,usr/libexec,usr/gcc "
            "-scan /lib/svc/method,/lib/svc/share,/etc,/opt/easyfsmod,/lib/svc/manifest "
            "-apply > /tmp/trim.log 2>&1; echo TRIM_RC=$?; /usr/bin/cat /tmp/trim.log; "
            "/usr/bin/rm -f /tmp/trim.log /tmp/fileos-trim /tmp/keep_solaris_illumos.txt "
            "/tmp/always_solaris_illumos.txt /tmp/junk_solaris_illumos.txt",
            timeout=1800)
        say("%s trim: %s" % (osname, ((o or "").strip().splitlines() or [""])[0][:200]))
        for line in (o or "").splitlines():
            if "ELF files" in line or "TRIM_RC" in line:
                say("%s trim: %s" % (osname, line.strip()))
        if "TRIM_RC=0" not in (o or ""):
            raise SystemExit("%s trim failed: %s" % (osname, (o or "")[-500:]))
        # Drop kernel modules that the running system never loaded (plus a small safe list of
        # storage/net drivers that can be loaded on hotplug).  The kernel modules are the biggest
        # remaining chunk in /kernel (~33 MiB on illumos); devices that are not present cannot be
        # used even if a module were present.
        # NOTE: only device drivers / filesystems are deleted.  Modules under sys/, strmod/, exec/,
        # sched/ are autoloaded on demand by syscalls (e.g. kaio is loaded by newfs/lockfs and is
        # NOT listed by modinfo at boot) - deleting them breaks newfs/mount.  ramdisk/lofi are also
        # loadable on demand (Solaris e2e uses ramdiskadm), hence the safe list.
        _SAFE_MODS = ("scsa2usb usbms usbkb usbvc hubd ugen usbsacm usbser usbser_edge "
                      "usbsksp usbsprl usbftdi audio usba10 usba usb_ah usbkbm usbwcm xhci ehci "
                      "ohci uhci ahci sd e1000g vioblk vioif virtio vioscsi vmxnet3s vnic hidparser "
                      "ramdisk lofi kaio aio tl")
        mods_cmd = (
            "modinfo 2>/dev/null | /usr/bin/awk '{print $6}' | sort -u > /tmp/loaded.txt; "
            "cp /tmp/loaded.txt /tmp/kept.txt; for x in " + _SAFE_MODS + "; do echo $x >> /tmp/kept.txt; done; "
            "kept=0; del=0; "
            "for d in /kernel/drv/amd64 /kernel/misc/amd64 /kernel/fs/amd64 /kernel/crypto/amd64 "
            "/kernel/mac/amd64 /kernel/socketmod/amd64 /kernel/cc/amd64 /kernel/overlay/amd64 "
            "/usr/kernel/drv/amd64 /usr/kernel/fs/amd64 /usr/kernel/socketmod/amd64 "
            "/usr/kernel/kmdb/amd64 /platform/i86pc/kernel/drv/amd64 /platform/i86pc/kernel/misc/amd64 "
            "/platform/i86pc/kernel/mach/amd64 /platform/i86pc/kernel/cpu/amd64 "
            "/platform/i86pc/kernel/dacf/amd64; do "
            "for f in \"$d\"/*; do [ -f \"$f\" ] || continue; b=\"${f##*/}\"; "
            "case \"$d\" in /kernel/crypto/amd64|/platform/i86pc/kernel/cpu/amd64) k=1;; *) k=0;; esac; "
            "if [ $k = 0 ] && ! egrep -s \"^$b$\" /tmp/kept.txt; then rm -f \"$f\"; del=$((del+1)); "
            "else kept=$((kept+1)); fi; done; done; "
            "echo \"MODS kept=$kept del=$del\"; "
            "rm -f /tmp/loaded.txt /tmp/kept.txt; rm -f /etc/sysobj/*.bak* 2>/dev/null; true")
        # Solaris checks /etc/sysobj/sysobj.db against the module set at boot; removing modules makes
        # that check fail and triggers sysobjadm restore (which needs libtopo, absent in the slimmed
        # Solaris seed) -> sysobj maintenance -> devfsadm offline -> /dev/ramdisk missing.  illumos
        # has no sysobj and survived the module trim in e2e, so only trim modules there.
        if osname == "illumos":
            try:
                rc, mo = ag.exec(mods_cmd, timeout=600)
                say("%s mods: %s" % (osname, (mo or "").strip().splitlines()[-1][:120] if (mo or "").strip() else ""))
            except Exception as e:
                say("%s mods: skipped (%s)" % (osname, e))
        if osname == "illumos":
            # Rebuild the boot archive without the removed modules (bootadm keeps the archive in
            # sync with the root filesystem), then restore the sha1 hash file and drop the cache.
            try:
                ag.exec("/sbin/bootadm update-archive > /tmp/ba.log 2>&1; true", timeout=900)
                import gzip as _gz, hashlib as _hl
                ba_dir = "/platform/i86pc/amd64"
                raw = ag.read(ba_dir + "/boot_archive")
                h = _hl.sha1(_gz.decompress(raw)).hexdigest()
                ag.write(ba_dir + "/boot_archive.hash", (h + "\n").encode())
                ag.exec("rm -rf " + ba_dir + "/archive_cache; sync", timeout=120)
                say("%s boot_archive: %d bytes sha1=%s" % (osname, len(raw), h))
            except Exception as e:
                say("%s boot_archive rebuild skipped: %s" % (osname, e))
        # Verify the ZFS toolchain is still fully usable: zpool/zfs/fstyp load libzfs -> libcrypto
        # -> libcryptoutil/libucrypto, and libzstd; a trim that removes any of them leaves dangling
        # /usr/lib symlinks and the appliance can no longer import/mount ZFS pools.
        _need = ["/lib/amd64/libcryptoutil.so.1"]
        if osname == "solaris":
            _need += ["/lib/amd64/libucrypto.so.1", "/usr/lib/64/libucrypto.so.1",
                      "/usr/lib/64/libzstd.so.1",
                      "/usr/lib/64/libpython3.11.so.1.0", "/usr/lib/fm/amd64/libtopo.so.1",
                      "/usr/lib/straddr.so.2", "/usr/lib/rad/rad",
                      "/usr/sbin/bootadm", "/usr/sbin/sysobjadm"]
        rc, o = ag.exec(
            "miss=0; for f in " + " ".join(_need) + "; do "
            "[ -e \"$f\" ] || { echo MISSING $f; miss=1; }; done; "
            "/sbin/zpool list >/dev/null 2>&1 || { echo ZPOOL_BROKEN; miss=1; }; "
            "/sbin/zfs list >/dev/null 2>&1 || { echo ZFS_BROKEN; miss=1; }; "
            "echo ZFS_LIBS_CHECKED miss=$miss", timeout=120)
        if "MISSING" in (o or "") or "BROKEN" in (o or ""):
            raise SystemExit("%s trim: ZFS toolchain broken after trim: %s" % (osname, (o or "")[-400:]))
        say("%s trim: %s" % (osname, (o or "").strip().splitlines()[-1][:160]))
        # Make the agent startup resilient to fast-boot NWAM races (easy-hypervisor boots
        # noticeably faster than qemu, so nwamd can enumerate datalinks before the NIC driver
        # attaches and leave net0 disabled).  Wait for net0, then restart network/physical once
        # if needed.  This file is only rewritten when the image uses the /opt/easyfsmod layout.
        if osname in ("solaris", "illumos"):
            try:
                chk = ag.exec("test -f /opt/easyfsmod/bin/start-agent.sh && echo yes || echo no", timeout=30)
                if "yes" in (chk[1] or ""):
                    ag.exec(
                        "cat > /opt/easyfsmod/bin/start-agent.sh <<'EOS'\n"
                        "#!/bin/sh\n"
                        "i=0\n"
                        "while [ $i -lt 20 ]; do\n"
                        "  /usr/sbin/ipadm show-if -p -o ifname,state 2>/dev/null | /usr/bin/grep -q '^net0:ok' && break\n"
                        "  /usr/bin/sleep 1; i=$((i+1))\n"
                        "done\n"
                        "if ! /usr/sbin/ipadm show-if -p -o ifname,state 2>/dev/null | /usr/bin/grep -q '^net0:ok'; then\n"
                        "  /usr/sbin/svcadm restart svc:/network/physical:default >/dev/null 2>&1\n"
                        "  i=0\n"
                        "  while [ $i -lt 30 ]; do\n"
                        "    /usr/sbin/ipadm show-if -p -o ifname,state 2>/dev/null | /usr/bin/grep -q '^net0:ok' && break\n"
                        "    /usr/bin/sleep 1; i=$((i+1))\n"
                        "  done\n"
                        "fi\n"
                        "A=/opt/easyfsmod/bin/easyvm-agent; [ -x /opt/easyfsmod/bin/easy-hypervisor-agent ] && A=/opt/easyfsmod/bin/easy-hypervisor-agent\n"
                        "/usr/bin/pkill -f 'agent -connect' 2>/dev/null\n"
                        "\"$A\" -connect 10.0.2.2:47590 >/var/log/easyvm-agent.log 2>&1 &\n"
                        "exit 0\n"
                        "EOS\n"
                        "chmod 755 /opt/easyfsmod/bin/start-agent.sh; sync; sync",
                        timeout=60)
                    say("%s: patched start-agent.sh with net0 wait" % osname)
            except Exception as e:
                say("%s: start-agent patch skipped: %s" % (osname, e))
        # zero-fill free space (sparse raw compresses much better)
        ag.exec("dd if=/dev/zero of=/zerofill bs=1048576 2>/dev/null; rm -f /zerofill; sync; sync", timeout=1800)
        try:
            ag.exec("sync; sync; /usr/sbin/shutdown -y -i5 -g0 2>&1 || poweroff", timeout=60)
        except Exception:
            pass
        try:
            a.proc.wait(timeout=300)
        except Exception:
            pass
    finally:
        try:
            a.stop()
        except Exception:
            pass



def build_illumos(work: pathlib.Path, old_disk: pathlib.Path, kernel: pathlib.Path | None = None) -> pathlib.Path:
    """Rebuild the illumos FileOS disk (1 GiB, 64 MiB ESP) from the old FileOS illumos disk.

    The old FileOS illumos disk already is a slimmed OmniOS r151060 with the self-built unix and its
    matching module set + boot_archive. Re-assembling the root with cpio from a running system
    produced a disk that hung in early boot, so — like Solaris — the root UFS (p2), the 64 MiB ESP
    (p1) and the 8 MiB boot partition (p9) are copied block-for-block into a fresh GPT disk with the
    same geometry, and the fresh Rust agent + libgcc + SMF method scripts are injected in-guest.
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    disk = work / "illumos.raw"
    total = 1024 * 1024 * 1024 // 512
    p1s, p1e = 256, 256 + 131072 - 1
    p2s = p1e + 1
    p9e = total - 34
    p9s = p9e - 16384 + 1
    p2e = p9s - 1
    if disk.exists():
        disk.unlink()
    subprocess.run(["truncate", "-s", "%d" % (1024 * 1024 * 1024), str(disk)], check=True)
    subprocess.run(["sgdisk", "-o", str(disk)], check=True, capture_output=True)
    for c in (["--set-alignment=1", "-n", "1:%d:%d" % (p1s, p1e), "-t", "1:ef00", "-c", "1:esp"],
              ["--set-alignment=1", "-n", "2:%d:%d" % (p2s, p2e), "-t", "2:bf01", "-c", "2:root"],
              ["--set-alignment=1", "-n", "9:%d:%d" % (p9s, p9e), "-t", "9:bf07", "-c", "9:boot"]):
        subprocess.run(["sgdisk"] + c + [str(disk)], check=True, capture_output=True)
    import re as _re
    def _part(num: int):
        pr = subprocess.run(["sgdisk", "-i", str(num), str(old_disk)], capture_output=True, text=True).stdout
        return (int(_re.search(r"First sector: (\d+)", pr).group(1)),
                int(_re.search(r"Partition size: (\d+) sectors", pr).group(1)))
    CH = 4 * 1024 * 1024
    with open(old_disk, "rb") as o, open(disk, "r+b") as d:
        for num, dst_s in ((1, p1s), (2, p2s), (9, p9s)):
            src_s, src_n = _part(num)
            off = 0
            total_b = src_n * 512
            while off < total_b:
                o.seek(src_s * 512 + off)
                b = o.read(min(CH, total_b - off))
                if not b:
                    break
                if b.count(0) != len(b):
                    d.seek(dst_s * 512 + off)
                    d.write(b)
                off += len(b)
    # The old FileOS illumos disk already carries the current Rust easy-hypervisor-agent
    # (621,936 bytes == agents-v1 illumos), libgcc_s.so.1 and the site/easyvm-agent SMF service;
    # the byte copy above preserves them. Then trim unused userland binaries + zero-fill free space.
    _trim_solaris_family(work, disk, "illumos")
    return _zst(disk)


def build_solaris(work: pathlib.Path, old_disk: pathlib.Path, kernel: pathlib.Path | None = None) -> pathlib.Path:
    """Rebuild the Oracle Solaris 11.4 FileOS disk (3 GiB, 64 MiB ESP) from the old FileOS Solaris disk.

    Solaris has no public kernel source (no kernel rebuild). The slimmed old Solaris appliance
    cannot run `newfs` (its libzfs needs libcrypto's SHA2Init, removed by the slim), so the root
    UFS filesystem is copied block-for-block from the old disk's p2 into the fresh 3 GiB disk's p2
    (UFS superblock offsets are relative to the partition start, so the partition can move), and
    the 64 MiB ESP is copied verbatim. The fresh Rust agent + libgcc + SMF method scripts are then
    injected inside the booted new disk (it is the old Solaris system, so it boots and its SMF
    repository already has site/easyvm-agent registered).
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    disk = work / "solaris.raw"
    total = 3 * 1024 * 1024 * 1024 // 512
    p1s, p1e = 256, 256 + 131072 - 1          # 64 MiB ESP
    p2s = p1e + 1
    p9e = total - 34
    p9s = p9e - 16384 + 1
    p2e = p9s - 1
    if disk.exists():
        disk.unlink()
    subprocess.run(["truncate", "-s", "%d" % (3 * 1024 * 1024 * 1024), str(disk)], check=True)
    subprocess.run(["sgdisk", "-o", str(disk)], check=True, capture_output=True)
    for c in (["--set-alignment=1", "-n", "1:%d:%d" % (p1s, p1e), "-t", "1:ef00", "-c", "1:loader"],
              ["--set-alignment=1", "-n", "2:%d:%d" % (p2s, p2e), "-t", "2:bf07", "-c", "2:root"],
              ["--set-alignment=1", "-n", "9:%d:%d" % (p9s, p9e), "-t", "9:bf07", "-c", "9:boot"]):
        subprocess.run(["sgdisk"] + c + [str(disk)], check=True, capture_output=True)
    # copy the old disk's p1 (64 MiB ESP) and p2 (root UFS) into the new geometry, skipping zero
    # blocks so the raw stays sparse.
    import re as _re
    pr = subprocess.run(["sgdisk", "-i", "1", str(old_disk)], capture_output=True, text=True).stdout
    old_p1s = int(_re.search(r"First sector: (\d+)", pr).group(1))
    old_p1n = int(_re.search(r"Partition size: (\d+) sectors", pr).group(1))
    pr2 = subprocess.run(["sgdisk", "-i", "2", str(old_disk)], capture_output=True, text=True).stdout
    old_p2s = int(_re.search(r"First sector: (\d+)", pr2).group(1))
    old_p2n = int(_re.search(r"Partition size: (\d+) sectors", pr2).group(1))
    pr9 = subprocess.run(["sgdisk", "-i", "9", str(old_disk)], capture_output=True, text=True).stdout
    old_p9s = int(_re.search(r"First sector: (\d+)", pr9).group(1))
    old_p9n = int(_re.search(r"Partition size: (\d+) sectors", pr9).group(1))
    CH = 4 * 1024 * 1024
    with open(old_disk, "rb") as o, open(disk, "r+b") as d:
        for os_, os_n, ds_ in ((old_p1s, old_p1n, p1s), (old_p2s, old_p2n, p2s), (old_p9s, old_p9n, p9s)):
            off = 0
            total_b = os_n * 512
            while off < total_b:
                o.seek(os_ * 512 + off)
                b = o.read(min(CH, total_b - off))
                if not b:
                    break
                if b.count(0) != len(b):
                    d.seek(ds_ * 512 + off)
                    d.write(b)
                off += len(b)
    # The old FileOS Solaris disk already carries the current Rust easy-hypervisor-agent
    # (626,520 bytes == agents-v1 solaris), libgcc_s.so.1 and the site/easyvm-agent SMF service
    # (registered in its /etc/svc repository); the byte copy above preserves them, so the copy is
    # packed as-is without booting it during the build (booting would risk dirtying sysobj/SMF).
    _trim_solaris_family(work, disk, "solaris")
    return _zst(disk)


# =====================================================================================
# CLI: build one OS.  usage: python3 -m easyfsmod.builder.fileos_rebuild <os> --work DIR \
#        --old old.raw [--kernel k] [--bzimage b] [--out file.raw.zst]
# =====================================================================================
def build_one(osname: str, work: pathlib.Path, old_disk: pathlib.Path,
              kernel: pathlib.Path | None = None, bzimage: pathlib.Path | None = None) -> pathlib.Path:
    if osname == "linux":
        return build_linux(work, old_disk, kernel_vmlinux=kernel, kernel_bzimage=bzimage)
    if osname == "netbsd":
        return build_netbsd(work, old_disk, kernel)
    if osname == "freebsd":
        return build_freebsd(work, old_disk, kernel)
    if osname == "openbsd":
        return build_openbsd(work, old_disk, kernel)
    if osname == "dragonfly":
        return build_dragonfly(work, old_disk, kernel)
    if osname == "illumos":
        return build_illumos(work, old_disk, kernel)
    if osname == "solaris":
        return build_solaris(work, old_disk, None)
    raise SystemExit("unknown os: %s" % osname)


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="fileos_rebuild.py")
    ap.add_argument("os")
    ap.add_argument("--work", required=True)
    ap.add_argument("--old", required=True)
    ap.add_argument("--kernel", default=None)
    ap.add_argument("--bzimage", default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    work = pathlib.Path(a.work)
    out = build_one(a.os, work, pathlib.Path(a.old),
                    pathlib.Path(a.kernel) if a.kernel else None,
                    pathlib.Path(a.bzimage) if a.bzimage else None)
    if a.out:
        shutil.copy2(out, a.out)
        out = pathlib.Path(a.out)
    say("done: %s (%d bytes)" % (out, out.stat().st_size))
    return 0


if __name__ == "__main__":
    sys.exit(main())
