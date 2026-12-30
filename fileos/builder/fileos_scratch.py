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
      - darwin: PureDarwin (launchd, zsh, toybox, configd/ipconfig) — evcore.kext is added to
        the prelinked kernel plus a tiny launchd runner for EXEC;
  * the easy-vm-virtio ``evcore`` EVRP driver (kernel module / add-on / userspace scheme), the
    only FileOS component in the guest: the host talks EVRP over virtio-serial with no guest
    agent and no network;
  * the self-built kernel (``kernels-v1`` release) and bootloader;
  * the OS's own runtime libraries and /etc configuration.

There is NO self-written userland binary in the rootfs. Each OS uses its own native, non-COW,
writable root filesystem:
  * Linux: ext4; FreeBSD: UFS2; NetBSD: FFSv2 (UFS2); OpenBSD: FFS (UFS1) with disklabel;
    DragonFly: UFS1; illumos: UFS1 (patched for illumos struct direct/superblock);
  * Redox: RedoxFS; Haiku: BFS; Darwin: ext4.
No tmpfs/mfs overlay of /etc, /var or /root is needed: the root partition itself is writable.

GRUB/loader.efi/BOOTX64.EFI/UEFI xnu-loader boot the kernel from the ESP (and load the root
filesystem from the root partition).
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

    The illumos support bundle carries the full toolchain library set; only the native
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

    The multipliers (illumos bundle) ship the same library under /lib, /usr/lib and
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


