"""easyfsmod.hostfs — host-side editors for filesystems whose appliance has no usable mount tool.

Two filesystems are edited by small upstream tools on the HOST instead of an appliance VM:

  bfs      Haiku's BFS, via the official Haiku `bfs_shell` host tool (needs libroot_build.so).
  redoxfs  RedoxFS v6 (Redox OS 0.9), via `redoxfs-tool` built from the redoxfs 0.6.11 crate.

Both have the same interface: mkfs / ls / read / write / mkdir / remove / rename, operating on a
raw disk image (optionally at a partition offset, which is auto-detected from MBR/GPT).

bfs_shell mounts the BFS root at `/myfs`; all paths are prefixed with `/myfs`.
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent


def _tool(name: str) -> pathlib.Path:
    """Locate a host tool: $EASYFSMOD_HOSTFS_DIR, then the repo's tools/hostfs."""
    env = os.environ.get("EASYFSMOD_HOSTFS_DIR")
    cands = []
    if env:
        cands.append(pathlib.Path(env) / name)
    for base in (HERE / "tools", REPO / "tools" / "hostfs"):
        cands.append(base / name)
    for c in cands:
        if c.exists():
            return c
    raise SystemExit(
        "easyfsmod: host tool %r not found (looked in %s). Set EASYFSMOD_HOSTFS_DIR or build it "
        "with tools/hostfs/build.sh." % (name, ", ".join(str(c) for c in cands)))


# ---------------------------------------------------------------------------------------------
# partition detection: MBR (0xeb Haiku / 0x83 / 0xee GPT) and GPT entries

def _partitions(path: pathlib.Path) -> list[tuple[int, int, int]]:
    """Return [(lba_start, sector_count, type)] from an MBR or a GPT protective MBR + header."""
    out: list[tuple[int, int, int]] = []
    try:
        with open(path, "rb") as f:
            mbr = f.read(512)
            if len(mbr) < 512 or mbr[510:512] != b"\x55\xaa":
                return out
            import struct
            for i in range(4):
                e = mbr[446 + i * 16: 446 + (i + 1) * 16]
                ptype = e[4]
                if ptype == 0:
                    continue
                start, count = struct.unpack("<II", e[8:16])
                if ptype == 0xEE and start == 1:
                    # GPT: read the header at LBA 1
                    f.seek(512)
                    hdr = f.read(512)
                    if hdr[:8] != b"EFI PART":
                        continue
                    part_lba = struct.unpack("<Q", hdr[72:80])[0]
                    num = struct.unpack("<I", hdr[80:84])[0]
                    esz = struct.unpack("<I", hdr[84:88])[0]
                    f.seek(part_lba * 512)
                    for j in range(min(num, 128)):
                        pe = f.read(esz)
                        if len(pe) < 56:
                            break
                        tguid = pe[0:16]
                        if tguid == b"\x00" * 16:
                            continue
                        first = struct.unpack("<Q", pe[32:40])[0]
                        last = struct.unpack("<Q", pe[40:48])[0]
                        # MBR type code approximation: 0xEF for EFI system partition, 0x83 else
                        out.append((first, last - first + 1, 0xEF if j == 0 else 0x83))
                else:
                    out.append((start, count, ptype))
    except OSError:
        pass
    return out


def bfs_partition_for(path: pathlib.Path) -> tuple[int, int] | None:
    """Find the BFS partition: (offset_bytes, size_bytes) or None when the image is a bare volume."""
    if not pathlib.Path(path).exists():
        return None
    parts = _partitions(path)
    if not parts:
        return None
    # Prefer a non-EFI partition (0xeb Haiku, 0x83 Linux, anything not 0xEF/0xEE/0x0C/0x0B)
    for start, count, ptype in parts:
        if ptype not in (0xEF, 0xEE, 0x0C, 0x0B, 0x0E, 0x06):
            return (start * 512, count * 512)
    return None


