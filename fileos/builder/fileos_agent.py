"""Fetch the FileOS Rust agent (`easy-hypervisor-agent`) and its runtime libs from the
`agents-v1` release of easydev-org/easy-vm-filemod.

Every FileOS appliance runs the Rust reverse-channel agent (protobuf v2) that dials
`10.0.2.2:47590`; the binaries are published once as release assets (built by
easydev-org/easy-hypervisor-agent's CI) so the disk builders only download them.
"""
from __future__ import annotations

import os
import pathlib
import shutil
import time
import urllib.request

RELEASE_TAG = os.environ.get("EASYFSMOD_AGENT_RELEASE", "agents-v1")
BASE = ("https://github.com/easydev-org/easy-vm-filemod/releases/download/%s/" % RELEASE_TAG)
ASSETS = {
    "linux": "easy-hypervisor-agent-linux-amd64",
    "netbsd": "easy-hypervisor-agent-netbsd-amd64",
    # OpenBSD 8.0 (libc 104 / libc++abi 10): built inside the OpenBSD 8.0 builder VM; the 7.8
    # binary needs libc.so.102 which 8.0 does not ship.
    "openbsd": "easy-hypervisor-agent-openbsd8-amd64",
    "freebsd": "easy-hypervisor-agent-freebsd-amd64",
    "dragonfly": "easy-hypervisor-agent-dragonfly-amd64",
    "illumos": "easy-hypervisor-agent-illumos-amd64",
    "libc++abi.so.9.0": "libc++abi.so.9.0",
    "libgcc_s.so.1": "libgcc_s.so.1",
}

# easy-vm-virtio EVRP drivers (separate release tag).
EVCORE_RELEASE = os.environ.get("EASYFSMOD_EVCORE_RELEASE", "evcore-v1")
EVCORE_BASE = ("https://github.com/easydev-org/easy-vm-filemod/releases/download/%s/" % EVCORE_RELEASE)
EVCORE_ASSETS = {
    "linux": "evcore-linux-amd64.ko",
    "freebsd": "evcore-freebsd-amd64.ko",
    "netbsd": "evcore-netbsd-amd64.kmod",
    "dragonfly": "evcore-dragonfly-amd64.ko",
    "illumos": "evcore-illumos-amd64",
    # userspace/kernel-add-on providers for the from-empty-disk targets
    # redox 0.9 kernel (from kernels-v1) uses the 0.9 memory/iopl syscall API.
    "redox": "evcore-redox09-amd64",
    "haiku": "evcore-haiku-amd64",
    "darwin": "evcore-darwin-amd64",
}
# PureDarwin prelinked kernel (XNU + 91 kexts + evcore.kext) matching the minimal image.
PUREDARWIN_KERNEL_ASSET = "puredarwin-kernel-evrp.zst"


def fetch(work: pathlib.Path, name: str) -> pathlib.Path:
    """Download asset `name` (an OS key or a lib filename) into <work>, cached."""
    asset = ASSETS.get(name, name)
    dest = work / asset
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    work.mkdir(parents=True, exist_ok=True)
    url = BASE + asset
    print("fileos_agent: fetch %s" % url, flush=True)
    last = None
    for attempt in range(1, 6):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "easyfsmod"})
            with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
            dest.chmod(0o755)
            return dest
        except Exception as e:  # noqa: BLE001 - transient reset / proxy blip
            last = e
            print("fileos_agent: attempt %d failed: %r" % (attempt, str(e)[:120]), flush=True)
            time.sleep(3)
    dest.unlink(missing_ok=True)
    raise SystemExit("fileos_agent: could not fetch %s: %s" % (url, last))


def fetch_evcore_asset(work: pathlib.Path, name: str) -> pathlib.Path:
    """Download an extra asset from the `evcore-v1` release (e.g. the PureDarwin prelinked kernel)."""
    dest = work / name
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    seed = os.environ.get("EASYFSMOD_EVCORE_DIR", "")
    if seed and (pathlib.Path(seed) / name).is_file():
        work.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pathlib.Path(seed) / name, dest)
        return dest
    work.mkdir(parents=True, exist_ok=True)
    url = EVCORE_BASE + name
    print("fileos_agent: fetch %s" % url, flush=True)
    for attempt in range(1, 8):
        try:
            with urllib.request.urlopen(url, timeout=300) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
            return dest
        except Exception as e:  # noqa: BLE001
            print("fileos_agent: evcore asset retry %d: %s" % (attempt, e), flush=True)
            time.sleep(min(30, 3 * attempt))
    raise SystemExit("fileos_agent: could not fetch %s" % url)


def fetch_evcore(work: pathlib.Path, osname: str) -> pathlib.Path:
    """Download the evcore EVRP driver for `osname` into <work>, cached."""
    asset = EVCORE_ASSETS.get(osname)
    if asset is None:
        raise SystemExit("fileos_agent: no evcore driver for %s" % osname)
    dest = work / asset
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    seed = os.environ.get("EASYFSMOD_EVCORE_DIR", "")
    if seed and (pathlib.Path(seed) / asset).is_file():
        work.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pathlib.Path(seed) / asset, dest)
        return dest
    work.mkdir(parents=True, exist_ok=True)
    url = EVCORE_BASE + asset
    print("fileos_agent: fetch %s" % url, flush=True)
    for attempt in range(1, 8):
        try:
            with urllib.request.urlopen(url, timeout=180) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
            return dest
        except Exception as e:  # noqa: BLE001
            print("fileos_agent: evcore retry %d: %s" % (attempt, e), flush=True)
            time.sleep(min(30, 3 * attempt))
    raise SystemExit("fileos_agent: could not fetch %s" % url)