def _fileos_agent():
    """Import fileos_agent whether this file runs as a module or as a standalone script."""
    try:
        from . import fileos_agent
        return fileos_agent
    except ImportError:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "fileos_agent", pathlib.Path(__file__).with_name("fileos_agent.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


def _evcore(work: pathlib.Path, osname: str) -> pathlib.Path:
    """Fetch the easy-vm-virtio EVRP driver (evcore) for `osname` (cached in `work`)."""
    return _fileos_agent().fetch_evcore(pathlib.Path(work), osname)


def _evcore_file(work: pathlib.Path, name: str) -> pathlib.Path:
    """Fetch an extra evcore-v1 asset (e.g. the PureDarwin prelinked kernel) into `work`."""
    return _fileos_agent().fetch_evcore_asset(pathlib.Path(work), name)


def _copy_support(tree: pathlib.Path, support: pathlib.Path | None) -> None:
    """Copy an OS "support bundle" (root-relative libs + loaders) prepared by CI or the caller.

    The bundle is a directory whose layout mirrors the target root, e.g.:
        lib/libc.so.7, libexec/ld-elf.so.1, boot/loader.efi, boot/lua/..., boot/defaults/...
    These are the OS's own runtime libraries (libc etc.) and its boot loader — the only things
    besides the kernel/evcore that a from-empty-disk FileOS needs. No distro userland is taken.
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


def _spec_mtree(work: pathlib.Path, name: str, devices: list[tuple[str, str, int, int]]) -> pathlib.Path:
    """Write a tiny mtree spec that adds device nodes to a makefs image without needing root.

    makefs -F spec + tree merges the spec entries (type=char device=native,maj,min) with the
    tree. illumos/macOS need explicit /dev nodes in the image; Linux/CI runners cannot mknod.
    """
    p = work / name
    lines = [". type=dir mode=0755 uid=0 gid=0", "./dev type=dir mode=0755 uid=0 gid=0"]
    for node, mode, major, minor in devices:
        lines.append("./dev/%s type=char mode=%s uid=0 gid=0 device=native,%d,%d"
                     % (node, mode, major, minor))
    p.write_text("\n".join(lines) + "\n")
    return p


def _drop_host_devnodes(tree: pathlib.Path) -> None:
    """Remove host-mknod /dev/console and /dev/null from the tree before makefs + mtree spec.

    On a root build host _mknod succeeds and writes Linux major/minor 5,1/1,3; makefs -F spec
    does not override existing tree entries, so the image would get the wrong OS device
    numbers (NetBSD needs 0,0/2,2, OpenBSD 0,0/2,2, DragonFly 0,0/2,2; illumos uses symlinks).
    """
    dev = tree / "dev"
    for n in ("console", "null"):
        p = dev / n
        if p.exists() or p.is_symlink():
            try:
                p.unlink()
            except OSError:
                pass


def _makefs_ffs(work: pathlib.Path, out: pathlib.Path, tree: pathlib.Path, *, version: int,
                size_mb: int, free_files: int | None = None, spec: pathlib.Path | None = None,
                freebsd: bool = False) -> pathlib.Path:
    """Build a UFS/FFS image from a tree with makefs (version=1 UFS1/FFS, version=2 UFS2/FFSv2).

    Debian/Ubuntu's makefs is the NetBSD/MirOS line: its UFS2 superblock has fs_sblockloc=8192
    instead of FreeBSD/NetBSD's SBLOCK_UFS2=65536 (FreeBSD rejects it: "fs_sblockloc (0x2000) !=
    SBLOCK_UFS2 (0x10000)") and its UFS1 has no FreeBSD RCS IDs. The FreeBSD bootstrap makefs
    published as ``freebsd-makefs-linux-amd64`` in scratch-support-v2 supports version=1 and
    version=2 correctly for FreeBSD/NetBSD/macOS. For DragonFly/OpenBSD UFS1 both work, but
    OpenBSD needs d_type=0 in directory entries (handled by _patch_openbsd_ffs).
    """
    out.unlink(missing_ok=True)
    exe = "makefs"
    if freebsd and version == 2:
        cands = [work / "freebsd-makefs-linux-amd64",
                 work.parent / "freebsd-makefs-linux-amd64",
                 work.parent.parent / "freebsd-makefs-linux-amd64",
                 pathlib.Path("work/freebsd-makefs-linux-amd64"),
                 pathlib.Path("/tmp/freebsd-makefs-linux-amd64")]
        for cand in cands:
            if cand.is_file() and os.access(cand, os.X_OK):
                exe = str(cand)
                break
        if exe == "makefs":
            raise SystemExit("fileos_scratch: freebsd UFS2 needs freebsd-makefs-linux-amd64 "
                             "(Debian makefs writes fs_sblockloc=8192, which FreeBSD rejects)")
    cmd = [exe, "-t", "ffs", "-o", "version=%d" % version, "-s", "%dm" % size_mb]
    if free_files:
        cmd += ["-f", str(free_files)]
    if spec is not None:
        _drop_host_devnodes(tree)
        cmd += ["-F", str(spec)]
    cmd += [str(out), str(tree)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("makefs failed: %s" % ((r.stdout or "") + (r.stderr or ""))[-1200:])
    say("makefs ffs v%d root: %d bytes" % (version, out.stat().st_size))
    return out


def _patch_openbsd_ffs_oldformat(path: pathlib.Path) -> None:
    """OpenBSD has an old-style struct direct: d_type=DT_UNKNOWN(0) and d_namlen as uint8.

    makefs writes d_type=DT_DIR/DT_REG/...; OpenBSD's ffs only treats directory entries as
    old-format when d_type == DT_UNKNOWN and otherwise expects the 4.4BSD d_type/d_namlen
    pair. Zeroing d_type makes entries readable by the OpenBSD kernel. (OpenBSD's kernel
    also ignores fs_old_flags FS_FLAGS_UPDATED if the new fields are zero-filled; the makefs
    UFS1 layout is otherwise compatible.) We walk all directories from inode 2 and patch
    d_type bytes in place.
    """
    d = bytearray(path.read_bytes())
    sb = d[8192:8192 + 8192]
    if struct.unpack_from("<I", sb, 1372)[0] != 0x011954:
        raise SystemExit("patch_openbsd_ffs: not a UFS1 image")
    bsize = struct.unpack_from("<i", sb, 48)[0]
    fsize = struct.unpack_from("<i", sb, 52)[0]
    iblkno = struct.unpack_from("<i", sb, 16)[0]
    inopb = bsize // 128

    def inode(ino: int):
        off = iblkno * fsize + ino * 128
        x = d[off:off + 128]
        mode = struct.unpack_from("<H", x, 0)[0]
        size = struct.unpack_from("<I", x, 8)[0]
        db = struct.unpack_from("<12I", x, 40)
        ib = struct.unpack_from("<3I", x, 88)
        return mode, size, db, ib

    def blocks(size: int, db, ib) -> list[int]:
        out: list[int] = []
        for b in db:
            if b and len(out) * bsize < size:
                out.append(b)
        if ib[0] and len(out) * bsize < size:
            ind = d[ib[0] * fsize:ib[0] * fsize + bsize]
            for i in range(bsize // 4):
                b = struct.unpack_from("<I", ind, i * 4)[0]
                if b and len(out) * bsize < size:
                    out.append(b)
        if ib[1] and len(out) * bsize < size:
            ind = d[ib[1] * fsize:ib[1] * fsize + bsize]
            for i in range(bsize // 4):
                b1 = struct.unpack_from("<I", ind, i * 4)[0]
                if not b1:
                    break
                ind2 = d[b1 * fsize:b1 * fsize + bsize]
                for j in range(bsize // 4):
                    b = struct.unpack_from("<I", ind2, j * 4)[0]
                    if b and len(out) * bsize < size:
                        out.append(b)
        return out

    seen: set[int] = set()
    stack = [2]
    while stack:
        ino = stack.pop()
        if ino in seen:
            continue
        seen.add(ino)
        mode, size, db, ib = inode(ino)
        if (mode & 0o170000) != 0o040000:
            continue
        logical = 0
        for b in blocks(size, db, ib):
            base = b * fsize
            end = min(bsize, size - logical)
            o = 0
            while o + 8 <= end:
                i, reclen = struct.unpack_from("<IH", d, base + o)
                if reclen == 0 or reclen > end - o:
                    break
                namlen = d[base + o + 7]
                if i != 0 and namlen:
                    name = bytes(d[base + o + 8:base + o + 8 + namlen]).decode("latin1")
                    if name not in (".", ".."):
                        stack.append(i)
                d[base + o + 6] = 0  # d_type = DT_UNKNOWN, OpenBSD old format
                o += reclen
            logical += bsize
    # OpenBSD's ffs_mountroot leaves the root mounted read-only unless fs_clean is set; and
    # does not mount rw unless fs_old_flags has FS_FLAGS_UPDATED clear or fs_clean == 1.
    # Ensure the clean flag and clear fmod.
    sb = d[8192:8192 + 8192]
    sb[208] = 0  # fs_fmod
    sb[209] = 1  # fs_clean
    sb[210] = 0  # fs_ronly
    d[8192:8192 + 8192] = sb
    # makefs keeps the HOST uid/gid (e.g. 9) on every inode; the OpenBSD boot loader only
    # trusts files owned by uid 0 (otherwise: "non-secure hd0a:/etc/boot.conf, will not
    # proceed" and `set tty com0` never applies, leaving the kernel console on VGA).  Rewrite
    # di_u.oldids (4..8) and di_uid/di_gid (112..120) to 0 for every allocated inode.
    ipg = struct.unpack_from("<i", sb, 184)[0]
    ncg = struct.unpack_from("<i", sb, 44)[0]
    fpg = struct.unpack_from("<i", sb, 188)[0]
    for cg in range(ncg):
        base = cg * fpg * fsize + iblkno * fsize
        for ino in range(ipg):
            off = base + ino * 128
            if off + 128 > len(d):
                continue
            if struct.unpack_from("<H", d, off)[0] == 0:
                continue
            struct.pack_into("<HH", d, off + 4, 0, 0)      # di_u.oldids (16-bit)
            struct.pack_into("<II", d, off + 112, 0, 0)    # di_uid, di_gid (32-bit)
    path.write_bytes(d)
    say("openbsd ffs: patched %d directories (d_type=0) + uid/gid=0" % len(seen))


def _patch_illumos_ufs(path: pathlib.Path) -> None:
    """Patch a makefs UFS1 image to what the illumos kernel and loader expect.

    Two on-disk differences matter:
      * illumos struct direct is {ino, reclen, u16 namlen, name} (no d_type); makefs writes the
        4.4BSD layout {ino, reclen, u8 d_type, u8 d_namlen} -> illumos reads namlen=namlen<<8
        and reports mangled directory entries, including for /platform/i86pc/... and /boot.
      * illumos expects fs_version=0, fs_logbno=0, fs_reclaim=0, clean=1, fs_state=FSOKAY-time,
        and no modern fs_flags/ffs1 flags.
    """
    d = bytearray(path.read_bytes())
    sb = d[8192:8192 + 8192]
    if struct.unpack_from("<I", sb, 1372)[0] != 0x011954:
        raise SystemExit("patch_illumos_ufs: not a UFS1 image")
    bsize = struct.unpack_from("<i", sb, 48)[0]
    fsize = struct.unpack_from("<i", sb, 52)[0]
    iblkno = struct.unpack_from("<i", sb, 16)[0]

    def inode(ino: int):
        off = iblkno * fsize + ino * 128
        x = d[off:off + 128]
        return (struct.unpack_from("<H", x, 0)[0], struct.unpack_from("<I", x, 8)[0],
                struct.unpack_from("<12I", x, 40), struct.unpack_from("<3I", x, 88))

    seen: set[int] = set()
    stack = [2]
    while stack:
        ino = stack.pop()
        if ino in seen:
            continue
        seen.add(ino)
        mode, size, db, ib = inode(ino)
        if (mode & 0o170000) != 0o040000:
            continue
        # collect data blocks (direct + single + double indirect)
        blocks: list[int] = []
        for b in db:
            if b and len(blocks) * bsize < size:
                blocks.append(b)
        if ib[0] and len(blocks) * bsize < size:
            ind = d[ib[0] * fsize:ib[0] * fsize + bsize]
            for i in range(bsize // 4):
                b = struct.unpack_from("<I", ind, i * 4)[0]
                if b and len(blocks) * bsize < size:
                    blocks.append(b)
        if ib[1] and len(blocks) * bsize < size:
            ind = d[ib[1] * fsize:ib[1] * fsize + bsize]
            for i in range(bsize // 4):
                b1 = struct.unpack_from("<I", ind, i * 4)[0]
                if not b1:
                    break
                ind2 = d[b1 * fsize:b1 * fsize + bsize]
                for j in range(bsize // 4):
                    b = struct.unpack_from("<I", ind2, j * 4)[0]
                    if b and len(blocks) * bsize < size:
                        blocks.append(b)
        logical = 0
        for b in blocks:
            base = b * fsize
            end = min(bsize, size - logical)
            o = 0
            while o + 8 <= end:
                i, reclen = struct.unpack_from("<IH", d, base + o)
                if reclen == 0 or reclen > end - o:
                    break
                namlen = d[base + o + 7]  # makefs: byte6=d_type, byte7=d_namlen
                if i != 0 and namlen:
                    name = bytes(d[base + o + 8:base + o + 8 + namlen]).decode("latin1")
                    if name not in (".", ".."):
                        stack.append(i)
                # rewrite to illumos struct direct: u16 d_namlen at byte 6 (LE: namlen, 0)
                d[base + o + 6] = namlen
                d[base + o + 7] = 0
                o += reclen
            logical += bsize
    sb = d[8192:8192 + 8192]
    t = struct.unpack_from("<i", sb, 32)[0]
    struct.pack_into("<i", sb, 1320, 0)  # fs_version = UFS_VERSION_MIN
    struct.pack_into("<i", sb, 1324, 0)  # fs_logbno
    struct.pack_into("<i", sb, 1328, 0)  # fs_reclaim
    struct.pack_into("<i", sb, 1332, 0)  # fs_sparecon2
    struct.pack_into("<i", sb, 132, (0x7c269d38 - t) & 0xFFFFFFFF)  # fs_state = FSOKAY - fs_time
    sb[208] = 0  # fs_fmod
    sb[209] = 1  # fs_clean = FSCLEAN
    sb[210] = 0  # fs_ronly
    sb[211] = 0  # fs_flags
    sb[212:214] = b"/\x00"
    d[8192:8192 + 8192] = sb
    # makefs writes the last 16 bytes of each inode as a 4.4BSD inode tail (spare/uid/gid),
    # but illumos reads them as ic_shadow/ic_uid/ic_gid/ic_oeftflag.  makefs leaves the
    # build user's uid in what illumos sees as ic_shadow/ic_uid/ic_gid (e.g. 9/9 for uid 9),
    # which makes the root mount fail with "Cannot mount root" / "Cannot find /devices".
    # Rewrite the tail of every allocated inode from the old 16-bit ic_suid/ic_sgid.
    ipg = struct.unpack_from("<i", sb, 184)[0]
    ncg = struct.unpack_from("<i", sb, 44)[0]
    fpg = struct.unpack_from("<i", sb, 188)[0]
    fixed = 0
    for cg in range(ncg):
        base = cg * fpg * fsize + iblkno * fsize
        for ino in range(ipg):
            off = base + ino * 128
            mode = struct.unpack_from("<H", d, off)[0]
            if mode == 0:
                continue
            suid = struct.unpack_from("<H", d, off + 4)[0]
            sgid = struct.unpack_from("<H", d, off + 6)[0]
            struct.pack_into("<I", d, off + 112, 0)    # ic_shadow
            struct.pack_into("<I", d, off + 116, suid)  # ic_uid (32-bit)
            struct.pack_into("<I", d, off + 120, sgid)  # ic_gid (32-bit)
            struct.pack_into("<I", d, off + 124, 0)    # ic_oeftflag
            fixed += 1
    path.write_bytes(d)
    say("illumos ufs: patched %d directories (struct direct, superblock) + %d inode tails" % (len(seen), fixed))


def _new_gpt(work: pathlib.Path, name: str, root_bytes: int, root_type: str = "8300",
             label: str = "root") -> tuple[pathlib.Path, int, int, int]:
    """Create a GPT disk: 64 MiB ESP at 2048 + root partition sized to fit root_bytes.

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


def _put_root(disk: pathlib.Path, p2s: int, rootimg: pathlib.Path) -> None:
    with open(disk, "r+b") as d, open(rootimg, "rb") as r:
        d.seek(p2s * 512)
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            d.write(b)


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
    say("%s disk built: %s (%d bytes, disk %d MiB = 64 ESP + %s)"
        % (osname, out, out.stat().st_size, disk_mib, root_desc))
    return out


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
        # The kernel reads /etc/name_to_major + /etc/driver_aliases from the boot_archive's
        # early root before the UFS root is mounted, and evcore's modload relies on the major
        # mapping being present there (otherwise "mod_installdrv: no major number for evcore").
        if name == "etc/name_to_major" and b"\nevcore " not in b"\n" + data:
            data = data.rstrip(b"\n") + b"\nevcore 293\n"
            nh = bytearray(h)
            nh[65:76] = b"%011o" % len(data)
            out += bytes(nh) + raw[o + 76:end] + data
            o = end + fs
            continue
        if name == "etc/driver_aliases" and b"evcore " not in data:
            data = data.rstrip(b"\n") + (b'\nevcore "pci1af4,1041"\n'
                b'evcore "pci1af4,1042"\nevcore "pci1af4,1043"\n'
                b'evcore "pci1af4,1044"\nevcore "pci1af4,1045"\n'
                b'evcore "pci1af4,1050"\nevcore "pci1af4,1052"\n'
                b'evcore "pci1af4,1059"\nevcore "pci1af4,106a"\n'
                b'evcore "pci1af4,106b"\n')
            nh = bytearray(h)
            nh[65:76] = b"%011o" % len(data)
            out += bytes(nh) + raw[o + 76:end] + data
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
    """Deprecated: kept for API compatibility; native writable roots no longer need /etc.ro."""
    return


def _linux_busybox(support: pathlib.Path | None, work: pathlib.Path) -> pathlib.Path:
    if support is not None and (pathlib.Path(support) / "busybox").is_file():
        return pathlib.Path(support) / "busybox"
    for cand in (work / "busybox", pathlib.Path("/tmp/busybox"), pathlib.Path("/usr/bin/busybox")):
        if cand.is_file():
            return cand
    raise SystemExit("fileos_scratch: linux needs static busybox in --support/busybox")


def build_linux_scratch(work: pathlib.Path, agent: pathlib.Path, kernel_bzImage: pathlib.Path,
                        support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """Blank GPT disk -> 64 MiB ESP (GRUB + kernel) + native writable ext4 root
    using a static busybox (native init + ash + applets) and the evcore EVRP kernel module."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    evcore = _evcore(work, "linux")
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
    shutil.copy2(evcore, tree / "usr/local/bin/evcore.ko")
    (tree / "usr/local/bin/evcore.ko").chmod(0o644)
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
        "mkdir -p /etc /tmp /var/run /var/log /var/tmp /root /mnt\n"
        "chmod 1777 /tmp /var/tmp\n"
        "hostname FileOS 2>/dev/null || true\n"
        "echo FILEOS_RC2 > /dev/console\n"
        "ip link set lo up 2>/dev/null || true\n"
        "insmod /usr/local/bin/evcore.ko >/tmp/evcore.log 2>&1 && echo EVCORE_LOADED > /dev/console\n"
        "echo booted > /tmp/booted\n"
        "while true; do sleep 3600; done\n")
    (tree / "etc/rc.fileos").chmod(0o755)
    (tree / "etc/inittab").write_text(
        "::sysinit:/etc/rc.fileos\n"
        "::respawn:/bin/sh\n"
        "::ctrlaltdel:/sbin/reboot\n"
        "::shutdown:/bin/umount -a -r\n")
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("linux ext4 tree: %d busybox applets" % len(applets))
    # Native writable ext4 root via mke2fs -d (host-side, no ISO9660, no /etc.ro).
    root_mib = 128
    rootimg = work / "linux-root.ext4"
    rootimg.unlink(missing_ok=True)
    r = subprocess.run(["truncate", "-s", "%dM" % root_mib, str(rootimg)], check=True)
    r = subprocess.run(["mke2fs", "-q", "-t", "ext4", "-F", "-L", "rootfs", "-d", str(tree), str(rootimg)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("mke2fs failed: %s" % ((r.stdout or "") + (r.stderr or ""))[-1200:])
    say("linux ext4 root: %d bytes" % rootimg.stat().st_size)
    disk, p1s, p2s, disk_mib = _new_gpt(work, "linux-scratch.raw", rootimg.stat().st_size, "8300", "root")
    _put_root(disk, p2s, rootimg)
    esp = _new_esp(work, "scratch-esp.img")
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/BOOT", "::/boot")
    mcopy(kernel_bzImage, "::/boot/vmlinuz-linux-fileos")
    cfg = work / "scratch-grub.cfg"
    cfg.write_text(
        "set timeout=0\nset default=0\n"
        "search --no-floppy --label EFI --set=root\n"
        'menuentry "FileOS 1.0 (native busybox)" {\n'
        "    linux /boot/vmlinuz-linux-fileos root=/dev/vda2 rootfstype=ext4 rw "
        "console=ttyS0,115200 init=/sbin/init\n}\n")
    bootx64 = work / "scratch-BOOTX64.EFI"
    mods = "part_gpt part_msdos fat ext2 linux normal echo search search_label"
    subprocess.run(["grub-mkstandalone", "-O", "x86_64-efi", "-o", str(bootx64),
                    "--install-modules=" + mods, "--modules=" + mods,
                    "--locales=", "--themes=", "--fonts=", "--compress=gz",
                    "boot/grub/grub.cfg=%s" % cfg], check=True, capture_output=True)
    mcopy(bootx64, "::/EFI/BOOT/BOOTX64.EFI")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "linux", disk_mib, "ext4 (busybox native)")

# ---------------------------------------------------------------------------------------------
# BSD family: native init + shell + tools + native DHCP client; /etc/rc is a native /bin/sh script
# that mounts pseudo-fs, remounts root rw and loads the evcore EVRP module.

def _bsd_common_rc(tree: pathlib.Path, *, dev_mode: str, tmpfs: str, dhcp: str,
                   interface_guess: str, remount_rw: bool = False,
                   remount_dev: str = "",
                   evcore_lines: list[str] | None = None) -> None:
    """Write the /etc/rc boot script + minimal /etc files for a BSD scratch root.

    The root is a native writable FFS/UFS partition, so /etc, /var and /root are NOT overlaid
    with tmpfs/mfs; only pseudo-filesystems (devfs/procfs) and the optional tmpfs on /tmp are
    mounted. dhcp: 'dhclient' (FreeBSD/DragonFly), 'dhcpcd' (NetBSD), 'dhcpleased' (OpenBSD).
    The evcore EVRP driver is loaded by the driver-specific lines passed in `evcore_lines`
    (no guest agent, no network needed for control).
    """
    if evcore_lines is None:
        evcore_lines = []
    _write_native_etc(tree, "FileOS")
    lines = [
        "#!/bin/sh",
        "PATH=/sbin:/bin:/usr/sbin:/usr/bin:/usr/local/bin",
        "export PATH",
        "mkdir -p /dev /tmp /var /var/run /var/log /var/tmp /root /mnt /proc /etc",
        "echo FILEOS_RC_START > /dev/console",
    ]
    if dev_mode == "devfs":
        lines += ["mount -t devfs devfs /dev >/dev/console 2>&1 || true"]
    if remount_rw:
        # OpenBSD / NetBSD / DragonFly kernels mount root read-only initially (MNT_RDONLY in
        # vfs_rootmountalloc); the stock /etc/rc remounts it read-write early.
        if dhcp == "dhcpcd":
            # NetBSD's stock /etc/rc.d/root does exactly this: umount -a; mount /.
            lines += [
                "umount -a >/dev/null 2>&1 || true",
                "mount / >/dev/console 2>&1 || /sbin/mount / >/dev/console 2>&1 || true",
            ]
        else:
            lines += [
                "mount -u -w / >/dev/console 2>&1 || /sbin/mount -u -w / >/dev/console 2>&1 || true",
            ]
    if tmpfs == "mfs":
        # OpenBSD has no tmpfs; mount_mfs is only used for /tmp, never for /etc or /var.
        lines += [
            "/sbin/mount_mfs -s 32768 swap /tmp >/dev/null 2>&1 || true",
            "mkdir -p /dev/pts /dev/shm",
            "/sbin/mknod /dev/console c 0 0 2>/dev/null || true",
            "/sbin/mknod /dev/null c 2 2 2>/dev/null || true",
        ]
    else:
        lines += [
            "mount -t tmpfs tmpfs /tmp >/dev/console 2>&1 || true",
        ]
    lines += [
        "chmod 1777 /tmp /var/tmp 2>/dev/null || true",
        "mkdir -p /etc /tmp /var/run /var/log /var/tmp /root /mnt /proc /etc /var/db /var/empty",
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
            "( dhcpcd -b -q -t 10 \"$IF\" >/tmp/dhcp.log 2>&1 ) &",
        ]
    elif dhcp == "dhcpleased":
        lines += [
            "( /sbin/dhcpleased >/tmp/dhcp.log 2>&1 & ifconfig \"$IF\" inet autoconf >/tmp/dhcp2.log 2>&1 ) &",
        ]
    if remount_rw:
        lines += [
            # ensure /root is writable on systems whose /etc/rc runs before the root remount
            "mount -u -w / >/dev/null 2>&1 || true",
        ]
    lines += [
        "ulimit -d unlimited 2>/dev/null || true",
        "ulimit -s unlimited 2>/dev/null || true",
        "ulimit -n 1024 2>/dev/null || true",
        "ulimit -p unlimited 2>/dev/null || true",
        *evcore_lines,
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
    """FreeBSD: ESP (loader.efi + lua/defaults + loader.conf + kernel) + native writable UFS2
    root with the native FreeBSD userland (init/sh/awk/sed/...) and the evcore EVRP kmod."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    evcore = _evcore(work, "freebsd")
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
    (tree / "boot/modules").mkdir(parents=True, exist_ok=True)
    shutil.copy2(evcore, tree / "boot/modules/evcore.ko")
    (tree / "boot/modules/evcore.ko").chmod(0o755)
    (tree / "usr/local/bin").mkdir(parents=True, exist_ok=True)
    _bsd_common_rc(tree, dev_mode="devfs", tmpfs="tmpfs", dhcp="dhclient", interface_guess="vtnet0",
                   remount_rw=True,
                   evcore_lines=["echo EVCORE_PRELOADED > /dev/console"])
    (tree / "etc/fstab").write_text("/dev/vtbd0p2 / ufs rw 0 0\n"
                                    "devfs /dev devfs rw 0 0\nproc /proc procfs rw 0 0\n")
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("freebsd ufs2 tree")
    _optimize_tree(tree, strip=False)
    rootimg = work / "freebsd-root.ufs"
    _makefs_ffs(work, rootimg, tree, version=2, size_mb=128, free_files=20000, freebsd=True)
    disk, p1s, p2s, disk_mib = _new_gpt(work, "freebsd-scratch.raw", rootimg.stat().st_size, "a503", "root")
    _put_root(disk, p2s, rootimg)
    esp = _new_esp(work, "freebsd-esp.img")
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/BOOT", "::/boot", "::/boot/kernel", "::/boot/lua", "::/boot/defaults",
        "::/boot/modules")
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
    # Preload evcore.ko from the loader (the FreeBSD base set ships no kldload in the minimal
    # support bundle; the loader loads configured *_load modules via its load command).
    lc.write_text('console="comconsole"\nboot_serial="YES"\ncomconsole_speed="115200"\n'
                  'autoboot_delay="0"\nkernels="kernel"\nvfs.root.mountfrom="ufs:/dev/vtbd0p2"\n'
                  'module_path="/boot/modules;/boot/kernel"\nevcore_load="YES"\n')
    mcopy(lc, "::/boot/loader.conf")
    mcopy(evcore, "::/boot/modules/evcore.ko")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "freebsd", disk_mib, "UFS2 (native FreeBSD userland)")