def redoxfs_partition_for(path: pathlib.Path) -> tuple[int, int] | None:
    """Find the RedoxFS partition: the partition whose first sector starts with RedoxFS\\0."""
    if not pathlib.Path(path).exists():
        return None
    parts = _partitions(path)
    with open(path, "rb") as f:
        for start, count, ptype in parts:
            f.seek(start * 512)
            if f.read(8) == b"RedoxFS\x00":
                return (start * 512, count * 512)
    return None


# ---------------------------------------------------------------------------------------------
# BFS via bfs_shell

class BfsEditor:
    """Edit a BFS volume on a disk image with Haiku's host bfs_shell."""

    MOUNT = "/myfs"

    def __init__(self, image: pathlib.Path | str, *, offset: int = 0, size: int | None = None):
        self.image = pathlib.Path(image)
        self.offset = offset
        self.size = size
        self._tool = _tool("bfs_shell")
        self._libdir = self._tool.parent
        self._attrs = tempfile.mkdtemp(prefix="fileos-bfs-attrs-")

    def _env(self) -> dict:
        env = dict(os.environ)
        old = env.get("LD_LIBRARY_PATH")
        env["LD_LIBRARY_PATH"] = str(self._libdir) + ((":" + old) if old else "")
        env["TMPDIR"] = self._attrs
        return env

    def _run(self, lines: list[str], *, timeout: int = 300, check: bool = True) -> str:
        cmd = [str(self._tool)]
        if self.offset:
            cmd += ["--start-offset", str(self.offset)]
        cmd.append(str(self.image))
        inp = "\n".join(lines + ["quit"]) + "\n"
        r = subprocess.run(cmd, input=inp, text=True, capture_output=True, env=self._env(),
                           timeout=timeout)
        out = (r.stdout or "") + (r.stderr or "")
        if check and ("Error:" in out or r.returncode != 0):
            raise SystemExit("easyfsmod: bfs_shell failed:\n%s" % out[-3000:])
        return out

    def _p(self, path: str) -> str:
        p = "/" + path.lstrip("/")
        if p == "/":
            return self.MOUNT
        return self.MOUNT + p

    def mkfs(self, label: str = "FileOS") -> None:
        label = label or "FileOS"
        # --initialize needs an explicit end-offset for a partition slice.
        cmd = [str(self._tool), "--initialize"]
        if self.offset:
            cmd += ["--start-offset", str(self.offset)]
            end = (self.offset + self.size) if self.size else self.image.stat().st_size
            cmd += ["--end-offset", str(end)]
        cmd += [str(self.image), label, "block_size 2048"]
        r = subprocess.run(cmd, input="quit\n", text=True, capture_output=True, env=self._env(),
                           timeout=300)
        if r.returncode != 0 or "Error:" in ((r.stdout or "") + (r.stderr or "")):
            raise SystemExit("easyfsmod: bfs initialize failed:\n%s%s" % (r.stdout, r.stderr))

    def ls(self, path: str = "/") -> list[str]:
        out = self._run(["ls %s" % self._p(path)], check=False)
        names = []
        for ln in out.splitlines():
            ln = ln.strip()
            # bfs_shell ls lines: "drwxr-xr-x  0  0       2048 2026-.. name"
            m = re.search(r"\s(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s(.+)$", ln)
            if m:
                name = m.group(2).strip()
                if name not in (".", ".."):
                    names.append(name)
        return names

    def read(self, path: str) -> bytes:
        tmp = pathlib.Path(self._attrs) / "out.bin"
        tmp.unlink(missing_ok=True)
        self._run(["cp %s :%s" % (self._p(path), tmp)])
        return tmp.read_bytes()

    def _ensure_parents(self, path: str) -> None:
        parts = [x for x in path.strip("/").split("/") if x]
        cur = ""
        for d in parts[:-1]:
            cur += "/" + d
            self._run(["mkdir %s" % self._p(cur)], check=False)

    def write(self, path: str, data: bytes, mode: int | None = None) -> None:
        self._ensure_parents(path)
        tmp = pathlib.Path(self._attrs) / "in.bin"
        tmp.write_bytes(data)
        self._run(["cp :%s %s" % (tmp, self._p(path))])

    def mkdir(self, path: str) -> None:
        path = "/" + path.strip("/")
        parent, _, name = path.rpartition("/")
        if name in self.ls(parent or "/"):
            return
        self._ensure_parents(path)
        self._run(["mkdir %s" % self._p(path)])

    def remove(self, path: str) -> None:
        self._run(["rm -r %s" % self._p(path)])

    def rename(self, src: str, dst: str) -> None:
        self._run(["mv %s %s" % (self._p(src), self._p(dst))])

    def close(self) -> None:
        shutil.rmtree(self._attrs, ignore_errors=True)


