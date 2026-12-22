#!/usr/bin/env python3
"""easyfsmod — build a FileOS disk FROM AN EMPTY DISK using each OS's NATIVE userland.

Unlike ``fileos_rebuild.py`` (which slims a mature distro rootfs), this builder starts from a
blank GPT disk and writes:

  * the OS's own native userland (init, shell, coreutils, DHCP client) from its official
    release sets / package files:
      - linux: static busybox init + ash + applets + udhcpc (Alpine/musl style appliance)
      - freebsd / netbsd / openbsd / dragonfly: native /sbin/init, /bin/sh, ifconfig and
        dhclient / dhcpcd / dhcpleased from the official base sets;
      - illumos: native /sbin/init (Solaris init), ksh93, OI coreutils, ipadm/dhcpagent,
        devfsadm and soconfig from OmniOS r151060 packages;
      - redox: native Redox initfs init + ion/bash/coreutils from the official RedoxFS image;
      - haiku: native launch_daemon/net_server + Haiku r1beta5 bash/coreutils from the hpkg;
      - darwin: PureDarwin (launchd, zsh, toybox, configd/ipconfig) — only a launchd job is added;
  * the Rust ``easy-hypervisor-agent`` (the only FileOS binary in the guest);
  * the self-built kernel (``kernels-v1`` release) and bootloader;
  * the OS's own runtime libraries and /etc configuration.

There is NO self-written userland binary in the rootfs. Writable paths are overlaid with
tmpfs/mfs at boot where the root is a read-only ISO9660 image (Linux/BSD/illumos); RedoxFS,
BFS and PureDarwin's ext4 root are natively writable.

ISO9660 is the unified read-only root format for Linux/BSDs/illumos; GRUB/loader.efi/BOOTX64.EFI
/UEFI xnu-loader boot the kernel from the ESP.
"""
from __future__ import annotations

import hashlib
import os
import pathlib
import shutil
import struct
import subprocess

ESP_MIB = 64
ROOT_MIB = 24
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


def _optimize_tree(tree: pathlib.Path, skip_strip: tuple[str, ...] = (), strip: bool = True) -> None:
    """Shrink the ISO tree before building it: strip ELF symbols and hardlink duplicate files.

    The multipliers (illumos/Solaris bundles) ship the same library under /lib, /usr/lib and
    the 64-bit/32-bit directories, and every applet is a full copy of the multicall binary.
    genisoimage emits duplicate extents for hardlinked files, and stripping symbol strings
    makes the whole image compress much better.
    """
    stripped = 0
    if strip:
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


# Kernel modules present in the illumos support bundle that our init never loads:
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
    "usr/local/bin/easy-hypervisor-agent",
]



def _base_dirs(tree: pathlib.Path) -> None:
    for d in ("bin", "sbin", "usr/bin", "usr/sbin", "usr/local/bin", "boot", "etc", "dev",
              "proc", "sys", "tmp", "var/run", "var/log", "var/tmp", "mnt", "root",
              "etc/rc.d", "dev/pts", "dev/shm"):
        (tree / d).mkdir(parents=True, exist_ok=True)


def _write_native_etc(tree: pathlib.Path, hostname: str = "FileOS") -> None:
    if not (tree / "etc/passwd").is_file():
        (tree / "etc/passwd").write_text(
            "root:x:0:0:root:/root:/bin/sh\n"
            "bin:x:1:1:bin:/bin:/sbin/nologin\n"
            "daemon:x:2:2:daemon:/sbin:/sbin/nologin\n"
            "nobody:x:65534:65534:nobody:/:/sbin/nologin\n")
    if not (tree / "etc/group").is_file():
        (tree / "etc/group").write_text("root:x:0:\nbin:x:1:\ndaemon:x:2:\nnobody:x:65534:\n")
    (tree / "etc/hostname").write_text(hostname + "\n")
    (tree / "etc/hosts").write_text("127.0.0.1 localhost\n::1 localhost\n")
    (tree / "etc/resolv.conf").write_text("nameserver 10.0.2.3\n")
    (tree / "etc/os-release").write_text(
        'NAME="FileOS"\nID=fileos\nPRETTY_NAME="FileOS 1.0 (native userland)"\n'
        'VERSION="1.0"\nVERSION_ID=1.0\n')
    (tree / "etc/profile").write_text("export PATH=/bin:/sbin:/usr/bin:/usr/sbin:/usr/local/bin\n")


def _stage_readonly_etc(tree: pathlib.Path, keep_etc: bool = True) -> None:
    """Mark the ISO root's /etc copy as /etc.ro so the boot script can copy it onto a tmpfs /etc."""
    if keep_etc and (tree / "etc").is_dir():
        dst = tree / "etc.ro"
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(tree / "etc", dst, symlinks=True)


def _linux_busybox(support: pathlib.Path | None, work: pathlib.Path) -> pathlib.Path:
    if support is not None and (pathlib.Path(support) / "busybox").is_file():
        return pathlib.Path(support) / "busybox"
    for cand in (work / "busybox", pathlib.Path("/tmp/busybox"), pathlib.Path("/usr/bin/busybox")):
        if cand.is_file():
            return cand
    raise SystemExit("fileos_scratch: linux needs static busybox in --support/busybox")


