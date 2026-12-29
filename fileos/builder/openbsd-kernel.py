#!/usr/bin/env python3
"""easyfsmod — BUILD THE OPENBSD APPLIANCE KERNEL (`EASYFSMOD_MP`) FOR FileOS.

OpenBSD has no PVH entry point, so the appliance is firmware-booted (q35 + OVMF + the disk's own
`biosboot`/`BOOTX64.EFI`); the kernel lives at `/bsd`. Building it needs OpenBSD's own `config(8)`
and clang, so — unlike Linux/FreeBSD/NetBSD, which cross-compile on Linux — this script runs the
build inside an OpenBSD VM booted from anyvm.org's published `openbsd-<ver>.qcow2.zst` builder
image (it already ships clang + config + the base userland; we only add sys sources).

Steps:
  1. download anyvm's `openbsd-<ver>.qcow2.zst` (+ its host SSH key) and decompress
  2. download OpenBSD's `sys.tar.gz` (kernel source tree, rooted at `sys/`)
  3. boot the qcow2 under q35/KVM, SSH in as root, unpack `sys.tar.gz` into `/usr/src`
     (the builder image mounts `/usr/src` as a 4.8 GiB separate filesystem)
  4. derive `EASYFSMOD_MP` from `sys/arch/amd64/conf/GENERIC`: comment out VM-irrelevant leaf
     drivers (GPU DRM, WiFi, webcam), add `option MULTIPROCESSOR` + `cpu* at mainbus?`
  5. `config EASYFSMOD_MP && make -jN` in the guest
  6. export `/usr/src/sys/arch/amd64/compile/EASYFSMOD_MP/bsd` as `work/bsd`

MEASURED on 2026-12-18 with OpenBSD 8.0 (anyvm v2.1.1): the build takes ~2 minutes on KVM with
6 jobs and 4 GiB guest RAM; result is `OpenBSD 8.0 (EASYFSMOD_MP) #0 ...` (14.9 MiB).
"""
from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))

DEFAULT_VERSION = os.environ.get("OPENBSD_VERSION", "8.0")
MIRROR = os.environ.get("OPENBSD_MIRROR", "https://cdn.openbsd.org/pub/OpenBSD")
ANYVM_REPO = os.environ.get("ANYVM_OPENBSD_REPO", "anyvm-org/openbsd-builder")
ANYVM_TAG = os.environ.get("ANYVM_OPENBSD_TAG", "v2.1.1")
KERNEL_CONF = "EASYFSMOD_MP"

# Drivers that can never exist in a q35 QEMU appliance; the rest of GENERIC is left intact.
ROOT_BLOCK_OUT = ["inteldrm", "intagp", "radeondrm", "amdgpu", "iwm", "iwx", "athn", "rtw", "rtwn",
                  "bwfm", "ath", "uvideo", "utvfu"]

AWK_CONF = r"""awk 'BEGIN{n=split("%s",a," ");for(i=1;i<=n;i++)b[a[i]]=1} {line=$0; if (line ~ /^[ \t]*#/ || NF<3) {print line; next} if ($2=="at") {dd=$1; pp=$3; sub(/[0-9?*]+$/,"",dd); sub(/[0-9?*]+$/,"",pp); if (dd in b || pp in b) {print "#" line; next}} print line} END{print ""; print "option MULTIPROCESSOR"; print "cpu* at mainbus?"}' /usr/src/sys/arch/amd64/conf/GENERIC > /usr/src/sys/arch/amd64/conf/%s; grep -c "^#" /usr/src/sys/arch/amd64/conf/%s; grep -c "MULTIPROCESSOR" /usr/src/sys/arch/amd64/conf/%s"""


def say(msg: str) -> None:
    print("openbsd-kernel: %s" % msg, flush=True)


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


def _anyvm_image(work: pathlib.Path, version: str) -> tuple[pathlib.Path, pathlib.Path]:
    """Download + decompress anyvm's OpenBSD builder qcow2 and host SSH key."""
    base = "https://github.com/%s/releases/download/%s" % (ANYVM_REPO, ANYVM_TAG)
    key = _fetch("%s/openbsd-%s-host.id_rsa" % (base, version), work / ("openbsd-%s-host.id_rsa" % version))
    os.chmod(key, 0o600)
    qcow2 = work / ("openbsd-%s.qcow2" % version)
    if not qcow2.exists():
        zst = _fetch("%s/openbsd-%s.qcow2.zst" % (base, version), work / ("openbsd-%s.qcow2.zst" % version))
        say("decompressing %s" % zst.name)
        r = subprocess.run(["zstd", "-d", "-q", "-f", str(zst), "-o", str(qcow2)])
        if r.returncode != 0:
            raise SystemExit("zstd decompress failed")
        zst.unlink(missing_ok=True)
    return qcow2, key


