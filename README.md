# easy-vm-filemod

Go libguestfs-style disk editor plus the FileOS appliance disk builders.

## Layout

- `cmd/vmfilemod` — CLI (edit/script/pull/info/eval/boot/mount) — the only disk-editing SDK/CLI (Go).
- `internal/evrp` — EVRP client over virtio-serial (the only guest control channel; no agent, no guest network).
- `internal/qmp` — minimal QMP client (blockdev-add / device_add usb-storage or virtio-blk-pci / blockdev-del).
- `internal/vm` — QEMU launch (q35 + OVMF, `-cpu qemu64`), per-OS profile, hot-plug/detach.
- `internal/filemod` — `Editor` API: `Open`/`Mkfs`/`Mount`/`Ls`/`Read`/`Write`/`Chroot`/`Close`.
- `internal/fusefs` — minimal pure-Go Linux FUSE (low-level `/dev/fuse` protocol, no libfuse)
  server; `vmfilemod mount` exposes the mounted target filesystem as a normal host directory.
- `internal/oci` — pull appliance disks (`ghcr.io/easydev-org/easy-vm-filemod:disk-<os>`).
- `cmd/fileos-e2e` — Go e2e drivers (boot + EVRP verify + QMP hotplug) used by `e2e-fileos.yml` and `e2e-scratch.yml`.
- `fileos/` — FileOS disk/kernel builders: 9 OS native-userland from-scratch builders (`fileos_scratch.py`), kernel build scripts.
- `.github/workflows/` — `e2e.yml`, `e2e-fileos.yml`, `e2e-scratch.yml`,
  `fileos-rebuild.yml` (all 9 additive builds + ghcr publish), `fileos-kernels.yml`, `publish-disks.yml`.

## From-scratch FileOS (9 OS)

`fileos/builder/fileos_scratch.py <os>` builds a disk for any of the 9 OSes **additively from
scratch**: it starts from an empty disk and explicitly adds every file (GPT/ESP bootloader +
kernel, and a native writable root built on the host from the support bundle with each OS's
native userland: init, shell, coreutils). No published or upstream OS image is unpacked,
trimmed, slimmed or reused — the builder writes every byte. This is also the pipeline used by
`fileos-rebuild.yml` to publish `disk-<os>`. There is no self-written FileOS
userland and no guest agent: the only FileOS component in the guest is the easy-vm-virtio
`evcore` EVRP driver (kernel module / add-on / userspace scheme, plus `evcore.kext` on Darwin),
and the host talks EVRP over a virtio-serial port with no guest network. Each OS uses its own
native, non-COW, writable root filesystem
(Linux ext4, FreeBSD UFS2, NetBSD FFSv2/UFS2, OpenBSD FFS/UFS1, DragonFly UFS1, illumos UFS1,
RedoxFS, BFS, ext4); `/etc`, `/var` and `/root` stay on the writable root, with no tmpfs/mfs
overlay of those directories.

All 9 disks share one uniform geometry: **exactly 512 MiB = 64 MiB boot region
(FAT ESP on the UEFI OSes, BIOS boot area on Haiku) + 448 MiB native root** (the root
filesystem image is 446 MiB so it fits the GPT partition after alignment/backup headers).