def build_linux_scratch(work: pathlib.Path, agent: pathlib.Path, kernel_bzImage: pathlib.Path,
                        support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """Blank GPT disk -> 64 MiB ESP (GRUB + kernel) + read-only ISO9660 (Rock Ridge) root
    using a static busybox (native init + ash + applets + udhcpc) and the Rust agent."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    agent = _need(agent, "linux agent binary")
    kernel_bzImage = _need(kernel_bzImage, "linux bzImage")
    bb = _need(_linux_busybox(support, work), "static busybox")
    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    _base_dirs(tree)
    shutil.copy2(bb, tree / "bin/busybox")
    (tree / "bin/busybox").chmod(0o755)
    applets = subprocess.run([str(bb), "--list"], capture_output=True, text=True, check=True).stdout.split()
    for a in applets:
        for d in ("bin", "sbin", "usr/bin", "usr/sbin"):
            p = tree / d / a
            if p.exists() or p.is_symlink():
                p.unlink()
            p.symlink_to("/bin/busybox")
    for link, target in (("bin/sh", "/bin/busybox"), ("sbin/init", "/bin/busybox")):
        p = tree / link
        if p.exists() or p.is_symlink():
            p.unlink()
        p.symlink_to(target)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    _write_native_etc(tree, "linux")
    (tree / "etc/udhcpc.script").write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  deconfig) /sbin/ifconfig \"$interface\" 0.0.0.0 2>/dev/null ;;\n"
        "  bound|renew)\n"
        "    /sbin/ifconfig \"$interface\" \"$ip\" netmask \"${subnet:-255.255.255.0}\" up\n"
        "    [ -n \"$router\" ] && /sbin/route add default gw \"$router\" || true\n"
        "    echo \"nameserver ${dns:-10.0.2.3}\" | tr ' ' '\\n' > /etc/resolv.conf\n"
        "    ;;\n"
        "esac\n")
    (tree / "etc/udhcpc.script").chmod(0o755)
    (tree / "etc/rc.fileos").write_text(
        "#!/bin/sh\n"
        "PATH=/sbin:/bin:/usr/sbin:/usr/bin:/usr/local/bin\n"
        "export PATH\n"
        "mkdir -p /dev /proc /sys /tmp /var/run /var/log /var/tmp /root /mnt /etc\n"
        "mount -t devtmpfs devtmpfs /dev 2>/dev/null || true\n"
        "mount -t proc proc /proc 2>/dev/null || true\n"
        "mount -t sysfs sysfs /sys 2>/dev/null || true\n"
        "for d in /tmp /var /root /etc; do mount -t tmpfs tmpfs $d 2>/dev/null || true; done\n"
        "cp -a /etc.ro/. /etc/ 2>/dev/null || true\n"
        "mkdir -p /etc /tmp /var/run /var/log /var/tmp /root /mnt\n"
        "hostname FileOS 2>/dev/null || true\n"
        "echo FILEOS_RC2 > /dev/console\n"
        "IF=eth0\n"
        "for i in /sys/class/net/*; do n=$(basename $i); [ \"$n\" = lo ] || { IF=$n; break; }; done 2>/dev/null\n"
        "echo IF=$IF > /dev/console\n"
        "ip link set lo up 2>/dev/null || true\n"
        "ip link set \"$IF\" up 2>/dev/null || true\n"
        "( udhcpc -i \"$IF\" -s /etc/udhcpc.script -n -q -t 4 -T 1 >/tmp/dhcp.log 2>&1 ) &\n"
        "sleep 3\n"
        "if ! ip addr show \"$IF\" 2>/dev/null | grep -q 'inet 10\\.'; then\n"
        "  ip addr add 10.0.2.15/24 dev \"$IF\" 2>/dev/null || true\n"
        "  ip route add default via 10.0.2.2 2>/dev/null || true\n"
        "  echo nameserver 10.0.2.3 > /etc/resolv.conf\n"
        "fi\n"
        "echo AFTER_DHCP > /dev/console\n"
        "/usr/local/bin/easy-hypervisor-agent -connect 10.0.2.2:47590 >/tmp/agent.log 2>&1 &\n"
        "echo booted > /tmp/booted\n"
        "while true; do sleep 3600; done\n")
    (tree / "etc/rc.fileos").chmod(0o755)
    _stage_readonly_etc(tree)
    (tree / "etc/inittab").write_text(
        "::sysinit:/etc/rc.fileos\n"
        "::respawn:/bin/sh\n"
        "::ctrlaltdel:/sbin/reboot\n"
        "::shutdown:/bin/umount -a -r\n")
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("linux iso9660 tree: %d busybox applets" % len(applets))
    iso = _make_iso_with_devpatch(work, tree, "scratch-root.iso",
                                  [("console", (5, 1)), ("null", (1, 3))])
    root_mib = max(ROOT_MIB, (iso.stat().st_size + 1048575) // 1048576 + 4)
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
        d.write(iso.read_bytes())
    esp = work / "scratch-esp.img"
    esp.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "%dM" % ESP_MIB, str(esp)], check=True)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "EFI", str(esp)], check=True, capture_output=True)
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    subprocess.run(["mmd", "-i", str(esp), "::/EFI", "::/EFI/BOOT", "::/boot"], check=True, env=env)
    subprocess.run(["mcopy", "-o", "-i", str(esp), str(kernel_bzImage), "::/boot/vmlinuz-linux-fileos"],
                   check=True, env=env)
    cfg = work / "scratch-grub.cfg"
    cfg.write_text(
        "set timeout=0\nset default=0\n"
        "search --no-floppy --label EFI --set=root\n"
        'menuentry "FileOS 1.0 (native busybox)" {\n'
        "    linux /boot/vmlinuz-linux-fileos root=/dev/vda2 rootfstype=iso9660 ro "
        "console=ttyS0,115200 init=/sbin/init\n}\n")
    bootx64 = work / "scratch-BOOTX64.EFI"
    mods = "part_gpt part_msdos fat iso9660 linux normal echo search search_label"
    subprocess.run(["grub-mkstandalone", "-O", "x86_64-efi", "-o", str(bootx64),
                    "--install-modules=" + mods, "--modules=" + mods,
                    "--locales=", "--themes=", "--fonts=", "--compress=gz",
                    "boot/grub/grub.cfg=%s" % cfg], check=True, capture_output=True)
    subprocess.run(["mcopy", "-o", "-i", str(esp), str(bootx64), "::/EFI/BOOT/BOOTX64.EFI"],
                   check=True, env=env)
    with open(disk, "r+b") as d, open(esp, "rb") as e:
        d.seek(p1s * 512)
        d.write(e.read())
    return _zst(disk, "linux", disk_mib, "ISO9660 (busybox native)")

# ---------------------------------------------------------------------------------------------
# BSD family: native init + shell + tools + native DHCP client; /etc/rc is a native /bin/sh script
# that mounts pseudo-fs, overlays writable paths with tmpfs/mfs and starts the agent.

def _bsd_common_rc(tree: pathlib.Path, *, dev_mode: str, tmpfs: str, dhcp: str,
                   interface_guess: str) -> None:
    """Write the /etc/rc boot script + minimal /etc files for a BSD scratch root.

    dhcp: 'dhclient' (FreeBSD/DragonFly), 'dhcpcd' (NetBSD), 'dhcpleased' (OpenBSD).
    """
    _write_native_etc(tree, "FileOS")
    _stage_readonly_etc(tree)
    lines = [
        "#!/bin/sh",
        "PATH=/sbin:/bin:/usr/sbin:/usr/bin:/usr/local/bin",
        "export PATH",
        "mkdir -p /dev /tmp /var /var/run /var/log /var/tmp /root /mnt /proc /etc",
        "echo FILEOS_RC_START > /dev/console",
    ]
    if dev_mode == "devfs":
        lines += ["mount -t devfs devfs /dev >/dev/console 2>&1 || true"]
    if tmpfs == "mfs":
        lines += [
            "for d in /etc /var /root /tmp; do",
            "  /sbin/mount_mfs -s 32768 swap $d >/dev/console 2>&1 || true",
            "done",
            "/sbin/mount_mfs -s 32768 swap /dev >/dev/null 2>&1 || true",
            "/sbin/mknod /dev/console c 0 0 || true",
            "/sbin/mknod /dev/null c 2 2 || true",
        ]
    else:
        lines += [
            "for d in /etc /var /root /tmp; do",
            "  /sbin/mount -t tmpfs tmpfs $d >/dev/console 2>&1 || true",
            "done",
        ]
    lines += [
        "cp -a /etc.ro/. /etc/ 2>/dev/console 2>&1 || true",
        "mkdir -p /etc /tmp /var/run /var/log /var/tmp /root /mnt /proc /etc",
        "hostname FileOS >/dev/null 2>&1 || true",
        "echo FILEOS_RC_MOUNTED > /dev/console",
        "IF=%s" % interface_guess,
        "for i in $(ifconfig -a 2>/dev/null | grep -E '^[a-z0-9]+:' | cut -d: -f1); do case \"$i\" in lo*) ;; *) IF=$i; break;; esac; done",
        "ifconfig \"$IF\" up >/dev/console 2>&1 || true",
        "ifconfig \"$IF\" inet 10.0.2.15 netmask 255.255.255.0 up >/dev/console 2>&1 || true",
        "route add default 10.0.2.2 >/dev/console 2>&1 || true",
        "echo nameserver 10.0.2.3 > /etc/resolv.conf 2>/dev/null || true",
    ]
    if dhcp == "dhclient":
        lines += [
            "( dhclient -nw \"$IF\" >/tmp/dhcp.log 2>&1 ) &",
        ]
    elif dhcp == "dhcpcd":
        lines += [
            "mkdir -p /var/chroot/dhcpcd /var/db/dhcpcd /etc/dhcpcd",
            "cp /etc.ro/dhcpcd.conf /etc/dhcpcd.conf 2>/dev/null || true",
            "( dhcpcd -b -q -t 10 \"$IF\" >/tmp/dhcp.log 2>&1 ) &",
        ]
    elif dhcp == "dhcpleased":
        lines += [
            "( /sbin/dhcpleased >/tmp/dhcp.log 2>&1 & ifconfig \"$IF\" inet autoconf >/tmp/dhcp2.log 2>&1 ) &",
        ]
    lines += [
        "i=0",
        "while [ $i -lt 20 ]; do",
        "  if ifconfig \"$IF\" 2>/dev/null | grep -q 'inet 10\\.' && ! ifconfig \"$IF\" 2>/dev/null | grep -q TENTATIVE; then break; fi",
        "  i=$((i + 1)); sleep 1",
        "done",
        "ulimit -d unlimited 2>/dev/null || true",
        "ulimit -s unlimited 2>/dev/null || true",
        "ulimit -n 1024 2>/dev/null || true",
        "ulimit -p unlimited 2>/dev/null || true",
        "/usr/local/bin/easy-hypervisor-agent -connect 10.0.2.2:47590 >/tmp/agent.log 2>&1 &",
        "echo FILEOS_RC_AGENT > /dev/console",
        "sleep 2",
        "echo FILEOS_RC_DBG > /dev/console",
        "cat /tmp/dhcp.log > /dev/console 2>&1 || true",
        "cat /tmp/agent.log > /dev/console 2>&1 || true",
        "ps -ax > /dev/console 2>&1 || ps > /dev/console 2>&1 || true",
        "ifconfig -a > /dev/console 2>&1 || ifconfig > /dev/console 2>&1 || true",
        "echo FILEOS_RC_DONE > /dev/console",
        "echo booted > /tmp/booted",
        "while true; do sleep 3600; done",
    ]
    (tree / "etc/rc").write_text("\n".join(lines) + "\n")
    (tree / "etc/rc").chmod(0o755)
    (tree / "etc/ttys").write_text("console\tnone\tunknown\toff secure\n")
    (tree / "etc/rc.conf").write_text("rc_configured=YES\nhostname=FileOS\n")


def build_freebsd_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                          support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """FreeBSD: ESP (loader.efi + lua/defaults + loader.conf + kernel) + ISO9660 root with the
    native FreeBSD userland (init/sh/ifconfig/dhclient/awk/sed/...) and agent."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    agent = _need(agent, "freebsd agent binary")
    kernel = _need(kernel, "freebsd kernel")
    if support is None:
        raise SystemExit("fileos_scratch: freebsd needs --support (native base bundle)")
    support = pathlib.Path(support)
    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    _base_dirs(tree)
    _copy_support(tree, support)
    (tree / "usr/local/bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    _bsd_common_rc(tree, dev_mode="devfs", tmpfs="tmpfs", dhcp="dhclient", interface_guess="vtnet0")
    (tree / "etc/fstab").write_text("/dev/vtbd0p2 / cd9660 ro 0 0\n"
                                    "devfs /dev devfs rw 0 0\nproc /proc procfs rw 0 0\n")
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("freebsd iso9660 tree")
    _optimize_tree(tree, strip=False)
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
    return _zst(disk, "freebsd", disk_mib, "ISO9660 (native FreeBSD userland)")


def build_netbsd_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                         support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """NetBSD: ESP (bootx64.efi + /netbsd + boot.cfg) + ISO9660 root with native NetBSD
    userland (init/sh/ifconfig/dhcpcd/...) and the agent."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    agent = _need(agent, "netbsd agent binary")
    kernel = _need(kernel, "netbsd kernel")
    if support is None:
        raise SystemExit("fileos_scratch: netbsd needs --support (native base bundle)")
    support = pathlib.Path(support)
    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    _base_dirs(tree)
    _copy_support(tree, support)
    (tree / "usr/local/bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    _bsd_common_rc(tree, dev_mode="static", tmpfs="tmpfs", dhcp="dhcpcd", interface_guess="vioif0")
    (tree / "etc/fstab").write_text("/dev/cd0a / cd9660 ro 0 0\n")
    # static device nodes; console 0,0 / null 2,2 placeholders patched below
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("netbsd iso9660 tree")
    _optimize_tree(tree, strip=False)
    iso = _make_iso_with_devpatch(work, tree, "scratch-root.iso", [("console", (0, 0)), ("null", (2, 2))])
    disk, p1s, p2s, disk_mib = _new_gpt(work, "netbsd-scratch.raw", iso.stat().st_size, "A902", "root")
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
    return _zst(disk, "netbsd", disk_mib, "ISO9660 (native NetBSD userland)")


def build_dragonfly_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                            support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """DragonFly: ESP (loader.efi + /boot) + ISO9660 root with native DragonFly userland
    (init/sh/ifconfig/dhclient/...) and the agent."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    agent = _need(agent, "dragonfly agent binary")
    kernel = _need(kernel, "dragonfly kernel")
    if support is None:
        raise SystemExit("fileos_scratch: dragonfly needs --support (native base bundle)")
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
    _base_dirs(tree)
    _copy_support(tree, support)
    (tree / "usr/local/bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    _bsd_common_rc(tree, dev_mode="devfs", tmpfs="tmpfs", dhcp="dhclient", interface_guess="vtnet0")
    (tree / "etc/fstab").write_text("/dev/vbd0s1 / cd9660 ro 0 0\n"
                                    "devfs /dev devfs rw 0 0\ntmpfs /tmp tmpfs rw 0 0\n")
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("dragonfly iso9660 tree")
    _optimize_tree(tree, strip=False)
    iso = _make_iso_with_devpatch(work, tree, "scratch-root.iso", [("console", (0, 0)), ("null", (2, 2))])
    disk, p1s, p2s, disk_mib = _new_gpt(work, "dragonfly-scratch.raw", iso.stat().st_size, "bf01", "root")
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
    return _zst(disk, "dragonfly", disk_mib, "ISO9660 (native DragonFly userland)")


def build_openbsd_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                          support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """OpenBSD: UEFI ESP (BOOTX64.EFI) + ISO9660 root (disklabel in ISO system area) with
    native OpenBSD userland (init/ksh/ifconfig/dhcpleased/...) and the agent."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    agent = _need(agent, "openbsd agent binary")
    kernel = _need(kernel, "openbsd kernel")
    if support is None:
        raise SystemExit("fileos_scratch: openbsd needs --support (native base bundle)")
    support = pathlib.Path(support)
    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    _base_dirs(tree)
    _copy_support(tree, support)
    (tree / "usr/local/bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    shutil.copy2(kernel, tree / "bsd")
    (tree / "bsd").chmod(0o755)
    (tree / "etc/boot.conf").write_text("set tty com0\nboot sd0d:/bsd\n")
    (tree / "etc/fstab").write_text("/dev/sd0d / cd9660 ro 0 0\n")
    # OpenBSD has no tmpfs: mount_mfs (native) + static dev nodes (0,0 console, 2,2 null)
    _bsd_common_rc(tree, dev_mode="static", tmpfs="mfs", dhcp="dhcpleased", interface_guess="vio0")
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("openbsd iso9660 tree")
    _optimize_tree(tree, strip=False)
    iso = _make_iso_with_devpatch(work, tree, "scratch-root.iso",
                                  [("console", (0, 0)), ("null", (2, 2))], long_names=True)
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
    iso_bytes = bytearray(iso.read_bytes())
    if len(iso_bytes) < 1024:
        raise SystemExit("fileos_scratch: openbsd ISO too small for disklabel")
    lab = bytearray(4096)
    struct.pack_into("<I", lab, 0, 0x82564557)
    struct.pack_into("<H", lab, 4, 4)
    lab[8:8 + 16] = b"SCSI disk       "[:16]
    lab[24:24 + 16] = b"FileOS          "[:16]
    struct.pack_into("<I", lab, 40, 512)
    struct.pack_into("<I", lab, 44, 63)
    struct.pack_into("<I", lab, 48, 16)
    struct.pack_into("<I", lab, 52, 1)
    struct.pack_into("<I", lab, 56, 63 * 16)
    struct.pack_into("<I", lab, 60, total & 0xffffffff)
    struct.pack_into("<H", lab, 112, (total >> 32) & 0xffff)
    struct.pack_into("<H", lab, 114, 1)
    struct.pack_into("<I", lab, 132, 0x82564557)
    struct.pack_into("<H", lab, 138, 16)
    def _part(i, psize, poff, fstype):
        struct.pack_into("<IIHHBBH", lab, 148 + i * 16,
                         psize & 0xffffffff, poff & 0xffffffff,
                         (poff >> 32) & 0xffff, (psize >> 32) & 0xffff,
                         fstype, 0, 0)
    iso_size = p2e - p2s + 1
    _part(0, iso_size, p2s, 12)
    _part(2, total, 0, 0)
    _part(3, iso_size, p2s, 12)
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
    esp = _new_esp(work, "openbsd-esp.img")
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/BOOT")
    mcopy(support / "boot/BOOTX64.EFI", "::/EFI/BOOT/BOOTX64.EFI")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "openbsd", disk_mib, "ISO9660 (native OpenBSD userland)")

# ---------------------------------------------------------------------------------------------
# Redox: official RedoxFS root + initfs; native init (Redox init) runs /etc/rc.fileos via bash.

def build_redox_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                        support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """Redox OS 0.9: UEFI ESP (BOOTX64.EFI) + RedoxFS v6 root partition at LBA 4096.

    The support bundle carries the Redox kernel/bootstrap/bootloader, the runtime daemons
    (redoxfs, pcid, smolnetd, dnsd, dhcpd, e1000d/virtio-netd drivers), the initfs, the host
    redoxfs-ar / redox-initfs-ar tools, and the native Redox userland (ion/bash/coreutils/tar/
    grep/gzip/find extracted from the official Redox image). No FileOS userland is injected:
    /etc/rc.fileos is a native bash script that brings up pcid/netstack/DHCP and runs the agent.
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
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
    _copy_support(tree, support / "root")
    (tree / "usr/local/bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    for d in ("etc/net", "etc/pcid.d", "usr/lib/init.d", "usr/lib/drivers",
              "usr/local/bin", "bin", "sbin", "usr/sbin", "proc", "tmp", "var/run", "var/log", "root"):
        (tree / d).mkdir(parents=True, exist_ok=True)
    (tree / "etc/os-release").write_text(
        'NAME="FileOS"\nID=fileos\nPRETTY_NAME="FileOS 1.0 (native Redox userland)"\n'
        'VERSION="1.0"\nVERSION_ID=1.0\n')
    (tree / "etc/hostname").write_text("redox\n")
    (tree / "etc/passwd").write_text("root:x:0:0:root:/root:/usr/bin/sh\n")
    (tree / "etc/group").write_text("root:x:0:\n")
    (tree / "etc/hosts").write_text("127.0.0.1 localhost\n")
    (tree / "etc/resolv.conf").write_text("nameserver 10.0.2.3\n")
    (tree / "usr/lib/init.d/05_netdev").write_text("pcid /etc/pcid.d/\n")
    (tree / "usr/lib/init.d/10_net").write_text("smolnetd\ndnsd\ndhcpd -b\n")
    for f in (tree / "usr/lib/init.d").iterdir():
        f.chmod(0o644)
    (tree / "etc/rc.fileos").write_text(
        "# native Redox userland startup: netstack daemons + agent\n"
        "export PATH=/bin\n"
        "/usr/bin/mkdir -p /tmp /var/run /var/log\n"
        "/usr/bin/pcid /etc/pcid.d/ >/var/log/pcid.log 2>&1 &\n"
        "/usr/bin/sleep 2\n"
        "/usr/bin/smolnetd >/var/log/smolnetd.log 2>&1 &\n"
        "/usr/bin/dnsd >/var/log/dnsd.log 2>&1 &\n"
        "/usr/bin/dhcpd -b >/var/log/dhcpd.log 2>&1 &\n"
        "/usr/bin/sleep 3\n"
        "/usr/local/bin/easy-hypervisor-agent -connect 10.0.2.2:47590 >/var/log/agent.log 2>&1 &\n"
        "while true; do /usr/bin/sleep 3600; done\n")
    (tree / "etc/rc.fileos").chmod(0o755)
    dev = tree / "dev"
    dev.mkdir(parents=True, exist_ok=True)
    for name, target in [("null", "/scheme/null"), ("zero", "/scheme/zero"),
                         ("random", "/scheme/rand"), ("urandom", "/scheme/rand"),
                         ("tty", "libc:tty")]:
        p = dev / name
        if p.exists() or p.is_symlink():
            p.unlink()
        p.symlink_to(target)
    # coreutils is Redox's native multi-call binary: link every applet it provides
    coreutils_applets = (
        "[ b2sum b3sum base32 base64 basename basenc cat chmod cksum comm cp csplit cut "
        "date dd df dir dircolors dirname du echo env expand expr factor false fmt fold "
        "hashsum head join link ln ls md5sum mkdir mktemp more mv nl numfmt od paste pr "
        "printenv printf ptx pwd readlink realpath rm rmdir seq sha1sum sha224sum "
        "sha256sum sha3-224sum sha3-256sum sha3-384sum sha3-512sum sha384sum sha3sum "
        "sha512sum shake128sum shake256sum shred shuf sleep sort split stat sum tac tail "
        "tee test touch tr true truncate tsort uname unexpand uniq unlink vdir wc yes").split()
    cu = tree / "usr/bin/coreutils"
    if cu.is_file():
        for a in coreutils_applets:
            q = tree / "usr/bin" / a
            if not q.exists() and not q.is_symlink():
                q.symlink_to("coreutils")
    for f in (tree / "usr/bin").iterdir():
        if f.is_file() and not f.is_symlink():
            f.chmod(0o755)
    for f in (tree / "usr/lib/drivers").iterdir():
        if f.is_file():
            f.chmod(0o755)

    # initfs: Redox's own init; init.rc runs /etc/rc.fileos with native bash
    initfs_tree = work / "scratch-initfs"
    if initfs_tree.exists():
        shutil.rmtree(initfs_tree)
    shutil.copytree(support / "initfs", initfs_tree, symlinks=True)
    _need(initfs_tree / "bin/init", "Redox initfs /bin/init")
    rc = initfs_tree / "etc/init.rc"
    lines = [l for l in rc.read_text().splitlines()
             if not l.startswith("run.d ") and "rc.fileos" not in l]
    lines.append("export PATH /bin")
    lines.append("/usr/bin/bash /etc/rc.fileos")
    rc.write_text("\n".join(lines) + "\n")
    initfs_img = work / "scratch-initfs.img"
    subprocess.run([str(arinitfs), "--output", str(initfs_img), str(initfs_tree), str(bootstrap)],
                   check=True, capture_output=True)
    (tree / "boot").mkdir(parents=True, exist_ok=True)
    shutil.copy2(initfs_img, tree / "boot/initfs")
    shutil.copy2(kernel_src, tree / "boot/kernel")
    shutil.copy2(bootstrap, tree / "boot/bootstrap")
    say("redox root tree: %d bytes initfs" % initfs_img.stat().st_size)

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
    return _zst(disk, "redox", total_sectors // 2048, "RedoxFS v6 root (native Redox userland)")


# ---------------------------------------------------------------------------------------------
# Haiku: BIOS MBR + BFS v2 root; native launch_daemon/net_server + Haiku bash/coreutils.

def build_haiku_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                        support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """Haiku (BIOS): MBR + BFS v2 root (LBA 12288) with native Haiku launch_daemon and tools.

    The support bundle carries the Haiku stage1/MBR, host bfs_shell (with libroot_build.so) and
    a native /boot/system runtime tree: kernel_x86_64, runtime_loader, libroot/libnetwork/libbe/
    libbnetapi/libstdc++/libgcc_s, storage/net drivers and add-ons, native servers
    (launch_daemon/net_server/registrar/debug_server/...), and native Haiku shell/tools
    (bash, coreutils, sed, grep, gawk, tar, gzip, findutils from the Haiku r1beta5 packages).
    The agent is started by a launch_daemon system job; no FileOS userland binary is injected.
    """
    work = pathlib.Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    agent = _need(pathlib.Path(agent).resolve(), "haiku agent binary")
    if support is None:
        raise SystemExit("fileos_scratch: haiku needs --support (haiku support bundle)")
    support = pathlib.Path(support).resolve()
    bfs = _need(support / "tools/bfs_shell", "Haiku host bfs_shell tool")
    stage1 = _need(support / "boot/stage1.bin", "Haiku BIOS stage1")
    mbr = _need(support / "boot/mbr.bin", "Haiku MBR boot code")
    system_src = _need(support / "root/system", "Haiku /boot/system runtime tree")
    built_kernel = pathlib.Path(kernel).resolve() if kernel and pathlib.Path(kernel).exists() else None

    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    shutil.copytree(support / "root", tree, symlinks=True)
    system = tree / "system"
    if built_kernel is not None:
        shutil.copy2(built_kernel, system / "kernel_x86_64")
        (system / "kernel_x86_64").chmod(0o755)
    (system / "bin").mkdir(parents=True, exist_ok=True)
    (system / "servers").mkdir(parents=True, exist_ok=True)
    _need(system / "servers/launch_daemon", "Haiku native launch_daemon")
    shutil.copy2(agent, system / "bin/easy-hypervisor-agent")
    (system / "bin/easy-hypervisor-agent").chmod(0o755)
    # ensure the native shell/tools are present (the support bundle normally carries them)
    for need_bin in ("sh", "bash", "ls", "cat", "cp", "mv", "rm", "mkdir", "ln", "chmod",
                     "echo", "printf", "test", "[", "true", "false", "sleep", "hostname",
                     "uname", "id", "wc", "tr", "cut", "head", "tail", "sort", "uniq", "tee",
                     "touch", "sed", "grep", "awk", "tar", "gzip", "gunzip", "find", "xargs",
                     "md5sum", "sync", "ps", "kill", "df", "du", "stat", "readlink", "realpath",
                     "basename", "dirname", "mktemp", "date", "env"):
        if not (system / "bin" / need_bin).exists() and not (system / "bin" / need_bin).is_symlink():
            raise SystemExit("fileos_scratch: haiku support missing native /system/bin/%s" % need_bin)
    (system / "settings/network").mkdir(parents=True, exist_ok=True)
    (system / "settings/network/hostname").write_text("haiku\n")
    # serialize kernel debug output to COM1 so the e2e console log shows boot progress:
    # the boot loader reads /boot/home/config/settings/kernel/drivers/kernel
    kdrivers = tree / "home/config/settings/kernel/drivers"
    kdrivers.mkdir(parents=True, exist_ok=True)
    (kdrivers / "kernel").write_text(
        "serial_debug_output true\nserial_debug_port 0\nserial_debug_speed 115200\n")
    # merge the support bundle's /boot/home tree into the builder's home tree
    shutil.copytree(support / "root/home", tree / "home", symlinks=True, dirs_exist_ok=True)
    # launch_daemon system job: start the agent once the system is up; net_server does DHCP
    # launch_daemon job syntax: each argument is a separate "launch" value; the
    # "launch" line is a driver_settings string, not a shell command.
    launch_dir = system / "settings/launch"
    launch_dir.mkdir(parents=True, exist_ok=True)
    launch_file = launch_dir / "fileos-agent"
    launch_file.write_text(
        "job x-vnd.FileOS-agent {\n"
        "\tlaunch /system/bin/easy-hypervisor-agent\n"
        "\tlaunch -connect\n"
        "\tlaunch 10.0.2.2:47590\n"
        "\tno_safemode\n"
        "\tlegacy\n"
        "}\n")
    legacy_system = launch_dir / "system"
    if legacy_system.exists():
        txt = legacy_system.read_text()
        if "x-vnd.FileOS-agent" in txt:
            legacy_system.write_text(txt.split("job x-vnd.FileOS-agent")[0])
    data_launch = system / "data/launch"
    if data_launch.exists():
        (data_launch / "fileos-agent").write_text(launch_file.read_text())
        if (data_launch / "system").exists():
            (data_launch / "system").write_text(launch_file.read_text())

    p0 = work / "scratch-haiku-bfs.img"
    p0.unlink(missing_ok=True)
    subprocess.run(["truncate", "-s", "420M", str(p0)], check=True)
    attr_dir = pathlib.Path("/tmp/haiku-attrs")
    attr_dir.mkdir(parents=True, exist_ok=True)
    try:
        attr_dir.chmod(0o1777)
    except OSError:
        pass
    env = dict(os.environ, LD_LIBRARY_PATH=str(support / "tools"))
    subprocess.run([str(bfs), "--initialize", str(p0), "Haiku", "block_size 2048"],
                   check=True, capture_output=True, env=env)
    cmds = ["cp -r --ignore-attributes :%s /myfs/system" % system, "sync", "quit"]
    r = subprocess.run([str(bfs), str(p0)], input="\n".join(cmds) + "\n", text=True,
                       capture_output=True, env=env)
    if r.returncode != 0 or "Error:" in r.stdout or "Error:" in r.stderr:
        say("haiku bfs_shell output: %s %s" % (r.stdout[-2000:], r.stderr[-1000:]))
        raise SystemExit("fileos_scratch: haiku bfs_shell failed")
    if (tree / "home").exists():
        cmds = ["cp -r --ignore-attributes :%s /myfs/home" % (tree / "home"), "sync", "quit"]
        subprocess.run([str(bfs), str(p0)], input="\n".join(cmds) + "\n", text=True,
                       capture_output=True, env=env)
    s1 = stage1.read_bytes()
    with open(p0, "r+b") as f:
        f.seek(0); f.write(s1[:512])
        f.seek(676); f.write(s1[676:1024])
        f.seek(506); f.write(struct.pack("<I", 12288))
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
    return _zst(disk, "haiku", total_sectors // 2048, "BFS v2 root (native Haiku userland)")


# ---------------------------------------------------------------------------------------------
# illumos (OmniOS r151060): GRUB2 standalone ESP + Joliet ISO9660 root; native Solaris init.

def build_illumos_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                          support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """illumos (OmniOS r151060): GRUB2 standalone ESP + Joliet ISO9660 root (p2, bf01).

    The illumos kernel (unix) is loaded by GRUB with the gzip'd boot_archive; rootconf mounts
    the ISO as hsfs (Joliet only; hsfs ignores Rock Ridge). The root contains the native
    OmniOS userland from the support bundle: /sbin/init (Solaris init), ksh93/bash, OI
    coreutils, ipadm/dladm/dlmgmtd/dhcpagent/ifconfig/route/soconfig, devfsadm and SMF
    (svc.startd/svc.configd). /etc/inittab runs a native-sh /etc/rc.fileos which overlays the
    writable paths with tmpfs, runs devfsadm, brings up the datalink/IP stack and starts the
    agent. No self-written userland or launcher is injected.
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    agent = _need(agent, "illumos agent binary")
    kernel = _need(kernel, "illumos unix kernel")
    if support is None:
        raise SystemExit("fileos_scratch: illumos needs --support (illumos support bundle)")
    support = pathlib.Path(support)
    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    _copy_support(tree, support)
    # Joliet has no symlinks: replace symlinks with real files where the target exists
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
    (tree / "usr/local/bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(agent, tree / "usr/local/bin/easy-hypervisor-agent")
    (tree / "usr/local/bin/easy-hypervisor-agent").chmod(0o755)
    for d in ("etc/svc/volatile/dladm", "etc/svc/volatile/ipadm", "etc/ipadm", "etc/dladm",
              "etc/dhcp", "etc/dev", "etc/devices", "dev", "devices", "proc", "tmp",
              "var/run", "var/log", "root", "mnt", "system/contract", "system/object",
              "system/boot", "system/volatile", "etc/mnttab", "etc/dfs/sharetab",
              "usr/kernel", "etc/sock2path.d", "dev/net", "dev/dsk", "dev/rdsk"):
        (tree / d).mkdir(parents=True, exist_ok=True)
    rel = tree / "platform/i86pc/kernel/amd64/unix"
    rel.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(kernel, rel)
    (tree / "etc/hostname").write_text("FileOS\n")
    (tree / "etc/hosts").write_text("127.0.0.1 localhost\n")
    (tree / "etc/resolv.conf").write_text("nameserver 10.0.2.3\n")
    (tree / "etc/system").write_text(
        "set zfs:zpool_cachefile = \"none\"\nset zfs:zfs_arc_max = 0x4000000\n")
    (tree / "etc/os-release").write_text(
        'NAME="FileOS"\nID=fileos\nPRETTY_NAME="FileOS 1.0 (native illumos userland)"\n')
    # native /etc/inittab: soconfig + our rc.fileos as sysinit
    (tree / "etc/inittab").write_text(
        "sp::sysinit:/sbin/soconfig -d /etc/sock2path.d\n"
        "fs::sysinit:/etc/rc.fileos\n")
    # The Solaris init's boot_init() runs the "smf" inittab line via /bin/sh; make sure
    # /bin/sh exists as a real native ksh93 (Joliet has no symlinks).
    (tree / "bin").mkdir(parents=True, exist_ok=True)
    if not (tree / "bin/sh").exists() or (tree / "bin/sh").is_symlink():
        if (tree / "bin/sh").is_symlink():
            (tree / "bin/sh").unlink()
        shutil.copy2(tree / "usr/bin/ksh93", tree / "bin/sh")
        (tree / "bin/sh").chmod(0o755)
    (tree / "etc/rc.fileos").write_text(
        "#!/sbin/sh\n"
        "PATH=/sbin:/usr/sbin:/bin:/usr/bin:/usr/local/bin\n"
        "export PATH\n"
        "CON=/devices/pseudo/cn@0:console\n"
        "exec >$CON 2>&1\n"
        "echo FILEOS_RC_START\n"
        "for d in /tmp /var /root /etc/dladm /etc/dhcp /etc/ipadm /etc/dev; do\n"
        "  mount -F tmpfs swap $d\n"
        "  chmod 777 $d\n"
        "done\n"
        "mkdir -p /var/run /var/log /var/tmp\n"
        ": > /etc/dladm/datalink.conf; chmod 644 /etc/dladm/datalink.conf\n"
        "cp /etc.ro/dhcp/* /etc/dhcp/; chmod 644 /etc/dhcp/*\n"
        "cp /etc.ro/dev/.devlink_db /etc/dev/.devlink_db; chmod 644 /etc/dev/.devlink_db\n"
        ": > /etc/ipadm/ipadm.conf; chmod 644 /etc/ipadm/ipadm.conf\n"
        "mount -F tmpfs -O swap /dev\n"
        "chmod 777 /dev\n"
        "mkdir -p /dev/net /dev/ipnet /dev/dsk /dev/rdsk\n"
        "ln -s /devices/pseudo/cn@0:console /dev/console\n"
        "ln -s /devices/pseudo/cn@0:syscon /dev/syscon\n"
        "ln -s /devices/pseudo/log@0:msglog /dev/msglog\n"
        "ln -s /devices/pseudo/mm@0:null /dev/null\n"
        "ln -s /devices/pseudo/mm@0:zero /dev/zero\n"
        "ln -s /devices/pseudo/random@0:random /dev/random\n"
        "ln -s /devices/pseudo/random@0:urandom /dev/urandom\n"
        "ln -s /devices/pseudo/sy@0:tty /dev/tty\n"
        "ln -s /devices/pseudo/dld@0:ctl /dev/dld\n"
        "ln -s /devices/pseudo/kstat@0:kstat /dev/kstat\n"
        "ln -s /devices/pseudo/clone@0:clone /dev/clone\n"
        "ln -s /devices/pseudo/ip@0:ip /dev/ip\n"
        "ln -s /devices/pseudo/ip6@0:ip6 /dev/ip6\n"
        "ln -s /devices/pseudo/udp@0:udp /dev/udp\n"
        "ln -s /devices/pseudo/udp6@0:udp6 /dev/udp6\n"
        "ln -s /devices/pseudo/tcp@0:tcp /dev/tcp\n"
        "ln -s /devices/pseudo/tcp6@0:tcp6 /dev/tcp6\n"
        "ln -s /devices/pseudo/arp@0:arp /dev/arp\n"
        "ln -s /devices/pseudo/icmp@0:icmp /dev/rawip\n"
        "ln -s /devices/pseudo/icmp6@0:icmp6 /dev/rawip6\n"
        "ln -s /devices/pseudo/tl@0:ticlts /dev/ticlts\n"
        "ln -s /devices/pseudo/tl@0:ticots /dev/ticots\n"
        "ln -s /devices/pseudo/tl@0:ticotsord /dev/ticotsord\n"
        "ln -s /devices/pseudo/rts@0:rts /dev/rts\n"
        "ln -s /devices/pseudo/sysmsg@0:sysmsg /dev/sysmsg\n"
        "ln -s /devices/pseudo/log@0:conslog /dev/conslog\n"
        "ln -s /devices/pseudo/keysock@0:keysock /dev/keysock\n"
        "ln -s /devices/pseudo/spdsock@0:spdsock /dev/spdsock\n"
        "ln -s /devices/pseudo/ipnet@0:lo0 /dev/ipnet/lo0\n"
        "ln -s /devices/pseudo/clone@0:vioif /dev/vioif\n"
        "ln -s /devices/pseudo/clone@0:e1000g /dev/e1000g\n"
        "ln -s /devices/pseudo/clone@0:virtio /dev/virtio\n"
        "mount -F tmpfs swap /etc/svc\n"
        "cp -r /etc.ro/svc/. /etc/svc/\n"
        "rm -f /etc/svc/volatile/ipadm/aobjmap.conf /etc/svc/volatile/dladm/*.cache\n"
        "chmod 600 /etc/svc/repository.db /etc/svc/volatile/svc_nonpersist.db\n"
        "chmod 777 /etc/svc/volatile /etc/svc/volatile/dladm /etc/svc/volatile/ipadm /etc/svc/volatile/nwam 2>/dev/null\n"
        "echo FILEOS_RC_TMPFS\n"
        "/lib/svc/bin/svc.configd -r /etc/svc/repository.db >/tmp/svc.configd.log 2>&1 &\n"
        "sleep 2\n"
        "SMF_FMRI=svc:/network/datalink-management:default /sbin/dlmgmtd -d >/tmp/dlmgmtd.log 2>&1 &\n"
        "sleep 2\n"
        "SMF_FMRI=svc:/network/ip-interface-management:default /lib/inet/ipmgmtd </dev/null >/tmp/ipmgmtd.log 2>&1\n"
        "sleep 2\n"
        "ifconfig lo0 plumb\n"
        "ifconfig lo0 127.0.0.1 up\n"
        "echo FILEOS_RC_DAEMONS\n"
        "/usr/sbin/devfsadm -i vioif\n"
        "sleep 2\n"
        "DEV=\n"
        "IF=\n"
        "for p in /devices/pci@0,0/*:vioif0 /devices/pci@0,0/*/*:vioif0 /devices/pci@0,0/*:e1000g0 /devices/pci@0,0/*/*:e1000g0; do\n"
        "  if [ -e \"$p\" ]; then DEV=$p; IF=${p##*:}; break; fi\n"
        "done\n"
        "if [ -n \"$DEV\" ]; then\n"
        "  MM=$(ls -l \"$DEV\" | awk '{print $5, $6}')\n"
        "  MAJ=${MM%%,*}; MIN=${MM##*, }\n"
        "  /usr/bin/mknod /dev/net/$IF c $MAJ $MIN 2>/dev/null || true\n"
        "  chmod 666 /dev/net/$IF 2>/dev/null || true\n"
        "  ln -s $DEV /dev/$IF 2>/dev/null || true\n"
        "  /usr/bin/mknod /dev/ipnet/$IF c 107 3 2>/dev/null || true\n"
        "  chmod 666 /dev/ipnet/$IF 2>/dev/null || true\n"
        "fi\n"
        "if [ -z \"$IF\" ]; then IF=vioif0; fi\n"
        "exec 3<>/dev/vioif 2>/dev/null || true\n"
        "sleep 2\n"
        "ifconfig $IF plumb >/tmp/net.log 2>&1\n"
        "ipadm create-if -t $IF >>/tmp/net.log 2>&1\n"
        "ipadm create-addr -t -T dhcp -w 15 $IF/v4 >>/tmp/net.log 2>&1 || "
        "ipadm create-addr -t -T static -a 10.0.2.15/24 $IF/v4 >>/tmp/net.log 2>&1\n"
        "route add default 10.0.2.2 >>/tmp/net.log 2>&1\n"
        "echo FILEOS_RC_NET\n"
        "/usr/local/bin/easy-hypervisor-agent -connect 10.0.2.2:47590 >/tmp/agent.log 2>&1 &\n"
        "echo FILEOS_RC_AGENT\n"
        "while true; do sleep 3600; done\n")
    (tree / "etc/rc.fileos").chmod(0o755)
    # Joliet cannot store device nodes/symlinks: native /sbin/init opens /dev/console
    # before any script runs. Provide plain files there so init can open its fds; rc.fileos
    # then mounts a tmpfs on /dev and lets devfsadm create the real nodes.
    devdir = tree / "dev"
    devdir.mkdir(parents=True, exist_ok=True)
    for n in ("console", "syscon", "msglog", "null", "zero", "random", "urandom", "tty", "dld"):
        q = devdir / n
        if q.is_symlink() or q.exists():
            if q.is_symlink():
                q.unlink()
            elif q.is_dir():
                continue
        if not q.exists():
            q.write_text("")
    # keep an /etc.ro copy for the tmpfs overlays (Joliet root is read-only)
    if (tree / "etc.ro").exists():
        shutil.rmtree(tree / "etc.ro")
    shutil.copytree(tree / "etc", tree / "etc.ro", symlinks=False)
    say("illumos iso9660 tree")
    _optimize_illumos_boot_archive(tree / "platform/i86pc/amd64/boot_archive")
    _optimize_tree(tree)
    iso = work / "scratch-root.iso"
    iso.unlink(missing_ok=True)
    subprocess.run(["genisoimage", "-quiet", "-J", "-relaxed-filenames", "-V", "FILEOS_ROOT",
                    "-o", str(iso), str(tree)], check=True)
    say("iso9660 root: %d bytes" % iso.stat().st_size)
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
        'menuentry "FileOS 1.0 (native illumos userland)" {\n'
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
    return _zst(disk, "illumos", disk_mib, "ISO9660 (Joliet, hsfs, native illumos userland)")


# ---------------------------------------------------------------------------------------------
# Darwin (PureDarwin minimal): all-native userland; only a LaunchDaemon wrapper starts the agent.

_DARWIN_STARTER_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
\t<key>Label</key>
\t<string>org.fileos.starter</string>
\t<key>ProgramArguments</key>
\t<array>
\t\t<string>/bin/sh</string>
\t\t<string>-c</string>
\t\t<string>for i in $(seq 1 120); do ip=$(/usr/sbin/ipconfig getifaddr en0 2>/dev/null); [ -n "$ip" ] &amp;&amp; echo "en0=$ip" &gt;/dev/console &amp;&amp; break; sleep 1; done; echo "nameserver 10.0.2.3" &gt; /etc/resolv.conf; /usr/local/bin/easy-hypervisor-agent -connect 10.0.2.2:47590 &gt;/dev/console 2&gt;&amp;1 &amp; wait</string>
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


def build_darwin_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                         support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """FileOS Darwin: PureDarwin x86_64 minimal image (all-native userland).

    PureDarwin (PureDarwin/PureDarwin, MPL-2.0 OR BSD-2-Clause) already ships XNU, launchd,
    libSystem, zsh, toybox, configd and ipconfig. The builder only injects the Rust agent and a
    LaunchDaemon (org.fileos.starter.plist) that waits for configd's DHCP address on en0 via
    native `ipconfig`, then starts the agent. No FileOS userland binary is added.
    """
    work = pathlib.Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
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
    r = subprocess.run(["sgdisk", "-i", "2", str(disk)], capture_output=True, text=True)
    info = (r.stdout or "") + "\n" + (r.stderr or "")
    import re as _re
    m1 = _re.search(r"First sector:\s*(\d+)", info)
    m2 = _re.search(r"Last sector:\s*(\d+)", info)
    if not m1 or not m2:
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
    def dbg(*cmd: str) -> None:
        subprocess.run(["debugfs", "-w", "-R", " ".join(cmd), str(root)],
                       check=False, capture_output=True)
    for d in ("/usr/local", "/usr/local/bin", "/var/run", "/var/log", "/etc/fileos"):
        dbg("mkdir", d)
    for p in ("/usr/local/bin/fileos-userland", "/usr/local/bin/easy-hypervisor-agent",
              "/System/Library/LaunchDaemons/org.fileos.starter.plist", "/etc/hostname"):
        dbg("rm", p)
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
    for p, mode in (("/usr/local/bin/easy-hypervisor-agent", "0100755"),
                    ("/System/Library/LaunchDaemons/org.fileos.starter.plist", "0100644"),
                    ("/etc/hostname", "0100644")):
        subprocess.run(["debugfs", "-w", "-R", "set_inode_field %s mode %s" % (p, mode), str(root)],
                       check=False, capture_output=True)
    with open(disk, "r+b") as f:
        f.seek(first * 512)
        f.write(root.read_bytes())
    total_sectors = disk.stat().st_size // 512
    return _zst(disk, "darwin", total_sectors // 2048,
                "PureDarwin ext4 root + FAT ESP (Darwin %s, native userland)" % src.name)


BUILDERS = {
    "linux": build_linux_scratch,
    "freebsd": build_freebsd_scratch,
    "netbsd": build_netbsd_scratch,
    "openbsd": build_openbsd_scratch,
    "dragonfly": build_dragonfly_scratch,
    "illumos": build_illumos_scratch,
    "redox": build_redox_scratch,
    "haiku": build_haiku_scratch,
    "darwin": build_darwin_scratch,
}


def build_one(osname: str, work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
              support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    fn = BUILDERS.get(osname)
    if fn is None:
        raise SystemExit("fileos_scratch: no from-empty-disk builder for %s yet" % osname)
    return fn(work, agent, kernel, support, userland)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="fileos_scratch.py")
    ap.add_argument("os")
    ap.add_argument("--work", required=True)
    ap.add_argument("--userland", default=None,
                    help="ignored; kept for backwards compatibility with old invocations")
    ap.add_argument("--agent", required=True)
    ap.add_argument("--kernel", required=True)
    ap.add_argument("--support", default=None,
                    help="root-relative support bundle dir (OS libs + native userland + boot loader)")
    a = ap.parse_args()
    print(build_one(a.os, pathlib.Path(a.work), pathlib.Path(a.agent),
                    pathlib.Path(a.kernel),
                    pathlib.Path(a.support) if a.support else None,
                    pathlib.Path(a.userland) if a.userland else None))
