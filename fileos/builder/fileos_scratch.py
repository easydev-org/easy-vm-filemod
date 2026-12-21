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

import hashlib
import os
import pathlib
import shutil
import struct
import subprocess

ESP_MIB = 64
ROOT_MIB = 24   # read-only ISO9660 root partition; the image itself is ~1.8 MiB for 1 userland + agent
ESP_SECTORS = ESP_MIB * 2048


def say(msg: str) -> None:
    print("fileos_scratch: %s" % msg, flush=True)


def _trim_elf(path: pathlib.Path) -> bool:
    """Strip an ELF executable/shared object down to its loadable segments.

    Runtime loaders use program headers only; symbol/debug/section-header tables are dead
    weight. ET_REL objects (kernel modules) are left alone: their loader needs section headers.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if len(data) < 64 or data[:4] != b"\x7fELF":
        return False
    cls = data[4]
    try:
        if cls == 1:
            et = struct.unpack_from("<H", data, 16)[0]
            phoff = struct.unpack_from("<I", data, 28)[0]
            phentsize = struct.unpack_from("<H", data, 42)[0]
            phnum = struct.unpack_from("<H", data, 44)[0]
            shoff_off, shnum_off, shstr_off = 32, 48, 50
            fmt = "<IIIIIIII"
        elif cls == 2:
            et = struct.unpack_from("<H", data, 16)[0]
            phoff = struct.unpack_from("<Q", data, 32)[0]
            phentsize = struct.unpack_from("<H", data, 54)[0]
            phnum = struct.unpack_from("<H", data, 56)[0]
            shoff_off, shnum_off, shstr_off = 40, 60, 62
            fmt = "<IIQQQQQQ"
        else:
            return False
        if et not in (2, 3):  # ET_EXEC / ET_DYN only
            return False
        end = 0
        for i in range(phnum):
            o = phoff + i * phentsize
            if o + phentsize > len(data):
                return False
            if cls == 1:
                typ, off, _vaddr, _paddr, filesz, _memsz, _flags, _align = struct.unpack_from(fmt, data, o)
            else:
                typ, _flags, off, _vaddr, _paddr, filesz, _memsz, _align = struct.unpack_from(fmt, data, o)
            if typ == 1:  # PT_LOAD
                end = max(end, off + filesz)
        if end == 0 or end >= len(data):
            return False
        out = bytearray(data[:end])
        if cls == 1:
            struct.pack_into("<I", out, shoff_off, 0)
            struct.pack_into("<H", out, shnum_off, 0)
            struct.pack_into("<H", out, shstr_off, 0)
        else:
            struct.pack_into("<Q", out, shoff_off, 0)
            struct.pack_into("<H", out, shnum_off, 0)
            struct.pack_into("<H", out, shstr_off, 0)
        mode = path.stat().st_mode
        path.write_bytes(bytes(out))
        os.chmod(path, mode)
        return True
    except (OSError, struct.error):
        return False


def _elf_needed(path: pathlib.Path) -> tuple[int | None, list[str]]:
    """Return (ELF class, DT_NEEDED sonames) for a 32/64-bit little-endian ELF, else (None, [])."""
    try:
        data = path.read_bytes()
    except OSError:
        return None, []
    if len(data) < 64 or data[:4] != b"\x7fELF":
        return None, []
    cls = data[4]
    try:
        if cls == 1:
            phoff = struct.unpack_from("<I", data, 28)[0]
            phentsize = struct.unpack_from("<H", data, 42)[0]
            phnum = struct.unpack_from("<H", data, 44)[0]
            entsz = 8
        elif cls == 2:
            phoff = struct.unpack_from("<Q", data, 32)[0]
            phentsize = struct.unpack_from("<H", data, 54)[0]
            phnum = struct.unpack_from("<H", data, 56)[0]
            entsz = 16
        else:
            return None, []
        loads = []
        dynamic = None
        for i in range(phnum):
            o = phoff + i * phentsize
            if o + phentsize > len(data):
                return cls, []
            typ = struct.unpack_from("<I", data, o)[0]
            if cls == 1:
                if typ == 1:  # PT_LOAD
                    off = struct.unpack_from("<I", data, o + 4)[0]
                    va = struct.unpack_from("<I", data, o + 8)[0]
                    filesz = struct.unpack_from("<I", data, o + 16)[0]
                    loads.append((va, off, filesz))
                elif typ == 2:  # PT_DYNAMIC
                    dynamic = (struct.unpack_from("<I", data, o + 4)[0],
                               struct.unpack_from("<I", data, o + 16)[0])
            else:
                if typ == 1:
                    off = struct.unpack_from("<Q", data, o + 8)[0]
                    va = struct.unpack_from("<Q", data, o + 16)[0]
                    filesz = struct.unpack_from("<Q", data, o + 32)[0]
                    loads.append((va, off, filesz))
                elif typ == 2:
                    dynamic = (struct.unpack_from("<Q", data, o + 8)[0],
                               struct.unpack_from("<Q", data, o + 32)[0])
        if dynamic is None:
            return cls, []
        def v2o(addr: int) -> int | None:
            for va, off, filesz in loads:
                if va <= addr < va + filesz:
                    return off + (addr - va)
            return None
        strtab = None
        needed = []
        o = dynamic[0]
        end = dynamic[0] + dynamic[1]
        while o + entsz <= end and o + entsz <= len(data):
            if cls == 2:
                tag, val = struct.unpack_from("<qQ", data, o)
            else:
                tag, val = struct.unpack_from("<iI", data, o)
            o += entsz
            if tag == 0:
                break
            if tag == 5:
                strtab = val
            elif tag == 1:
                needed.append(val)
        if strtab is None:
            return cls, []
        so = v2o(strtab)
        if so is None:
            return cls, []
        names = []
        for off in needed:
            stop = data.find(b"\0", so + off)
            if stop > 0:
                names.append(data[so + off:stop].decode("latin1"))
        return cls, names
    except struct.error:
        return cls, []


def _prune_libraries(tree: pathlib.Path, tools: list[str], keep_extra: tuple[str, ...] = ()) -> None:
    """Remove libraries no boot-time tool (and its transitive DT_NEEDED closure) can load.

    illumos/Solaris support bundles carry the full toolchain library set; only the native
    tools our init drives (ipadm/dladm/dlmgmtd/dhcpagent/ifconfig/route/devfsadm/svc.configd)
    plus their shared-object closures are needed at boot.
    """
    def find_lib(name: str, cls: int) -> pathlib.Path | None:
        dirs = (["lib/64", "lib/amd64", "usr/lib/64", "usr/lib/amd64", "lib", "usr/lib"]
                if cls == 2 else
                ["lib", "usr/lib", "lib/64", "lib/amd64", "usr/lib/64", "usr/lib/amd64"])
        for d in dirs:
            p = tree / d / name
            if p.is_file():
                try:
                    if p.read_bytes()[:5][4:5] == bytes([cls]):
                        return p
                except OSError:
                    pass
        return None
    keep: set[str] = set()
    queue: list[pathlib.Path] = []
    def add(p: pathlib.Path) -> None:
        rp = os.path.realpath(p)
        if rp not in keep:
            keep.add(rp)
            queue.append(p)
    for rel in list(tools) + list(keep_extra):
        p = tree / rel
        if p.is_file():
            add(p)
    visited: set[str] = set()
    while queue:
        p = queue.pop()
        rp = os.path.realpath(p)
        if rp in visited:
            continue
        visited.add(rp)
        cls, needed = _elf_needed(p)
        if cls is None:
            continue
        for name in needed:
            lp = find_lib(name, cls)
            if lp is not None:
                add(lp)
    # nss modules are dlopen()ed by name, not listed in DT_NEEDED
    for base in ("lib", "usr/lib"):
        d = tree / base
        if d.is_dir():
            for p in d.rglob("nss_*.so*"):
                if p.is_file() and not p.is_symlink():
                    add(p)
    # dynamic loaders and libc for both classes
    for rel in ("lib/ld.so.1", "lib/64/ld.so.1", "lib/amd64/ld.so.1",
                "lib/ld.so.4", "lib/64/ld.so.4", "lib/amd64/ld.so.4",
                "lib/libc.so.1", "lib/64/libc.so.1", "lib/amd64/libc.so.1"):
        p = tree / rel
        if p.is_file():
            add(p)
    removed = 0
    for base in ("lib", "usr/lib"):
        d = tree / base
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                if p.read_bytes()[:4] != b"\x7fELF":
                    continue
            except OSError:
                continue
            if os.path.realpath(p) in keep:
                continue
            p.unlink()
            removed += 1
    say("pruned %d unused shared libraries" % removed)


def _optimize_tree(tree: pathlib.Path, skip_strip: tuple[str, ...] = ()) -> None:
    """Shrink the ISO tree before building it: strip ELF symbols and hardlink duplicate files.

    The multipliers (illumos/Solaris bundles) ship the same library under /lib, /usr/lib and
    the 64-bit/32-bit directories, and every applet is a full copy of the multicall binary.
    genisoimage emits duplicate extents for hardlinked files, and stripping symbol strings
    makes the whole image compress much better.
    """
    stripped = 0
    for p in sorted(tree.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        rel = str(p.relative_to(tree))
        if any(rel == pre or rel.startswith(pre + "/") for pre in skip_strip):
            continue
        if _trim_elf(p):
            stripped += 1
    seen: dict[tuple[str, int], pathlib.Path] = {}
    deduped = 0
    for p in sorted(tree.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            st = p.lstat()
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            continue
        key = (digest, st.st_mode & 0o7777)
        if key in seen:
            os.unlink(p)
            os.link(seen[key], p)
            deduped += 1
        else:
            seen[key] = p
    say("optimized iso tree: %d ELF stripped, %d duplicate files hardlinked" % (stripped, deduped))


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
    # The userland binary is for the TARGET OS: it only runs on the build host when both match
    # (e.g. building linux on linux). Otherwise fall back to the fixed applet list.
    try:
        applets = subprocess.run([str(userland), "list"], capture_output=True, text=True,
                                 check=True).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        applets = ("ls cat cp mv rm mkdir rmdir ln chmod chown chgrp dd df du touch stat readlink "
                   "realpath basename dirname echo printf test [ true false uname hostname id "
                   "whoami sleep sync mktemp tee head tail wc cut tr sort uniq find xargs grep sed "
                   "tar gzip gunzip sha256sum md5sum cksum chroot kill ps free date mknod").split()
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
    # grub-mkstandalone defaults to embedding every module, every locale/theme/font (~6.7 MB).
    # Install only the modules we use and drop locales/themes/fonts; --compress=gz shrinks the
    # embedded memdisk to ~0.94 MB (xz is rejected by grub-mkstandalone 2.14 for .mod files).
    subprocess.run(["grub-mkstandalone", "-O", "x86_64-efi", "-o", str(bootx64),
                    "--install-modules=" + mods, "--modules=" + mods,
                    "--locales=", "--themes=", "--fonts=", "--compress=gz",
                    "boot/grub/grub.cfg=%s" % cfg], check=True, capture_output=True)
    subprocess.run(["mcopy", "-o", "-i", str(esp), str(bootx64), "::/EFI/BOOT/BOOTX64.EFI"],
                   check=True, env=env)
    with open(disk, "r+b") as d, open(esp, "rb") as e:
        d.seek(p1s * 512)
        d.write(e.read())

    out = disk.with_suffix(".raw.zst")
    subprocess.run(["zstd", "-q", "-f", "--ultra", "-22", "--long=27", "--sparse",
                    str(disk), "-o", str(out)], check=True)
    say("linux iso9660 disk built: %s (%d bytes, disk %d MiB = 64 ESP + %d root)"
        % (out, out.stat().st_size, disk_mib, root_mib))
    return out




def _copy_support(tree: pathlib.Path, support: pathlib.Path | None) -> None:
    """Copy an OS "support bundle" (root-relative libs + loaders) prepared by CI or the caller.

    The bundle is a directory whose layout mirrors the target root, e.g.:
        lib/libc.so.7, libexec/ld-elf.so.1, boot/loader.efi, boot/lua/..., boot/defaults/...
    These are the OS's own runtime libraries (libc etc.) and its boot loader — the only things
    besides the kernel/agent that a from-empty-disk FileOS needs. No distro userland is taken.
    """
    if support is None:
        return
    support = pathlib.Path(support)
    if not support.is_dir():
        raise SystemExit("fileos_scratch: support bundle is not a directory: %s" % support)
    for src in sorted(support.rglob("*")):
        if not (src.is_file() or src.is_symlink()):
            continue
        rel = src.relative_to(support)
        dst = tree / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        if src.is_symlink():
            dst.symlink_to(os.readlink(src))
        else:
            shutil.copy2(src, dst)


def _mknod(path: pathlib.Path, mode: int, major: int, minor: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        path.unlink()
    try:
        os.mknod(path, mode, os.makedev(major, minor))
    except OSError:
        # unprivileged build hosts may not be allowed to create device nodes; the booted OS
        # mounts devfs/devtmpfs over /dev anyway.
        pass


def _make_iso(work: pathlib.Path, tree: pathlib.Path, name: str = "scratch-root.iso",
              long_names: bool = False) -> pathlib.Path:
    iso = work / name
    iso.unlink(missing_ok=True)
    cmd = ["genisoimage", "-quiet", "-R", "-J", "-r"]
    if long_names:
        # OpenBSD's boot loader reads only the base ISO9660 names (no Rock Ridge), so files
        # like /etc/boot.conf need ISO level 2 / long names instead of 8.3 truncation.
        cmd.append("-l")
    cmd += ["-V", "FILEOS_ROOT", "-o", str(iso), str(tree)]
    subprocess.run(cmd, check=True)
    say("iso9660 root: %d bytes" % iso.stat().st_size)
    return iso


def _new_gpt(work: pathlib.Path, name: str, root_bytes: int, root_type: str = "8300",
             label: str = "root") -> tuple[pathlib.Path, int, int, int]:
    """Create a GPT disk: 64 MiB ESP at 2048 + ISO root partition sized to fit root_bytes.

    Returns (disk, p1_start_sector, p2_start_sector, disk_mib).
    """
    root_mib = max(ROOT_MIB, (root_bytes + 1048575) // 1048576 + 4)
    disk_mib = ESP_MIB + root_mib + 4
    total = disk_mib * 1024 * 1024 // 512
    p1s, p1e = 2048, 2048 + ESP_SECTORS - 1
    p2s = (p1e + 1 + 2047) // 2048 * 2048
    p2e = total - 34
    disk = work / name
    disk.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "%dM" % disk_mib, str(disk)], check=True)
    subprocess.run(["sgdisk", "-o", str(disk)], check=True, capture_output=True)
    subprocess.run(["sgdisk", "--set-alignment=2048",
                    "-n", "1:%d:%d" % (p1s, p1e), "-t", "1:ef00", "-c", "1:EFI",
                    "-n", "2:%d:%d" % (p2s, p2e), "-t", "2:" + root_type, "-c", "2:" + label,
                    str(disk)], check=True, capture_output=True)
    return disk, p1s, p2s, disk_mib


def _put_iso(disk: pathlib.Path, p2s: int, iso: pathlib.Path) -> None:
    with open(disk, "r+b") as d:
        d.seek(p2s * 512)
        d.write(iso.read_bytes())


def _new_esp(work: pathlib.Path, name: str = "scratch-esp.img", label: str = "EFI") -> pathlib.Path:
    esp = work / name
    esp.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "%dM" % ESP_MIB, str(esp)], check=True)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", label, str(esp)], check=True, capture_output=True)
    return esp


def _mtools(esp: pathlib.Path):
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    def mmd(*dirs):
        subprocess.run(["mmd", "-i", str(esp)] + list(dirs), check=True, env=env)
    def mcopy(src, dst):
        subprocess.run(["mcopy", "-o", "-i", str(esp), str(src), dst], check=True, env=env)
    return mmd, mcopy


def _put_esp(disk: pathlib.Path, p1s: int, esp: pathlib.Path) -> None:
    with open(disk, "r+b") as d, open(esp, "rb") as e:
        d.seek(p1s * 512)
        d.write(e.read())


def _zst(disk: pathlib.Path, osname: str, disk_mib: int, root_desc: str) -> pathlib.Path:
    # zstd -22 --long=27: keep decompression fast on the host (xz decompression is slower and
    # the sizes are close); do not use xz for the published images.
    out = disk.with_suffix(".raw.zst")
    subprocess.run(["zstd", "-q", "-f", "--ultra", "-22", "--long=27", "--sparse",
                    str(disk), "-o", str(out)], check=True)
    say("%s iso9660 disk built: %s (%d bytes, disk %d MiB = 64 ESP + %s)"
        % (osname, out, out.stat().st_size, disk_mib, root_desc))
    return out


def build_freebsd_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                          kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """FreeBSD: ESP (loader.efi + boot/lua + boot/defaults + loader.conf + kernel) + ISO9660 root
    (userland + agent + libc/libthr/libsys/libgcc_s + ld-elf.so.1 from the support bundle)."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(userland, "userland binary")
    agent = _need(agent, "freebsd agent binary")
    kernel = _need(kernel, "freebsd kernel")
    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    n = _fill_with_tree(tree, userland)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    (tree / "etc/fstab").write_text("/dev/vtbd0p2 / cd9660 ro 0 0\n"
                                    "devfs /dev devfs rw 0 0\nproc /proc procfs rw 0 0\n")
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    _copy_support(tree, support)
    say("freebsd iso9660 tree: %d applets" % n)
    _optimize_tree(tree)
    iso = _make_iso(work, tree)
    disk, p1s, p2s, disk_mib = _new_gpt(work, "freebsd-scratch.raw", iso.stat().st_size, "a503", "root")
    _put_iso(disk, p2s, iso)
    esp = _new_esp(work, "freebsd-esp.img")
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/BOOT", "::/boot", "::/boot/kernel", "::/boot/lua", "::/boot/defaults")
    b64 = work / "BOOTX64.EFI"
    shutil.copy2(support / "boot/loader.efi", b64)
    mcopy(b64, "::/EFI/BOOT/BOOTX64.EFI")
    ktrim = work / "kernel.stripped"
    shutil.copy2(kernel, ktrim)
    _trim_elf(ktrim)
    mcopy(ktrim, "::/boot/kernel/kernel")
    for sub in ("boot/lua", "boot/defaults"):
        for f in sorted((support / sub).iterdir()):
            if f.is_file():
                mcopy(f, "::/%s/%s" % (sub, f.name))
    lc = work / "loader.conf"
    lc.write_text('console="comconsole"\nboot_serial="YES"\ncomconsole_speed="115200"\n'
                  'autoboot_delay="0"\nkernels="kernel"\nvfs.root.mountfrom="cd9660:/dev/vtbd0p2"\n')
    mcopy(lc, "::/boot/loader.conf")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "freebsd", disk_mib, "ISO9660")