| OS | native userland | boot layout |
|---|---|---|
| linux | static busybox (init + ash + applets) | 64 MiB ESP: GRUB2 standalone + bzImage; 448 MiB ext4 root |
| freebsd | native /sbin/init, /bin/sh, ifconfig, dhclient, awk/sed/bsdtar | 64 MiB ESP: loader.efi + kernel; 448 MiB UFS2 root |
| netbsd | native /sbin/init, /bin/sh, ifconfig, dhcpcd, tar | 64 MiB ESP: bootx64.efi; 448 MiB FFSv2/UFS2 root (`/netbsd` + `boot.cfg` on root) |
| openbsd | native /sbin/init, ksh, ifconfig, dhcpleased, tar | 64 MiB ESP: BOOTX64.EFI; 448 MiB OpenBSD FFS/UFS1 root with disklabel in its system area |
| dragonfly | native /sbin/init, /bin/sh, ifconfig, dhclient, bsdtar | 64 MiB ESP: loader.efi + `/boot`; 448 MiB UFS1 root |
| illumos | native /sbin/init (Solaris init), ksh93, OI coreutils, ipadm/dladm/dlmgmtd/ipmgmtd/dhcpagent, devfsadm, soconfig | 64 MiB ESP: GRUB2 standalone (multiboot2 unix + boot_archive); 448 MiB UFS1 root |
| redox | native Redox initfs init + bash/coreutils/applets/ion, pcid/smolnetd/dnsd/dhcpd | 64 MiB FAT32 ESP (`BOOTX64.EFI`) + 448 MiB RedoxFS v6 root at LBA 133120 |
| haiku | native launch_daemon/net_server + bash/coreutils/sed/grep/awk/tar from r1beta5 packages | 64 MiB BIOS boot area (MBR + stage1) + 448 MiB BFS v2 root at LBA 131072 |
| darwin | PureDarwin (launchd, zsh, toybox, configd/ipconfig) | fresh GPT: 64 MiB FAT ESP (`BOOTX64.EFI`/`BOOTIA32.EFI` xnu-loader + `kernel` + `boot-args.txt`) + 448 MiB ext4 root built with `mke2fs -d` |

Each OS loads `evcore` with its native mechanism: `insmod` in `/etc/rc.fileos` (Linux),
`evcore_load="YES"` in the FreeBSD loader.conf, `modload` (NetBSD, illumos `modload` +
`devfsadm`), `kldload` (DragonFly; the support bundle ships the DragonFly `kldload` binary),
built into the OpenBSD kernel, the `evcore` userspace scheme service via `/etc/rc.fileos`
(Redox), a kernel add-on under `/boot/system/add-ons/kernel/drivers` (Haiku), and
`evcore.kext` prelinked into the XNU kernel + a tiny launchd runner for EXEC (Darwin). Host
control is EVRP over `virtio-serial-pci-non-transitional` port `fileos`; no guest
DHCP/network is needed.

Size optimization (all applied at build time in `fileos_scratch.py`): ELF executables/shared
objects are trimmed to their `PT_LOAD` segments where the OS loader tolerates it (BSD native
userland is kept intact because their rtld/static-pie needs section headers), content-duplicate
files are hardlinked so the ISO stores shared extents, illumos `boot_archive` hardlinks are
deduplicated, and the final raw disk is compressed with `zstd --ultra -22 --long=27` (fast
decompression; xz is not used).

Measured `.raw.zst` sizes: linux ~15 MB, freebsd ~16 MB, netbsd ~8 MB, openbsd ~9 MB,
dragonfly ~7 MB, illumos ~56 MB, redox ~9 MB, haiku ~26 MB, darwin ~64 MB.

Kernels (release `kernels-v1`, all built from source unless noted): `linux` keeps its PVH
microvm kernel (`linux-microvm-vmlinux`/`linux-microvm-bzImage`) and adds a full default-config
kernel (`linux-full-bzImage` from `x86_64_defconfig` + `linux-full-modules.tar.zst`); `netbsd`
keeps `netbsd-netbsd-MICROVM` and adds `netbsd-netbsd-GENERIC`; `freebsd` keeps
`freebsd-freebsd-kern.bin` and adds `freebsd-freebsd-GENERIC` (upstream GENERIC + built-in ZFS);
`openbsd` builds unmodified `GENERIC`; `dragonfly` keeps `dragonfly-kernel` and adds
`dragonfly-kernel-generic` (unmodified `X86_64_GENERIC`); `illumos` builds `unix` from OmniOS
r151060 source; `redox` builds `redox-redox-kernel` from redox-os/kernel 0.9.0 (rev 9673fa26);
`haiku` builds `haiku-haiku-kernel_x86_64` from Haiku r1beta5 source. The scratch disks boot the
full default-config kernels.

### Mounting a target filesystem on the host (FUSE)