def build_netbsd_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                         support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """NetBSD: ESP (bootx64.efi + boot.cfg) + native writable FFSv2 (UFS2) root with native
    NetBSD userland (init/sh/ifconfig/...) and the evcore EVRP kmod."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    evcore = _evcore(work, "netbsd")
    kernel = _need(kernel, "netbsd kernel")
    if support is None:
        raise SystemExit("fileos_scratch: netbsd needs --support (native base bundle)")
    support = pathlib.Path(support)
    here = pathlib.Path(__file__).resolve().parent
    tree = work / "scratch-root"
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    _base_dirs(tree)
    _copy_support(tree, support)
    (tree / "usr/local/bin").mkdir(parents=True, exist_ok=True)
    # The minimal base set ships no modload; use the NetBSD 11.1 binary (from the same base
    # set) so rc loads evcore after userland is up.  Preloading via boot.cfg `load=` fails
    # the kobj symbol check (the kernel symbol table isn't registered yet at that point).
    shutil.copy2(evcore, tree / "usr/local/bin/evcore.kmod")
    (tree / "usr/local/bin/evcore.kmod").chmod(0o644)
    modload = _need(here / "netbsd-modload", "netbsd modload binary")
    shutil.copy2(modload, tree / "sbin/modload")
    (tree / "sbin/modload").chmod(0o755)
    _bsd_common_rc(tree, dev_mode="static", tmpfs="tmpfs", dhcp="dhcpcd", interface_guess="vioif0",
                   remount_rw=True,
                   evcore_lines=["sleep 2",
                                 "/sbin/modload /usr/local/bin/evcore.kmod >/dev/console 2>&1 || true",
                                 "echo EVCORE_LOADED > /dev/console"])
    mffs = next((p for p in (support / "mount_ffs", work / "netbsd-mount_ffs-linux-amd64",
                             work.parent / "netbsd-mount_ffs-linux-amd64", work.parent.parent / "netbsd-mount_ffs-linux-amd64",
                             pathlib.Path("work/netbsd-mount_ffs-linux-amd64"),
                             pathlib.Path("/tmp/netbsd-mount_ffs-linux-amd64")) if p.is_file()), None)
    if mffs is not None:
        shutil.copy2(mffs, tree / "sbin/mount_ffs")
        (tree / "sbin/mount_ffs").chmod(0o755)
    (tree / "etc/fstab").write_text("/dev/dk1 / ffs rw,log 0 0\n")
    # NetBSD loader loads /netbsd from the root partition (not the ESP: putting it on the ESP
    # makes the loader pick the ESP as root and modules fail to load).
    # Do not strip the NetBSD kernel: MODULAR kernels resolve module symbols through the
    # kernel's symbol/ksym tables; stripping the ELF breaks kobj_checksyms ("symbol X not
    # found") and the evcore.kmod load fails.
    shutil.copy2(kernel, tree / "netbsd")
    (tree / "boot.cfg").write_text("timeout=0\ndefault=0\nconsdev=com0\nmenu=FileOS:boot\n")
    # static device nodes; makefs -F spec adds console 0,0 / null 2,2 without needing root
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("netbsd ffsv2 tree")
    _optimize_tree(tree, strip=False)
    spec = _spec_mtree(work, "netbsd-devs.spec",
                       [("console", "0600", 0, 0), ("null", "0666", 2, 2)])
    # /dev/dk1 is the root wedge on this GPT disk (dk0 is the ESP FAT partition);
    # mount(8) resolves the fstab device via /dev/dk1 before exec'ing mount_ffs.
    with open(spec, "a") as f:
        f.write("./dev/dk1 type=block mode=0640 uid=0 gid=5 device=native,168,1\n")
        f.write("./dev/rdk1 type=char mode=0640 uid=0 gid=5 device=native,168,1\n")
    rootimg = work / "netbsd-root.ffs"
    # NetBSD accepts the Debian/NetBSD makefs UFS2 layout (sblockloc=8192) and, unlike
    # FreeBSD's makefs on Linux, writes the mtree device numbers correctly.
    _makefs_ffs(work, rootimg, tree, version=2, size_mb=128, free_files=20000, spec=spec, freebsd=False)
    disk, p1s, p2s, disk_mib = _new_gpt(work, "netbsd-scratch.raw", rootimg.stat().st_size, "A902", "root")
    _put_root(disk, p2s, rootimg)
    esp = _new_esp(work, "netbsd-esp.img")
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/boot", "::/EFI/NetBSD")
    mcopy(support / "boot/bootx64.efi", "::/EFI/boot/bootx64.efi")
    bc = work / "boot.cfg"
    bc.write_text("timeout=0\ndefault=0\nconsdev=com0\nmenu=FileOS:boot\n")
    mcopy(bc, "::/boot.cfg")
    mcopy(bc, "::/EFI/NetBSD/boot.cfg")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "netbsd", disk_mib, "FFSv2/UFS2 (native NetBSD userland)")


def build_dragonfly_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                            support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """DragonFly: ESP (loader.efi + /boot) + native writable UFS1 root with native DragonFly
    userland (init/sh/ifconfig/...) and the evcore EVRP kmod."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    evcore = _evcore(work, "dragonfly")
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
    (tree / "boot/modules").mkdir(parents=True, exist_ok=True)
    shutil.copy2(evcore, tree / "boot/modules/evcore.ko")
    (tree / "boot/modules/evcore.ko").chmod(0o755)
    # kldload is not part of the minimal base support bundle; ship the DragonFly 6.4 binary
    # (extracted from the stock image) so rc can load evcore after userland is up.  Preloading
    # the module in the loader would fork1 before init exists and panic in objcache_get when an
    # EVRP EXEC forks from lwp0.
    kld = _need(here / "dragonfly-kldload", "dragonfly kldload binary")
    shutil.copy2(kld, tree / "sbin/kldload")
    (tree / "sbin/kldload").chmod(0o755)
    (tree / "usr/local/bin").mkdir(parents=True, exist_ok=True)
    _bsd_common_rc(tree, dev_mode="devfs", tmpfs="tmpfs", dhcp="dhclient", interface_guess="vtnet0",
                   remount_rw=True,
                   evcore_lines=["sleep 2",
                                 "/sbin/kldload /boot/modules/evcore.ko >/dev/console 2>&1 || true",
                                 "echo EVCORE_LOADED > /dev/console"])
    mufs = next((p for p in (support / "mount_ufs", work / "dragonfly-mount_ufs-linux-amd64",
                             work.parent / "dragonfly-mount_ufs-linux-amd64", work.parent.parent / "dragonfly-mount_ufs-linux-amd64",
                             pathlib.Path("work/dragonfly-mount_ufs-linux-amd64"),
                             pathlib.Path("/tmp/dragonfly-mount_ufs-linux-amd64")) if p.is_file()), None)
    if mufs is not None:
        shutil.copy2(mufs, tree / "sbin/mount_ufs")
        (tree / "sbin/mount_ufs").chmod(0o755)
    (tree / "etc/fstab").write_text("/dev/vbd0s1 / ufs rw 0 0\n"
                                    "devfs /dev devfs rw 0 0\ntmpfs /tmp tmpfs rw 0 0\n")
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("dragonfly ufs1 tree")
    _optimize_tree(tree, strip=False)
    spec = _spec_mtree(work, "dragonfly-devs.spec",
                       [("console", "0600", 0, 0), ("null", "0666", 2, 2)])
    rootimg = work / "dragonfly-root.ufs"
    _makefs_ffs(work, rootimg, tree, version=1, size_mb=128, free_files=20000, spec=spec)
    disk, p1s, p2s, disk_mib = _new_gpt(work, "dragonfly-scratch.raw", rootimg.stat().st_size, "bf01", "root")
    _put_root(disk, p2s, rootimg)
    esp = _new_esp(work, "dragonfly-esp.img")
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/BOOT", "::/boot", "::/boot/kernel", "::/boot/defaults", "::/boot/modules")
    mcopy(loader, "::/EFI/BOOT/BOOTX64.EFI")
    lc = work / "dragonfly-loader.conf"
    lc.write_text('vfs.root.mountfrom="ufs:vbd0s1"\nconsole="comconsole"\n'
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
    return _zst(disk, "dragonfly", disk_mib, "UFS1 (native DragonFly userland)")


def build_openbsd_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                          support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """OpenBSD: UEFI ESP (BOOTX64.EFI) + native writable OpenBSD FFS (UFS1) root with a
    disklabel in its system area and native OpenBSD userland (init/ksh/ifconfig/...).
    evcore (EVRP) is built into the EASYFSMOD_MP kernel, so no module is injected."""
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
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
    shutil.copy2(kernel, tree / "bsd")
    (tree / "bsd").chmod(0o755)
    # The EFI loader reads the kernel through UEFI block I/O (sd0a); once the kernel boots,
    # all virtio functions are claimed by evcore (no native vioblk), so the root filesystem
    # is evio-blk0a.
    (tree / "etc/boot.conf").write_text("set tty com0\nboot sd0a:/bsd\n")
    (tree / "etc/fstab").write_text("/dev/evio-blk0a / ffs rw,wxallowed 0 1\n")
    # OpenBSD has no tmpfs: mount_mfs is only used for /tmp; /etc, /var and /root stay on the
    # writable FFS root. Static dev nodes (0,0 console, 2,2 null) come from the makefs spec.
    _bsd_common_rc(tree, dev_mode="static", tmpfs="mfs", dhcp="dhcpleased", interface_guess="vio0",
                   remount_rw=True, evcore_lines=["echo EVCORE_BUILTIN > /dev/console"])
    mffs = next((p for p in (support / "mount_ffs", work / "openbsd-mount_ffs-linux-amd64",
                             work.parent / "openbsd-mount_ffs-linux-amd64", work.parent.parent / "openbsd-mount_ffs-linux-amd64",
                             pathlib.Path("work/openbsd-mount_ffs-linux-amd64"),
                             pathlib.Path("/tmp/openbsd-mount_ffs-linux-amd64")) if p.is_file()), None)
    if mffs is not None:
        shutil.copy2(mffs, tree / "sbin/mount_ffs")
        (tree / "sbin/mount_ffs").chmod(0o755)
    _mknod(tree / "dev/console", 0o600 | 0o20000, 5, 1)
    _mknod(tree / "dev/null", 0o666 | 0o20000, 1, 3)
    say("openbsd ffs tree")
    _optimize_tree(tree, strip=False)
    spec = _spec_mtree(work, "openbsd-devs.spec",
                       [("console", "0600", 0, 0), ("null", "0666", 2, 2)])
    # OpenBSD mount(8) helper mount_ffs resolves "/dev/sd0a" for `mount -u -w /`; add the
    # block/char nodes (major 4/13, unit 0 = sd0a) to the makefs spec.
    with open(spec, "a") as f:
        f.write("./dev/sd0a type=block mode=0640 uid=0 gid=5 device=native,4,0\n")
        f.write("./dev/rsd0a type=char mode=0640 uid=0 gid=5 device=native,13,0\n")
        f.write("./dev/evio-blk0a type=block mode=0640 uid=0 gid=5 device=native,19,0\n")
        f.write("./dev/revio-blk0a type=char mode=0640 uid=0 gid=5 device=native,19,0\n")
    root_mib = 128
    rootimg = work / "openbsd-root.ffs"
    _makefs_ffs(work, rootimg, tree, version=1, size_mb=root_mib, free_files=20000, spec=spec)
    _patch_openbsd_ffs_oldformat(rootimg)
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
    root_bytes = bytearray(rootimg.read_bytes())
    if len(root_bytes) < 1024:
        raise SystemExit("fileos_scratch: openbsd FFS image too small for disklabel")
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
    fs_size = p2e - p2s + 1
    _part(0, fs_size, p2s, 7)  # 'a' = root FFS
    _part(2, total, 0, 0)      # 'c' = whole disk
    _part(3, fs_size, p2s, 7)
    cks = 0
    for i in range(0, 148 + 52 * 16, 2):
        if i == 136:
            continue
        cks ^= struct.unpack_from("<H", lab, i)[0]
    struct.pack_into("<H", lab, 136, cks)
    # OpenBSD's disklabel lives in sector 1 of the partition (offset 512).
    root_bytes[512:512 + 512] = lab[:512]
    rootimg.write_bytes(root_bytes)
    _put_root(disk, p2s, rootimg)
    esp = _new_esp(work, "openbsd-esp.img")
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/BOOT")
    mcopy(support / "boot/BOOTX64.EFI", "::/EFI/BOOT/BOOTX64.EFI")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "openbsd", disk_mib, "OpenBSD FFS/UFS1 (native OpenBSD userland)")

