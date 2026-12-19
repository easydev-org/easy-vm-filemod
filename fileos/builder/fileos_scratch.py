#!/usr/bin/env python3
"""easyfsmod — build a FileOS disk FROM AN EMPTY DISK using the self-written userland.

Unlike ``fileos_rebuild.py`` (which slims a mature distro rootfs and swaps a few binaries),
this builder starts from a blank GPT disk and writes ONLY:

  * our self-written multicall userland (``easydev-org/easy-vm-userland``): it is PID 1
    (``init``) for the whole OS, provides ``/bin/sh`` and the coreutils applets, and runs
    the self-written DHCPv4 client;
  * the Rust ``easy-hypervisor-agent``;
  * the self-built kernel (``kernels-v1`` release);
  * the bootloader (GRUB standalone on Linux, loader.efi on FreeBSD, bootx64.efi on NetBSD);
  * a handful of /etc config files.

No distro userland (busybox/coreutils/bash/dhclient/native init) is present in the rootfs.
``mkfs``/``newfs``/``fsck``/loader-install helpers are NOT baked in yet; they are host-side
(mke2fs/makefs) for disk creation, and native in-guest tools can be added later for the
hot-plug e2e path.

Currently implemented: linux — 64 MiB FAT ESP (GRUB standalone + kernel) + a READ-ONLY
ISO9660 (Rock Ridge) root partition (~1.8 MiB of content; the partition can be sized to fit).
ISO9660 is the one simple read-only filesystem every one of the 7 OS kernels can mount
(cd9660/HSFS/iso9660), so it is the unified root format. Our init (PID 1) mounts a tmpfs and
builds an overlayfs root with pivot_root, so the read-only ISO stays the lower layer while
/etc, /var, /root are writable in RAM (ephemeral).

"""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess

ESP_MIB = 64
ROOT_MIB = 24   # read-only ISO9660 root partition; the image itself is ~1.8 MiB for 1 userland + agent
ESP_SECTORS = ESP_MIB * 2048


def say(msg: str) -> None:
    print("fileos_scratch: %s" % msg, flush=True)


def _need(path: pathlib.Path, what: str) -> pathlib.Path:
    if not pathlib.Path(path).exists():
        raise SystemExit("fileos_scratch: missing %s: %s" % (what, path))
    return pathlib.Path(path)


def _fill_with_tree(tree: pathlib.Path, userland: pathlib.Path) -> int:
    """Populate the scratch rootfs from the single self-written userland binary.

    Returns the number of applet symlinks created.
    """
    for d in ("bin", "sbin", "usr/bin", "usr/sbin", "usr/local/bin", "boot", "etc", "dev",
              "proc", "sys", "tmp", "var/run", "var/log", "var/tmp", "mnt", "root"):
        (tree / d).mkdir(parents=True, exist_ok=True)
    for d in ("dev/pts", "dev/shm"):
        (tree / d).mkdir(parents=True, exist_ok=True)
    dst = tree / "bin/fileos-userland"
    shutil.copy2(userland, dst)
    dst.chmod(0o755)
    for link in ("bin/init", "bin/sh", "bin/userland", "sbin/init"):
        p = tree / link
        if p.exists() or p.is_symlink():
            p.unlink()
        p.symlink_to("/bin/fileos-userland")
    applets = subprocess.run([str(userland), "list"], capture_output=True, text=True, check=True).stdout.split()
    for a in applets:
        if a in ("sh", "init", "userland"):
            continue
        for d in ("bin", "usr/bin"):
            p = tree / d / a
            if p.exists() or p.is_symlink():
                p.unlink()
            p.symlink_to("/bin/fileos-userland")
    # passwd/group/shadow so `id`/`whoami` and tools that look at them have sane data
    (tree / "etc/passwd").write_text(
        "root:x:0:0:root:/root:/bin/sh\n"
        "bin:x:1:1:bin:/bin:/sbin/nologin\n"
        "daemon:x:2:2:daemon:/sbin:/sbin/nologin\n"
        "nobody:x:65534:65534:nobody:/:/sbin/nologin\n")
    (tree / "etc/group").write_text("root:x:0:\nbin:x:1:\ndaemon:x:2:\nnobody:x:65534:\n")
    (tree / "etc/hostname").write_text("FileOS\n")
    (tree / "etc/hosts").write_text("127.0.0.1 localhost\n::1 localhost\n127.0.1.1 FileOS\n")
    (tree / "etc/resolv.conf").write_text("nameserver 10.0.2.3\n")
    (tree / "etc/os-release").write_text(
        'NAME="FileOS"\nID=fileos\nPRETTY_NAME="FileOS 1.0 (self-hosted userland)"\n'
        'VERSION="1.0"\nVERSION_ID=1.0\n')
    (tree / "etc/profile").write_text("export PATH=/bin:/sbin:/usr/bin:/usr/sbin:/usr/local/bin\n")
    (tree / "etc/fstab").write_text(
        "/dev/vda2 / ext4 rw,relatime 0 1\n"
        "proc /proc proc defaults 0 0\n"
        "sysfs /sys sysfs defaults 0 0\n"
        "devtmpfs /dev devtmpfs defaults 0 0\n"
        "tmpfs /tmp tmpfs defaults 0 0\n")
    return len(applets)


