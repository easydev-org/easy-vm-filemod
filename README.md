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
- `.github/workflows/` — `e2e.yml`, `e2e-userland.yml`, `e2e-fileos.yml`, `fileos-rebuild.yml`,
  `fileos-kernels.yml`, `publish-disks.yml`.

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