# ---------------------------------------------------------------------------------------------
# Redox: official RedoxFS root + initfs; native init (Redox init) runs /etc/rc.fileos via bash.

def build_redox_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                        support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """Redox OS 0.9: UEFI ESP (BOOTX64.EFI) + RedoxFS v6 root partition at LBA 4096.

    The support bundle carries the Redox kernel/bootstrap/bootloader, the runtime daemons
    (redoxfs, pcid, e1000d/virtio-netd drivers), the initfs, the host redoxfs-ar /
    redox-initfs-ar tools, and the native Redox userland (ion/bash/coreutils/tar/grep/gzip/find
    extracted from the official Redox image). No FileOS userland is injected: /etc/rc.fileos is a
    native bash script that starts the easy-vm-virtio `evcore` userspace EVRP driver.
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    evcore = _evcore(work, "redox")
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
    shutil.copy2(evcore, tree / "usr/local/bin/evcore")
    (tree / "usr/local/bin/evcore").chmod(0o755)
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
    # evcore is a Redox userspace scheme service: it owns the virtio-serial function and serves
    # EVRP directly (no netstack, no DHCP, no guest agent).
    (tree / "etc/rc.fileos").write_text(
        "# native Redox userland startup: evcore EVRP driver\n"
        "export PATH=/bin\n"
        "/usr/bin/mkdir -p /tmp /var/run /var/log\n"
        "/usr/local/bin/evcore >/var/log/evcore.log 2>&1 &\n"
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
    evcore is a legacy kernel add-on; no FileOS userland binary or daemon is injected.
    """
    work = pathlib.Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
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
    evcore = _need(_evcore(work, "haiku"), "haiku evcore add-on")
    drv_bin = system / "add-ons/kernel/drivers/bin"
    drv_dev = system / "add-ons/kernel/drivers/dev"
    drv_bin.mkdir(parents=True, exist_ok=True)
    drv_dev.mkdir(parents=True, exist_ok=True)
    shutil.copy2(evcore, drv_bin / "evcore")
    (drv_bin / "evcore").chmod(0o755)
    link = drv_dev / "evcore"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to("../bin/evcore")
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
    # Strip any previous agent launch job from the support bundle (evcore loads as a kernel
    # add-on and serves EVRP; no userspace daemon/network is needed for control).
    launch_dir = system / "settings/launch"
    launch_dir.mkdir(parents=True, exist_ok=True)
    legacy_system = launch_dir / "system"
    data_launch = system / "data/launch/system"
    for p in (legacy_system, data_launch):
        if p.exists():
            txt = p.read_text()
            if "x-vnd.FileOS-agent" in txt:
                p.write_text(txt.split("job x-vnd.FileOS-agent")[0].rstrip() + "\n")
    (system / "data/launch/system").parent.mkdir(parents=True, exist_ok=True)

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
# illumos (OmniOS r151060): GRUB2 standalone ESP + native writable UFS1 root; native Solaris init.

