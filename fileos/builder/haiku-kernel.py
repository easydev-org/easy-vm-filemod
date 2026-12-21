#!/usr/bin/env python3
"""Build the Haiku kernel (`kernel_x86_64`) from source in anyvm's Haiku builder VM.

Haiku's kernel is a C++ Jam target (src/system/kernel/Jamfile: `kernel_x86_64`).  We boot
anyvm's haiku-r1beta6 builder image (ships gcc 13.3 + jam + git), check out Haiku's r1beta5
branch at the last pre-beta5 commit (d82ab106, 2024-09-12), and run `jam kernel_x86_64`.

The builder image has no `gcc_syslibs_devel` package (needed for the kernel's libsupc++-kernel.a
and libgcc-kernel.a) and /boot/system is read-only, so the script patches the Jam rules to
pick up the compiler's own headers, extracts libsupc++-kernel.a from the upstream 15.3 package
we ship in the work dir, and builds.  The result is `work/haiku-kernel_x86_64`.

Measured: ~4 minutes for a clean kernel build on 4 vCPUs.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys

REPO = "https://github.com/haiku/haiku"
REV = os.environ.get("HAIKU_SRC_REV", "d82ab10606e61dbd2d41ace9c8108778e9180134")
ANYVM_REPO = os.environ.get("ANYVM_HAIKU_REPO", "anyvm-org/haiku-builder")
ANYVM_TAG = os.environ.get("ANYVM_HAIKU_TAG", "v2.0.3")
RELEASE = os.environ.get("HAIKU_RELEASE", "r1beta6")


def say(msg: str) -> None:
    print("haiku-kernel: %s" % msg, flush=True)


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
    key = _fetch("%s/haiku-%s-host.id_rsa" % (base, RELEASE), work / "haiku-host.id_rsa")
    os.chmod(key, 0o600)
    qcow2 = work / "haiku.qcow2"
    if not qcow2.exists():
        zst = _fetch("%s/haiku-%s.qcow2.zst" % (base, RELEASE), work / "haiku.qcow2.zst")
        say("decompressing %s" % zst.name)
        r = subprocess.run(["zstd", "-d", "-q", "-f", str(zst), "-o", str(qcow2)])
        if r.returncode != 0:
            raise SystemExit("zstd decompress failed")
        zst.unlink(missing_ok=True)
    return qcow2, key


PATCH_HEADERS = r'''
p="build/jam/ArchitectureRules"
s=open(p).read()
inc=" -isystem /boot/system/develop/tools/lib/gcc/x86_64-unknown-haiku/13.3.0/include -isystem /boot/system/develop/tools/lib/gcc/x86_64-unknown-haiku/13.3.0/include-fixed"
cxxinc=" -isystem /boot/system/develop/tools/lib/gcc/x86_64-unknown-haiku/13.3.0/include/c++ -isystem /boot/system/develop/tools/lib/gcc/x86_64-unknown-haiku/13.3.0/include/c++/x86_64-unknown-haiku"
if "include-fixed" not in s:
    s=s.replace("HAIKU_CCFLAGS_$(architecture) += $(ccBaseFlags) -nostdinc ;",
                "HAIKU_CCFLAGS_$(architecture) += $(ccBaseFlags) -nostdinc"+inc+" ;")
    s=s.replace("HAIKU_C++FLAGS_$(architecture) += $(ccBaseFlags) -nostdinc ;",
                "HAIKU_C++FLAGS_$(architecture) += $(ccBaseFlags) -nostdinc"+inc+cxxinc+" ;")
    open(p,"w").write(s)
print("headers patched")
'''

PATCH_LIBS = r'''
p="build/jam/SystemLibraryRules"
s=open(p).read()
oldsupc=["""		return [
			BuildFeatureAttribute QUALIFIED $(TARGET_KERNEL_ARCH):gcc_syslibs_devel
				: libsupc++-kernel.a : $(flags)
		] ;""","""		return [
			BuildFeatureAttribute gcc_syslibs_devel
				: libsupc++-kernel.a : $(flags)
		] ;"""]
for o in oldsupc:
    if o in s:
        s=s.replace(o, "		return /boot/home/libsupc++-kernel.a ;")
old2="""		return [
			BuildFeatureAttribute QUALIFIED $(TARGET_KERNEL_ARCH):gcc_syslibs_devel
				: libgcc-kernel.a : $(flags)
		] ;"""
if old2 in s:
    s=s.replace(old2, "		return /boot/system/develop/tools/lib/gcc/x86_64-unknown-haiku/13.3.0/libgcc-kernel.a ;")
open(p,"w").write(s)
print("libs patched")
'''


LIBSUPC_HPKG = ("https://haikuports-repository.cdn.haiku-os.org/master/x86_64/current/packages/"
                "gcc_syslibs_devel-15.3.0_2026_10_11-2-x86_64.hpkg")


def _extract_libsupc(work: pathlib.Path, out: pathlib.Path) -> None:
    """Pull `libsupc++-kernel.a` out of the upstream gcc_syslibs_devel hpkg.

    The hpkg is an hpkr: a zstd stream whose payload is a package image.  The static archive
    is the one ~360 KB ar archive that defines __cxa_throw (the kernel's libsupc++-kernel.a).
    """
    import re
    import subprocess
    hpkg = work / "gcc_syslibs_devel.hpkg"
    if not hpkg.exists():
        _fetch(LIBSUPC_HPKG, hpkg)
    raw = hpkg.read_bytes()
    i = raw.find(b"\x28\xb5\x2f\xfd")
    if i < 0:
        raise SystemExit("no zstd payload in %s" % hpkg)
    # the hpkg has trailing metadata after the zstd frames; decode frames until EOF
    data = subprocess.run(["zstd", "-dc", "--no-check"], input=raw[i:],
                          capture_output=True).stdout
    offs = [m.start() for m in re.finditer(rb"!<arch>\n", data)]
    for n, o in enumerate(offs):
        end = offs[n + 1] if n + 1 < len(offs) else len(data)
        seg = data[o:end]
        if 300_000 < len(seg) < 500_000 and b"__cxa_throw" in seg and b"_Znwm" in seg:
            out.write_bytes(seg)
            say("extracted %s (%d bytes)" % (out.name, len(seg)))
            return
    raise SystemExit("libsupc++-kernel.a not found in %s" % hpkg)



def build_kernel(work: pathlib.Path, *, mem_mib: int = 4096, jobs: int = 4,
                 timeout_s: int = 3600) -> pathlib.Path:
    from fileos.builder.anyvmvm import SshVM  # noqa: E402

    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    qcow2, key = _anyvm_image(work)
    libsupc = work / "libsupc++-kernel.a"
    if not libsupc.exists():
        _extract_libsupc(work, libsupc)
    vm = SshVM(work / "vm", qcow2, key, mem_mib=mem_mib, smp=jobs, user="user",
               machine="pc,accel=kvm,hpet=off,smm=off,graphics=off,vmport=off,usb=on",
               cpu="host,kvm=on,l3-cache=on,+hypervisor,migratable=no,+invtsc,pmu=off",
               disk_if="ide", nic="e1000",
               ssh_port=int(os.environ.get("EASYFSMOD_SSH_PORT", "11024")), boot_timeout=600)
    try:
        vm.start()
        say("guest booted (Haiku %s builder image)" % RELEASE)
        for name, text in (("patch_headers.py", PATCH_HEADERS), ("patch_libs.py", PATCH_LIBS)):
            (work / name).write_text(text)
            vm.write(work / name, "/boot/home/" + name)
        vm.write(libsupc, "/boot/home/libsupc++-kernel.a")

        def sh(cmd: str, t: float = 600, tag: str = "") -> tuple[int, str]:
            rc, o = vm.run(cmd, timeout=t)
            say("[%s] rc=%d %s" % (tag, rc, (o or "").strip()[-300:]))
            return rc, o or ""

        rc, o = sh("uname -a", 60, "ident")
        if rc != 0:
            raise SystemExit("guest shell failed: %s" % o[-400:])
        # source tarball (git archive of the pinned revision) uploaded from the host cache
        src_tgz = work / "haiku-src.tar.gz"
        if not src_tgz.exists():
            raise SystemExit("missing %s (git archive of %s)" % (src_tgz, REV))
        vm.write(src_tgz, "/boot/home/haiku-src.tar.gz")
        rc, o = sh("rm -rf /boot/home/haiku-src && mkdir -p /boot/home/haiku-src && "
                   "cd /boot/home/haiku-src && tar xzf ../haiku-src.tar.gz && "
                   "rm -f ../haiku-src.tar.gz && "
                   "if [ ! -f Jamfile ]; then d=$(dirname $(find . -maxdepth 2 -name Jamfile | head -1)); "
                   "mv \"$d\"/* . && rm -rf \"$d\"; fi; ls Jamfile", 600, "unpack")
        if rc != 0:
            raise SystemExit("unpack failed: %s" % o[-500:])
        rc, o = sh("cd /boot/home/haiku-src && python3 /boot/home/patch_headers.py && "
                   "python3 /boot/home/patch_libs.py && ./configure --no-downloads 2>&1 | tail -3",
                   300, "configure")
        if rc != 0:
            raise SystemExit("configure failed: %s" % o[-500:])
        say("building kernel_x86_64 with %d jobs" % jobs)
        # ResComp1 writes into these generated dirs; on this image the first jam pass fails
        # unless they already exist.
        rc, o = sh("cd /boot/home/haiku-src && mkdir -p "
                   "generated/objects/haiku/x86_64/common/data/mime_db "
                   "generated/objects/common/data/mime_db/application "
                   "generated/objects/haiku/x86_64/common/system/kernel && "
                   "LIBRARY_PATH=/boot/system/lib HAIKU_REVISION=%s "
                   "jam -j%d -q kernel_x86_64 > /tmp/jam.log 2>&1; echo jamrc=$?; "
                   "grep -c '^\\.\\.\\.failed' /tmp/jam.log; tail -4 /tmp/jam.log"
                   % (os.environ.get("HAIKU_REVISION", "hrev57937+113"), jobs),
                   timeout_s, "jam")
        kobj = "generated/objects/haiku/x86_64/release/system/kernel/kernel_x86_64"
        rc2, o2 = vm.run("test -s /boot/home/haiku-src/%s && echo KERN_YES || echo KERN_NO" % kobj,
                         timeout=60)
        say("result: %s" % (o2 or "").strip()[-100:])
        if "KERN_YES" not in (o2 or ""):
            raise SystemExit("kernel build failed:\n%s" % (o or "")[-2000:])
        out = work / "haiku-kernel_x86_64"
        vm.read("/boot/home/haiku-src/" + kobj, out)
        say("built %s (%d bytes)" % (out, out.stat().st_size))
        return out
    finally:
        vm.stop()


def main() -> int:
    ap = argparse.ArgumentParser(prog="haiku-kernel.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--mem", type=int, default=4096)
    ap.add_argument("--jobs", type=int, default=4)
    a = ap.parse_args()
    out = build_kernel(pathlib.Path(a.work), mem_mib=a.mem, jobs=a.jobs)
    say("done: %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
