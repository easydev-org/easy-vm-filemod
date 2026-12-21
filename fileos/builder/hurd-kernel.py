#!/usr/bin/env python3
"""Build the GNU Mach kernel (`gnumach`) from source in anyvm's Hurd builder VM.

Debian's gnumach source (1.8+git20250731-3, the version in the Hurd builder image) is fetched
with `apt-get source gnumach` inside anyvm's hurd-2025 builder VM, then built with
`dpkg-buildpackage -b` (the stock Debian build: the default upstream config, unmodified).
The resulting `gnumach-1.8-amd64-up.gz` is exported as `work/hurd-gnumach.gz`.

Measured: ~5 minutes for the full build on 1 vCPU (the builder profile is 1 CPU).
"""
from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys

ANYVM_REPO = os.environ.get("ANYVM_HURD_REPO", "anyvm-org/hurd-builder")
ANYVM_TAG = os.environ.get("ANYVM_HURD_TAG", "v2.0.1")
RELEASE = os.environ.get("HURD_RELEASE", "2025")


def say(msg: str) -> None:
    print("hurd-kernel: %s" % msg, flush=True)


def _fetch(url: str, dest: pathlib.Path) -> pathlib.Path:
    if dest.exists() and dest.stat().st_size > 0:
        say("%s already present (%.1f MiB)" % (dest.name, dest.stat().st_size / 1048576))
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


def _anyvm_image(work: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    base = "https://github.com/%s/releases/download/%s" % (ANYVM_REPO, ANYVM_TAG)
    key = _fetch("%s/hurd-%s-host.id_rsa" % (base, RELEASE), work / "hurd-host.id_rsa")
    os.chmod(key, 0o600)
    qcow2 = work / "hurd.qcow2"
    if not qcow2.exists():
        zst = _fetch("%s/hurd-%s.qcow2.zst" % (base, RELEASE), work / "hurd.qcow2.zst")
        say("decompressing %s" % zst.name)
        r = subprocess.run(["zstd", "-d", "-q", "-f", str(zst), "-o", str(qcow2)])
        if r.returncode != 0:
            raise SystemExit("zstd decompress failed")
        zst.unlink(missing_ok=True)
    return qcow2, key


def build_kernel(work: pathlib.Path, *, mem_mib: int = 4096, timeout_s: int = 3600) -> pathlib.Path:
    from fileos.builder.anyvmvm import SshVM  # noqa: E402

    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    qcow2, key = _anyvm_image(work)
    vm = SshVM(work / "vm", qcow2, key, mem_mib=mem_mib, smp=1,
               machine="q35,accel=kvm,smm=off,graphics=off,vmport=off,usb=on",
               cpu="host,kvm=on,l3-cache=on,+hypervisor,migratable=no,+invtsc,pmu=off",
               disk_if="ahci", nic="e1000",
               ssh_port=int(os.environ.get("EASYFSMOD_SSH_PORT", "11026")), boot_timeout=900)
    try:
        vm.start()
        say("guest booted (Hurd %s builder image)" % RELEASE)

        def sh(cmd: str, t: float = 600, tag: str = "") -> tuple[int, str]:
            try:
                rc, o = vm.run(cmd, timeout=t)
            except subprocess.TimeoutExpired:
                say("[%s] TIMEOUT after %ss" % (tag, t))
                return 1, ""
            say("[%s] rc=%d %s" % (tag, rc, (o or "").strip()[-300:]))
            return rc, o or ""

        rc, o = sh("id; uname -a", 60, "ident")
        if rc != 0:
            raise SystemExit("guest shell failed: %s" % o[-400:])
        # Debian Hurd builder: apt sources point at the snapshot; install build deps
        rc, o = sh("export DEBIAN_FRONTEND=noninteractive; apt-get update >/tmp/apt.log 2>&1; "
                   "apt-get install -y --no-install-recommends git build-essential mig-for-host "
                   "autoconf automake texinfo bison flex gawk gettext patch ca-certificates "
                   "debhelper-compat sharutils xorriso >/tmp/apt2.log 2>&1; echo rc=$?; "
                   "tail -2 /tmp/apt2.log", 1800, "deps")
        if rc != 0:
            raise SystemExit("installing build deps failed: %s" % o[-1000:])
        rc, o = sh("rm -rf /tmp/gnumach-src && mkdir -p /tmp/gnumach-src && cd /tmp/gnumach-src && "
                   "apt-get source gnumach >/tmp/src.log 2>&1; echo rc=$?; ls -d gnumach-*", 1200, "source")
        if rc != 0:
            raise SystemExit("apt-get source gnumach failed: %s" % o[-1000:])
        say("building gnumach (Debian stock config, default upstream config)")
        rc, o = sh("cd /tmp/gnumach-src/gnumach-* && "
                   "DEB_HOST_GNU_TYPE=x86_64-gnu DEB_HOST_GNU_CPU=x86_64 DEB_HOST_ARCH=hurd-amd64 "
                   "DEB_HOST_MULTIARCH=x86_64-gnu DEB_BUILD_GNU_TYPE=x86_64-gnu NCPUS=1 "
                   "dpkg-buildpackage -b -uc -us -j2 > /tmp/gnubuild.log 2>&1; echo rc=$?; "
                   "tail -3 /tmp/gnubuild.log", timeout_s, "build")
        if rc != 0:
            raise SystemExit("gnumach build failed: %s" % o[-2000:])
        rc, o = sh("cd /tmp/gnumach-src && rm -rf gdeb && mkdir gdeb && "
                   "dpkg-deb -x gnumach-image-1.8-amd64-up_*.deb gdeb && "
                   "ls -la gdeb/boot/", 120, "extract")
        if rc != 0:
            raise SystemExit("extracting gnumach failed: %s" % o[-1000:])
        out = work / "hurd-gnumach.gz"
        vm.read("/tmp/gnumach-src/gdeb/boot/gnumach-1.8-amd64-up.gz", out)
        say("built %s (%d bytes)" % (out, out.stat().st_size))
        return out
    finally:
        vm.stop()


def main() -> int:
    ap = argparse.ArgumentParser(prog="hurd-kernel.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--mem", type=int, default=4096)
    a = ap.parse_args()
    out = build_kernel(pathlib.Path(a.work), mem_mib=a.mem)
    say("done: %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