def _patch_rr_dev(iso: bytes, names_devs: dict[tuple[str, tuple[int, int]], tuple[int, int]]) -> bytes:
    """Patch Rock Ridge PN (device number) records in an ISO9660 image.

    genisoimage copies device numbers from the host; an unprivileged container cannot mknod
    0,0 (NetBSD/OpenBSD console) or 2,2 etc. This rewrites the PN record for a given entry
    name (found near the PN record in the RR area) to the requested (major, minor).
    names_devs maps (entry_name_lower, (src_major, src_minor)) -> (new_major, new_minor).
    """
    data = bytearray(iso)
    off = 0
    patched = 0
    while True:
        idx = data.find(b"PN\x14\x01", off)
        if idx < 0:
            break
        import struct as _st
        hi = _st.unpack("<I", data[idx + 4:idx + 8])[0]
        lo = _st.unpack("<I", data[idx + 12:idx + 16])[0]
        window = bytes(data[max(0, idx - 260):idx + 26]).lower()
        for (name, src), dst in names_devs.items():
            if (hi, lo) == src and name.encode() in window:
                new_hi, new_lo = dst
                data[idx + 4:idx + 8] = _st.pack("<I", new_hi)
                data[idx + 8:idx + 12] = _st.pack(">I", new_hi)
                data[idx + 12:idx + 16] = _st.pack("<I", new_lo)
                data[idx + 16:idx + 20] = _st.pack(">I", new_lo)
                patched += 1
        off = idx + 4
    return bytes(data)


def _make_iso_with_devpatch(work: pathlib.Path, tree: pathlib.Path, name: str,
                            devspec: list[tuple[str, tuple[int, int]]],
                            long_names: bool = False) -> pathlib.Path:
    """Build the ISO; each (name, (major, minor)) in devspec gets its device node hard-patched.

    The tree is expected to contain placeholder char devices (created via mknod with any
    numbers the host allows, e.g. 5,1); the patch rewrites them to the target OS numbers.
    """
    iso = _make_iso(work, tree, name, long_names=long_names)
    if devspec:
        mapping = {}
        for name, dst in devspec:
            mapping[(name, (5, 1))] = dst
            mapping[(name, (1, 3))] = dst
        iso.write_bytes(_patch_rr_dev(iso.read_bytes(), mapping))
    return iso


def build_netbsd_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                         kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """NetBSD: ESP (UEFI bootx64.efi + /netbsd + boot.cfg) + read-only ISO9660 root.

    NetBSD's static /dev has console at char 0,0 (patched into the Rock Ridge PN record), so
    our init gets stdio without devfs. libc/libpthread/libgcc_s + ld.elf_so come from the
    support bundle; the root contains no NetBSD userland.
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(userland, "userland binary")
    agent = _need(agent, "netbsd agent binary")
    kernel = _need(kernel, "netbsd kernel")
    if support is None:
        raise SystemExit("fileos_scratch: netbsd needs --support (libc/libexec/loader bundle)")
    support = pathlib.Path(support)
    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    n = _fill_with_tree(tree, userland)
    # NetBSD execs /sbin/init and expects a real file (symlink to /bin/fileos-userland works
    # too, but a copy keeps argv[0] = /sbin/init and avoids any readlink path issue).
    p = tree / "sbin/init"
    if p.exists() or p.is_symlink():
        p.unlink()
    shutil.copy2(userland, p)
    p.chmod(0o755)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    (tree / "etc/fstab").write_text("/dev/cd0a / cd9660 ro 0 0\n"
                                    "tmpfs /tmp tmpfs rw 0 0\n")
    _copy_support(tree, support)
    # NetBSD needs libs under /lib and /usr/lib (we place the bundle as given; CI mirrors both)
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)  # placeholder, patched to 0,0
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)    # placeholder, patched to 2,2
    say("netbsd iso9660 tree: %d applets" % n)
    _optimize_tree(tree)
    iso = _make_iso_with_devpatch(work, tree, "scratch-root.iso",
                                  [("console", (0, 0)), ("null", (2, 2))])
    disk, p1s, p2s, disk_mib = _new_gpt(work, "netbsd-scratch.raw", iso.stat().st_size,
                                        "A902", "root")
    _put_iso(disk, p2s, iso)
    esp = _new_esp(work, "netbsd-esp.img")
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/boot", "::/EFI/NetBSD")
    mcopy(support / "boot/bootx64.efi", "::/EFI/boot/bootx64.efi")
    ktrim = work / "kernel.stripped"
    shutil.copy2(kernel, ktrim)
    _trim_elf(ktrim)
    mcopy(ktrim, "::/netbsd")
    bc = work / "boot.cfg"
    bc.write_text("timeout=0\ndefault=0\nconsdev=com0\nmenu=FileOS:boot hd0a:/netbsd\n")
    mcopy(bc, "::/boot.cfg")
    mcopy(bc, "::/EFI/NetBSD/boot.cfg")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "netbsd", disk_mib, "ISO9660")




def build_dragonfly_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                            kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """DragonFly: standard UEFI ESP (loader.efi as BOOTX64.EFI + /boot files) + ISO9660 root (p2).

    DragonFly's EFI loader (loader.efi) runs directly from the FAT ESP; the loader, its
    defaults/dloader.rc, the kernel and ehci/xhci modules all live on the ESP under /boot,
    and loader.conf points the kernel at the read-only ISO9660 root partition. No UFS1 boot
    partition is needed (GPT p2 is the ISO root, mounted as cd9660:vbd0s1).
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(userland, "userland binary")
    agent = _need(agent, "dragonfly agent binary")
    kernel = _need(kernel, "dragonfly kernel")
    if support is None:
        raise SystemExit("fileos_scratch: dragonfly needs --support (libs bundle)")
    support = pathlib.Path(support)
    here = pathlib.Path(__file__).resolve().parent
    loader = _need(here / "dragonfly-loader.efi", "dragonfly EFI loader")
    defaults_conf = _need(here / "dragonfly-loader.conf", "dragonfly defaults/loader.conf")
    dmenu = _need(here / "dragonfly-dloader.menu", "dragonfly defaults/dloader.menu")
    drc = _need(here / "dragonfly-dloader.rc", "dragonfly dloader.rc")
    ehci = _need(here / "dragonfly-ehci.ko", "dragonfly ehci.ko")
    xhci = _need(here / "dragonfly-xhci.ko", "dragonfly xhci.ko")

    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    n = _fill_with_tree(tree, userland)
    p = tree / "sbin/init"
    if p.exists() or p.is_symlink():
        p.unlink()
    shutil.copy2(userland, p)
    p.chmod(0o755)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    (tree / "etc/fstab").write_text("/dev/vbd0s1 / cd9660 ro 0 0\n"
                                    "devfs /dev devfs rw 0 0\n"
                                    "tmpfs /tmp tmpfs rw 0 0\n")
    _copy_support(tree, support)
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("dragonfly iso9660 tree: %d applets" % n)
    _optimize_tree(tree)
    iso = _make_iso_with_devpatch(work, tree, "scratch-root.iso",
                                  [("console", (0, 0)), ("null", (2, 2))])

    disk, p1s, p2s, disk_mib = _new_gpt(work, "dragonfly-scratch.raw", iso.stat().st_size,
                                        "bf01", "root")
    _put_iso(disk, p2s, iso)

    esp = _new_esp(work, "dragonfly-esp.img")
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/BOOT", "::/boot", "::/boot/kernel", "::/boot/defaults")
    mcopy(loader, "::/EFI/BOOT/BOOTX64.EFI")
    lc = work / "dragonfly-loader.conf"
    lc.write_text('vfs.root.mountfrom="cd9660:vbd0s1"\nconsole="comconsole"\n'
                  'comconsole_speed="115200"\nautoboot_delay="0"\n')
    mcopy(lc, "::/boot/loader.conf")
    mcopy(drc, "::/boot/dloader.rc")
    mcopy(defaults_conf, "::/boot/defaults/loader.conf")
    mcopy(dmenu, "::/boot/defaults/dloader.menu")
    ktrim = work / "kernel.stripped"
    shutil.copy2(kernel, ktrim)
    _trim_elf(ktrim)
    mcopy(ktrim, "::/boot/kernel/kernel")
    mcopy(ehci, "::/boot/kernel/ehci.ko")
    mcopy(xhci, "::/boot/kernel/xhci.ko")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "dragonfly", disk_mib, "ISO9660 (ESP-only boot)")