def build_illumos_scratch(work: pathlib.Path, agent: pathlib.Path, kernel: pathlib.Path,
                          support: pathlib.Path | None = None, userland: pathlib.Path | None = None) -> pathlib.Path:
    """illumos (OmniOS r151060): GRUB2 standalone ESP + native writable UFS1 root (p2, bf01).

    The illumos kernel (unix) is loaded by GRUB with the gzip'd boot_archive from the UFS root;
    rootconf mounts the root partition as ufs (fstype=ufs). The root contains the native
    OmniOS userland from the support bundle: /sbin/init (Solaris init), ksh93/bash, OI
    coreutils, ipadm/dladm/dlmgmtd/dhcpagent/ifconfig/route/soconfig, devfsadm and SMF
    (svc.startd/svc.configd), plus the native OmniOS /boot loader files (loader.rc, forth,
    loader.conf) needed by the GRUB menu. /etc/inittab runs a native-sh /etc/rc.fileos which
    recreates /dev nodes (the root image carries real symlinks too), runs devfsadm, brings up
    the datalink/IP stack and loads the evcore EVRP driver. No self-written userland or
    launcher is injected.
    """
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    evcore = _need(_evcore(work, "illumos"), "illumos evcore driver")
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
    # easy-vm-virtio EVRP driver: a loadable illumos driver at /kernel/drv/amd64/evcore.
    # name_to_major + driver_aliases entries let the kernel and devfs attach it at boot.
    (tree / "kernel/drv/amd64").mkdir(parents=True, exist_ok=True)
    shutil.copy2(evcore, tree / "kernel/drv/amd64/evcore")
    (tree / "kernel/drv/amd64/evcore").chmod(0o755)
    ntm = tree / "etc/name_to_major"
    ntm_txt = ntm.read_text() if ntm.is_file() else ""
    if "\nevcore " not in "\n" + ntm_txt:
        ntm.write_text(ntm_txt.rstrip("\n") + "\nevcore 293\n")
    da = tree / "etc/driver_aliases"
    da_txt = da.read_text() if da.is_file() else ""
    # Match easy-vm-virtio's virtio-serial (0x1043) and the evio-channel (0x106a) /
    # evio-shmem (0x106b) functions (what easy-hypervisor offers instead of 0x1043).
    for alias in ('pci1af4,1041', 'pci1af4,1042', 'pci1af4,1043', 'pci1af4,1044',
                  'pci1af4,1045', 'pci1af4,1050', 'pci1af4,1052', 'pci1af4,1059',
                  'pci1af4,106a', 'pci1af4,106b'):
        if ('evcore "%s"' % alias) not in da_txt:
            da_txt = da_txt.rstrip("\n") + '\nevcore "%s"\n' % alias
            da.write_text(da_txt)
    # evio-channel RPC mode (EVRP over 0x106a instead of virtio-serial 0x1043): the driver
    # checks the rpc_evio driver property, so provide kernel/drv/evcore.conf.
    (tree / "kernel/drv/evcore.conf").write_text('rpc_evio=1;\n')
    for d in ("etc/svc/volatile/dladm", "etc/svc/volatile/ipadm", "etc/ipadm", "etc/dladm",
              "etc/dhcp", "etc/dev", "etc/devices", "dev", "devices", "proc", "tmp",
              "var/run", "var/log", "root", "mnt", "system/contract", "system/object",
              "system/boot", "system/volatile", "etc/dfs",
              "usr/kernel", "etc/sock2path.d", "dev/net", "dev/dsk", "dev/rdsk"):
        (tree / d).mkdir(parents=True, exist_ok=True)
    # mount points: /etc/mnttab and /etc/dfs/sharetab are plain FILES (mntfs/sharefs mount over
    # them); the old ISO tree created them as directories by mistake.
    for f in ("etc/mnttab", "etc/dfs/sharetab"):
        p = tree / f
        if p.is_dir():
            shutil.rmtree(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
    # mount -F ufs invokes /usr/lib/fs/ufs/mount (in the bundle it is a 28-byte placeholder);
    # use the real helper from etc/fs/ufs/mount, and provide /etc/vfstab for mount/remount.
    real_ufs_mount = tree / "etc/fs/ufs/mount"
    helper = tree / "usr/lib/fs/ufs/mount"
    if real_ufs_mount.is_file() and real_ufs_mount.stat().st_size > 1024:
        helper.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(real_ufs_mount, helper)
        helper.chmod(0o755)
    (tree / "etc/vfstab").write_text(
        "/devices/pci@0,0/pci1af4,2@2/blkdev@0,0:b - / ufs 1 no -\n")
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
        "/sbin/mount -o remount,rw /\n"
        "mount -F ufs -o remount,rw /devices/pci@0,0/pci1af4,2@2/blkdev@0,0:b / || true\n"
        "mkdir -p /var/run /var/log /var/tmp /tmp /etc/dladm /etc/dhcp /etc/ipadm /etc/dev /etc/svc/volatile\n"
        "chmod 1777 /tmp /var/tmp\n"
        # keep the support bundle's /etc/dladm/datalink.conf (it maps vioif0/e1000g0 to the
        # permanent link IDs) and /etc/ipadm/ipadm.conf: truncating them makes dlmgmtd/ipmgmtd
        # forget the physical links and `vioif0: DL_ATTACH_REQ failed: DL_BADPPA`.
        "chmod 644 /etc/dladm/datalink.conf /etc/ipadm/ipadm.conf 2>/dev/null || true\n"
        "mount -F tmpfs -O swap /dev\n"
        "chmod 777 /dev\n"
        "mkdir -p /dev/net /dev/ipnet /dev/dsk /dev/rdsk /dev/pts /dev/shm\n"
        "ln -sf /devices/pseudo/cn@0:console /dev/console\n"
        "ln -sf /devices/pseudo/cn@0:syscon /dev/syscon\n"
        "ln -sf /devices/pseudo/log@0:msglog /dev/msglog\n"
        "ln -sf /devices/pseudo/mm@0:null /dev/null\n"
        "ln -sf /devices/pseudo/mm@0:zero /dev/zero\n"
        "ln -sf /devices/pseudo/random@0:random /dev/random\n"
        "ln -sf /devices/pseudo/random@0:urandom /dev/urandom\n"
        "ln -sf /devices/pseudo/sy@0:tty /dev/tty\n"
        "ln -sf /devices/pseudo/dld@0:ctl /dev/dld\n"
        "ln -sf /devices/pseudo/kstat@0:kstat /dev/kstat\n"
        "ln -sf /devices/pseudo/clone@0:clone /dev/clone\n"
        "ln -sf /devices/pseudo/ip@0:ip /dev/ip\n"
        "ln -sf /devices/pseudo/ip6@0:ip6 /dev/ip6\n"
        "ln -sf /devices/pseudo/udp@0:udp /dev/udp\n"
        "ln -sf /devices/pseudo/udp6@0:udp6 /dev/udp6\n"
        "ln -sf /devices/pseudo/tcp@0:tcp /dev/tcp\n"
        "ln -sf /devices/pseudo/tcp6@0:tcp6 /dev/tcp6\n"
        "ln -sf /devices/pseudo/arp@0:arp /dev/arp\n"
        "ln -sf /devices/pseudo/icmp@0:icmp /dev/rawip\n"
        "ln -sf /devices/pseudo/icmp6@0:icmp6 /dev/rawip6\n"
        "ln -sf /devices/pseudo/tl@0:ticlts /dev/ticlts\n"
        "ln -sf /devices/pseudo/tl@0:ticots /dev/ticots\n"
        "ln -sf /devices/pseudo/tl@0:ticotsord /dev/ticotsord\n"
        "ln -sf /devices/pseudo/rts@0:rts /dev/rts\n"
        "ln -sf /devices/pseudo/sysmsg@0:sysmsg /dev/sysmsg\n"
        "ln -sf /devices/pseudo/log@0:conslog /dev/conslog\n"
        "ln -sf /devices/pseudo/keysock@0:keysock /dev/keysock\n"
        "ln -sf /devices/pseudo/spdsock@0:spdsock /dev/spdsock\n"
        "ln -sf /devices/pseudo/ipnet@0:lo0 /dev/ipnet/lo0\n"
        "ln -sf /devices/pseudo/clone@0:vioif /dev/vioif\n"
        "ln -sf /devices/pseudo/clone@0:e1000g /dev/e1000g\n"
        "ln -sf /devices/pseudo/clone@0:virtio /dev/virtio\n"
        # doors (dlmgmtd's /etc/svc/volatile/dladm/dlmgmt_door, svc.configd) only work on
        # tmpfs, not on UFS: mount tmpfs on /etc/svc/volatile so fattach() succeeds.
        "mount -F tmpfs swap /etc/svc/volatile\n"
        "mkdir -p /etc/svc/volatile/dladm /etc/svc/volatile/ipadm /etc/svc/volatile/nwam\n"
        "rm -f /etc/svc/volatile/ipadm/aobjmap.conf /etc/svc/volatile/dladm/*.cache\n"
        "chmod 600 /etc/svc/repository.db 2>/dev/null\n"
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
        "/usr/sbin/modload /kernel/drv/amd64/evcore >/tmp/evcore.log 2>&1 || true\n"
        "/usr/sbin/devfsadm -i evcore >>/tmp/evcore.log 2>&1 || true\n"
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
        "while true; do sleep 3600; done\n")
    (tree / "etc/rc.fileos").chmod(0o755)
    # UFS root can hold the real loader files, forth scripts and dev symlinks that the
    # GRUB menu + UFS loader need (the old Joliet ISO could not). The support bundle includes
    # the OmniOS /boot/defaults, /boot/forth, /boot/loader.rc and /boot/loader.conf. Ensure the
    # GRUB menu auto-boots without the OmniOS beastie menu and without archive hash failures.
    (tree / "boot").mkdir(parents=True, exist_ok=True)
    if (tree / "boot/defaults").is_dir():
        lc_path = tree / "boot/loader.conf"
        prev = lc_path.read_text() if lc_path.is_file() else ""
        add = 'autoboot_delay="0"\nboot_archive.hash_load="NO"\n'
        lc_path.write_text(prev + ("\n" if prev and not prev.endswith("\n") else "") + add)
    devdir = tree / "dev"
    devdir.mkdir(parents=True, exist_ok=True)
    # Solaris init opens /dev/console before /devices is mounted. Plain files were enough for
    # the old ISO root; use the same placeholders and let rc.fileos create the real symlinks.
    for n in ("console", "syscon", "msglog", "null", "zero", "random", "urandom", "tty", "dld"):
        q = devdir / n
        if q.is_symlink():
            q.unlink()
        elif q.is_dir():
            continue
        if not q.exists():
            q.write_text("")
    say("illumos ufs tree")
    _optimize_illumos_boot_archive(tree / "platform/i86pc/amd64/boot_archive")
    _optimize_tree(tree)
    root_mib = 400
    rootimg = work / "illumos-root.ufs"
    # illumos struct direct / superblock differ from 4.4BSD; makefs UFS1 + patch works and
    # the illumos kernel/loader can read it (verified in KVM).
    _makefs_ffs(work, rootimg, tree, version=1, size_mb=root_mib, free_files=40000)
    _patch_illumos_ufs(rootimg)
    disk_mib = ESP_MIB + root_mib + 4
    disk, p1s, p2s, disk_mib = _new_gpt(work, "illumos-scratch.raw",
                                       rootimg.stat().st_size, "bf01", "root")
    _put_root(disk, p2s, rootimg)
    esp = _new_esp(work, "illumos-esp.img")
    cfg = work / "illumos-grub.cfg"
    cfg.write_text(
        "set timeout=0\nset default=0\n"
        'menuentry "FileOS 1.0 (native illumos userland)" {\n'
        "  search --no-floppy --file --set=root /platform/i86pc/kernel/amd64/unix\n"
        "  set kern=/platform/i86pc/kernel/amd64/unix\n"
        "  multiboot2 $kern $kern -B console=ttya -B os_console=ttya -B fstype=ufs\n"
        "  insmod gzio\n"
        "  module2 /platform/i86pc/amd64/boot_archive\n"
        "  boot\n}\n")
    b64 = work / "illumos-BOOTX64.EFI"
    mods = "part_gpt part_msdos fat ufs1 ufs2 multiboot2 normal echo search search_label gzio"
    subprocess.run(["grub-mkstandalone", "-O", "x86_64-efi", "-o", str(b64),
                    "--install-modules=" + mods, "--modules=" + mods,
                    "--locales=", "--themes=", "--fonts=", "--compress=gz",
                    "boot/grub/grub.cfg=%s" % cfg],
                   check=True, capture_output=True)
    mmd, mcopy = _mtools(esp)
    mmd("::/EFI", "::/EFI/BOOT")
    mcopy(b64, "::/EFI/BOOT/BOOTX64.EFI")
    _put_esp(disk, p1s, esp)
    return _zst(disk, "illumos", disk_mib, "UFS1 (native illumos userland)")