`vmfilemod mount --fs <fs> --source <raw/qcow2/...> --mountpoint <dir>` boots the appliance,
mounts the target filesystem inside it and exports it to the host via FUSE (`/dev/fuse` +
`CAP_SYS_ADMIN` required on the host). File data uses EVRP `FS_READ`/`FS_WRITE`; metadata
(`mkdir`/`mv`/`rm`/`chmod`/`truncate`/symlinks/`df`) uses EVRP `EXEC` in the appliance until
the EVRP protocol grows native POSIX metadata operations. The FUSE layer (`internal/fusefs`)
was validated in a KVM Linux guest against a raw ext4 image (write/append/copy/mv/symlink/
chmod/truncate/rm/df, image clean under `e2fsck -fn`).

CI: `.github/workflows/e2e-scratch.yml` (matrix `[linux, freebsd, netbsd, openbsd, dragonfly,
illumos, redox, haiku, darwin]`). Native runtime support bundles live in release
`scratch-support-v2`: `linux-support.tar.zst` (static busybox),
`freebsd/netbsd/openbsd/dragonfly-support.tar.zst` (native base tools + libs),
`illumos-support.tar.zst` (OmniOS r151060 bloated userland + kernel modules),
`redox-support.tar.zst` (bootloader/bootstrap/kernel + native Redox root tree + initfs +
host `redoxfs-ar`/`redox-initfs-ar`), `haiku-support.tar.zst` (stage1/MBR + `bfs_shell` +
native Haiku runtime tree, shell/tools, ICU/OpenSSL/libcurl libs), `darwin-support.tar.zst`
(PureDarwin root tree + `BOOTX64.EFI`/`BOOTIA32.EFI`/`boot-args.txt`). Kernels come from
`kernels-v1`; the EVRP drivers (`evcore-*`, `puredarwin-kernel-evrp.zst`) come from
`evcore-serial-v1` (all shims match virtio-serial 1af4:1043 only; native block/NIC drivers stay). The scratch builders use the kernels matching the drivers: `linux-microvm-bzImage`
(matches the `evcore-linux-amd64.ko` vermagic), `netbsd-netbsd-MICROVM` (MODULAR),
`dragonfly-kernel`, `redox-redox-kernel` (0.9, matches `evcore-redox09-amd64`).

### Redox OS 0.9 (UEFI, RedoxFS v6)

`fileos_scratch.py redox` builds a GPT disk: 1 MiB FAT12 ESP (`EFI/BOOT/BOOTX64.EFI`, the Redox
bootloader) + a RedoxFS v6 root partition at LBA 4096 (no ISO9660 root — the Redox bootloader
only reads RedoxFS). The support bundle carries the kernel, bootstrap, bootloader, the native
Redox runtime deamons (`pcid`, `smolnetd`, `dnsd`, `dhcpd`, `e1000d`/`virtio-netd`), the official
Redox userland (bash, coreutils multi-call binary + all applets, ion/ksh, grep, findutils,
tar, gzip), the minimal initfs image and host `redoxfs-ar` / `redox-initfs-ar` tools. The
builder appends `/usr/bin/bash /etc/rc.fileos` to initfs `/etc/init.rc`; the script starts
the `evcore` userspace scheme service (EVRP); no netstack/DHCP is needed. Redox's shell only
resolves executables when `PATH` contains a single directory, so `init.rc` exports `PATH=/bin`.
The support bundle also carries the xHCI/USB-storage drivers (`xhcid`, `usbscsid`, `usbhubd`,
`usbhidd`) and `etc/pcid.d/xhcid.toml`, so starting the native `/usr/bin/pcid /etc/pcid.d/`
exposes USB storage as `/scheme/disk.usb-<xhci-scheme>+<port>-scsi`. These are the upstream
Redox 0.9 `xhcid`/`usbscsid` built against the 0.9 relibc with four bug fixes needed for QEMU:
`config_desc` is looked up by `configuration_value` (not vector index), the endpoint-descriptor
parser skips SuperSpeed companion descriptors instead of bailing out, `endp_ctx_max_esit_payload`
handles a missing SSP companion, and `usbscsid` reads the 8-byte `READ CAPACITY(10)` reply
correctly and does not panic when QEMU rejects the short `MODE SENSE(10)` query. Redox 0.9's
`xhcid` enumerates ports only once at probe time, so a USB disk must be attached before `pcid`
starts (e2e attaches it via QMP, then runs `pcid`, then mounts the RedoxFS volume with
`redoxfs /scheme/disk.usb-.../0 /mnt`).
In the e2e VMs the Redox disk must be attached as AHCI (`ide-hd` on `ich9-ahci`), not
virtio-blk: Redox 0.9's `virtio-blkd` panics on partition enumeration of the boot disk; the
bootloader's resolution menu also needs an Enter keypress (sent via QMP).

