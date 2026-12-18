# easy-vm-filemod

libguestfs-style host tooling: boot a tiny FileOS appliance VM (1 vCPU / 2 GiB, q35 + OVMF,
vendor-neutral CPU) and **hot-plug** target disk images into it over QMP as USB mass storage, so the
host can create/mount/read/write/chroot inside ext4, xfs, btrfs, vfat, UFS/FFS, HAMMER2, ZFS and
illumos/Solaris UFS via the appliance's own native tools — no filesystem code runs on the host.

Go implementation (replaces the legacy Python `easyfsmod`).

## Layout

- `internal/agent` — easyvm-agent protocol v2 client over the reverse TCP channel (protobuf wire,
  hand-rolled, zero external deps). Wire-compatible with `easydev-org/easy-hypervisor-agent`.
- `internal/qmp` — minimal QMP client (blockdev-add / device_add usb-storage / blockdev-del).
- `internal/vm` — QEMU launch (q35 + OVMF, `-cpu qemu64`, 1C/2G), per-OS profile (NIC, USB controller),
  agent wait, disk hot-plug/detach.
- `internal/filemod` — `Editor` API: `Open`/`Mkfs`/`Mount`/`Ls`/`Read`/`Write`/`Chroot`/`Close`, plus a
  JSON op script (`Apply`).
- `internal/oci` — pull appliance disks from ghcr (`ghcr.io/easydev-org/easy-vm-filemod:disk-<os>`).
- `cmd/vmfilemod` — CLI.

## Appliance disks (7 OS)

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
