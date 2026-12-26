"""easyfsmod.evrp — host-side client for the EVRP RPC protocol over virtio-serial.

The guest driver (`easy-vm-virtio` evcore) serves file/exec/power operations directly on the
virtio-serial port named "fileos", without a guest userspace agent and without a network. This
module speaks the same protocol as Go's internal/evrp:

    magic "EVRP" | version u8 | kind u8 | seq u32 | len u32 | payload[len]   (little-endian)

Reply bodies (all little-endian):
  INFO:   blob os, blob version, blob arch, u8 privileged, u32 nops, nops * blob op
  FS_READ:  i32 status, blob data
  FS_WRITE: i32 status, u32 written
  FS_STAT:  i32 status, u64 size, u32 mode, u64 mtime, u8 is_dir, u8 symlink
  FS_LIST:  i32 status, blob (u32 count, count * (u32 len + name))
  FS_DELETE:i32 status, u8 removed
  EXEC:     i32 status, u64 pid
  JOB:      i32 status, blob state, i32 code, blob stdout, blob stderr, u8 out_trunc, u8 err_trunc
  KILL:     i32 status
  SHUTDOWN: i32 status
"""
from __future__ import annotations

import socket
import struct
import threading
import time

MAGIC = b"EVRP"
VERSION = 1
HEADER_LEN = 14

PING, INFO, FS_READ, FS_WRITE, FS_STAT, FS_LIST, SHUTDOWN = 1, 2, 3, 4, 5, 6, 7
FS_DELETE, EXEC, EXEC_STATUS, JOB, KILL, AUTH = 8, 9, 10, 11, 12, 13
MAX_DATA = 32768


def _blob(b: bytes) -> bytes:
    return struct.pack("<I", len(b)) + b


def _dec_blob(d: bytes, off: int) -> tuple[bytes, int]:
    n = struct.unpack_from("<I", d, off)[0]
    return d[off + 4: off + 4 + n], off + 4 + n


class EvrpError(RuntimeError):
    pass


