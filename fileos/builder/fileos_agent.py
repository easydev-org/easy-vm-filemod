"""Fetch the FileOS EVRP driver (`evcore`, from easy-vm-virtio, release `evcore-v1`).

EVRP (`evcore`) is the only guest control channel in every appliance and from-empty-disk
image; the retired Rust reverse-channel agent is not fetched or injected anywhere.
"""
from __future__ import annotations

import os
import pathlib
import shutil
import time
import urllib.request

# easy-vm-virtio EVRP drivers (separate release tag).
EVCORE_RELEASE = os.environ.get("EASYFSMOD_EVCORE_RELEASE", "evcore-serial-v1")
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