# ---------------------------------------------------------------------------------------------
# RedoxFS v6 via redoxfs-tool

class RedoxfsEditor:
    """Edit a RedoxFS v6 volume on a disk image with the host redoxfs-tool."""

    def __init__(self, image: pathlib.Path | str, *, offset: int = 0, size: int | None = None):
        self.image = pathlib.Path(image)
        self.offset = offset
        self.size = size
        self._tool = _tool("redoxfs-tool")

    def _cmd(self, *args: str) -> list[str]:
        cmd = [str(self._tool)]
        if self.offset:
            cmd += ["--offset", str(self.offset)]
        if self.size:
            cmd += ["--size", str(self.size)]
        return cmd + list(args)

    def _run(self, *args: str, timeout: int = 300) -> str:
        r = subprocess.run(self._cmd(*args), capture_output=True, timeout=timeout)
        if r.returncode != 0:
            raise SystemExit("easyfsmod: redoxfs-tool %s failed: %s" %
                             (" ".join(args[:1]), (r.stderr or b"").decode("utf-8", "replace")[-2000:]))
        return r.stdout.decode("utf-8", "replace")

    def mkfs(self, label: str = "") -> None:
        self._run("mkfs", str(self.image))

    def ls(self, path: str = "/") -> list[str]:
        out = self._run("ls", str(self.image), path)
        names = []
        for ln in out.splitlines():
            parts = ln.split("\t")
            if len(parts) == 3:
                names.append(parts[2])
        return names

    def read(self, path: str) -> bytes:
        r = subprocess.run(self._cmd("cat", str(self.image), path), capture_output=True, timeout=300)
        if r.returncode != 0:
            raise SystemExit("easyfsmod: redoxfs-tool cat failed: %s" %
                             (r.stderr or b"").decode("utf-8", "replace")[-1000:])
        return r.stdout

    def write(self, path: str, data: bytes, mode: int | None = None) -> None:
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(data)
            tmp = f.name
        try:
            self._run("put", str(self.image), tmp, path)
        finally:
            os.unlink(tmp)

    def mkdir(self, path: str) -> None:
        self._run("mkdir", str(self.image), path)

    def remove(self, path: str) -> None:
        self._run("rm", str(self.image), path, "-r")

    def rename(self, src: str, dst: str) -> None:
        self._run("mv", str(self.image), src, dst)

    def close(self) -> None:
        pass


def open_hostfs(fs: str, image: pathlib.Path | str, *, partition=None):
    """Return a host-side editor for bfs/redoxfs, or None if `fs` is not host-edited."""
    image = pathlib.Path(image)
    if fs == "bfs":
        off, size = 0, None
        if partition is not None:
            parts = _partitions(image)
            if partition == "auto":
                p = bfs_partition_for(image)
                if p:
                    off, size = p
            else:
                idx = int(partition)
                if 1 <= idx <= len(parts):
                    start, count, _t = parts[idx - 1]
                    off, size = start * 512, count * 512
        else:
            p = bfs_partition_for(image)
            if p:
                off, size = p
        return BfsEditor(image, offset=off, size=size)
    if fs == "redoxfs":
        off, size = 0, None
        if partition is not None:
            parts = _partitions(image)
            if partition == "auto":
                p = redoxfs_partition_for(image)
                if p:
                    off, size = p
            else:
                idx = int(partition)
                if 1 <= idx <= len(parts):
                    start, count, _t = parts[idx - 1]
                    off, size = start * 512, count * 512
        else:
            p = redoxfs_partition_for(image)
            if p:
                off, size = p
        return RedoxfsEditor(image, offset=off, size=size)
    return None