# ---------------------------------------------------------------------------------------------
# Darwin (PureDarwin minimal): all-native userland + evcore.kext (EVRP); no userspace daemon.

# The launchd runner executes the small /tmp/evcore-todo-<seq> scripts that evcore.kext writes
# (PureDarwin's launchd registers no UND server, so the kernel's KUNCExecute fails with
# MACH_SEND_INVALID_DEST).  It is the only FileOS script on the disk.
_DARWIN_EVRP_RUNNER = """#!/bin/sh
while true; do
  for f in /tmp/evcore-todo-*; do
    [ -e "$f" ] || continue
    p=$(/bin/cat "$f" 2>/dev/null)
    /bin/rm -f "$f"
    if [ -n "$p" ] && [ -f "$p" ]; then
      ( /bin/sh "$p" >/dev/null 2>&1 & )
    fi
  done
  /bin/sleep 1
done
"""

_DARWIN_EVRP_RUNNER_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
\t<key>Label</key>
\t<string>org.fileos.evrp-runner</string>
\t<key>ProgramArguments</key>
\t<array>
\t\t<string>/bin/sh</string>
\t\t<string>/bin/fileos-evrp-runner</string>
\t</array>
\t<key>RunAtLoad</key>
\t<true/>
\t<key>KeepAlive</key>
\t<true/>
\t<key>StandardOutPath</key>
\t<string>/dev/null</string>
\t<key>StandardErrorPath</key>
\t<string>/dev/null</string>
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
    """FileOS Darwin: PureDarwin x86_64 minimal image (all-native userland) with EVRP.

    PureDarwin (PureDarwin/PureDarwin, MPL-2.0 OR BSD-2-Clause) already ships XNU, launchd,
    libSystem, zsh, toybox, configd and ipconfig. The builder injects the easy-vm-virtio
    evcore.kext into the prelinked kernel on the ESP (matched to 1af4:1043 only), installs the
    tiny launchd runner that evcore.kext uses for EXEC/FS_DELETE/KILL (PureDarwin launchd has
    no UND server), and removes any agent/starter files from earlier images. No FileOS binary
    or daemon is added.
    """
    work = pathlib.Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    src = pathlib.Path(kernel).resolve() if kernel else None
    if src is None or not src.exists():
        raise SystemExit("fileos_scratch: darwin needs --kernel <puredarwin minimal .img[.zst]>")
    disk = work / "darwin-scratch.raw"
    disk.unlink(missing_ok=True)
    zst = src.read_bytes()[:4] == b"\x28\xb5\x2f\xfd"
    if zst:
        subprocess.run(["zstd", "-q", "-d", "-f", str(src), "-o", str(disk)], check=True)
    else:
        shutil.copy2(src, disk)
    # Verify the image is the expected PureDarwin minimal layout (GPT: ESP + ext4 root).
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

    for d in ("/usr/local", "/usr/local/bin", "/var/run", "/var/log", "/etc/fileos", "/tmp"):
        dbg("mkdir", d)
    dbg("set_inode_field", "/tmp", "mode", "041777")
    for p in ("/usr/local/bin/fileos-userland", "/usr/local/bin/easy-hypervisor-agent",
              "/System/Library/LaunchDaemons/org.fileos.starter.plist",
              "/System/Library/LaunchDaemons/org.fileos.evrp-runner.plist",
              "/bin/fileos-evrp-runner", "/etc/hostname"):
        dbg("rm", p)

    runner = work / "fileos-evrp-runner"
    runner.write_text(_DARWIN_EVRP_RUNNER)
    runner.chmod(0o755)
    subprocess.run(["debugfs", "-w", "-R",
                    "write %s /bin/fileos-evrp-runner" % runner, str(root)],
                   check=True, capture_output=True)
    plist = work / "org.fileos.evrp-runner.plist"
    plist.write_text(_DARWIN_EVRP_RUNNER_PLIST)
    subprocess.run(["debugfs", "-w", "-R",
                    "write %s /System/Library/LaunchDaemons/org.fileos.evrp-runner.plist" % plist,
                    str(root)], check=True, capture_output=True)
    hostname = work / "darwin-hostname"
    hostname.write_text("darwin\n")
    subprocess.run(["debugfs", "-w", "-R", "write %s /etc/hostname" % hostname, str(root)],
                   check=True, capture_output=True)
    for p, mode in (("/bin/fileos-evrp-runner", "0100755"),
                    ("/System/Library/LaunchDaemons/org.fileos.evrp-runner.plist", "0100644"),
                    ("/etc/hostname", "0100644")):
        subprocess.run(["debugfs", "-w", "-R", "set_inode_field %s mode %s" % (p, mode), str(root)],
                       check=False, capture_output=True)
    with open(disk, "r+b") as f:
        f.seek(first * 512)
        f.write(root.read_bytes())

    # ESP: replace the prelinked kernel with the evcore-enabled PureDarwin KC (XNU + kexts +
    # evcore.kext).  The prelinked kernel is an evcore-v1 release asset built from the same
    # PureDarwin minimal kernel/kext set (only evcore.kext + the boot KC UUID differ).
    kc_zst = _evcore_file(work, "puredarwin-kernel-evrp.zst")
    kc = work / "puredarwin-kernel-evrp"
    if not kc.exists() or kc.stat().st_size < 1000000:
        subprocess.run(["zstd", "-q", "-d", "-f", str(kc_zst), "-o", str(kc)], check=True)
    esp_part = work / "darwin-esp.img"
    esp_part.unlink(missing_ok=True)
    with open(disk, "rb") as f:
        f.seek(2048 * 512)
        esp_part.write_bytes(f.read(ESP_MIB * 1048576))
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    subprocess.run(["mcopy", "-o", "-i", str(esp_part), str(kc), "::/EFI/BOOT/kernel"],
                   check=True, env=env)
    with open(disk, "r+b") as f:
        f.seek(2048 * 512)
        f.write(esp_part.read_bytes())
    total_sectors = disk.stat().st_size // 512
    return _zst(disk, "darwin", total_sectors // 2048,
                "PureDarwin ext4 root + FAT ESP (Darwin %s, native userland + evcore.kext)" % src.name)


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
    ap.add_argument("--agent", default=None,
                    help="ignored (kept for backwards compatibility; EVRP/evcore is used instead)")
    ap.add_argument("--kernel", required=True)
    ap.add_argument("--support", default=None,
                    help="root-relative support bundle dir (OS libs + native userland + boot loader)")
    a = ap.parse_args()
    print(build_one(a.os, pathlib.Path(a.work),
                    pathlib.Path(a.agent) if a.agent else pathlib.Path("/nonexistent"),
                    pathlib.Path(a.kernel),
                    pathlib.Path(a.support) if a.support else None,
                    pathlib.Path(a.userland) if a.userland else None))
