# easy-vm-filemod

Go libguestfs-style disk editor plus the FileOS appliance disk builders.

## Layout

- `cmd/vmfilemod` — CLI (edit/script/pull/info/eval/boot).
- `internal/agent` — easy-hypervisor-agent v2 client over the reverse TCP channel.
- `internal/qmp` — minimal QMP client (blockdev-add / device_add usb-storage / blockdev-del).
- `internal/vm` — QEMU launch (q35 + OVMF, `-cpu qemu64`), per-OS profile, hot-plug/detach.
- `internal/filemod` — `Editor` API: `Open`/`Mkfs`/`Mount`/`Ls`/`Read`/`Write`/`Chroot`/`Close`.
- `internal/oci` — pull appliance disks (`ghcr.io/easydev-org/easy-vm-filemod:disk-<os>`).
- `fileos/` — FileOS disk/kernel builders: 7 OS rootfs import, closure trimming, ESP/root disks,
  kernel build scripts, `fileos_trimdata/`, Go trimmer `fileos-trim/`.
- `.github/workflows/` — `e2e.yml`, `e2e-userland.yml`, `e2e-fileos.yml`, `e2e-scratch.yml`,
  `fileos-rebuild.yml`, `fileos-kernels.yml`, `publish-disks.yml`.

## From-scratch FileOS (10 OS)

`fileos/builder/fileos_scratch.py <os>` builds a disk for any of the 10 OSes: a 64 MiB
FAT ESP with a standalone bootloader + the OS kernel, and a read-only ISO9660 root partition.
The root contains only the self-written `fileos-userland` multicall binary (PID 1 + shell +
coreutils), the Rust `easy-hypervisor-agent`, and the OS's own runtime libs + a few `/etc`
device databases — no distro userland (no busybox/bash/dhclient). Writable paths are overlaid
with tmpfs at boot; the network stack is brought up by the self-written DHCP client (Linux/BSDs)
or the OS's own `ipadm`/`dhcpagent` driven by our init (illumos).

Per-OS boot layout:

| OS | ESP | extra | ISO root |
|---|---|---|---|
| linux | GRUB2 standalone + bzImage | — | Rock Ridge (`-R -J`) |
| freebsd | loader.efi + kernel | — | Rock Ridge |
| netbsd | bootx64.efi + /netbsd | — | Rock Ridge |
| openbsd | BOOTX64.EFI | — (OpenBSD disklabel embedded in the ISO9660 system area; GPT p2 is type A600, part `a`/`d` = ISO root, part `c` = whole disk); mfs template | Rock Ridge + long names (`-l`, `etc/boot.conf`) |
| dragonfly | loader.efi (as BOOTX64.EFI) + `/boot/{loader.conf,dloader.rc,defaults/*,kernel/{kernel,ehci.ko,xhci.ko}}` | — (loader runs directly from the FAT ESP; no UFS boot partition) | Rock Ridge |
| illumos | GRUB2 standalone (multiboot2 unix + boot_archive) | — | **Joliet** (hsfs NORRIP ignores Rock Ridge), hardlinked multicall applets, static `illumos-launcher` as /sbin/init |

Size optimization (all applied at build time in `fileos_scratch.py`): ELF executables/shared objects
are trimmed to their `PT_LOAD` segments (symbol/section tables removed; OpenBSD system libs are
kept intact because their loaders need section headers), content-duplicate files are hardlinked so
the ISO stores shared extents, illumos `boot_archive` hardlinks are deduplicated, illumos unused
shared libraries are pruned to the closure of the native tools our init runs, and the final raw
disk is compressed with `zstd --ultra -22 --long=27` (fast decompression; xz is not used).

Measured `.raw.zst` sizes: linux 11.76 MB, netbsd 2.69 MB, freebsd 7.18 MB, openbsd 6.48 MB,
dragonfly 3.80 MB, illumos 21.90 MB; redox ~2.7 MB, haiku ~5.5 MB, hurd ~364 MB, darwin ~64 MB.

Kernel images (FreeBSD/NetBSD/DragonFly) are stripped on the ESP/staging copy too. Kernel modules
are kept complete: no kernel module tree is dropped from the illumos ISO root or boot_archive
(only hardlink dedup + gzip -9).

