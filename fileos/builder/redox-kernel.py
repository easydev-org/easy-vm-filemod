#!/usr/bin/env python3
"""Build the Redox OS 0.9.0 kernel from source (full default kernel).

The Redox kernel is a Rust crate (gitlab.redox-os.org/redox-os/kernel).  Redox 0.9.0 was
released 2024-09-07; the matching kernel revision is 9673fa26 (2024-09-08, the 0.9.0 branch
head) with its pinned Rust toolchain nightly-2024-05-11 (see the redox repo's
rust-toolchain.toml at tag 0.9.0).

The build is done with `cargo rustc --release -Z build-std=core,alloc` against the kernel's own
target spec (targets/x86_64-unknown-kernel.json), then `objcopy --strip-debug` to produce the
`kernel` file Redox's bootloader loads from /boot/kernel.

Only the x86_64 target is built; the aarch64-only `fdt` git dependency is removed from the
manifest/lock so the x86_64 build needs no network access to gitlab.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys

REPO = "https://gitlab.redox-os.org/redox-os/kernel.git"
REV = os.environ.get("REDOX_KERNEL_REV", "9673fa26b6c03f422eb095012a77282c0c0ac9a2")
TOOLCHAIN = os.environ.get("REDOX_KERNEL_TOOLCHAIN", "nightly-2024-05-11")


def say(msg: str) -> None:
    print("redox-kernel: %s" % msg, flush=True)


def run(argv: list[str], *, cwd: pathlib.Path | None = None, step: str, env: dict | None = None,
        capture: bool = False) -> subprocess.CompletedProcess:
    say("$ %s" % " ".join(argv[:6]))
    r = subprocess.run(argv, cwd=str(cwd) if cwd else None, env=env,
                       capture_output=capture, text=True)
    if r.returncode != 0:
        out = ((r.stdout or "") + (r.stderr or "")) if capture else ""
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, out[-2000:]))
    return r


def build_kernel(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    work.mkdir(parents=True, exist_ok=True)
    src = work / "redox-kernel-src"
    if not (src / "Cargo.toml").exists():
        if src.exists():
            shutil.rmtree(src)
        run(["git", "clone", "-q", REPO, str(src)], step="git clone kernel")
        run(["git", "checkout", "-q", REV], cwd=src, step="git checkout")
        run(["git", "submodule", "update", "--init", "--recursive", "--depth", "1"], cwd=src,
            step="git submodules")
    # x86_64 build does not need the aarch64-only fdt git dependency (and gitlab returns 401
    # for anonymous fetches of that fork); drop it from the manifest and lockfile.
    ct = src / "Cargo.toml"
    text = ct.read_text()
    if "rosehuds/fdt" in text:
        lines = [l for l in text.splitlines(keepends=True) if "rosehuds/fdt" not in l]
        ct.write_text("".join(lines))
    lock = src / "Cargo.lock"
    if lock.exists():
        import re
        lt = lock.read_text()
        lt = re.sub(r'\[\[package\]\]\nname = "fdt"\n.*?\n\n', "", lt, flags=re.S)
        lt = lt.replace(' "fdt",\n', "")
        lock.write_text(lt)

    env = dict(os.environ)
    env["PATH"] = os.path.expanduser("~/.cargo/bin") + ":" + env.get("PATH", "")
    env["RUST_TARGET_PATH"] = str(src / "targets")
    # make sure the pinned toolchain + rust-src are present
    subprocess.run(["rustup", "toolchain", "install", TOOLCHAIN, "--profile", "minimal",
                    "--component", "rust-src"], env=env, capture_output=True)
    cfg = src / "config.toml"
    if not cfg.exists() and (src / "config.toml.example").exists():
        shutil.copy2(src / "config.toml.example", cfg)
    jobs = str(os.cpu_count() or 4)
    out_all = work / "redox-kernel.all"
    run(["rustup", "run", TOOLCHAIN, "cargo", "rustc", "--bin", "kernel",
         "--target", "targets/x86_64-unknown-kernel.json", "--release",
         "-Z", "build-std=core,alloc", "--jobs", jobs, "--",
         "-C", "link-arg=-T", "-Clink-arg=linkers/x86_64.ld",
         "-C", "link-arg=-z", "-Clink-arg=max-page-size=0x1000",
         "--emit", "link=%s" % out_all], cwd=src, step="cargo rustc kernel", env=env,
        capture=True)
    out = work / "redox-kernel"
    run(["objcopy", "--strip-debug", str(out_all), str(out)], step="objcopy --strip-debug")
    say("built %s (%d bytes)" % (out, out.stat().st_size))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(prog="redox-kernel.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    out = build_kernel(pathlib.Path(a.work))
    say("done: %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