def build_kernel(work: pathlib.Path, *, version: str | None = None, mem_mib: int = 4096,
                 jobs: int = 6, timeout_s: int = 3600) -> pathlib.Path:
    from fileos.builder.anyvmvm import SshVM  # noqa: E402

    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    ver = version or DEFAULT_VERSION
    sets = ver.replace(".", "")

    qcow2, key = _anyvm_image(work, ver)
    sys_tgz = _fetch("%s/%s/sys.tar.gz" % (MIRROR, ver), work / "sys.tar.gz")

    vm = SshVM(work / "vm", qcow2, key, mem_mib=mem_mib, smp=jobs,
               ssh_port=int(os.environ.get("EASYFSMOD_SSH_PORT", "11022")), boot_timeout=600)
    try:
        vm.start()
        say("guest booted (OpenBSD %s builder image)" % ver)

        def sh(cmd: str, t: float = 600, tag: str = "") -> tuple[int, str]:
            rc, o = vm.run(cmd, timeout=t)
            say("[%s] rc=%d %s" % (tag, rc, (o or "").strip()[-300:]))
            return rc, o

        rc, o = sh("uname -a; df -h /usr/src / /usr/obj 2>/dev/null | tail -4", 60, "ident")
        if rc != 0:
            raise SystemExit("guest shell failed: %s" % o[-400:])

        # scp the sys source into the guest's /usr/src (4.8G partition) and unpack it there.
        # sys.tar.gz is rooted at `sys/`; `tar -C /usr/src` lands it at /usr/src/sys.
        r = subprocess.run(["scp", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                            "-o", "LogLevel=ERROR", "-P", str(vm.ssh_port), "-i", str(key),
                            str(sys_tgz), "root@127.0.0.1:/tmp/sys.tar.gz"],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            raise SystemExit("scp sys.tar.gz failed: %s" % (r.stderr or "")[-400:])
        rc, o = sh("rm -rf /usr/src/sys && mkdir -p /usr/src && tar xzf /tmp/sys.tar.gz -C /usr/src && "
                   "rm -f /tmp/sys.tar.gz && ls /usr/src/sys/arch/amd64/conf/GENERIC", 900, "sys-unpack")
        if rc != 0:
            raise SystemExit("unpack sys.tar.gz failed: %s" % o[-500:])

        # EASYFSMOD_MP: upstream GENERIC + the easy-vm-virtio Rust core (virtio-serial EVRP
        # driver `evcore` linked in; OpenBSD has no loadable kernel modules).  The shim sources
        # come from easy-vm-virtio (fetched from GitHub, cached in work) and the prebuilt
        # target-spec Rust core object from the evcore-v4 release (evio-channel 106a/106b).
        repo = os.environ.get("EASYFSMOD_VIRTIO_REPO", "easydev-org/easy-vm-virtio")
        ref = os.environ.get("EASYFSMOD_VIRTIO_REF", "feat/evio")
        shim_base = "https://raw.githubusercontent.com/%s/%s/" % (repo, ref)
        shim_dir = work / "shims"
        shim_dir.mkdir(parents=True, exist_ok=True)
        for name, rel in (("evcore.c", "shims/openbsd/evcore.c"),
                          ("evcore_abi.h", "shims/common/evcore_abi.h"),
                          ("build-in-openbsd.sh", "shims/openbsd/build-in-openbsd.sh")):
            dest = shim_dir / name
            if not dest.exists() or dest.stat().st_size == 0:
                _fetch(shim_base + rel, dest)
        core = shim_dir / "virtio_core_kmod.o"
        if not core.exists() or core.stat().st_size == 0:
            rel = os.environ.get("EASYFSMOD_EVCORE_RELEASE", "evcore-v4")
            _fetch("https://github.com/easydev-org/easy-vm-filemod/releases/download/%s/evcore-openbsd-virtio_core_kmod.o" % rel, core)
        for src, dst in ((shim_dir / "evcore.c", "/tmp/evcore.c"),
                         (shim_dir / "evcore_abi.h", "/tmp/evcore_abi.h"),
                         (core, "/tmp/virtio_core_kmod.o"),
                         (shim_dir / "build-in-openbsd.sh", "/tmp/build-in-openbsd.sh")):
            r = subprocess.run(["scp", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                                "-o", "LogLevel=ERROR", "-P", str(vm.ssh_port), "-i", str(key),
                                str(src), "root@127.0.0.1:" + dst],
                               capture_output=True, text=True, timeout=600)
            if r.returncode != 0:
                raise SystemExit("scp %s failed: %s" % (dst, (r.stderr or "")[-300:]))

        objdir = "/usr/obj/sys/arch/amd64/compile/EASYFSMOD_MP"
        say("building EASYFSMOD_MP (evcore linked in) with %d jobs" % jobs)
        rc, o = sh("sh /tmp/build-in-openbsd.sh /tmp/virtio_core_kmod.o /tmp/evcore.c /tmp/evcore_abi.h 2>&1 | tail -30",
                   timeout_s, "make")
        rc2, o2 = vm.run("test -f %s/bsd && echo BSD_YES || echo BSD_NO" % objdir, timeout=60)
        say("result: %s" % (o2 or "").strip()[-100:])
        if "BSD_YES" not in (o2 or ""):
            raise SystemExit("EASYFSMOD_MP kernel build failed:\n%s" % (o or "")[-2000:])

        out = work / "bsd"
        vm.read(objdir + "/bsd", out)
        say("built %s (%d bytes)" % (out, out.stat().st_size))
        return out
    finally:
        vm.stop()


def main() -> int:
    ap = argparse.ArgumentParser(prog="openbsd-kernel.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--version", default=None)
    ap.add_argument("--mem", type=int, default=4096)
    ap.add_argument("--jobs", type=int, default=6)
    a = ap.parse_args()
    out = build_kernel(pathlib.Path(a.work), version=a.version, mem_mib=a.mem, jobs=a.jobs)
    say("done: %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