Kernels (release `kernels-v1`, all built from source unless noted): `linux` keeps its PVH
microvm kernel (`linux-microvm-vmlinux`/`linux-microvm-bzImage`) and adds a full default-config
kernel (`linux-full-bzImage` from `x86_64_defconfig` + `linux-full-modules.tar.zst`); `netbsd`
keeps `netbsd-netbsd-MICROVM` and adds `netbsd-netbsd-GENERIC`; `freebsd` keeps
`freebsd-freebsd-kern.bin` and adds `freebsd-freebsd-GENERIC` (upstream GENERIC + built-in ZFS);
`openbsd` builds unmodified `GENERIC`; `dragonfly` keeps `dragonfly-kernel` and adds
`dragonfly-kernel-generic` (unmodified `X86_64_GENERIC`); `illumos` builds `unix` from OmniOS
r151060 source; `redox` builds `redox-redox-kernel` from redox-os/kernel 0.9.0 (rev 9673fa26);
`haiku` builds `haiku-haiku-kernel_x86_64` from Haiku r1beta5 source; `hurd` builds
`hurd-hurd-gnumach.gz` from Debian gnumach 1.8+git20250731 source. The scratch disks boot the
full default-config kernels.

CI: `.github/workflows/e2e-scratch.yml` (matrix `[linux, freebsd, netbsd, openbsd, dragonfly,
illumos, redox, hurd, haiku, darwin]`). illumos/Redox/Hurd/Haiku runtime support
bundles live in release `scratch-support-v1` (`illumos-support.tar.zst`,
`redox-support.tar.zst` + `redoxlibs` inside it,
`hurd-support.tar.zst`, `hurd-sysroot.tar.zst`, `haiku-support.tar.zst`,
`haiku-sysroot.tar.zst`);
the userland comes from `easy-vm-userland`'s `build-userland` artifacts and the kernel/agent
from `kernels-v1` / `agents-v1`.

### Redox OS 0.9 (UEFI, RedoxFS v6)

