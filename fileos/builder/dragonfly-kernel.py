#!/usr/bin/env python3
"""easyfsmod — BUILD THE DRAGONFLY APPLIANCE KERNEL (`EASYFSMOD64`) FOR FileOS.

DragonFly has no PVH entry point; the appliance is firmware-booted (q35 + OVMF + the disk's own
`loader`). The kernel lives at `/boot/kernel/kernel`. Building it needs DragonFly's own gcc /
binutils, so this script runs the compile inside anyvm.org's published
`dragonflybsd-6.4.2.qcow2.zst` builder VM and adds the DragonFly source + prebuilt toolchain
(`dftoolchain.tar.gz`, `dftc2.tar.gz`) over SSH.

Steps:
  1. download anyvm's `dragonflybsd-<ver>.qcow2.zst` (+ its host SSH key) and decompress
  2. download DragonFly's source tarball (`v<ver>.tar.gz`) and the two toolchain tarballs
  3. boot the qcow2 under q35/KVM, SSH in as root, unpack source into `/usr/src` and toolchains into `/`
  4. apply the build fixes MEASURED to be needed on the slim builder image:
       - chmod +x the unpacked gcc/binutils binaries (the tarballs keep non-exec modes)
       - `/usr/bin/{as,ld,nm}` from the toolchain (the image's legacy binutils wrappers misbehave)
       - drop `-pipe` from kern.pre.mk / kmod.mk / sys.mk (GCC 8 cannot pipe to the old as)
       - `-fno-use-linker-plugin` on `hack.So` and `SYSTEM_LD` (no LTO plugin in the toolchain)
  5. `config EASYFSMOD64` + `make depend` + `make genassym.o assym.s` + `make` in /usr/obj/...
  6. export `kernel.stripped` (fallback `kernel`) as `work/kernel`

The config is `dragonfly-appliance.conf` (X86_64_GENERIC with VM-irrelevant drivers commented out:
RAID/SCSI cards, WiFi, FireWire, AGP, sensors, PCCARD, physical NICs, sound).

MEASURED on 2026-12-18 with DragonFly 6.4.2 (anyvm v2.0.8): ~6 minutes on KVM; result is
`DragonFly 6.4-RELEASE #0 ...` (8,898,976 bytes). The `modules` sub-target fails at the end
(missing module bits on the builder image); the kernel itself is already linked and stripped, so
that failure is ignored.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))
KERNEL_CONF = "EASYFSMOD64"
KERNEL_CONF_SOURCE = HERE / "dragonfly-appliance.conf"
DFLY_VERSION = os.environ.get("DRAGONFLY_VERSION", "6.4.2")
ANYVM_REPO = os.environ.get("ANYVM_DRAGONFLY_REPO", "anyvm-org/dragonflybsd-builder")
ANYVM_TAG = os.environ.get("ANYVM_DRAGONFLY_TAG", "v2.0.8")
# The avalon.dragonflybsd.org toolchain directory is 404 since 2026; the same tarballs are pinned
# as assets of our `kernel-deps-v1` release (md5: bdb67c4d... / c6d9c57b...).
TOOLCHAIN_URLS = {
    "dftoolchain.tar.gz": os.environ.get(
        "EASYFSMOD_DFLY_DFTOOLCHAIN_URL",
        "https://github.com/easydev-org/easy-vm-filemod/releases/download/kernel-deps-v1/dftoolchain.tar.gz"),
    "dftc2.tar.gz": os.environ.get(
        "EASYFSMOD_DFLY_DFTC2_URL",
        "https://github.com/easydev-org/easy-vm-filemod/releases/download/kernel-deps-v1/dftc2.tar.gz"),
}


def say(msg: str) -> None:
    print("dragonfly-kernel: %s" % msg, flush=True)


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
    base = "https://github.com/%s/releases/download/%s" % (ANYVM_REPO, ANYVM_TAG)
    key = _fetch("%s/dragonflybsd-%s-host.id_rsa" % (base, version),
                 work / ("dragonflybsd-%s-host.id_rsa" % version))
    os.chmod(key, 0o600)
    qcow2 = work / ("dragonflybsd-%s.qcow2" % version)
    if not qcow2.exists():
        zst = _fetch("%s/dragonflybsd-%s.qcow2.zst" % (base, version),
                     work / ("dragonflybsd-%s.qcow2.zst" % version))
        say("decompressing %s" % zst.name)
        r = subprocess.run(["zstd", "-d", "-q", "-f", str(zst), "-o", str(qcow2)])
        if r.returncode != 0:
            raise SystemExit("zstd decompress failed")
        zst.unlink(missing_ok=True)
    return qcow2, key


def _scp(port: int, key: pathlib.Path, src: pathlib.Path, remote: str) -> None:
    r = subprocess.run(["scp", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                        "-o", "LogLevel=ERROR", "-P", str(port), "-i", str(key),
                        str(src), "root@127.0.0.1:" + remote],
                       capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise SystemExit("scp %s failed: %s" % (src, (r.stderr or "")[-400:]))


def build_kernel(work: pathlib.Path, *, version: str | None = None, src_tgz: pathlib.Path | None = None,
                 mem_mib: int = 4096, jobs: int = 4, timeout_s: int = 5400) -> pathlib.Path:
    from fileos.builder.anyvmvm import SshVM  # noqa: E402

    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    ver = version or DFLY_VERSION

    qcow2, key = _anyvm_image(work, ver)
    src = pathlib.Path(src_tgz) if src_tgz else _fetch(
        "https://github.com/DragonFlyBSD/DragonFlyBSD/archive/refs/tags/v%s.tar.gz" % ver,
        work / "dfly-src.tar.gz")
    tc = {name: _fetch(url, work / name) for name, url in TOOLCHAIN_URLS.items()}
    if not KERNEL_CONF_SOURCE.exists():
        raise SystemExit("missing kernel config %s" % KERNEL_CONF_SOURCE)

    port = int(os.environ.get("EASYFSMOD_SSH_PORT", "11023"))
    # anyvm's dragonflybsd-6.4.2 profile: IDE disk, 8 vCPUs, Broadwell-v4 (+invtsc, pmu=off).
    vm = SshVM(work / "vm", qcow2, key, mem_mib=mem_mib, smp=8, ssh_port=port, boot_timeout=600,
               disk_if="ide", cpu="Broadwell-v4,+hypervisor,+invtsc,pmu=off")
    try:
        vm.start()
        say("guest booted (DragonFly %s builder image)" % ver)

        def sh(cmd: str, t: float = 600, tag: str = "") -> tuple[int, str]:
            try:
                rc, o = vm.run(cmd, timeout=t)
            except Exception as e:  # noqa: BLE001
                say("[%s] EXC %r" % (tag, str(e)[:200]))
                return 1, ""
            say("[%s] rc=%d %s" % (tag, rc, (o or "").strip()[-300:]))
            return rc, o

        rc, o = sh("uname -a; df -h / | tail -1", 60, "ident")
        if rc != 0:
            raise SystemExit("guest shell failed: %s" % o[-400:])

        _scp(port, key, src, "/tmp/dfly-src.tar.gz")
        for name, path in tc.items():
            _scp(port, key, path, "/tmp/" + name)
        _scp(port, key, KERNEL_CONF_SOURCE, "/tmp/%s.conf" % KERNEL_CONF)

        sh("rm -rf /usr/src && mkdir -p /usr/src && "
           "tar xzf /tmp/dfly-src.tar.gz -C /usr/src --strip-components=1 && "
           "ls /usr/src/sys/config/X86_64_GENERIC", 1200, "src-unpack")
        sh("cd / && tar xzf /tmp/dftoolchain.tar.gz 2>&1 | tail -1; tar xzf /tmp/dftc2.tar.gz 2>&1 | tail -1; "
           "chmod -R u+rwX,go+rX /usr/libexec/gcc47 /usr/libexec/gcc80 /usr/libexec/binutils227 "
           "/usr/libexec/binutils234 /usr/lib/gcc47 /usr/lib/gcc80 2>&1; "
           "chmod +x /usr/libexec/gcc80/* /usr/libexec/gcc47/* /usr/libexec/binutils234/elf/* "
           "/usr/libexec/binutils227/elf/* 2>/dev/null; "
           "cp -f /usr/libexec/binutils234/elf/as /usr/bin/as; "
           "cp -f /usr/libexec/binutils234/elf/ld.bfd /usr/bin/ld; "
           "cp -f /usr/libexec/binutils227/elf/nm /usr/bin/nm; "
           "chmod +x /usr/bin/as /usr/bin/ld /usr/bin/nm /usr/bin/cc /usr/bin/gcc /usr/bin/c++ "
           "/usr/bin/g++ /usr/bin/cpp 2>/dev/null; "
           "/usr/bin/cc --version 2>&1 | head -1", 1200, "tc-unpack")
        sh("cd /usr/src && for f in sys/conf/kern.pre.mk sys/conf/kmod.mk share/mk/sys.mk; do "
           "sed -i '' 's/-pipe //g; s/ -pipe//g' $f; done; "
           "sed 's|shared -nostdlib hack.c|shared -nostdlib -fno-use-linker-plugin hack.c|' "
           "sys/conf/kern.post.mk > /tmp/kp && mv /tmp/kp sys/conf/kern.post.mk; "
           "sed 's|SYSTEM_LD= @${CC} -nostdlib|SYSTEM_LD= @${CC} -fno-use-linker-plugin -nostdlib|' "
           "sys/conf/kern.pre.mk > /tmp/kr && mv /tmp/kr sys/conf/kern.pre.mk; "
           "grep -c pipe sys/conf/kern.pre.mk sys/conf/kmod.mk share/mk/sys.mk", 120, "fixmk")
        sh("cp /tmp/%s.conf /usr/src/sys/config/%s && grep -n ident /usr/src/sys/config/%s"
           % (KERNEL_CONF, KERNEL_CONF, KERNEL_CONF), 60, "conf")
        sh("rm -rf /usr/obj/usr/src/sys/%s; mkdir -p /usr/obj/usr/src/sys/%s; "
           "cd /usr/src/sys/config && config -d /usr/obj/usr/src/sys/%s %s 2>&1 | tail -3"
           % (KERNEL_CONF, KERNEL_CONF, KERNEL_CONF, KERNEL_CONF), 120, "config")
        # Run the build SYNCHRONOUSLY over SSH with a long timeout (detached `&` held the ssh
        # channel open and timed out the launch step in CI).
        say("building %s with %d jobs (this takes a few minutes)" % (KERNEL_CONF, jobs))
        rc, o = sh("cd /usr/obj/usr/src/sys/%s && (make -j1 WERROR= KERNEL=kernel depend; "
                   "make -j1 WERROR= genassym.o assym.s; make -j%d WERROR= KERNEL=kernel) 2>&1 | tail -30"
                   % (KERNEL_CONF, jobs), timeout_s, "make")
        rc2, o2 = vm.run("test -s /usr/obj/usr/src/sys/%s/kernel.stripped && echo KERN_YES || echo KERN_NO"
                         % KERNEL_CONF, timeout=60)
        say("result: %s" % (o2 or "").strip()[-100:])
        if "KERN_YES" not in (o2 or ""):
            raise SystemExit("kernel build failed:\n%s" % (o or "")[-2000:])

        out = work / "kernel"
        vm.read("/usr/obj/usr/src/sys/%s/kernel.stripped" % KERNEL_CONF, out)
        say("built %s (%d bytes)" % (out, out.stat().st_size))

        # --- 7. the FULL kernel: upstream X86_64_GENERIC (default config, unmodified) ----
        say("building X86_64_GENERIC (full default kernel)")
        sh("rm -rf /usr/obj/usr/src/sys/X86_64_GENERIC; mkdir -p /usr/obj/usr/src/sys/X86_64_GENERIC; "
           "cd /usr/src/sys/config && config -d /usr/obj/usr/src/sys/X86_64_GENERIC X86_64_GENERIC 2>&1 | tail -3",
           120, "config-generic")
        rc, o = sh("cd /usr/obj/usr/src/sys/X86_64_GENERIC && (make -j1 WERROR= KERNEL=kernel NO_MODULES=yes depend; "
                   "make -j1 WERROR= genassym.o assym.s; make -j%d WERROR= KERNEL=kernel NO_MODULES=yes) 2>&1 | tail -30"
                   % jobs, timeout_s, "make-generic")
        rc2, o2 = vm.run("test -s /usr/obj/usr/src/sys/X86_64_GENERIC/kernel.stripped && echo KERN_YES || "
                         "(test -s /usr/obj/usr/src/sys/X86_64_GENERIC/kernel && echo KERN_YES || echo KERN_NO)",
                         timeout=60)
        if "KERN_YES" not in (o2 or ""):
            raise SystemExit("X86_64_GENERIC kernel build failed:\n%s" % (o or "")[-2000:])
        gout = work / "kernel-generic"
        rk = vm.run("test -s /usr/obj/usr/src/sys/X86_64_GENERIC/kernel.stripped && "
                    "echo kernel.stripped || echo kernel", timeout=60)
        vm.read("/usr/obj/usr/src/sys/X86_64_GENERIC/" + (rk[1].strip() or "kernel"), gout)
        say("built %s (%d bytes)" % (gout, gout.stat().st_size))
        return out
    finally:
        vm.stop()


def main() -> int:
    ap = argparse.ArgumentParser(prog="dragonfly-kernel.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--version", default=None)
    ap.add_argument("--src", default=None, help="local DragonFly source tarball")
    ap.add_argument("--mem", type=int, default=4096)
    ap.add_argument("--jobs", type=int, default=4)
    a = ap.parse_args()
    out = build_kernel(pathlib.Path(a.work), version=a.version, src_tgz=a.src,
                       mem_mib=a.mem, jobs=a.jobs)
    say("done: %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