### Haiku (BIOS MBR + BFS v2 root)

`fileos_scratch.py haiku` builds a BIOS disk: the official Haiku MBR boot code, then a BFS v2
root partition at LBA 12288 whose first two sectors carry the Haiku BIOS stage1 (block 0 +
bytes 676..1024 of block 1, partition LBA at offset 506). Stage1 resolves
`system/packages/haiku_loader*.hpkg` on the BFS volume and loads the stage2 loader, which reads
`system/kernel_x86_64` and the kernel boot add-ons (`system/add-ons/kernel/boot`). The support
bundle `haiku-support.tar.zst` carries the stage1/MBR, the host-built Haiku `bfs_shell` tool
(with `libroot_build.so`) and the native `system/` runtime tree (runtime_loader, libroot/libbe/
libbsd/libnetwork/libgnu/libbnetapi/libstdc++/libgcc_s, ICU 74 + OpenSSL 3 + libcurl, PCI/ATA/
AHCI/virtio storage, random bus manager, the network stack + ipro1000/virtio_net drivers, devfs
null/zero/console, native servers launch_daemon/net_server/registrar/debug_server/mount_server,
and native bash/coreutils/sed/grep/gawk/tar/gzip/findutils). The support bundle also ships the
Haiku r1beta6 runtime USB stack (`add-ons/kernel/bus_managers/usb`,
`add-ons/kernel/busses/usb/{xhci,ehci,ohci,uhci}`, `add-ons/kernel/drivers/disk/usb_disk`) and
the native `mount`/`unmount`/`mountvolume` tools, so a USB-storage disk attached to `qemu-xhci`
appears as `/dev/disk/usb/0/0/raw` and can be mounted with `mount <dev> /mnt` (e2e verifies a
BFS image hotplugged over QMP: mount, write, read back, unmount). The builder packs the tree into a
fresh BFS image with `bfs_shell`, merges the `home/config/settings/kernel/drivers/kernel`
serial-debug settings, and installs the legacy kernel add-on `evcore` at
`system/add-ons/kernel/drivers/{bin,dev}/evcore` (EVRP; no userspace daemon/network needed).
Measured `.raw.zst`: ~17 MB.

### Darwin (PureDarwin x86_64 minimal, MPL-2.0 OR BSD-2-Clause)