def build_openbsd_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                          kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """OpenBSD: standard UEFI ESP (BOOTX64.EFI) + ISO9660 root partition (p2, A600).

    OpenBSD 8.0's EFI loader reads /etc/boot.conf and /bsd from the ISO9660 partition (the
    GPT A600 partition with fstype FS_ISO9660=12 in its disklabel). The disklabel is embedded
    in the ISO9660 system area (sector 1), so the ISO root partition itself carries the
    OpenBSD partition layout: part a/d = ISO root (FS_ISO9660), part c = whole disk. No FFS2
    boot partition is needed; the kernel and all userland live on the ISO9660 root.
    """
    import struct
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(userland, "userland binary")
    agent = _need(agent, "openbsd agent binary")
    kernel = _need(kernel, "openbsd kernel")
    if support is None:
        raise SystemExit("fileos_scratch: openbsd needs --support (libs/loader bundle)")
    support = pathlib.Path(support)
    here = pathlib.Path(__file__).resolve().parent
    mfs_chunks = _need(here / "openbsd-mfs.chunks", "openbsd mfs template")

    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    n = _fill_with_tree(tree, userland)
    # /sbin/init must be a real file so argv[0] is /sbin/init (OpenBSD execs it as PID1)
    p = tree / "sbin/init"
    if p.exists() or p.is_symlink():
        p.unlink()
    shutil.copy2(userland, p)
    p.chmod(0o755)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    # empty newfs-formatted FFS2 template for mfs mounts (decoded by our init into mmap)
    (tree / "usr/share/fileos").mkdir(parents=True, exist_ok=True)
    shutil.copy2(mfs_chunks, tree / "usr/share/fileos/mfs.chunks")
    shutil.copy2(kernel, tree / "bsd")
    (tree / "bsd").chmod(0o755)
    (tree / "etc/fstab").write_text("/dev/sd0d / cd9660 ro 0 0\n")
    (tree / "etc/boot.conf").write_text("set tty com0\nboot sd0d:/bsd\n")
    _copy_support(tree, support)
    # static console/null placeholders; Rock Ridge PN records patched to OpenBSD 0,0 and 2,2
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("openbsd iso9660 tree: %d applets" % n)
    # OpenBSD's ld.so/rtld does not tolerate section-header-less shared objects; the kernel
    # (/bsd) and the self-written userland strip fine, keep the system libs untouched.
    _optimize_tree(tree, skip_strip=("usr/lib", "usr/libexec"))
    iso = _make_iso_with_devpatch(work, tree, "scratch-root.iso",
                                  [("console", (0, 0)), ("null", (2, 2))],
                                  long_names=True)

    # GPT: p1 = 64 MiB ESP, p2 = ISO9660 root (OpenBSD disklabel partition type A600).
    root_mib = max(ROOT_MIB, (iso.stat().st_size + 1048575) // 1048576 + 4)
    disk_mib = ESP_MIB + root_mib + 4
    total = disk_mib * 1024 * 1024 // 512
    p1s = 2048
    p1e = p1s + ESP_MIB * 2048 - 1
    p2s = p1e + 1
    p2e = total - 34
    disk = work / "openbsd-scratch.raw"
    disk.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "%dM" % disk_mib, str(disk)], check=True)
    subprocess.run(["sgdisk", "-o", str(disk)], check=True, capture_output=True)
    subprocess.run(["sgdisk", "--set-alignment=1",
                    "-n", "1:%d:%d" % (p1s, p1e), "-t", "1:ef00", "-c", "1:esp",
                    "-n", "2:%d:%d" % (p2s, p2e), "-t", "2:a600", "-c", "2:root",
                    str(disk)], check=True, capture_output=True)

    # Embed an OpenBSD disklabel in the ISO9660 system area (sector 1 of the ISO, which is
    # otherwise unused): part a/d = ISO root (FS_ISO9660=12), part c = whole disk.
    iso_bytes = bytearray(iso.read_bytes())
    if len(iso_bytes) < 1024:
        raise SystemExit("fileos_scratch: openbsd ISO too small for disklabel")
    lab = bytearray(4096)
    struct.pack_into("<I", lab, 0, 0x82564557)            # d_magic
    struct.pack_into("<H", lab, 4, 4)                      # d_type = DTYPE_SCSI
    lab[8:8 + 16] = b"SCSI disk       "[:16]
    lab[24:24 + 16] = b"FileOS          "[:16]
    struct.pack_into("<I", lab, 40, 512)                   # d_secsize
    struct.pack_into("<I", lab, 44, 63)                    # d_nsectors
    struct.pack_into("<I", lab, 48, 16)                    # d_ntracks
    struct.pack_into("<I", lab, 52, 1)                     # d_ncylinders
    struct.pack_into("<I", lab, 56, 63 * 16)               # d_secpercyl
    struct.pack_into("<I", lab, 60, total & 0xffffffff)    # d_secperunit
    struct.pack_into("<H", lab, 112, (total >> 32) & 0xffff)  # d_secperunith
    struct.pack_into("<H", lab, 114, 1)                    # d_version
    struct.pack_into("<I", lab, 132, 0x82564557)           # d_magic2
    struct.pack_into("<H", lab, 138, 16)                   # d_npartitions
    def _part(i, psize, poff, fstype):
        struct.pack_into("<IIHHBBH", lab, 148 + i * 16,
                         psize & 0xffffffff, poff & 0xffffffff,
                         (poff >> 32) & 0xffff, (psize >> 32) & 0xffff,
                         fstype, 0, 0)
    iso_size = p2e - p2s + 1
    _part(0, iso_size, p2s, 12)                            # part a: ISO root
    _part(2, total, 0, 0)                                  # part c: whole disk
    _part(3, iso_size, p2s, 12)                            # part d: ISO root (root on sd0d)
    cks = 0
    for i in range(0, 148 + 52 * 16, 2):
        if i == 136:
            continue
        cks ^= struct.unpack_from("<H", lab, i)[0]
    struct.pack_into("<H", lab, 136, cks)
    iso_bytes[512:512 + 512] = lab[:512]
    with open(disk, "r+b") as d:
        d.seek(p2s * 512)
        d.write(bytes(iso_bytes))

    # ESP: BOOTX64.EFI only
    esp = _new_esp(work, "openbsd-esp.img")
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/BOOT")
    mcopy(support / "boot/BOOTX64.EFI", "::/EFI/BOOT/BOOTX64.EFI")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "openbsd", disk_mib, "ISO9660 (ESP-only boot, disklabel in ISO system area)")


def _gzip_member_ok(data: bytes) -> bool:
    return len(data) >= 18 and data[:2] == b"\x1f\x8b" and data[3] & 0x08 == 0


def _optimize_illumos_boot_archive(path: pathlib.Path) -> None:
    """Shrink the illumos boot_archive (gzip of an odc cpio): later hardlinks carry size 0 and
    the archive is recompressed at gzip -9."""
    import gzip
    try:
        raw = gzip.decompress(path.read_bytes())
    except OSError:
        return
    out = bytearray()
    o = 0
    first: set[tuple[bytes, bytes]] = set()
    # Full kernel module set: nothing is dropped here (only hardlinks are deduplicated and
    # the archive is recompressed at gzip -9).
    drop = ()
    while o + 76 <= len(raw):
        h = raw[o:o + 76]
        if h[:6] != b"070707":
            break
        dev = h[6:12]; ino = h[12:18]
        nlink = int(h[36:42], 8)
        ns = int(h[59:65], 8)
        fs = int(h[65:76], 8)
        name = raw[o + 76:o + 76 + ns - 1].decode("latin1")
        end = o + 76 + ns
        data = raw[end:end + fs]
        if name == "TRAILER!!!":
            out += raw[o:end] + data
            break
        if any(name.lower().startswith(x) for x in drop):
            o = end + fs
            continue
        key = (dev, ino)
        if fs > 0 and nlink > 1:
            if key in first:
                nh = bytearray(h)
                nh[65:76] = b"%011o" % 0
                out += bytes(nh) + raw[o + 76:end]
                o = end + fs
                continue
            first.add(key)
        out += raw[o:end] + data
        o = end + fs
    while len(out) % 512:
        out.append(0)
    path.write_bytes(gzip.compress(bytes(out), compresslevel=9, mtime=0))
    say("illumos boot_archive: %d -> %d bytes (hardlinks deduped)" % (len(raw), len(out)))