class EvrpClient:
    """Synchronous EVRP client over one established stream socket."""

    def __init__(self, conn: socket.socket, timeout: float = 60.0):
        self.conn = conn
        self.timeout = timeout
        self.buf = b""
        self.seq = 0
        self._mu = threading.Lock()

    def close(self) -> None:
        try:
            self.conn.close()
        except OSError:
            pass

    def _recv_frame(self, kind: int, seq: int, timeout: float) -> bytes:
        deadline = time.time() + timeout
        while True:
            if len(self.buf) >= HEADER_LEN:
                if self.buf[:4] != MAGIC or self.buf[4] != VERSION:
                    raise EvrpError("bad EVRP frame header %r" % self.buf[:6])
                rk = self.buf[5]
                rseq, rlen = struct.unpack_from("<II", self.buf, 6)
                if len(self.buf) >= HEADER_LEN + rlen:
                    body = self.buf[HEADER_LEN:HEADER_LEN + rlen]
                    self.buf = self.buf[HEADER_LEN + rlen:]
                    if rk == kind and rseq == seq:
                        return body
                    continue
            if time.time() > deadline:
                raise EvrpError("evrp timeout waiting for reply")
            self.conn.settimeout(max(0.05, deadline - time.time()))
            try:
                d = self.conn.recv(65536)
            except socket.timeout:
                continue
            if not d:
                raise EvrpError("evrp connection closed")
            self.buf += d

    def call(self, kind: int, payload: bytes = b"", timeout: float | None = None) -> bytes:
        with self._mu:
            self.seq += 1
            seq = self.seq
            frame = MAGIC + bytes([VERSION, kind]) + struct.pack("<II", seq, len(payload)) + payload
            t = timeout or self.timeout
            self.conn.settimeout(t)
            try:
                self.conn.sendall(frame)
                return self._recv_frame(kind, seq, t)
            except OSError as e:
                raise EvrpError("evrp: %s" % e) from e

    # ---- protocol ops ----

    def ping(self) -> bool:
        try:
            self.call(PING, b"", timeout=5)
            return True
        except EvrpError:
            return False

    def info(self) -> dict:
        b = self.call(INFO, b"", timeout=15)
        osn, off = _dec_blob(b, 0)
        ver, off = _dec_blob(b, off)
        arch, off = _dec_blob(b, off)
        priv = b[off] != 0
        off += 1
        n = struct.unpack_from("<I", b, off)[0]
        off += 4
        ops = []
        for _ in range(n):
            o, off = _dec_blob(b, off)
            ops.append(o.decode("utf-8", "replace"))
        return {"os": osn.decode(), "version": ver.decode(), "arch": arch.decode(),
                "privileged": priv, "ops": ops}

    def exec(self, line: str, *, timeout: int = 3600) -> tuple[int, str]:
        return self.exec_args([], shell=line, cwd="", env=[], timeout=timeout)

    def exec_args(self, argv, *, shell="", cwd="", env=(), timeout=3600) -> tuple[int, str]:
        if not env:
            env = ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME=/root"]
        req = _blob(shell.encode())
        req += struct.pack("<I", len(argv))
        for a in argv:
            req += _blob(a.encode())
        req += _blob(cwd.encode())
        req += struct.pack("<I", len(env))
        for e in env:
            req += _blob(e.encode())
        req += struct.pack("<I", int(timeout))
        b = self.call(EXEC, req, timeout=60)
        rc, pid = struct.unpack_from("<iQ", b, 0)
        if rc < 0:
            raise EvrpError("evrp exec: status %d" % rc)
        deadline = time.time() + (timeout or 1800)
        while True:
            jb = self.call(JOB, struct.pack("<QB", pid, 0), timeout=60)
            jrc = struct.unpack_from("<i", jb, 0)[0]
            if jrc < 0:
                raise EvrpError("evrp job: status %d" % jrc)
            state, off = _dec_blob(jb, 4)
            code = struct.unpack_from("<i", jb, off)[0]
            off += 4
            out, off = _dec_blob(jb, off)
            err, off = _dec_blob(jb, off)
            if state == b"exited":
                return code, (out + err).decode("utf-8", "replace")
            if time.time() > deadline:
                try:
                    self.call(KILL, struct.pack("<Q", pid), timeout=10)
                except EvrpError:
                    pass
                raise EvrpError("evrp exec: timeout")
            time.sleep(0.05)

    def ls(self, path: str) -> list[str]:
        b = self.call(FS_LIST, _blob(path.encode()))
        rc = struct.unpack_from("<i", b, 0)[0]
        if rc < 0:
            raise EvrpError("evrp list %s: status %d" % (path, rc))
        blob, _ = _dec_blob(b, 4)
        n = struct.unpack_from("<I", blob, 0)[0]
        off = 4
        names = []
        for _ in range(n):
            nm, off = _dec_blob(blob, off)
            names.append(nm.decode("utf-8", "replace"))
        return names

    def read(self, path: str) -> bytes:
        out = b""
        off = 0
        while True:
            req = _blob(path.encode()) + struct.pack("<QI", off, MAX_DATA)
            b = self.call(FS_READ, req, timeout=300)
            rc = struct.unpack_from("<i", b, 0)[0]
            if rc < 0:
                raise EvrpError("evrp read %s: status %d" % (path, rc))
            data, _ = _dec_blob(b, 4)
            if not data:
                return out
            out += data
            off += len(data)
            if len(data) < MAX_DATA:
                return out

    def read_at(self, path: str, off: int, size: int = MAX_DATA) -> bytes:
        req = _blob(path.encode()) + struct.pack("<QI", off, min(size, MAX_DATA))
        b = self.call(FS_READ, req, timeout=300)
        rc = struct.unpack_from("<i", b, 0)[0]
        if rc < 0:
            raise EvrpError("evrp read %s: status %d" % (path, rc))
        data, _ = _dec_blob(b, 4)
        return data

    def write_at(self, path: str, off: int, data: bytes) -> int:
        chunk = data[:MAX_DATA]
        req = _blob(path.encode()) + struct.pack("<Q", off) + _blob(chunk)
        b = self.call(FS_WRITE, req, timeout=300)
        rc = struct.unpack_from("<i", b, 0)[0]
        if rc < 0:
            raise EvrpError("evrp write %s: status %d" % (path, rc))
        return struct.unpack_from("<I", b, 4)[0]

    def write(self, path: str, data: bytes) -> None:
        off = 0
        while True:
            chunk = data[off:off + MAX_DATA]
            req = _blob(path.encode()) + struct.pack("<Q", off) + _blob(chunk)
            b = self.call(FS_WRITE, req, timeout=300)
            rc = struct.unpack_from("<i", b, 0)[0]
            if rc < 0:
                raise EvrpError("evrp write %s: status %d" % (path, rc))
            n = struct.unpack_from("<I", b, 4)[0]
            off += n
            if off >= len(data):
                return
            if n == 0:
                raise EvrpError("evrp write %s: short write" % path)

    def stat(self, path: str) -> dict:
        b = self.call(FS_STAT, _blob(path.encode()))
        rc, size, mode, mtime, is_dir, symlink = struct.unpack_from("<iQIQBB", b, 0)
        if rc < 0:
            raise EvrpError("evrp stat %s: status %d" % (path, rc))
        return {"size": size, "mode": mode, "mtime": mtime, "is_dir": bool(is_dir),
                "symlink": bool(symlink)}

    def delete(self, path: str, recursive: bool = False) -> None:
        b = self.call(FS_DELETE, _blob(path.encode()) + bytes([1 if recursive else 0]))
        rc = struct.unpack_from("<i", b, 0)[0]
        if rc < 0:
            raise EvrpError("evrp delete %s: status %d" % (path, rc))

    def remove(self, path: str) -> None:
        self.delete(path, recursive=False)

    def shutdown(self, mode: int = 0) -> None:
        try:
            self.call(SHUTDOWN, bytes([mode]), timeout=10)
        except EvrpError:
            pass
