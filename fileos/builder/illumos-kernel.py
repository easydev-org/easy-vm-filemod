#!/usr/bin/env python3
"""easyfsmod — BUILD THE ILLUMOS APPLIANCE KERNEL (`unix`) FOR FileOS.

illumos (OmniOS r151060) has no PVH entry point: the appliance boots via q35 + OVMF from its own
disk. The kernel is `/platform/i86pc/kernel/amd64/unix` and is built from the OmniOS illumos
source (`omniosorg/illumos-omnios`, branch `r151060`) with the ON build system (`bldenv`/`dmake`).

The build runs inside anyvm.org's published `omnios-r151060-build` builder VM (it ships gcc 14 and
the pkg(1) package manager; we install `developer/build/onbld`, `developer/build-essential`,
`system/header`, `developer/gnu-binutils`, `developer/versioning/git` and clone the source).

Steps (all over SSH to the builder VM, root):
  1. boot anyvm `omnios-r151060-build.qcow2` (e1000 NIC, virtio disk, snapshot overlay)
  2. ensure networking (static 10.0.2.15/24 via vioif0, gw 10.0.2.2, dns 10.0.2.3)
  3. `pkg install ...` + `git clone --depth 1 -b r151060 illumos-omnios`
  4. write the build env (`/build/ws/on.env`): gcc14 primary, no shadow compilers, no smatch,
     no closed binaries, `NIGHTLY_OPTIONS='-nCDAmr'`
  5. `bldenv -d on.env 'cd $SRC/tools && dmake install'`   (build tools into proto/)
  6. generate `ql_fw_table.c` (the dmake FWTABLE rule is fragile in non-interactive shells)
  7. `bldenv -d on.env 'cd $SRC/uts && dmake install'`    (the kernel + modules)
  8. scp `proto/root_i386/platform/i86pc/kernel/amd64/unix` back as `work/unix`

MEASURED on 2026-12-12 in the OmniOS r151060-build VM: ~25 minutes for the uts build with 6 jobs,
result `SunOS ... 5.11 illumos-omnios r151060-0-g3895157f`, 2,640,968 bytes.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))

ANYVM_REPO = os.environ.get("ANYVM_OMNIOS_REPO", "anyvm-org/omnios-builder")
ANYVM_TAG = os.environ.get("ANYVM_OMNIOS_TAG", "v2.1.4")
RELEASE = os.environ.get("OMNIOS_RELEASE", "r151060-build")
BRANCH = os.environ.get("ILLUMOS_BRANCH", "r151060")
PKGS = ("developer/build-essential system/header developer/gnu-binutils "
        "developer/build/onbld developer/versioning/git")


def say(msg: str) -> None:
    print("illumos-kernel: %s" % msg, flush=True)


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
    key = _fetch("%s/omnios-%s-host.id_rsa" % (base, RELEASE),
                 work / ("omnios-%s-host.id_rsa" % RELEASE))
    os.chmod(key, 0o600)
    qcow2 = work / ("omnios-%s.qcow2" % RELEASE)
    if not qcow2.exists():
        zst = _fetch("%s/omnios-%s.qcow2.zst" % (base, RELEASE),
                     work / ("omnios-%s.qcow2.zst" % RELEASE))
        say("decompressing %s" % zst.name)
        r = subprocess.run(["zstd", "-d", "-q", "-f", str(zst), "-o", str(qcow2)])
        if r.returncode != 0:
            raise SystemExit("zstd decompress failed")
        zst.unlink(missing_ok=True)
    return qcow2, key


def build_kernel(work: pathlib.Path, *, mem_mib: int = 6144, jobs: int = 6,
                 timeout_s: int = 7200) -> pathlib.Path:
    from fileos.builder.anyvmvm import SshVM  # noqa: E402

    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    qcow2, key = _anyvm_image(work)

    port = int(os.environ.get("EASYFSMOD_SSH_PORT", "11025"))
    vm = SshVM(work / "vm", qcow2, key, mem_mib=mem_mib, smp=8, ssh_port=port, boot_timeout=900,
               machine="pc,accel=kvm,hpet=off,smm=off,graphics=on,vmport=off,usb=on",
               cpu="Broadwell-v4,+hypervisor,+invtsc,pmu=off",
               disk_if="virtio", nic="e1000")
    try:
        vm.start()
        say("guest booted (OmniOS %s builder image)" % RELEASE)

        def sh(cmd: str, t: float = 900, tag: str = "") -> tuple[int, str]:
            try:
                rc, o = vm.run(cmd, timeout=t)
            except subprocess.TimeoutExpired:
                say("[%s] TIMEOUT after %ss" % (tag, t))
                return 1, ""
            say("[%s] rc=%d %s" % (tag, rc, (o or "").strip()[-300:]))
            return rc, o or ""

        # --- 1. network: static IPv4 on vioif0 + resolver -------------------------------
        # anyvm's omnios profile already DHCPs e1000g1 on 192.168.122.0/24. The slirp DNS server is
        # 192.168.122.3 (192.168.122.1 is the gateway and does not answer ping).
        sh("echo 'nameserver 192.168.122.3' > /etc/resolv.conf; "
           "ipadm show-addr 2>&1 | grep -E 'e1000g|vioif' ; "
           "getent hosts github.com 2>&1 | head -2", 120, "net")
        rc, o = sh("getent hosts github.com 2>&1 | head -2; ping -c1 github.com 2>&1 | tail -1", 120, "net-test")
        if "github.com" not in (o or ""):
            sh("echo 'nameserver 192.168.122.3' > /etc/resolv.conf; "
               "route -p add default 192.168.122.2 2>&1 || route add default 192.168.122.2 2>&1; "
               "getent hosts github.com 2>&1 | head -2; ping -c1 github.com 2>&1 | tail -1", 120, "net-fix")

        # --- 2. build packages + source --------------------------------------------------
        sh("(pkg install --accept --licenses %s > /var/tmp/pi.log 2>&1; echo EXIT=$? >> /var/tmp/pi.log); "
           "tail -2 /var/tmp/pi.log; which git nightly dmake 2>&1" % PKGS, 1800, "pkg")
        sh("mkdir -p /build/ws && cd /build/ws && rm -rf illumos-omnios && "
           "git clone --depth 1 -b %s https://github.com/omniosorg/illumos-omnios.git illumos-omnios 2>&1 | tail -2; "
           "ls /build/ws/illumos-omnios/usr/src/uts/i86pc | head -3; du -sh /build/ws/illumos-omnios" % BRANCH,
           1800, "clone")

        # --- 3. build environment ---------------------------------------------------------
        W = "/build/ws/illumos-omnios"
        sh("cp %s/usr/src/tools/env/illumos.sh /build/ws/on.env && cat >> /build/ws/on.env <<'EOF'\n"
           "export GNUC_ROOT=/opt/gcc-14\n"
           "export PRIMARY_CC=gcc14,/opt/gcc-14/bin/gcc,gnu\n"
           "export PRIMARY_CCC=gcc14,/opt/gcc-14/bin/g++,gnu\n"
           "export SHADOW_CCS=\n"
           "export SHADOW_CCCS=\n"
           "export ENABLE_SMATCH=\n"
           "export ON_CLOSED_BINS=\n"
           "export NIGHTLY_OPTIONS='-nCDAmr'\n"
           "export DMAKE_MAX_JOBS=%d\n"
           "EOF\n"
           "/usr/bin/ksh93 -c '. /build/ws/on.env; echo SRC=$SRC; echo PRIMARY_CC=$PRIMARY_CC; echo GNUC_ROOT=$GNUC_ROOT'" % (W, jobs),
           60, "env")

        # --- 4. build tools (onbld) into proto/ --------------------------------------------
        sh("cd %s && PATH=/opt/onbld/bin:/opt/onbld/bin/i386:$PATH "
           "bldenv -d /build/ws/on.env 'cd $SRC/tools && dmake install' > /build/ws/tools.log 2>&1; "
           "echo TOOLS_EXIT=$?; tail -2 /build/ws/tools.log" % W, 2400, "tools")

        # --- 5. ql_fw_table.c (the FWTABLE dmake rule misbehaves in non-interactive shells) --
        sh("cd %s/usr/src/uts/common/io/fibre-channel/fca/qlc && rm -f ql_fw_table.c && "
           "echo '#include <ql_apps.h>' >> ql_fw_table.c && echo '#include <ql_api.h>' >> ql_fw_table.c && "
           "echo 'struct fw_table fw_table[] = {' >> ql_fw_table.c && "
           "grep FW_VERSION_STRING ql_fw_*.c | grep '#define' | sed 's/[0-9]\"/& },/' | sed 's/.*ql_fw_/{ 0x/' | "
           "sed 's/.c:#define/,/' | sed 's/FW_VERSION_STRING//' >> ql_fw_table.c && "
           "echo '{ 0, NULL }' >> ql_fw_table.c && echo '};' >> ql_fw_table.c && "
           "head -6 ql_fw_table.c" % W, 120, "fwtable")

        # --- 6. the kernel (uts) -----------------------------------------------------------
        # Run dmake SYNCHRONOUSLY over SSH with a long timeout (detached `&` held the ssh channel
        # open and timed out the launch step in CI).
        say("building the kernel with %d jobs (this takes ~10-25 minutes)" % jobs)
        rc, o = sh("cd %s && PATH=/opt/onbld/bin:/opt/onbld/bin/i386:$PATH "
                   "bldenv -d /build/ws/on.env \"cd \\$SRC/uts && dmake install\" > /build/ws/kern.log 2>&1; "
                   "echo KERN_EXIT=$?; tail -3 /build/ws/kern.log" % W, timeout_s, "make")
        rc2, o2 = vm.run("test -s %s/proto/root_i386/platform/i86pc/kernel/amd64/unix && echo KERN_YES || echo KERN_NO" % W,
                         timeout=60)
        say("result: %s" % (o2 or "").strip()[-100:])
        if "KERN_YES" not in (o2 or "") or "KERN_EXIT=0" not in (o or ""):
            rc3, o3 = vm.run("grep -nE 'Error|error:|\\*\\*\\*' /build/ws/kern.log | tail -20", timeout=60)
            raise SystemExit("illumos kernel build failed:\n%s\n%s" % ((o or "")[-1500:], (o3 or "")[-1000:]))

        out = work / "unix"
        vm.read("%s/proto/root_i386/platform/i86pc/kernel/amd64/unix" % W, out)
        say("built %s (%d bytes)" % (out, out.stat().st_size))
        return out
    finally:
        vm.stop()


def main() -> int:
    ap = argparse.ArgumentParser(prog="illumos-kernel.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--mem", type=int, default=6144)
    ap.add_argument("--jobs", type=int, default=6)
    a = ap.parse_args()
    out = build_kernel(pathlib.Path(a.work), mem_mib=a.mem, jobs=a.jobs)
    say("done: %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