`fileos_scratch.py darwin` builds a FileOS Darwin disk **additively** from the open-source
PureDarwin (`PureDarwin/PureDarwin` v2026.12.1) support bundle (`darwin-support.tar.zst`:
root tree + `BOOTX64.EFI`/`BOOTIA32.EFI`/`boot-args.txt`) and the `puredarwin-kernel-evrp.zst`
prelinked kernel collection from `evcore-serial-v1` (`--kernel`). PureDarwin is a full Darwin
userland with XNU, `launchd`, `libSystem` and its own kernel-extension/userland packages; its
own code is dual-licensed MPL-2.0 OR BSD-2-Clause and its NOTICE explicitly allows
forks/modifications with attribution, so the resulting disk is freely redistributable (unlike
Apple's macOS Recovery image).

The builder creates a fresh GPT disk (64 MiB FAT ESP + 448 MiB ext4 root) and writes every
file itself; no PureDarwin image is unpacked or edited:

- the ext4 root (`darwin-ext4`, UUID `cc946954-07e6-4f68-8786-4c884d1080bf`, matching the
  xnu-loader ext4 UUID scan) is built with `mke2fs -d` from the support root tree, with
  `/sbin/launchd` as PID 1 and the PureDarwin userland unchanged;
- the evcore-prelinked XNU kernel collection is the ESP `EFI/BOOT/kernel`
  (`puredarwin-kernel-evrp.zst`: same PureDarwin minimal kernel/kext set plus `evcore.kext`,
  which only claims 1af4:1043 for EVRP; existing `IOVirtIOBlock` still binds the root disk);
- `/bin/fileos-evrp-runner` + `/System/Library/LaunchDaemons/org.fileos.evrp-runner.plist` —
  a `RunAtLoad`+`KeepAlive` LaunchDaemon running native `/bin/sh` that executes the
  `/tmp/evcore-todo-*` script markers written by `evcore.kext` (PureDarwin's launchd registers
  no UND server, so the kernel's `KUNCExecute` fails), plus `/etc/hostname`. No agent binary
  or starter plist.

USB storage works out of the box: the PureDarwin kernel collection already contains
`AppleUSBEHCI`/`RavynXHCIPort`/`IOUSBMassStorageClass`, so a `usb-storage` disk hotplugged on
`qemu-xhci` shows up as `/dev/disk<N>s<M>` and can be mounted with `mount -t apfs` (e2e verifies
a 128 MiB APFS image created with `mkapfs`: device appears, mount, write, read back, umount).
The PureDarwin VM must not have a second virtio-blk disk at boot — PureDarwin probes it as a
root candidate and then hits ext4 I/O errors on the real root.

## Appliance disks

Published as single-layer OCI artifacts `ghcr.io/easydev-org/easy-vm-filemod:disk-<os>`:

| OS | filesystem(s) |
|---|---|
| linux | ext4, xfs, btrfs, vfat |
| netbsd | ffs |
| openbsd | ffs2 |
| freebsd | ufs, ufs2, zfs |
| dragonfly | hammer2, dragonfly-ufs |
| illumos | illumos-ufs, illumos-zfs |
| darwin | apfs (read/write via PureDarwin; new containers created on host with `mkapfs`) |

Host-edited filesystems (no appliance VM; small upstream tools in `tools/hostfs/`):

| filesystem | tool | source |
|---|---|---|
| bfs | `bfs_shell` (+ `libroot_build.so`) | Haiku host `bfs_shell`; mounts the BFS root at `/myfs` |
| redoxfs | `redoxfs-tool` | built from the redoxfs 0.6.11 crate (RedoxFS v6, the Redox OS 0.9 format) |

Both auto-detect the filesystem partition from an MBR/GPT table (RedoxFS: first sector `RedoxFS\0`;
BFS: the non-EFI partition) and fall back to the whole image for a bare volume. Rebuild with
`tools/hostfs/build.sh`; see `tools/hostfs/README.md`.

## Usage

```sh
go build -o vmfilemod ./cmd/vmfilemod
vmfilemod pull linux
vmfilemod edit --fs ext4 --source disk.raw --mkfs --put ./hello.txt:/hello.txt --ls /
vmfilemod edit --fs apfs --source apfs.img --appliance darwin-app.raw --mount --ls / --put ./hello.txt:/hello.txt
vmfilemod edit --fs bfs --source haiku.img --mkfs --mount --ls / --put ./hello.txt:/hello.txt
vmfilemod edit --fs redoxfs --source redox.img --mkfs --mount --ls / --put ./hello.txt:/hello.txt
vmfilemod script --fs ext4 --source disk.raw --script ops.json
```

Requires `/dev/kvm`, `qemu-system-x86_64` (q35/OVMF), OVMF pflash (`OVMF_CODE_4M.fd`/`OVMF_VARS_4M.fd`),
`zstd`, `socat` (default unix agent mode), and `apfsprogs` (`mkapfs`) for `--fs apfs --mkfs`.
Host-edited filesystems (`bfs`, `redoxfs`) need only the tools in `tools/hostfs/` and no VM.
