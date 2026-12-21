#!/usr/bin/env python3
"""easyfsmod.builder.anyvmvm — boot an anyvm.org release qcow2 and drive it over SSH.

The OpenBSD and DragonFly kernel builders need the target OS's own compiler + `config(8)`, so
they compile *inside* a VM. anyvm.org publishes ready-made builder qcow2 images for both
(`openbsd-8.0.qcow2.zst`, `dragonflybsd-6.4.2.qcow2.zst`) plus the matching SSH host key.

This module is the minimal driver for those images: start qemu (q35, virtio-blk/net, user-net
with hostfwd to :22), wait for SSH, run shell commands, copy files out with scp. No agent, no
guest setup — the image already boots to an SSH daemon as root.
"""
from __future__ import annotations

import os
import pathlib
import socket
import subprocess
import time


class SshVM:
    def __init__(self, work: pathlib.Path | str, qcow2: pathlib.Path | str,
                 key: pathlib.Path | str, *, mem_mib: int = 4096, smp: int = 4,
                 machine: str = "pc,accel=kvm,hpet=off,smm=off,graphics=on,vmport=off,usb=on",
                 cpu: str | None = None, ssh_port: int = 11022,
                 disk_if: str = "virtio", nic: str = "virtio-net-pci",
                 snapshot: bool = True,
                 extra_drives: list[tuple[pathlib.Path | str, str]] | None = None,
                 boot_timeout: float = 600, user: str = "root"):
        self.work = pathlib.Path(work)
        self.work.mkdir(parents=True, exist_ok=True)
        self.qcow2 = pathlib.Path(qcow2)
        self.key = pathlib.Path(key)
        self.mem_mib = mem_mib
        self.smp = smp
        self.machine = machine
        # The exact CPU string anyvm.org uses for its KVM builder images: pmu=off (DragonFly
        # wrmsr-traps otherwise), invtsc + migratable=no, l3-cache, hypervisor bit.
        self.cpu = cpu or os.environ.get(
            "EASYFSMOD_CPU", "host,kvm=on,l3-cache=on,+hypervisor,migratable=no,+invtsc,pmu=off")
        self.ssh_port = ssh_port
        # anyvm's builder profiles differ: OpenBSD uses virtio-blk, DragonFly boots from IDE.
        self.disk_if = disk_if
        # OmniOS/Solaris: virtio-net-pci does not attach (vtionet) -> e1000.
        self.nic = nic
        # snapshot=True: throwaway overlay (pristine image). False: persist guest changes (e.g. a
        # one-time package install into the builder image).
        self.snapshot = snapshot
        self.extra_drives = list(extra_drives or [])
        self.boot_timeout = boot_timeout
        # anyvm's haiku-builder logs in as `user` (uid 0) instead of root.
        self.user = user
        self.console = self.work / "console.log"
        self.proc: subprocess.Popen | None = None

    def _ssh_base(self) -> list[str]:
        return ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR",
                "-p", str(self.ssh_port), "-i", str(self.key), self.user + "@127.0.0.1"]

    def _scp_base(self) -> list[str]:
        return ["scp", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                "-o", "LogLevel=ERROR", "-P", str(self.ssh_port), "-i", str(self.key)]

    def start(self) -> "SshVM":
        accel = os.environ.get("EASYFSMOD_ACCEL", "kvm")
        cmd = [
            "qemu-system-x86_64",
            "-machine", self.machine.replace("accel=kvm", "accel=" + accel),
            "-cpu", self.cpu, "-smp", str(self.smp), "-m", str(self.mem_mib),
            "-serial", "file:%s" % self.console, "-display", "none",
            "-rtc", "base=utc,clock=host,driftfix=slew",
            # snapshot=on: every boot runs on a throwaway overlay, so the downloaded image stays
            # pristine and a killed/rerun build can never leave the guest disk dirty.
            "-drive", "file=%s,if=%s,format=qcow2,snapshot=%s,discard=unmap,detect-zeroes=unmap"
                      % (self.qcow2,
                         "none" if self.disk_if == "ahci" else self.disk_if,
                         "on" if self.snapshot else "off"),
            "-netdev", "user,id=net0,net=192.168.122.0/24,dhcpstart=192.168.122.10,ipv6=off,"
                       "hostfwd=tcp:127.0.0.1:%d-:22" % self.ssh_port,
            "-device", "%s,netdev=net0" % self.nic,
            "-device", "virtio-balloon-pci",
            "-object", "rng-builtin,id=rng0",
            "-device", "virtio-rng-pci,rng=rng0,max-bytes=1024,period=1000",
            "-vga", "virtio",
            "-global", "kvm-pit.lost_tick_policy=delay",
        ]
        if self.disk_if == "ahci":
            cmd += ["-device", "ich9-ahci,id=ahci0",
                    "-device", "ide-hd,bus=ahci0.0,drive=disk0"]
            # the drive id must match the one above
            cmd = [c.replace("file=%s,if=none" % self.qcow2,
                             "file=%s,if=none,id=disk0" % self.qcow2) for c in cmd]
        for i, (path, fmt) in enumerate(self.extra_drives):
            cmd += ["-drive", "file=%s,if=none,format=%s,id=extra%d" % (path, fmt, i),
                    "-device", "virtio-blk-pci,drive=extra%d" % i]
        try:
            self.console.unlink()
        except FileNotFoundError:
            pass
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        deadline = time.time() + self.boot_timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise SystemExit("anyvmvm: qemu exited early (%d)" % self.proc.returncode)
            rc = subprocess.run(self._ssh_base() + ["true"], capture_output=True, text=True).returncode
            if rc == 0:
                return self
            time.sleep(3)
        raise SystemExit("anyvmvm: SSH did not come up in %ds (console %s)" % (self.boot_timeout, self.console))

    def run(self, cmd: str, timeout: float = 900) -> tuple[int, str]:
        r = subprocess.run(self._ssh_base() + ["sh -s"], input=cmd, capture_output=True,
                           text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")

    def read(self, remote: str, local: pathlib.Path) -> pathlib.Path:
        local.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(self._scp_base() + [self.user + "@127.0.0.1:" + remote, str(local)],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            raise SystemExit("anyvmvm: scp %s failed: %s" % (remote, (r.stderr or "")[-400:]))
        return local

    def write(self, local: pathlib.Path, remote: str) -> pathlib.Path:
        r = subprocess.run(self._scp_base() + [str(local), self.user + "@127.0.0.1:" + remote],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            raise SystemExit("anyvmvm: scp %s failed: %s" % (remote, (r.stderr or "")[-400:]))
        return pathlib.Path(remote)

    def stop(self) -> None:
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=10)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