def _optimize_solaris_boot_archive(path: pathlib.Path) -> None:
    """Rebuild the Solaris boot_archive: an ISO9660 volume where each file is an individual gzip
    member. Recompress members at gzip -9, hardlink identical members and drop the boot splash
    images, KICONV tables and NFS modules our init never uses."""
    import gzip
    import hashlib
    try:
        d = path.read_bytes()
    except OSError:
        return
    B = 2048
    if len(d) < 17 * B or d[16 * B + 1:16 * B + 6] != b"CD001":
        return

    def rr_name(rec: bytes, iso: bytes) -> str:
        i = 33 + len(iso)
        if len(iso) % 2 == 0:
            i += 1
        out = []
        while i + 4 <= len(rec):
            sig = rec[i:i + 2]
            ln = rec[i + 2]
            if ln < 4 or i + ln > len(rec):
                break
            body = rec[i + 4:i + ln]
            if sig == b"NM" and body:
                out.append(body[1:].decode("latin1"))
            i += ln
        return "".join(out) if out else iso.decode("latin1").split(";")[0]

    def dirents(lba: int, size: int):
        o = lba * B
        end = o + size
        while o + 33 <= end:
            l = d[o]
            if l == 0:
                o = (o // B + 1) * B
                continue
            if l < 33 or o + l > end:
                break
            ext = struct.unpack_from("<I", d, o + 2)[0]
            sz = struct.unpack_from("<I", d, o + 10)[0]
            fl = d[o + 25]
            nl = d[o + 32]
            iso = d[o + 33:o + 33 + nl]
            yield rr_name(d[o:o + l], iso), ext, sz, fl
            o += l

    pvd = d[16 * B:17 * B]
    rr = pvd[156:190]
    files: dict[str, bytes] = {}
    dirs: set[str] = set()

    def walk(lba: int, size: int, pre: str = "") -> None:
        for nm, ext, sz, fl in dirents(lba, size):
            if nm in (".", "..", "\x00", "\x01"):
                continue
            if fl & 2:
                dirs.add(pre + nm)
                walk(ext, sz, pre + nm + "/")
            else:
                files[pre + nm] = d[ext * B:ext * B + sz]

    walk(struct.unpack_from("<I", rr, 2)[0], struct.unpack_from("<I", rr, 10)[0])
    # Full kernel module set: keep every kernel module and file (only recompress at gzip -9 and
    # hardlink identical members).
    drop_prefix = ()
    tree = path.parent / "boot_archive.tree"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    for p in dirs:
        (tree / p).mkdir(parents=True, exist_ok=True)
    seen: dict[str, pathlib.Path] = {}
    kept = 0
    for k, raw in files.items():
        if any(k.lower().startswith(x) for x in drop_prefix):
            continue
        try:
            data = gzip.decompress(raw)
        except OSError:
            data = raw
        out = gzip.compress(data, compresslevel=9, mtime=0)
        dest = tree / k
        dest.parent.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256(out).hexdigest()
        if h in seen:
            os.link(seen[h], dest)
        else:
            dest.write_bytes(out)
            seen[h] = dest
        kept += 1
    subprocess.run(["genisoimage", "-quiet", "-R", "-J", "-l", "-D", "-N", "-d", "-relaxed-filenames",
                    "-V", "CDROM", "-o", str(path), str(tree)], check=True)
    shutil.rmtree(tree)
    say("solaris boot_archive: %d -> %d bytes (%d files kept)" % (len(d), path.stat().st_size, kept))


# Kernel modules present in both illumos and Solaris support bundles that our init never loads:
# firmware blobs for fibre-channel/PMCS HBAs, unused filesystems, storage-multipath targets, crypto
# providers, audio/1394/PCMCIA/USB (QEMU uses virtio), e1000g on illumos (virtio-net).
_IL_SOL_DROP_MODULES = (
    "kernel/misc/qlc", "kernel/misc/pmcs", "kernel/misc/kgss", "kernel/ipp", "kernel/crypto",
    "kernel/strmod/amd64/rpcmod", "kernel/sys/amd64/rpcmod",
    "kernel/fs/amd64/udfs", "kernel/fs/amd64/autofs", "kernel/sys/amd64/autofs", "kernel/fs/amd64/namefs",
    "kernel/drv/amd64/audio", "kernel/drv/amd64/hci1394", "kernel/drv/amd64/pcic", "kernel/drv/amd64/cardbus",
    "kernel/drv/amd64/stmf", "kernel/drv/amd64/stmf_sbd", "kernel/drv/amd64/sad", "kernel/drv/amd64/fct",
    "kernel/drv/amd64/fp", "kernel/misc/amd64/scsi_vhci", "kernel/misc/scsi_vhci",
)


def _prune_modules(tree: pathlib.Path, extra: tuple[str, ...] = (),
                   keep: tuple[str, ...] = ()) -> None:
    removed = 0
    for rel in [m for m in _IL_SOL_DROP_MODULES + extra
                if not any(m == k or m.startswith(k + "/") for k in keep)]:
        p = tree / rel
        if p.is_dir():
            shutil.rmtree(p)
            removed += 1
        elif p.exists() or p.is_symlink():
            p.unlink()
            removed += 1
    say("pruned %d unused kernel module trees" % removed)


_IL_SOL_TOOLS = [
    "sbin/ipadm", "sbin/dladm", "sbin/dlmgmtd", "sbin/dhcpagent", "sbin/ifconfig",
    "sbin/route", "sbin/soconfig", "sbin/modload", "sbin/modinfo", "usr/sbin/devfsadm",
    "lib/inet/ipmgmtd", "lib/svc/bin/svc.configd", "usr/lib/devfsadm/devfsadmd",
    "bin/fileos-userland", "usr/local/bin/easy-hypervisor-agent",
]


def build_redox_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                        kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """Redox OS 0.9: UEFI ESP (BOOTX64.EFI) + RedoxFS v6 root partition at LBA 4096.

    Redox's bootloader only reads a RedoxFS volume (no ISO9660 root) and its init is a userspace
    service manager started from the initfs scheme. The support bundle (release scratch-support-v1,
    redox-support.tar.zst) carries the Redox kernel/bootstrap/bootloader, the runtime daemons our
    init.d needs (redoxfs, pcid, smolnetd, dnsd, dhcpd, e1000d, AHCI/virtio-blk initfs drivers),
    the host redoxfs-ar / redox-initfs-ar tools, and the /etc net + pcid config. The builder swaps
    /bin/init in the initfs for our self-written userland and adds a 90_fileos init.d unit that
    runs it as starter (DHCP wait + agent).
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(userland, "userland binary")
    agent = _need(agent, "redox agent binary")
    if support is None:
        raise SystemExit("fileos_scratch: redox needs --support (redox support bundle)")
    support = pathlib.Path(support)
    arfs = _need(support / "tools/redoxfs-ar", "redoxfs-ar host tool")
    arinitfs = _need(support / "tools/redox-initfs-ar", "redox-initfs-ar host tool")
    bootx64 = _need(support / "boot/BOOTX64.EFI", "Redox UEFI bootloader")
    kernel_src = _need(kernel if kernel and kernel.exists() else support / "boot/kernel", "Redox kernel")
    bootstrap = _need(support / "boot/bootstrap", "Redox bootstrap")

    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    _fill_with_tree(tree, userland)
    # Redox init.d units call /usr/bin/fileos-userland; _fill_with_tree only places /bin/fileos-userland.
    (tree / "usr/bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(userland, tree / "usr/bin/fileos-userland")
    (tree / "usr/bin/fileos-userland").chmod(0o755)
    _copy_support(tree, support / "root")
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    for d in ("etc/net", "etc/pcid.d", "usr/lib/init.d", "usr/lib/drivers",
              "usr/local/bin", "bin", "sbin", "usr/sbin", "proc", "tmp", "var/run", "var/log", "root"):
        (tree / d).mkdir(parents=True, exist_ok=True)
    (tree / "etc/os-release").write_text(
        'NAME="FileOS"\nID=fileos\nPRETTY_NAME="FileOS 1.0 (self-hosted userland)"\n'
        'VERSION="1.0"\nVERSION_ID=1.0\n')
    (tree / "etc/hostname").write_text("redox\n")
    (tree / "etc/passwd").write_text("root:x:0:0:root:/root:/usr/bin/sh\n")
    (tree / "etc/group").write_text("root:x:0:\n")
    (tree / "etc/hosts").write_text("127.0.0.1 localhost\n")
    (tree / "etc/resolv.conf").write_text("nameserver 10.0.2.3\n")
    (tree / "usr/lib/init.d/05_netdev").write_text("pcid /etc/pcid.d/\n")
    (tree / "usr/lib/init.d/10_net").write_text("smolnetd\ndnsd\ndhcpd -b\n")
    (tree / "usr/lib/init.d/90_fileos").write_text("/usr/bin/fileos-userland init --starter\n")
    # Redox device nodes are symlinks into the kernel/user schemes; the agent opens /dev/null for
    # child stdio and /dev/tty, so they must exist in the RedoxFS tree.
    dev = tree / "dev"
    dev.mkdir(parents=True, exist_ok=True)
    for name, target in [("null", "/scheme/null"), ("zero", "/scheme/zero"),
                         ("random", "/scheme/rand"), ("urandom", "/scheme/rand"),
                         ("tty", "libc:tty")]:
        p = dev / name
        if p.exists() or p.is_symlink():
            p.unlink()
        p.symlink_to(target)
    for f in (tree / "usr/lib/init.d").iterdir():
        f.chmod(0o644)
    for f in (tree / "usr/bin").iterdir():
        if f.is_file() and not f.is_symlink():
            f.chmod(0o755)
    for f in (tree / "usr/lib/drivers").iterdir():
        if f.is_file():
            f.chmod(0o755)

    # initfs: minimal service-manager image with our userland as /bin/init
    initfs_tree = work / "scratch-initfs"
    if initfs_tree.exists():
        shutil.rmtree(initfs_tree)
    shutil.copytree(support / "initfs", initfs_tree, symlinks=True)
    # Keep Redox's own init as initfs /bin/init: it mounts the RedoxFS root and runs
    # /usr/lib/init.d/90_fileos, which starts OUR userland as the starter (network + agent).
    _need(initfs_tree / "bin/init", "Redox initfs /bin/init")
    initfs_img = work / "scratch-initfs.img"
    subprocess.run([str(arinitfs), str(initfs_tree), str(bootstrap), "-o", str(initfs_img)],
                   check=True, capture_output=True)
    (tree / "boot").mkdir(parents=True, exist_ok=True)
    shutil.copy2(initfs_img, tree / "boot/initfs")
    shutil.copy2(kernel_src, tree / "boot/kernel")
    shutil.copy2(bootstrap, tree / "boot/bootstrap")
    say("redox root tree: %d bytes userland, %d bytes initfs" %
        (userland.stat().st_size, initfs_img.stat().st_size))

    # RedoxFS v6 partition image (redoxfs-ar truncates it to the used size)
    part = work / "scratch-redoxfs.img"
    part.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "384M", str(part)], check=True)
    subprocess.run([str(arfs), str(part), str(tree)], check=True, capture_output=True)
    part_bytes = part.stat().st_size
    p2sectors = (part_bytes + 511) // 512
    p2s, p2e = 4096, 4096 + p2sectors - 1
    total_sectors = p2e + 2048
    disk = work / "redox-scratch.raw"
    disk.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "%d" % (total_sectors * 512), str(disk)], check=True)
    subprocess.run(["sgdisk", "-o", str(disk)], check=True, capture_output=True)
    subprocess.run(["sgdisk", "--set-alignment=2048",
                    "-n", "1:2048:4095", "-t", "1:ef00", "-c", "1:EFI",
                    "-n", "2:%d:%d" % (p2s, p2e), "-t", "2:8300", "-c", "2:REDOX",
                    str(disk)], check=True, capture_output=True)
    with open(disk, "r+b") as d, open(part, "rb") as p:
        d.seek(p2s * 512)
        shutil.copyfileobj(p, d)
    # 1 MiB FAT12 ESP with EFI/BOOT/BOOTX64.EFI (matches the official Redox image layout)
    esp = work / "redox-esp.img"
    esp.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "1M", str(esp)], check=True)
    subprocess.run(["mkfs.vfat", "-F", "12", "-n", "EFI", str(esp)], check=True, capture_output=True)
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    subprocess.run(["mmd", "-i", str(esp), "::/EFI", "::/EFI/BOOT"], check=True, env=env)
    subprocess.run(["mcopy", "-o", "-i", str(esp), str(bootx64), "::/EFI/BOOT/BOOTX64.EFI"],
                   check=True, env=env)
    with open(disk, "r+b") as d, open(esp, "rb") as e:
        d.seek(2048 * 512)
        d.write(e.read())
    return _zst(disk, "redox", total_sectors // 2048, "RedoxFS v6 root (300+ MiB)")


def build_hurd_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                       kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """Debian GNU/Hurd: GRUB (BIOS, MBR) + gnumach multiboot + Hurd servers + ext2 root (p2).

    Hurd's root is a userspace ext2fs translator started by the multiboot modules (pci-arbiter,
    acpi, rumpdisk, ext2fs, exec); /hurd/init then runs /usr/libexec/runsystem.hurd. The
    support bundle (release scratch-support-v1, hurd-support.tar.zst) carries the official
    Debian GNU/Hurd disk image's boot area (first 1 MiB: MBR + GRUB core) and the ext2 root
    partition. The builder patches the root with debugfs: /usr/sbin/init and /bin/sh become our
    self-written userland, /usr/local/bin/easy-hypervisor-agent is added, and
    /etc/hurd/runsystem.hurd + /usr/libexec/runsystem.hurd start pfinet (static slirp address
    10.0.2.15/24, gateway 10.0.2.2) and exec our init as PID 1.
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(userland, "hurd userland binary")
    agent = _need(agent, "hurd agent binary")
    if support is None:
        raise SystemExit("fileos_scratch: hurd needs --support (hurd support bundle)")
    support = pathlib.Path(support)
    boot_area = _need(support / "boot_area.bin", "Debian Hurd GRUB boot area (1 MiB)")
    root_img_src = _need(support / "root.ext2", "Debian Hurd ext2 root partition")
    # --kernel is the gnumach built from source (release kernels-v1/hurd-gnumach.gz); when
    # omitted the support bundle's own gnumach is used.
    built_kernel = pathlib.Path(kernel).resolve() if kernel and pathlib.Path(kernel).exists() else None
    root = work / "scratch-hurd-root.ext2"
    if root.exists():
        root.unlink()
    shutil.copy2(root_img_src, root)
    # patch the root with debugfs (no mount / no root needed)
    shutil.copy2(userland, work / "hurd-init")
    shutil.copy2(agent, work / "hurd-agent")
    runsystem = (
        "#!/bin/sh\n"
        "PATH=/bin:/sbin:/usr/bin:/usr/sbin\n"
        "export PATH\n"
        "umask 022\n"
        "fsysopts / --update --writable\n"
        "settrans -fg /servers/socket/2 /hurd/pfinet --interface=/dev/eth0 "
        "--address=10.0.2.15 --netmask=255.255.255.0 --gateway=10.0.2.2\n"
        "exec /sbin/init -a\n")
    (work / "hurd-runsystem").write_text(runsystem)
    cmds = [
        "rm /usr/sbin/init",
        "write %s /usr/sbin/init" % (work / "hurd-init"),
        "set_inode_field /usr/sbin/init mode 0100755",
        "rm /usr/local/bin/easy-hypervisor-agent",
        "write %s /usr/local/bin/easy-hypervisor-agent" % (work / "hurd-agent"),
        "set_inode_field /usr/local/bin/easy-hypervisor-agent mode 0100755",
    ]
    for rel in ("/etc/hurd/runsystem.hurd", "/usr/libexec/runsystem.hurd"):
        cmds += ["rm " + rel, "write %s %s" % (work / "hurd-runsystem", rel),
                 "set_inode_field %s mode 0100755" % rel]
    if built_kernel is not None:
        cmds += ["rm /boot/gnumach-1.8-amd64-up.gz",
                 "write %s /boot/gnumach-1.8-amd64-up.gz" % built_kernel,
                 "set_inode_field /boot/gnumach-1.8-amd64-up.gz mode 0100644"]
    for c in cmds:
        subprocess.run(["debugfs", "-w", "-R", c, str(root)], check=True,
                       capture_output=True)
    subprocess.run(["e2fsck", "-fy", str(root)], capture_output=True)
    p2_start = 1953792
    p2_sectors = root.stat().st_size // 512
    total_sectors = p2_start + p2_sectors
    disk = work / "hurd-scratch.raw"
    disk.unlink(missing_ok=True)
    with open(disk, "wb") as d:
        d.truncate(total_sectors * 512)
        d.seek(0)
        d.write(boot_area.read_bytes())
        # fix the MBR p2 size field (offset 446+16+12) to our partition length
        d.seek(446 + 16 + 12)
        d.write(struct.pack("<I", p2_sectors))
        d.seek(p2_start * 512)
        shutil.copyfileobj(open(root, "rb"), d)
    return _zst(disk, "hurd", total_sectors // 2048, "ext2 root (Debian GNU/Hurd, patched)")


_HAIKU_APPLETS = ("ls cat cp mv rm mkdir rmdir ln chmod chown chgrp dd df du touch stat readlink "
                  "realpath basename dirname echo printf test [ true false uname hostname id whoami "
                  "sleep sync mktemp tee head tail wc cut tr sort uniq find xargs grep sed tar gzip "
                  "gunzip sha256sum md5sum cksum chroot kill ps free date mknod").split()


def build_haiku_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                        kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """Haiku (BIOS): MBR + BFS v2 root (starting at LBA 12288) with a minimal /boot/system.

    Haiku's BIOS stage1 is embedded in the first two sectors of the BFS partition (block 0 and
    the code part of block 1, bytes 676..1024; offset 506 holds the partition start LBA). It
    resolves system/packages/haiku_loader* on the BFS volume, loads the stage2 loader from that
    hpkg, which reads system/kernel_x86_64 and the kernel boot add-ons (add-ons/kernel/boot).

    The support bundle (release scratch-support-v1, haiku-support.tar.zst) carries the Haiku
    boot loader build (stage1.bin), the official MBR boot code, the host-built bfs_shell tool
    (with libroot_build.so) and a minimal /boot/system runtime tree (kernel, runtime_loader,
    libroot/libbsd/libnetwork/libgnu/libstdc++/libgcc_s, PCI/ATA/AHCI/virtio storage, the
    network stack + ipro1000/virtio_net drivers, devfs console/null/zero/random, and the
    haiku_loader hpkg). The builder places our self-written userland as
    system/servers/launch_daemon (the kernel's init process) and system/bin/fileos-userland +
    applet symlinks, the agent as system/bin/easy-hypervisor-agent, then packs the tree into a
    fresh BFS image with bfs_shell.
    """
    work = pathlib.Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(pathlib.Path(userland).resolve(), "haiku userland binary")
    agent = _need(pathlib.Path(agent).resolve(), "haiku agent binary")
    if support is None:
        raise SystemExit("fileos_scratch: haiku needs --support (haiku support bundle)")
    support = pathlib.Path(support).resolve()
    bfs = _need(support / "tools/bfs_shell", "Haiku host bfs_shell tool")
    stage1 = _need(support / "boot/stage1.bin", "Haiku BIOS stage1")
    mbr = _need(support / "boot/mbr.bin", "Haiku MBR boot code")
    sysroot = _need(support / "root/system", "Haiku /boot/system runtime tree")
    # --kernel is the kernel_x86_64 built from source (release kernels-v1/haiku-kernel_x86_64);
    # when omitted the support bundle's own kernel is used.
    built_kernel = pathlib.Path(kernel).resolve() if kernel and pathlib.Path(kernel).exists() else None

    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    shutil.copytree(support / "root", tree, symlinks=True)
    system = tree / "system"
    if built_kernel is not None:
        shutil.copy2(built_kernel, system / "kernel_x86_64")
        (system / "kernel_x86_64").chmod(0o755)
    # our userland = the kernel's init process (system/servers/launch_daemon) + applet links
    (system / "servers").mkdir(parents=True, exist_ok=True)
    (system / "bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(userland, system / "servers/launch_daemon")
    shutil.copy2(userland, system / "bin/fileos-userland")
    shutil.copy2(userland, system / "bin/sh")
    for a in _HAIKU_APPLETS:
        link = system / "bin" / a
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to("fileos-userland")
    shutil.copy2(agent, system / "bin/easy-hypervisor-agent")
    for f in (system / "servers/launch_daemon", system / "bin/fileos-userland",
              system / "bin/sh", system / "bin/easy-hypervisor-agent"):
        f.chmod(0o755)
    (system / "settings/network").mkdir(parents=True, exist_ok=True)
    (system / "settings/network/hostname").write_text("haiku\n")

    # bfs_shell needs libroot_build.so: provide a private copy next to a rewritten RPATH is not
    # possible without patchelf, so run it with LD_LIBRARY_PATH pointing at the tools dir.
    p0 = work / "scratch-haiku-bfs.img"
    p0.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "350M", str(p0)], check=True)
    # libroot_build.so (inside the support bundle) stores host attributes under a fixed
    # directory; the bundle is patched to use /tmp/haiku-attrs, which must exist and be
    # writable by whoever runs bfs_shell (the builder may run as an unprivileged user).
    attr_dir = pathlib.Path("/tmp/haiku-attrs")
    attr_dir.mkdir(parents=True, exist_ok=True)
    try:
        attr_dir.chmod(0o1777)
    except OSError:
        pass
    env = dict(os.environ, LD_LIBRARY_PATH=str(support / "tools"))
    subprocess.run([str(bfs), "--initialize", str(p0), "Haiku", "block_size 2048"],
                   check=True, capture_output=True, env=env)
    cmds = ["cp -r --ignore-attributes :%s /myfs/system" % system,
            "sync", "quit"]
    r = subprocess.run([str(bfs), str(p0)], input="\n".join(cmds) + "\n", text=True,
                       capture_output=True, env=env)
    if r.returncode != 0 or "Error:" in r.stdout or "Error:" in r.stderr:
        say("haiku bfs_shell output: %s %s" % (r.stdout[-2000:], r.stderr[-1000:]))
        raise SystemExit("fileos_scratch: haiku bfs_shell failed")
    home = tree.parent / "scratch-haiku-home"
    if (support / "root/home").exists():
        cmds = ["cp -r --ignore-attributes :%s /myfs/home" % (support / "root/home"), "sync", "quit"]
        subprocess.run([str(bfs), str(p0)], input="\n".join(cmds) + "\n", text=True,
                       capture_output=True, env=env)

    # patch stage1 into BFS block 0 + the second half of block 1, with the partition start LBA
    s1 = stage1.read_bytes()
    with open(p0, "r+b") as f:
        f.seek(0); f.write(s1[:512])
        f.seek(676); f.write(s1[676:1024])
        f.seek(506); f.write(struct.pack("<I", 12288))
    # MBR: official boot code + one active partition (type 0xBeOS = 0xeb) at LBA 12288
    disk = work / "haiku-scratch.raw"
    disk.unlink(missing_ok=True)
    total_sectors = 12288 + p0.stat().st_size // 512
    with open(disk, "wb") as d:
        d.write(mbr.read_bytes()[:440])
        d.write(b"\0" * 6)
        d.write(struct.pack("<BBBBBBBBII", 0x80, 0xff, 0xff, 0xff, 0xeb, 0xff, 0xff, 0xff,
                            12288, p0.stat().st_size // 512))
        d.write(b"\0" * 48)
        d.write(b"\x55\xaa")
        d.seek(12288 * 512)
        shutil.copyfileobj(open(p0, "rb"), d)
    return _zst(disk, "haiku", total_sectors // 2048, "BFS v2 root (Haiku)")


def build_illumos_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                          kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """illumos (OmniOS r151060): GRUB2 standalone ESP + Joliet ISO9660 root (p2, bf01).

    The illumos kernel (unix) is a multiboot2 ELF loaded by GRUB from the ESP together with the
    gzip'd boot_archive module; rootconf mounts the ISO as hsfs. hsfs_mountroot() passes
    NORRIP, so the ISO MUST be built with Joliet (-J), not Rock Ridge; genisoimage -J does not
    store symlinks, so every tree entry is a real file or a hardlink to the multicall binary.
    The static illumos-launcher is /sbin/init: it opens the devfs console, sets fds 0..2 and
    execve()s /bin/fileos-userland initd (the dynamic Rust userland would abort before /dev/null
    exists). Network storage/io kernel modules, 64/32-bit runtime libs, devfsadm, dlmgmtd,
    ipmgmtd, dhcpagent, ipadm/dladm/ifconfig/route/soconfig and /etc tables come from the
    illumos support bundle (release scratch-support-v1); only the kernel and the self-written
    userland/agent are supplied separately.
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(userland, "userland binary")
    agent = _need(agent, "illumos agent binary")
    kernel = _need(kernel, "illumos unix kernel")
    if support is None:
        raise SystemExit("fileos_scratch: illumos needs --support (illumos support bundle)")
    support = pathlib.Path(support)
    here = pathlib.Path(__file__).resolve().parent
    launcher = _need(here / "illumos-launcher", "illumos static launcher")

    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    _fill_with_tree(tree, userland)
    # Junctions on Joliet: replace symlinks with hardlinks to the multicall binary.
    for d in ("bin", "sbin", "usr/bin", "usr/sbin"):
        (tree / d).mkdir(parents=True, exist_ok=True)
    binp = tree / "bin/fileos-userland"
    for a in list((tree / "bin").iterdir()) + list((tree / "usr/bin").iterdir()):
        if a == binp:
            continue
        if a.is_symlink():
            a.unlink()
            os.link(binp, a)
    for link in ("bin/init", "bin/sh", "bin/userland"):
        p = tree / link
        if p.exists() or p.is_symlink():
            p.unlink()
        os.link(binp, p)
    p = tree / "sbin/init"
    if p.exists() or p.is_symlink():
        p.unlink()
    shutil.copy2(launcher, p)
    p.chmod(0o755)

    _copy_support(tree, support)
    # replace symlinks copied from support with their real files (ISO/Joliet has no symlinks)
    for src in sorted(support.rglob("*")):
        if src.is_symlink():
            real = src.resolve()
            dst = tree / src.relative_to(support)
            if real.is_file():
                if dst.exists() or dst.is_symlink():
                    dst.unlink()
                shutil.copy2(real, dst)
            elif dst.is_symlink():
                dst.unlink()

    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    for d in ("etc/svc/volatile/dladm", "etc/svc/volatile/ipadm", "etc/ipadm", "etc/dladm", "etc/dhcp",
              "etc/dev", "etc/devices", "dev", "devices", "proc", "tmp", "var/run", "var/log",
              "root", "mnt", "system/contract", "system/object", "system/boot", "etc/mnttab",
              "etc/dfs/sharetab", "usr/kernel", "etc/sock2path.d"):
        (tree / d).mkdir(parents=True, exist_ok=True)
    rel = tree / "platform/i86pc/kernel/amd64/unix"
    rel.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(kernel, rel)
    (tree / "etc/hostname").write_text("FileOS\n")
    (tree / "etc/hosts").write_text("127.0.0.1 localhost\n")
    (tree / "etc/resolv.conf").write_text("nameserver 10.0.2.3\n")
    (tree / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/sh\n"
                                     "nobody:*:65534:65534:nobody:/:/nonexistent\n")
    (tree / "etc/group").write_text("root:*:0:\nsys:*:3:\nbin:*:2:\nnobody:*:65534:\n")
    (tree / "etc/netconfig").write_text(
        "udp tpi_cots_ord v inet udp /dev/udp - -\n"
        "tcp tpi_cots_ord v inet tcp /dev/tcp - -\n"
        "ticlts tpi_cots v loopback - /dev/ticlts udp -\n"
        "ticots tpi_cots v loopback - /dev/ticots udp -\n"
        "ticotsord tpi_cots_ord v loopback - /dev/ticotsord udp -\n")
    (tree / "etc/system").write_text(
        "forceload: drv/vioif\nforceload: drv/dld\nforceload: misc/mac\nforceload: misc/dls\n"
        "forceload: misc/mac_ether\nforceload: misc/virtio\nforceload: misc/neti\n"
        "set zfs:zpool_cachefile = \"none\"\nset zfs:zfs_arc_max = 0x4000000\n")
    (tree / "etc/os-release").write_text(
        'NAME="FileOS"\nID=fileos\nPRETTY_NAME="FileOS 1.0 (scratch iso)"\n')
    say("illumos iso9660 tree: %d applets" % len(list((tree / "bin").iterdir())))
    _prune_libraries(tree, _IL_SOL_TOOLS)
    # Full kernel module set: keep every module tree in the root.
    _optimize_illumos_boot_archive(tree / "platform/i86pc/amd64/boot_archive")
    _optimize_tree(tree)

    # hsfs_mountroot() ignores Rock Ridge (NORRIP): the ISO must be Joliet, without -R.
    # genisoimage's Joliet mangles ':' in names to '_' (e.g. user_attr.d/system:core-os ->
    # system_core-os), which breaks Solaris/illumos security attribute lookups (chkauthattr()
    # then reports "Insufficient user authorizations"). -relaxed-filenames keeps the ':' so the
    # Joliet names match what libsecdb expects.
    iso = work / "scratch-root.iso"
    iso.unlink(missing_ok=True)
    subprocess.run(["genisoimage", "-quiet", "-J", "-relaxed-filenames", "-V", "FILEOS_ROOT",
                    "-o", str(iso), str(tree)], check=True)
    say("iso9660 root: %d bytes" % iso.stat().st_size)

    ESP_MIB = 64
    root_mib = max(ROOT_MIB, (iso.stat().st_size + 1048575) // 1048576 + 4)
    disk_mib = ESP_MIB + root_mib + 4
    total = disk_mib * 1024 * 1024 // 512
    p1s, p1e = 256, 256 + ESP_MIB * 2048 - 1
    p2s = p1e + 1
    p2e = total - 34
    disk = work / "illumos-scratch.raw"
    disk.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "%dM" % disk_mib, str(disk)], check=True)
    subprocess.run(["sgdisk", "-o", str(disk)], check=True, capture_output=True)
    subprocess.run(["sgdisk", "--set-alignment=1",
                    "-n", "1:%d:%d" % (p1s, p1e), "-t", "1:ef00", "-c", "1:esp",
                    "-n", "2:%d:%d" % (p2s, p2e), "-t", "2:bf01", "-c", "2:root",
                    str(disk)], check=True, capture_output=True)
    with open(disk, "r+b") as d:
        d.seek(p2s * 512)
        d.write(iso.read_bytes())

    esp = _new_esp(work, "illumos-esp.img")
    cfg = work / "illumos-grub.cfg"
    cfg.write_text(
        "set timeout=0\nset default=0\n"
        'menuentry "FileOS 1.0 (scratch ISO9660 root)" {\n'
        "  search --no-floppy --file --set=root /platform/i86pc/kernel/amd64/unix\n"
        "  set kern=/platform/i86pc/kernel/amd64/unix\n"
        "  multiboot2 $kern $kern -B console=ttya -B os_console=ttya -B fstype=hsfs\n"
        "  insmod gzio\n"
        "  module2 /platform/i86pc/amd64/boot_archive\n"
        "  boot\n}\n")
    b64 = work / "illumos-BOOTX64.EFI"
    mods = "part_gpt part_msdos fat iso9660 multiboot2 normal echo search search_label gzio"
    subprocess.run(["grub-mkstandalone", "-O", "x86_64-efi", "-o", str(b64),
                    "--install-modules=" + mods, "--modules=" + mods,
                    "--locales=", "--themes=", "--fonts=", "--compress=gz",
                    "boot/grub/grub.cfg=%s" % cfg],
                   check=True, capture_output=True)
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/BOOT")
    mcopy(b64, "::/EFI/BOOT/BOOTX64.EFI")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "illumos", disk_mib, "ISO9660 (Joliet, hsfs)")


def build_solaris_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                          kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """Oracle Solaris 11.4: GRUB2 standalone ESP + Joliet ISO9660 root (p2, bf01).

    Same multiboot2 design as illumos: GRUB loads the Solaris unix kernel + boot_archive from
    the ESP, rootconf mounts the ISO as hsfs (Joliet, NORRIP). Solaris 11.4 has no virtio-net
    driver, so the appliance uses an e1000 NIC (e1000g). The support bundle (release
    scratch-support-v1/solaris-support.tar.zst) carries the unix kernel, boot_archive, kernel
    modules, 64/32-bit libs, devfsadm/dlmgmtd/ipmgmtd/dhcpagent/ipadm/dladm/ifconfig/route,
    nss_files.so.1 and the /etc device/security databases. libsecdb only reads the base
    /etc/user_attr, /etc/security/{auth_attr,prof_attr,exec_attr}; the *.d fragments are
    folded into those base files at build time (the ISO root is read-only at boot).
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(userland, "userland binary")
    agent = _need(agent, "solaris agent binary")
    if support is None:
        raise SystemExit("fileos_scratch: solaris needs --support (solaris support bundle)")
    support = pathlib.Path(support)
    kern = pathlib.Path(kernel) if kernel else None
    if kern is None or not kern.exists():
        kern = support / "platform/i86pc/kernel/amd64/unix"
    kern = _need(kern, "solaris unix kernel")
    here = pathlib.Path(__file__).resolve().parent
    launcher = _need(here / "illumos-launcher", "illumos static launcher")

    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    _copy_support(tree, support)
    # Joliet cannot store symlinks: replace any symlink copied from support with its target.
    for src in sorted(support.rglob("*")):
        if src.is_symlink():
            real = src.resolve()
            dst = tree / src.relative_to(support)
            if real.is_file():
                if dst.exists() or dst.is_symlink():
                    dst.unlink()
                shutil.copy2(real, dst)
            elif dst.is_symlink():
                dst.unlink()

    _fill_with_tree(tree, userland)
    binp = tree / "bin/fileos-userland"
    for d in ("bin", "sbin", "usr/bin", "usr/sbin"):
        (tree / d).mkdir(parents=True, exist_ok=True)
    for a in list((tree / "bin").iterdir()) + list((tree / "usr/bin").iterdir()):
        if a == binp:
            continue
        if a.is_symlink():
            a.unlink()
        if not a.exists():
            os.link(binp, a)
    for link in ("bin/init", "bin/sh", "bin/userland"):
        p = tree / link
        if p.exists() or p.is_symlink():
            p.unlink()
        os.link(binp, p)
    for link in ("sbin/init", "usr/sbin/init"):
        p = tree / link
        if p.exists() or p.is_symlink():
            p.unlink()
        p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(launcher, p)
        p.chmod(0o755)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    for d in ("etc/svc/volatile/dladm", "etc/svc/volatile/ipadm", "system/volatile/dladm",
              "system/volatile/ipadm", "etc/ipadm", "etc/dladm", "etc/dhcp", "etc/dev",
              "etc/devices", "dev", "devices", "proc", "tmp", "var/run", "var/log", "root",
              "mnt", "system/contract", "system/object", "system/boot", "etc/mnttab",
              "etc/dfs/sharetab", "usr/kernel", "etc/sock2path.d", "platform/i86pc/kernel/amd64",
              "platform/i86pc/amd64"):
        if (tree / d).is_file() or (tree / d).is_symlink():
            (tree / d).unlink()
        (tree / d).mkdir(parents=True, exist_ok=True)
    rel = tree / "platform/i86pc/kernel/amd64/unix"
    rel.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(kern, rel)

    # Fold the *.d attribute fragments into the base files (libsecdb reads only the base file).
    def _merge_attr(base: str, frag_dir: str) -> None:
        b = tree / base
        d = tree / frag_dir
        if not d.is_dir():
            return
        extra = [f.read_text(errors="replace") for f in sorted(d.iterdir()) if f.is_file()]
        if not extra and not b.exists():
            return
        txt = b.read_text(errors="replace") if b.exists() else ""
        b.write_text(txt.rstrip("\n") + "\n" + "\n".join(extra) + "\n")
    _merge_attr("etc/user_attr", "etc/user_attr.d")
    _merge_attr("etc/security/auth_attr", "etc/security/auth_attr.d")
    _merge_attr("etc/security/prof_attr", "etc/security/prof_attr.d")
    _merge_attr("etc/security/exec_attr", "etc/security/exec_attr.d")
    (tree / "etc/passwd").write_text(
        "root:x:0:0:Super-User:/root:/bin/sh\n"
        "daemon:x:1:1::/:/usr/bin/false\nbin:x:2:2::/usr/bin:/usr/bin/false\n"
        "sys:x:3:3::/:\nadm:x:4:4:Admin:/var/adm:/usr/bin/false\n"
        "dladm:x:15:65:Datalink Admin:/var/adm:/usr/bin/false\n"
        "netadm:x:16:65:Network Admin:/var/adm:/usr/bin/false\n"
        "nobody:x:60001:60001:Nobody:/:/usr/bin/false\n")
    (tree / "etc/group").write_text(
        "root::0:\ndaemon::1:\nbin::2:\nsys::3:\nadm::4:\ndladm::65:\nnetadm::65:\nnobody::60001:\n")
    (tree / "etc/hostname").write_text("FileOS\n")
    (tree / "etc/hosts").write_text("127.0.0.1 localhost\n")
    (tree / "etc/resolv.conf").write_text("nameserver 10.0.2.3\n")
    (tree / "etc/netconfig").write_text(
        "udp tpi_cots_ord v inet udp /dev/udp - -\n"
        "tcp tpi_cots_ord v inet tcp /dev/tcp - -\n"
        "ticlts tpi_cots v loopback - /dev/ticlts udp -\n"
        "ticots tpi_cots v loopback - /dev/ticots udp -\n"
        "ticotsord tpi_cots_ord v loopback - /dev/ticotsord udp -\n")
    (tree / "etc/system").write_text(
        "forceload: drv/e1000g\nforceload: drv/dld\nforceload: misc/mac\n"
        "forceload: misc/dls\nforceload: misc/mac_ether\nset zfs:zfs_arc_max = 0x4000000\n")
    (tree / "etc/dladm/datalink.conf").write_text(
        "e1000g0\tclass=int,1;media=int,4;phyinst=int,1;phymaj=int,40;devname=string,e1000g0;\n")
    (tree / "etc/os-release").write_text(
        'NAME="FileOS"\nID=fileos\nPRETTY_NAME="FileOS 1.0 (scratch iso)"\n')
    say("solaris iso9660 tree: %d applets" % len(list((tree / "bin").iterdir())))
    _prune_libraries(tree, _IL_SOL_TOOLS)
    # Solaris's route/dhcpagent path failed with any kernel-module tree removed
    # (route: could not open route database; ipadm: Object not found) -> keep all modules.
    # Full kernel module set: keep all modules.
    _optimize_solaris_boot_archive(tree / "platform/i86pc/amd64/boot_archive")
    # Solaris's unix kernel faults in early boot when its section headers/symbols are removed
    # ("Unexpected trap ... unexpected trap in early boot"); keep the kernel intact.
    _optimize_tree(tree, skip_strip=("platform/i86pc/kernel/amd64/unix",))

    iso = work / "scratch-root.iso"
    iso.unlink(missing_ok=True)
    subprocess.run(["genisoimage", "-quiet", "-J", "-relaxed-filenames", "-V", "FILEOS_ROOT",
                    "-o", str(iso), str(tree)], check=True)
    say("iso9660 root: %d bytes" % iso.stat().st_size)

    ESP_MIB = 64
    root_mib = max(ROOT_MIB, (iso.stat().st_size + 1048575) // 1048576 + 4)
    disk_mib = ESP_MIB + root_mib + 4
    total = disk_mib * 1024 * 1024 // 512
    p1s, p1e = 256, 256 + ESP_MIB * 2048 - 1
    p2s = p1e + 1
    p2e = total - 34
    disk = work / "solaris-scratch.raw"
    disk.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "%dM" % disk_mib, str(disk)], check=True)
    subprocess.run(["sgdisk", "-o", str(disk)], check=True, capture_output=True)
    subprocess.run(["sgdisk", "--set-alignment=1",
                    "-n", "1:%d:%d" % (p1s, p1e), "-t", "1:ef00", "-c", "1:esp",
                    "-n", "2:%d:%d" % (p2s, p2e), "-t", "2:bf01", "-c", "2:root",
                    str(disk)], check=True, capture_output=True)
    with open(disk, "r+b") as d:
        d.seek(p2s * 512)
        d.write(iso.read_bytes())

    esp = _new_esp(work, "solaris-esp.img")
    cfg = work / "solaris-grub.cfg"
    cfg.write_text(
        "set timeout=0\nset default=0\n"
        'menuentry "FileOS 1.0 (scratch ISO9660 root)" {\n'
        "  search --no-floppy --file --set=root /platform/i86pc/kernel/amd64/unix\n"
        "  set kern=/platform/i86pc/kernel/amd64/unix\n"
        "  multiboot2 $kern $kern -B console=ttya -B os_console=ttya -B fstype=hsfs\n"
        "  insmod gzio\n"
        "  module2 /platform/i86pc/amd64/boot_archive\n"
        "  boot\n}\n")
    b64 = work / "solaris-BOOTX64.EFI"
    mods = "part_gpt part_msdos fat iso9660 multiboot2 normal echo search search_label gzio"
    subprocess.run(["grub-mkstandalone", "-O", "x86_64-efi", "-o", str(b64),
                    "--install-modules=" + mods, "--modules=" + mods,
                    "--locales=", "--themes=", "--fonts=", "--compress=gz",
                    "boot/grub/grub.cfg=%s" % cfg],
                   check=True, capture_output=True)
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/BOOT")
    mcopy(b64, "::/EFI/BOOT/BOOTX64.EFI")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "solaris", disk_mib, "ISO9660 (Joliet, hsfs)")



_DARWIN_STARTER_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
\t<key>Label</key>
\t<string>org.fileos.starter</string>
\t<key>ProgramArguments</key>
\t<array>
\t\t<string>/usr/local/bin/fileos-userland</string>
\t\t<string>init</string>
\t\t<string>--starter</string>
\t</array>
\t<key>RunAtLoad</key>
\t<true/>
\t<key>KeepAlive</key>
\t<true/>
\t<key>StandardOutPath</key>
\t<string>/dev/console</string>
\t<key>StandardErrorPath</key>
\t<string>/dev/console</string>
\t<key>EnvironmentVariables</key>
\t<dict>
\t\t<key>PATH</key>
\t\t<string>/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
\t</dict>
</dict>
</plist>
"""


def build_darwin_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                         kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """FileOS Darwin: based on the PureDarwin x86_64 minimal image.

    PureDarwin (PureDarwin/PureDarwin, MPL-2.0 OR BSD-2-Clause) is an open-source Darwin
    distribution with XNU, launchd, libSystem and a small userland. Its minimal x86_64 image is a
    GPT disk: a FAT ESP carrying xnu-loader + the XNU kernel, and an ext4 root with launchd.
    We keep the kernel and bootloader unchanged and inject our self-written multicall userland
    (compiled for x86_64-apple-darwin), the Rust easy-hypervisor-agent, and a launchd
    LaunchDaemon (org.fileos.starter.plist) that runs `fileos-userland init --starter`
    (waits for configd's DHCP address on en0, starts the agent, stays alive).

    ``kernel`` is the PureDarwin minimal image (raw .img or .img.zst). Root is injected with
    debugfs; no PureDarwin build toolchain (Nix) is needed.
    """
    work = pathlib.Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(pathlib.Path(userland).resolve(), "darwin userland binary")
    agent = _need(pathlib.Path(agent).resolve(), "darwin agent binary")
    src = pathlib.Path(kernel).resolve() if kernel else None
    if src is None or not src.exists():
        raise SystemExit("fileos_scratch: darwin needs --kernel <puredarwin minimal .img[.zst]>")
    disk = work / "darwin-scratch.raw"
    disk.unlink(missing_ok=True)
    with open(src, "rb") as _f:
        is_zst = _f.read(4) == b"\x28\xb5\x2f\xfd"
    if is_zst:
        subprocess.run(["zstd", "-q", "-d", "-f", str(src), "-o", str(disk)], check=True)
    else:
        shutil.copy2(src, disk)
    # locate the ext4 root partition (GPT partition 2)
    r = subprocess.run(["sgdisk", "-i", "2", str(disk)], capture_output=True, text=True)
    info = (r.stdout or "") + "\n" + (r.stderr or "")
    import re as _re
    m1 = _re.search(r"First sector:\s*(\d+)", info)
    m2 = _re.search(r"Last sector:\s*(\d+)", info)
    if not m1 or not m2:
        # fall back to the GPT header's partition entry (type 0FC63DAF = Linux/Darwin ext4)
        with open(disk, "rb") as f:
            f.seek(512)
            hdr = f.read(92)
            plba = struct.unpack_from("<Q", hdr, 72)[0]
            n = struct.unpack_from("<I", hdr, 80)[0]
            esz = struct.unpack_from("<I", hdr, 84)[0]
            f.seek(plba * 512)
            for _ in range(n):
                e = f.read(esz)
                if e[:16] == b"\0" * 16:
                    continue
                first, last = struct.unpack_from("<QQ", e, 32)
                if last - first > 4096:
                    break
            else:
                raise SystemExit("fileos_scratch: could not parse darwin root partition")
    else:
        first, last = int(m1.group(1)), int(m2.group(1))
    root = work / "darwin-root.img"
    with open(disk, "rb") as f:
        f.seek(first * 512)
        root.write_bytes(f.read((last - first + 1) * 512))
    # our binaries + dirs (debugfs writes into the ext4 image without mounting it)
    def dbg(*cmd: str) -> None:
        subprocess.run(["debugfs", "-w", "-R", " ".join(cmd), str(root)],
                       check=False, capture_output=True)
    for d in ("/usr/local", "/usr/local/bin", "/var/run", "/var/log", "/etc/fileos"):
        dbg("mkdir", d)
    for p in ("/usr/local/bin/fileos-userland", "/usr/local/bin/easy-hypervisor-agent",
              "/System/Library/LaunchDaemons/org.fileos.starter.plist", "/etc/hostname"):
        dbg("rm", p)
    subprocess.run(["debugfs", "-w", "-R",
                    "write %s /usr/local/bin/fileos-userland" % userland, str(root)],
                   check=True, capture_output=True)
    subprocess.run(["debugfs", "-w", "-R",
                    "write %s /usr/local/bin/easy-hypervisor-agent" % agent, str(root)],
                   check=True, capture_output=True)
    plist = work / "org.fileos.starter.plist"
    plist.write_text(_DARWIN_STARTER_PLIST)
    subprocess.run(["debugfs", "-w", "-R",
                    "write %s /System/Library/LaunchDaemons/org.fileos.starter.plist" % plist,
                    str(root)], check=True, capture_output=True)
    hostname = work / "darwin-hostname"
    hostname.write_text("darwin\n")
    subprocess.run(["debugfs", "-w", "-R", "write %s /etc/hostname" % hostname, str(root)],
                   check=True, capture_output=True)
    for p, mode in (("/usr/local/bin/fileos-userland", "0100755"),
                    ("/usr/local/bin/easy-hypervisor-agent", "0100755"),
                    ("/System/Library/LaunchDaemons/org.fileos.starter.plist", "0100644"),
                    ("/etc/hostname", "0100644")):
        subprocess.run(["debugfs", "-w", "-R", "set_inode_field %s mode %s" % (p, mode), str(root)],
                       check=False, capture_output=True)
    # write the root partition back
    with open(disk, "r+b") as f:
        f.seek(first * 512)
        f.write(root.read_bytes())
    total_sectors = disk.stat().st_size // 512
    return _zst(disk, "darwin", total_sectors // 2048,
                "PureDarwin ext4 root + FAT ESP (Darwin %s)" % src.name)


def build_winpe_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                        kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """FileOS WinPE: remaster a Windows PE (boot.wim) with our userland and agent.

    NOTE ON LICENSING: Windows PE is proprietary (Microsoft licence restricts redistribution of
    modified media). This builder does not publish or bundle any Microsoft files: it takes a
    Windows installation ISO supplied by the caller (``--kernel``) and produces a local,
    modified WinPE ISO intended for self-use / CI verification only.

    Steps: extract sources/boot.wim + the El Torito/UEFI boot files from the ISO (UDF layer, via
    7z); apply the WinPE image (index 1, EditionID WindowsPE); install ``\\FileOS\\
    fileos-userland.exe`` and ``\\FileOS\\easy-hypervisor-agent.exe``; replace
    ``\\Windows\\System32\\startnet.cmd`` so ``wpeinit`` runs and then our userland starter
    (``init --starter``) configures the network and dials out to the agent; recapture boot.wim
    (LZX, boot image); rebuild the ISO with genisoimage -udf using the no-prompt UEFI image
    (efisys_noprompt.bin) so no "press any key" race exists.
    """
    work = pathlib.Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(pathlib.Path(userland).resolve(), "windows userland binary")
    agent = _need(pathlib.Path(agent).resolve(), "windows agent binary")
    src = pathlib.Path(kernel).resolve() if kernel else None
    if src is None or not src.exists():
        raise SystemExit("fileos_scratch: winpe needs --kernel <windows installation .iso>")
    for tool in ("7z", "wimlib-imagex", "genisoimage"):
        if not shutil.which(tool):
            raise SystemExit("fileos_scratch: winpe needs host tool %s" % tool)
    iso_tree = work / "winpe-iso"
    if iso_tree.exists():
        shutil.rmtree(iso_tree)
    iso_tree.mkdir(parents=True)
    subprocess.run(["7z", "x", "-y", "-o%s" % iso_tree, str(src),
                    "sources/boot.wim", "efi/microsoft/boot/bcd",
                    "efi/microsoft/boot/efisys_noprompt.bin", "efi/boot/bootx64.efi",
                    "boot/boot.sdi", "boot/etfsboot.com", "boot/bootfix.bin", "bootmgr.efi"],
                   check=True, capture_output=True)
    pe = work / "winpe-root"
    if pe.exists():
        shutil.rmtree(pe)
    subprocess.run(["wimlib-imagex", "apply", str(iso_tree / "sources/boot.wim"), "1", str(pe)],
                   check=True, capture_output=True)
    # drop our binaries and the starter script
    fileos = pe / "FileOS"
    fileos.mkdir(exist_ok=True)
    shutil.copy2(userland, fileos / "fileos-userland.exe")
    shutil.copy2(agent, fileos / "easy-hypervisor-agent.exe")
    startnet = pe / "Windows/System32/startnet.cmd"
    startnet.write_bytes(b"@echo off\r\nwpeinit\r\nX:\\FileOS\\fileos-userland.exe init --starter\r\n")
    boot_wim = work / "winpe-boot.wim"
    boot_wim.unlink(missing_ok=True)
    subprocess.run(["wimlib-imagex", "capture", str(pe), str(boot_wim),
                    "Microsoft Windows PE (amd64, FileOS)", "FileOS WinPE",
                    "--compress=LZX", "--boot", "--threads=4"],
                   check=True, capture_output=True)
    shutil.copy2(boot_wim, iso_tree / "sources/boot.wim")
    iso = work / "winpe-scratch.iso"
    iso.unlink(missing_ok=True)
    r = subprocess.run([
        "genisoimage", "-quiet", "-udf", "-iso-level", "3", "-allow-limited-size",
        "-J", "-joliet-long", "-r", "-V", "WINPE_FILEOS",
        "-b", "boot/etfsboot.com", "-no-emul-boot", "-boot-load-size", "8", "-boot-info-table",
        "-c", "boot.catalog",
        "-eltorito-alt-boot", "-e", "efi/microsoft/boot/efisys_noprompt.bin",
        "-boot-load-size", "1", "-no-emul-boot",
        "-o", str(iso), str(iso_tree)],
        capture_output=True, text=True)
    err = (r.stderr or "").strip()
    ok_warn = "Warning: creating filesystem that does not conform to ISO-9660."
    if r.returncode != 0 or (err and ok_warn not in err):
        raise SystemExit("fileos_scratch: winpe genisoimage failed: %s" % err[-2000:])
    total_sectors = iso.stat().st_size // 512
    return _zst(iso, "winpe", total_sectors // 2048,
                "WinPE boot.wim with FileOS userland + agent (remastered ISO)")


def _gpt_first_partition_offset(disk: pathlib.Path) -> int:
    """Byte offset of the first GPT partition (the OpenCore ESP in boot.img)."""
    with open(disk, "rb") as f:
        f.seek(512)
        hdr = f.read(92)
        if hdr[:8] != b"EFI PART":
            return 1048576
        plba = struct.unpack_from("<Q", hdr, 72)[0]
        n = struct.unpack_from("<I", hdr, 80)[0]
        esz = struct.unpack_from("<I", hdr, 84)[0]
        f.seek(plba * 512)
        for _ in range(n):
            e = f.read(esz)
            if e[:16] == b"\0" * 16:
                continue
            first, last = struct.unpack_from("<QQ", e, 32)
            if last - first > 16:
                return first * 512
    return 1048576


def _patch_recovery_image(path: pathlib.Path, starter: bytes) -> int:
    """Replace /usr/libexec/recoveryosd (the Recovery UI binary) with our starter script in place.

    The binary is located by a unique string it embeds and then its Mach-O 64 header by scanning
    backwards. The whole 53 KiB allocation extent is rewritten so the file shrinks logically but
    keeps its inode blocks. The HFS+ journal is disabled so journal replay cannot revert the edit.
    Works on the file via mmap (the image is 2.5 GiB; no full copy in RAM). Returns the offset.
    """
    import mmap
    needle = b"recoveryosd was told to reboot and exit"
    magic = b"\xcf\xfa\xed\xfe"  # MH_MAGIC_64 (little-endian)
    extent = 53248  # 51744 bytes of Mach-O content, sector padded
    if len(starter) >= extent:
        raise SystemExit("fileos_scratch: macosrecovery: starter script is too large")
    with open(path, "r+b") as f:
        m = mmap.mmap(f.fileno(), 0)
        try:
            pos = m.find(needle)
            if pos < 0:
                raise SystemExit("fileos_scratch: macosrecovery: recoveryosd binary not found")
            start = None
            probe = pos
            while probe > max(0, pos - 4 * 1024 * 1024):
                probe = m.rfind(magic, 0, probe)
                if probe < 0:
                    break
                if m[probe + 4:probe + 8] in (b"\x07\x00\x00\x01", b"\x0c\x00\x00\x01"):
                    start = probe
                    break
            if start is None:
                raise SystemExit("fileos_scratch: macosrecovery: recoveryosd Mach-O header not found")
            m[start:start + extent] = starter + b"\n" * (extent - len(starter))
            # disable the HFS+ journal (volume header is at offset 1024 of the volume; the
            # Recovery HFS+ volume starts right after the GPT header area at 0x4800)
            vh = m.find(b"H+\x00\x04", 1024, 1024 * 1024)
            if vh >= 0:
                attrs = struct.unpack_from(">I", m, vh + 4)[0]
                struct.pack_into(">I", m, vh + 4, attrs & ~0x2000)
                jiblk = struct.unpack_from(">I", m, vh + 12)[0]
                struct.pack_into(">I", m, vh + 12, 0)
                if jiblk and jiblk * 512 + 512 < len(m):
                    m[jiblk * 512:jiblk * 512 + 512] = b"\0" * 512
            m.flush()
            return start
        finally:
            m.close()


def build_macosrecovery_scratch(work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
                                kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    """FileOS macOS Recovery (Intel): Apple Recovery image with our userland as the recovery UI.

    LICENSING: macOS Recovery is Apple-proprietary. This builder takes a Recovery image supplied
    by the caller (``--kernel``, a ``recovery.dmg`` or already-converted raw image) and produces
    a local patched copy for self-use / CI verification only; no Apple binaries are published by
    this repository.

    Layout and injection (measured on macOS Tahoe 26 Recovery, x86_64):
      * Recovery is a GPT disk whose root volume ``macOS Base System`` is HFS+ (``/dev/disk1s1``
        on the USB bus). Its launchd runs ``/usr/libexec/recoveryosd``, the Reinstall / Disk
        Utility menu. The builder replaces that file in place (same extent, padded with newlines)
        with ``macosrecovery-starter.sh`` (a ``/bin/sh`` script) and disables the HFS+ journal so
        journal replay cannot revert the edit;
      * the OpenCore ESP (``boot.img``, GPT + FAT) gets ``/FileOS/fileos-userland`` and
        ``/FileOS/easy-hypervisor-agent`` -- Recovery mounts it at ``/dev/disk0s1``;
      * the starter mounts the ESP, copies the two binaries to ``/tmp`` and runs
        ``fileos-userland init --starter`` (network + reverse-channel agent). The Darwin starter
        detects the first real ethernet interface and falls back to the static slirp address
        10.0.2.15 when configd is not running (as in Recovery).
    Outputs: ``macosrecovery-scratch.raw.zst`` (patched Recovery disk) and the sidecar
    ``macosrecovery-boot.img`` (OpenCore ESP with /FileOS). Boot with OpenCore + macos.rom/vars
    from the support bundle, USB-storing the Recovery disk, QEMU e1000 NIC, and press Enter at
    the OpenCore picker (it shows the Recovery USB entry when an ESP without an OS is present).
    """
    work = pathlib.Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    userland = _need(pathlib.Path(userland).resolve(), "darwin userland binary")
    agent = _need(pathlib.Path(agent).resolve(), "darwin agent binary")
    if support is None:
        raise SystemExit("fileos_scratch: macosrecovery needs --support (boot.img/macos.rom/macos.vars)")
    support = pathlib.Path(support).resolve()
    boot = _need(support / "boot.img", "macosrecovery support boot.img")
    _need(support / "macos.rom", "macosrecovery support macos.rom")
    _need(support / "macos.vars", "macosrecovery support macos.vars")
    starter_path = pathlib.Path(__file__).with_name("macosrecovery-starter.sh")
    starter = _need(starter_path, "macosrecovery starter script").read_bytes()
    src = pathlib.Path(kernel).resolve() if kernel else None
    if src is None or not src.exists():
        raise SystemExit("fileos_scratch: macosrecovery needs --kernel <recovery.dmg|recovery.raw>")
    disk = work / "macosrecovery-scratch.raw"
    disk.unlink(missing_ok=True)
    with open(src, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 512))
        tail = f.read(512)
    if tail[:4] == b"koly":
        # UDIF DMG -> raw (qemu-img reads both zlib and raw blkx runs)
        subprocess.run(["qemu-img", "convert", "-f", "dmg", "-O", "raw", str(src), str(disk)],
                       check=True)
    else:
        shutil.copyfile(src, disk)
    start = _patch_recovery_image(disk, starter)
    say("macosrecovery: recoveryosd at 0x%x -> starter (%d bytes)" % (start, len(starter)))
    # add /FileOS/{fileos-userland,easy-hypervisor-agent} to the OpenCore ESP (boot.img)
    boot_out = work / "macosrecovery-boot.img"
    shutil.copyfile(boot, boot_out)
    esp_off = _gpt_first_partition_offset(boot_out)
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    subprocess.run(["mmd", "-i", "%s@@%d" % (boot_out, esp_off), "::/FileOS"],
                   capture_output=True, env=env)
    for srcbin, name in ((userland, "fileos-userland"), (agent, "easy-hypervisor-agent")):
        subprocess.run(["mcopy", "-o", "-i", "%s@@%d" % (boot_out, esp_off),
                        str(srcbin), "::/FileOS/%s" % name], check=True, env=env)
    try:
        boot_out.chmod(0o644)
    except OSError:
        pass
    total_mib = (disk.stat().st_size + boot_out.stat().st_size) // (1024 * 1024)
    return _zst(disk, "macosrecovery", total_mib,
                "macOS Recovery HFS+ root (recoveryosd -> starter) + OpenCore ESP /FileOS")

BUILDERS = {
    "linux": build_linux_scratch,
    "freebsd": build_freebsd_scratch,
    "netbsd": build_netbsd_scratch,
    "openbsd": build_openbsd_scratch,
    "dragonfly": build_dragonfly_scratch,
    "illumos": build_illumos_scratch,
    "solaris": build_solaris_scratch,
    "redox": build_redox_scratch,
    "hurd": build_hurd_scratch,
    "haiku": build_haiku_scratch,
    "darwin": build_darwin_scratch,
    "winpe": build_winpe_scratch,
    "macosrecovery": build_macosrecovery_scratch,
}


def build_one(osname: str, work: pathlib.Path, userland: pathlib.Path, agent: pathlib.Path,
              kernel: pathlib.Path, support: pathlib.Path | None = None) -> pathlib.Path:
    fn = BUILDERS.get(osname)
    if fn is None:
        raise SystemExit("fileos_scratch: no from-empty-disk builder for %s yet" % osname)
    if osname == "linux":
        return fn(work, userland, agent, kernel)
    return fn(work, userland, agent, kernel, support)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="fileos_scratch.py")
    ap.add_argument("os")
    ap.add_argument("--work", required=True)
    ap.add_argument("--userland", required=True)
    ap.add_argument("--agent", required=True)
    ap.add_argument("--kernel", required=True)
    ap.add_argument("--support", default=None,
                    help="root-relative support bundle dir (OS libs + boot loader)")
    a = ap.parse_args()
    print(build_one(a.os, pathlib.Path(a.work), pathlib.Path(a.userland),
                    pathlib.Path(a.agent), pathlib.Path(a.kernel),
                    pathlib.Path(a.support) if a.support else None))