def build_linux_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                        kernel_bzimage: pathlib.Path) -> pathlib.Path:
    """Blank GPT disk -> 64 MiB ESP (GRUB + kernel) + read-only ISO9660 (Rock Ridge) root.

    ISO9660 is the unified from-scratch root filesystem for all 7 OSes: simple, read-only,
    and mountable by every kernel (iso9660/cd9660/HSFS). Our init (PID 1) adds an overlayfs
    on tmpfs and pivot_roots into it, so /etc, /var, /root are writable in RAM (ephemeral).
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(userland, "userland binary")
    agent = _need(agent, "linux agent binary")
    kernel_bzimage = _need(kernel_bzimage, "linux bzImage")

    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    n = _fill_with_tree(tree, userland)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    # the kernel lives on the ESP (not in the read-only root)
    say("linux iso9660 tree: %d applets, %d bytes userland" % (n, userland.stat().st_size))

    rootimg = work / "scratch-root.iso"
    rootimg.unlink(missing_ok=True)
    subprocess.run(["genisoimage", "-quiet", "-R", "-J", "-r", "-V", "FILEOS_ROOT",
                    "-o", str(rootimg), str(tree)], check=True)
    say("iso9660 root: %d bytes" % rootimg.stat().st_size)
    root_mib = max(ROOT_MIB, (rootimg.stat().st_size + 1048575) // 1048576 + 4)
    disk_mib = ESP_MIB + root_mib + 4

    total = disk_mib * 1024 * 1024 // 512
    p1s, p1e = 2048, 2048 + ESP_SECTORS - 1
    p2s = (p1e + 1 + 2047) // 2048 * 2048
    p2e = total - 34
    disk = work / "linux-scratch.raw"
    disk.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "%dM" % disk_mib, str(disk)], check=True)
    subprocess.run(["sgdisk", "-o", str(disk)], check=True, capture_output=True)
    subprocess.run(["sgdisk", "--set-alignment=2048",
                    "-n", "1:%d:%d" % (p1s, p1e), "-t", "1:ef00", "-c", "1:EFI",
                    "-n", "2:%d:%d" % (p2s, p2e), "-t", "2:8300", "-c", "2:root",
                    str(disk)], check=True, capture_output=True)
    with open(disk, "r+b") as d:
        d.seek(p2s * 512)
        d.write(rootimg.read_bytes())

    # ESP: GRUB standalone + embedded grub.cfg + the kernel
    esp = work / "scratch-esp.img"
    esp.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "%dM" % ESP_MIB, str(esp)], check=True)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "EFI", str(esp)], check=True, capture_output=True)
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    subprocess.run(["mmd", "-i", str(esp), "::/EFI", "::/EFI/BOOT", "::/boot"], check=True, env=env)
    subprocess.run(["mcopy", "-o", "-i", str(esp), str(kernel_bzimage), "::/boot/vmlinuz-linux-fileos"],
                   check=True, env=env)
    cfg = work / "scratch-grub.cfg"
    cfg.write_text(
        "set timeout=0\nset default=0\n"
        "search --no-floppy --label EFI --set=root\n"
        'menuentry "FileOS 1.0 (self-hosted userland)" {\n'
        "    linux /boot/vmlinuz-linux-fileos root=/dev/vda2 rootfstype=iso9660 ro "
        "console=ttyS0,115200 init=/bin/init\n}\n")
    bootx64 = work / "scratch-BOOTX64.EFI"
    mods = "part_gpt part_msdos fat iso9660 linux normal echo search search_label"
    subprocess.run(["grub-mkstandalone", "-O", "x86_64-efi", "-o", str(bootx64),
                    "--modules=" + mods, "boot/grub/grub.cfg=%s" % cfg], check=True, capture_output=True)
    subprocess.run(["mcopy", "-o", "-i", str(esp), str(bootx64), "::/EFI/BOOT/BOOTX64.EFI"],
                   check=True, env=env)
    with open(disk, "r+b") as d, open(esp, "rb") as e:
        d.seek(p1s * 512)
        d.write(e.read())

    out = disk.with_suffix(".raw.zst")
    subprocess.run(["zstd", "-q", "-f", "-19", "--sparse", str(disk), "-o", str(out)], check=True)
    say("linux iso9660 disk built: %s (%d bytes, disk %d MiB = 64 ESP + %d root)"
        % (out, out.stat().st_size, disk_mib, root_mib))
    return out


BUILDERS = {
    "linux": build_linux_scratch,
}


def build_one(osname: str, work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
              kernel: pathlib.Path) -> pathlib.Path:
    fn = BUILDERS.get(osname)
    if fn is None:
        raise SystemExit("fileos_scratch: no from-empty-disk builder for %s yet" % osname)
    return fn(work, userland, agent, kernel)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="fileos_scratch.py")
    ap.add_argument("os")
    ap.add_argument("--work", required=True)
    ap.add_argument("--userland", required=True)
    ap.add_argument("--agent", required=True)
    ap.add_argument("--kernel", required=True)
    a = ap.parse_args()
    print(build_one(a.os, pathlib.Path(a.work), pathlib.Path(a.userland),
                    pathlib.Path(a.agent), pathlib.Path(a.kernel)))
