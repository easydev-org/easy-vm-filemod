"""easyfsmod — edit a disk image's filesystem from the host, by driving an appliance over EVRP.

    from fileos import Editor
    with Editor(work="/tmp/e", fs="ext4",
                kernel=".../vmlinuz", appliance_disk=".../debian.raw") as ed:
        ed.open("disk.qcow2").mount()                # /dev/vdb already has a fs -> mount
        ed.write("/etc/motd", "hello\\n")
        print(ed.ls("/etc"))
        ed.umount().close("out.raw", format="raw", size_gib=128)

    # or make a fresh filesystem first:
    with Editor(..., fs="zfs", kernel=".../freebsd-kern.bin", appliance_disk=".../freebsd.raw") as ed:
        ed.open("blank.qcow2").mkfs().mount() ...

THE SCRIPT RUNS ON THE HOST. There is no daemon and no guest agent: the library starts qemu
directly, attaches the target disk as /dev/vdb, and talks EVRP to the `evcore` driver that the
APPLIANCE boots (virtio-serial port `fileos`, from easy-vm-filemod's `evcore-v1` release). The appliance's own kernel and mkfs/newfs/zpool do
the filesystem work, so ext4/xfs/btrfs are edited by a Debian appliance and UFS2/ZFS by a FreeBSD one.

WHAT NEEDS TO BE ON THE HOST: `qemu-system-x86_64`, `qemu-img`, and (for speed) `/dev/kvm`; TCG is a
fallback. The appliance IMAGE supplies the fs tools and the agent; it is published to ghcr as
`easyfsmod-debian` / `easyfsmod-freebsd` (see `easyfsmod/images.py`).
"""
from .launch import Appliance
from .editor import Editor
from .appliance import family_for, mkfs_command

__all__ = ["Editor", "Appliance", "family_for", "mkfs_command"]
__version__ = "0.1.0"