`fileos_scratch.py redox` builds a GPT disk: 1 MiB FAT12 ESP (`EFI/BOOT/BOOTX64.EFI`, the Redox
bootloader) + a RedoxFS v6 root partition at LBA 4096 (no ISO9660 root — the Redox bootloader
only reads RedoxFS). The support bundle carries the kernel, bootstrap, bootloader, the runtime
daemons our init.d starts (`redoxfs`, `pcid`, `smolnetd`, `dnsd`, `dhcpd`, `e1000d`), the minimal
initfs image (Redox's own `/bin/init` + AHCI/virtio-blk drivers), host `redoxfs-ar` /
`redox-initfs-ar` tools and the relibc static sysroot. The builder adds
`/usr/lib/init.d/{05_netdev,10_net,90_fileos}`: `pcid` spawns `e1000d`, `smolnetd/dnsd/dhcpd`
bring up the netstack and get a lease, then `90_fileos` runs `/usr/bin/fileos-userland init
--starter` (waits for the `/scheme/netcfg` lease, starts the agent). Measured `.raw.zst`: ~2.7 MB.
`easy-hypervisor-agent` needs a synchronous reverse-channel loop on Redox because relibc cannot
`dup()` a socket (`TcpStream::try_clone()` returns EINVAL). In the e2e VMs the Redox disk must
be attached as AHCI (`ide-hd` on `ich9-ahci`), not virtio-blk: Redox 0.9's `virtio-blkd` panics
on partition enumeration of the boot disk; the bootloader's resolution menu also needs an Enter
keypress (sent via QMP).

### Haiku (BIOS MBR + BFS v2 root)

`fileos_scratch.py haiku` builds a BIOS disk: the official Haiku MBR boot code, then a BFS v2
root partition at LBA 12288 whose first two sectors carry the Haiku BIOS stage1 (block 0 +
bytes 676..1024 of block 1, partition LBA at offset 506). Stage1 resolves
`system/packages/haiku_loader*.hpkg` on the BFS volume and loads the stage2 loader, which reads
`system/kernel_x86_64` and the kernel boot add-ons (`system/add-ons/kernel/boot`). The support
bundle `haiku-support.tar.zst` carries the stage1/MBR, the host-built Haiku `bfs_shell` tool
(with `libroot_build.so`) and the minimal `system/` runtime tree (kernel, runtime_loader,
libroot/libbsd/libnetwork/libgnu/libstdc++/libgcc_s, PCI/ATA/AHCI/virtio storage, random bus
manager, the network stack + ipro1000/virtio_net drivers, devfs null/zero/console, and the
haiku_loader hpkg). The builder packs the tree into a fresh 350 MiB BFS image with `bfs_shell`,
places our userland as `system/servers/launch_daemon` (the kernel's init process) and
`system/bin/fileos-userland` + applet symlinks, and the agent as
`system/bin/easy-hypervisor-agent`. There is no `net_server`: our starter configures the first
`/dev/net` device directly with `SIOCAIFADDR`/`SIOCSIFFLAGS`/`SIOCADDRT` (10.0.2.15/24, gw
10.0.2.2), then starts the agent. `easy-hypervisor-agent` serves the reverse channel with raw
`recv`/`send` on the socket fd (Haiku's `TcpStream::read()` on a connected socket returns EOF
immediately) and the server uses a `BTreeMap` (no `HashMap` getentropy dependency on a minimal
disk). Measured `.raw.zst`: ~5.5 MB.

### GNU/Hurd (BIOS GRUB + gnumach + ext2 translator root)

`fileos_scratch.py hurd` starts from the Debian GNU/Hurd disk's 1 MiB BIOS/GRUB boot area and
its ext2 root partition (both in `hurd-support.tar.zst`), and patches the root with `debugfs`:
`/usr/sbin/init` and `/bin/sh` become the self-written userland, the agent is installed at
`/usr/local/bin/easy-hypervisor-agent`, and `/etc/hurd/runsystem.hurd` +
`/usr/libexec/runsystem.hurd` start `pfinet` on `/dev/eth0` with the slirp static address
(10.0.2.15/24, gateway 10.0.2.2) and `exec /sbin/init -a`. The root is writable (ext2fs
translator switched writable), so the Hurd userland is PID 1 and the agent connects over
10.0.2.2:47590. Measured `.raw.zst`: ~364 MB (the Debian root is kept whole for now).

### Darwin (PureDarwin x86_64 minimal, MPL-2.0 OR BSD-2-Clause)

`fileos_scratch.py darwin` builds a FileOS Darwin disk from the open-source PureDarwin
(`PureDarwin/PureDarwin` v2026.12.1) x86_64 minimal image (`puredarwin-minimal-*.img.zst`,
passed as `--kernel`). PureDarwin is a full Darwin userland with XNU, `launchd`, `libSystem`
and its own kernel-extension/userland packages; its own code is dual-licensed
MPL-2.0 OR BSD-2-Clause and its NOTICE explicitly allows forks/modifications with attribution,
so the resulting disk is freely redistributable (unlike Apple's macOS Recovery image).

The image is a GPT disk: a FAT ESP with `EFI/BOOT/BOOTX64.EFI` (`xnu-loader`) + `EFI/BOOT/kernel`
(XNU kernel collection) + `boot-args.txt`, and an ext4 root (`darwin-ext4`) with
`/sbin/launchd` as PID 1. The builder keeps the kernel, bootloader and PureDarwin userland
unchanged, and injects into the ext4 root with `debugfs` (no mount, no Nix):

- `/usr/local/bin/fileos-userland` — our multicall userland built for `x86_64-apple-darwin`
  (zig cc as linker + a libiconv stub), compiled with `OS_NAME="darwin"`;
- `/usr/local/bin/easy-hypervisor-agent` — the Darwin x86_64 agent;
- `/System/Library/LaunchDaemons/org.fileos.starter.plist` — a `RunAtLoad`+`KeepAlive`
  LaunchDaemon running `fileos-userland init --starter`. PureDarwin's `configd` brings up
  `en0` with DHCP (10.0.2.15) on its own; the starter waits for `ipconfig getifaddr en0` and
  the slirp gateway on `10.0.2.2:47590`, then starts the agent and stays alive (no `ipconfig
  set` call, which would fight configd). Our `detect_iface()` skips Darwin pseudo-interfaces
  (`gif`, `stf`, `utun`, `awdl`, `llw`, `bridge`, `anpi`, `p2p`) and picks `en0`.

`easy-vm-userland` builds both the Windows and Darwin userland in its `build-userland`
workflow (new `windows` and `darwin` cross jobs); `easy-hypervisor-agent` builds the x86_64
Darwin agent cross with zig (`agent-darwin-amd64`).

## Appliance disks

Published as single-layer OCI artifacts `ghcr.io/easydev-org/easy-vm-filemod:disk-<os>`:

| OS | filesystem(s) |
|---|---|
| linux | ext4, xfs, btrfs, vfat |
| netbsd | ffs |
| openbsd | ffs2 |
| freebsd | ufs, ufs2 |
| dragonfly | hammer2, dragonfly-ufs |
| illumos | illumos-ufs, illumos-zfs |
| solaris | solaris-ufs, solaris-zfs |

## Usage

```sh
go build -o vmfilemod ./cmd/vmfilemod
vmfilemod pull linux
vmfilemod edit --fs ext4 --source disk.raw --mkfs --put ./hello.txt:/hello.txt --ls /
vmfilemod script --fs ext4 --source disk.raw --script ops.json
```

Requires `/dev/kvm`, `qemu-system-x86_64` (q35/OVMF), OVMF pflash (`OVMF_CODE_4M.fd`/`OVMF_VARS_4M.fd`)
and `zstd`.
