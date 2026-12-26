// Package filemod implements the host-side libguestfs-style API: boot a FileOS appliance VM, hot-plug
// a target disk image over QMP (USB mass storage), and create/mount/read/write/chroot inside it using
// the appliance's own native filesystem tools.
package filemod

import (
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"github.com/easydev-org/easy-vm-filemod/internal/fusefs"
	"github.com/easydev-org/easy-vm-filemod/internal/vm"
)

// FS describes how a target filesystem is made and mounted by an appliance OS.
type FS struct {
	Name      string // ext4, xfs, btrfs, vfat, ffs, ufs, hammer2, apfs, redoxfs, bfs, zfs, illumos-ufs, illumos-zfs
	OS        string // appliance OS: linux, netbsd, openbsd, freebsd, dragonfly, illumos, darwin, redox, haiku
	Partition bool   // mount a disklabel/partition 'a' node rather than the whole disk
}

// Supported maps filesystem names to the appliance OS and mkfs/mount rules.
var Supported = map[string]FS{
	"ext4":  {Name: "ext4", OS: "linux"},
	"xfs":   {Name: "xfs", OS: "linux"},
	"btrfs": {Name: "btrfs", OS: "linux"},
	"vfat":  {Name: "vfat", OS: "linux"},
	"fat":   {Name: "vfat", OS: "linux"},
	"msdos": {Name: "vfat", OS: "linux"},
	"ffs":   {Name: "ffs", OS: "netbsd", Partition: true},
	"ffs2":  {Name: "ffs", OS: "openbsd", Partition: true},
	"ufs":   {Name: "ufs", OS: "freebsd"},
	"ufs2":  {Name: "ufs2", OS: "freebsd"},
	// FreeBSD native ZFS (the FreeBSD appliance kernel has ZFS built in; zpool/zfs are in the
	// native support bundle). A pool is created/imported and its root dataset mounted at /mnt.
	"zfs":           {Name: "zfs", OS: "freebsd"},
	"hammer2":       {Name: "hammer2", OS: "dragonfly"},
	"dragonfly-ufs": {Name: "dragonfly-ufs", OS: "dragonfly"},
	// APFS: mounted read-write by the PureDarwin (Darwin/XNU) appliance, which ships Apple's
	// APFS filesystem kext. New containers are created on the host with mkapfs (apfsprogs)
	// because Darwin has no mkfs_apfs; existing containers are mounted and modified in the guest.
	"apfs":        {Name: "apfs", OS: "darwin"},
	"illumos-ufs": {Name: "illumos-ufs", OS: "illumos"},
	"illumos-zfs": {Name: "illumos-zfs", OS: "illumos"},
	// Host-edited filesystems: Haiku's BFS and RedoxFS v6 are edited by small host tools
	// (bfs_shell / redoxfs-tool), not an appliance VM (see hostfs.go).
	"bfs":     {Name: "bfs", OS: "haiku"},
	"redoxfs": {Name: "redoxfs", OS: "redox"},
}

// IsHostFS reports whether a filesystem is edited on the host (no appliance VM).
func IsHostFS(name string) bool {
	return name == "bfs" || name == "redoxfs"
}

// Editor drives one appliance VM and an attached target disk.
type Editor struct {
	Config  vm.Config
	FS      FS
	VM      *vm.VM
	Device  string // whole-disk device path inside the guest (e.g. /dev/sda, /dev/da0, /dev/rdsk/c2t0d0)
	Mounted bool
	MountPt string
	subvol  string
	att     *vm.Attached
	seq     int
	host    *hostFS
	// Partition is the host-edit partition selector: "", "auto" or "N".
	Partition string
}

// New constructs an Editor for a filesystem name (see Supported).
func New(fsName string, cfg vm.Config) (*Editor, error) {
	fs, ok := Supported[strings.ToLower(fsName)]
	if !ok {
		return nil, fmt.Errorf("unsupported fs %q; known: %s", fsName, knownFS())
	}
	cfg.OS = fs.OS
	if cfg.WorkDir == "" {
		d, err := os.MkdirTemp("", "vmfilemod-")
		if err != nil {
			return nil, err
		}
		cfg.WorkDir = d
	}
	if !IsHostFS(fs.Name) && cfg.Appliance == "" {
		// default cache location: $VMFILEMOD_CACHE or /var/cache/easy-vm-filemod
		cache := os.Getenv("VMFILEMOD_CACHE")
		if cache == "" {
			cache = "/var/cache/easy-vm-filemod"
		}
		cfg.Appliance = filepath.Join(cache, "disk-"+fs.OS+".raw")
	}
	return &Editor{Config: cfg, FS: fs, MountPt: "/mnt"}, nil
}

func knownFS() string {
	var names []string
	for k := range Supported {
		names = append(names, k)
	}
	return strings.Join(names, ", ")
}

// Start boots the appliance VM (no target attached yet). Host-edited filesystems need no VM.
func (e *Editor) Start() error {
	if IsHostFS(e.FS.Name) {
		if e.host == nil {
			e.host = &hostFS{kind: e.FS.Name}
			if e.FS.Name == "bfs" {
				d, err := os.MkdirTemp("", "filemod-bfs-")
				if err != nil {
					return err
				}
				e.host.attrs = d
			}
		}
		return nil
	}
	v, err := vm.Start(e.Config)
	if err != nil {
		return err
	}
	e.VM = v
	return nil
}

// Stop powers the VM off.
func (e *Editor) Stop() {
	if e.host != nil {
		if e.host.attrs != "" {
			_ = os.RemoveAll(e.host.attrs)
			e.host.attrs = ""
		}
		return
	}
	if e.VM != nil {
		e.VM.Stop()
		e.VM = nil
	}
}

// SetFS switches the filesystem profile (and thus the required appliance OS). Only valid before Start.
func (e *Editor) SetFS(fsName string) error {
	fs, ok := Supported[strings.ToLower(fsName)]
	if !ok {
		return fmt.Errorf("unsupported fs %q; known: %s", fsName, knownFS())
	}
	if e.VM != nil && fs.OS != e.FS.OS {
		return fmt.Errorf("cannot switch fs from %s to %s without restarting the appliance", e.FS.Name, fs.Name)
	}
	e.FS = fs
	e.Config.OS = fs.OS
	return nil
}

// Open hot-plugs the target disk image into the running VM and discovers its guest device path.
// Host-edited filesystems just record the image path (and partition offset, if any).
func (e *Editor) Open(source, format string) error {
	if IsHostFS(e.FS.Name) {
		if e.host == nil {
			if err := e.Start(); err != nil {
				return err
			}
		}
		e.host.image = source
		off, size := hostPartition(e.FS.Name, source, e.Partition)
		e.host.offset = off
		e.host.size = size
		return nil
	}
	if e.VM == nil {
		if err := e.Start(); err != nil {
			return err
		}
	}
	if e.FS.Name == "apfs" {
		// Darwin synthesizes an APFS container disk + volume disk (diskN -> diskN+1sM) from the
		// attached raw disk, so there is no single stable block-device name to discover here.
		// Mount() scans /dev/disk*s* for the APFS volume once the target is attached.
		a, err := e.VM.Attach(source, format)
		if err != nil {
			return err
		}
		e.att = a
		e.seq++
		e.Device = ""
		return nil
	}
	// Record the disk list BEFORE hot-plugging: the guest can enumerate the new device within
	// milliseconds, so taking the baseline after Attach() races and hides the target.
	baseline := e.diskSet()
	a, err := e.VM.Attach(source, format)
	if err != nil {
		return err
	}
	e.att = a
	e.seq++
	dev, err := e.discoverDevice(baseline)
	if err != nil {
		_ = a.Detach()
		e.att = nil
		return err
	}
	e.Device = dev
	return nil
}

// Close detaches the target disk (leaving the VM running for further opens).
func (e *Editor) Close() {
	if e.Mounted {
		_ = e.Umount()
	}
	if IsHostFS(e.FS.Name) {
		if e.host != nil && e.host.attrs != "" {
			_ = os.RemoveAll(e.host.attrs)
			e.host.attrs = ""
		}
		return
	}
	if e.att != nil {
		if e.FS.OS == "illumos" {
			_, _, _ = e.VM.Exec("for p in $(zpool list -H -o name 2>/dev/null | grep -v '^rpool$'); do zpool export -f \"$p\" 2>/dev/null || zpool destroy -f \"$p\" 2>/dev/null || true; done; true", 60*time.Second)
		}
		if e.FS.Name == "zfs" {
			_, _, _ = e.VM.Exec("zpool export -f tank 2>/dev/null || true", 60*time.Second)
		}
		if e.FS.Name == "apfs" {
			// diskarbitrationd may have auto-mounted the APFS volume under /Volumes; release
			// every mount so QEMU can detach the USB block backend cleanly.
			_, _, _ = e.VM.Exec("sync; umount /mnt 2>/dev/null; for v in /Volumes/*; do [ -L \"$v\" ] || umount \"$v\" 2>/dev/null || true; done; true", 60*time.Second)
		}
		_ = e.att.Detach()
		e.att = nil
		e.Device = ""
	}
}

// Run executes a shell line in the appliance.
func (e *Editor) Run(line string, timeout time.Duration) (int, string, error) {
	return e.VM.Exec(line, timeout)
}

// Must runs a shell line and errors on non-zero exit.
func (e *Editor) Must(line string, timeout time.Duration) (string, error) {
	return e.VM.MustExec(line, timeout)
}

var devRe = regexp.MustCompile(`^(/dev/(?:rdsk/)?(?:sd|da|vd|ld|c)[a-zA-Z0-9]+)`)

// discoverDevice finds the newly hot-plugged disk. It records the baseline disk list before attach,
// so the target is always "the new one".
func (e *Editor) discoverDevice(baseline map[string]bool) (string, error) {
	deadline := time.Now().Add(90 * time.Second)
	first := true
	for time.Now().Before(deadline) {
		if !first && e.FS.OS == "illumos" {
			// `devfsadm` creates the nodes; `-C` (clean) can hang while a USB disk is attached.
			_, _, _ = e.VM.Exec("/usr/sbin/devfsadm -c disk 2>/dev/null; true", 90*time.Second)
		}
		first = false
		if e.FS.OS == "illumos" {
			// The boot disk (c1t0d0) and its devfs nodes can materialise concurrently with the
			// hotplugged USB target; pick only cXtYdZ whose /dev/dsk alias resolves to a
			// USB mass-storage device (.../storage@N/...).
			rc, o, _ := e.VM.Exec(
				"for d in /dev/dsk/c*t*d*s2; do [ -e \"$d\" ] || continue; "+
					"p=$(readlink -f \"$d\" 2>/dev/null); "+
					"case \"$p\" in */storage@*) echo \"$d\";; esac; done 2>/dev/null", 60*time.Second)
			_ = rc
			re := regexp.MustCompile(`c[0-9]+t[0-9]+d[0-9]+`)
			if m := re.FindString(o); m != "" {
				return e.devicePath(m), nil
			}
			time.Sleep(1 * time.Second)
			continue
		}
		now := e.diskSet()
		for d := range now {
			if !baseline[d] {
				return e.devicePath(d), nil
			}
		}
		time.Sleep(1 * time.Second)
	}
	return "", fmt.Errorf("hot-plugged disk never appeared in the guest (os=%s)", e.FS.OS)
}

// diskSet lists candidate block device base names the guest sees.
func (e *Editor) diskSet() map[string]bool {
	out := map[string]bool{}
	var cmd string
	switch e.FS.OS {
	case "linux":
		cmd = "ls /sys/block 2>/dev/null | grep -E '^(sd|vd)'"
	case "netbsd":
		// /dev has STATIC sd0..7 / ld0..7 nodes created by MAKEDEV even when no disk is attached
		// (NetBSD's slim appliance lacks sysctl), so a name-only list would mask the newly
		// hot-plugged disk reusing the lowest name (sd0). Probe which nodes really open.
		cmd = "for d in /dev/sd[0-9] /dev/ld[0-9]; do dd if=$d of=/dev/null bs=512 count=1 2>/dev/null && echo $d; done"
	case "openbsd":
		cmd = "sysctl -n hw.disknames 2>/dev/null"
	case "freebsd":
		// Exclude the appliance root disk (always vtbd0: ufs:/dev/vtbd0p2): EVRP can answer
		// before rc(8) mounts devfs, so a baseline taken early may be empty and the newly
		// attached target would then be confused with the root disk.
		cmd = "for d in /dev/da[0-9] /dev/vtbd[0-9]; do [ \"$d\" = /dev/vtbd0 ] && continue; [ -e \"$d\" ] && echo \"$d\"; done"
	case "dragonfly":
		// `ls` in the slim DragonFly appliance is a broken ncurses-linked binary; use the shell's
		// own glob expansion instead.
		cmd = "echo /dev/da[0-9]*"
	case "illumos":
		// /dev/rdsk in the slim images carries STALE cXtYdZ symlinks from build time (e.g. a
		// leftover c5t0d0 pointing at a storage@1 that no longer exists). A name-only baseline
		// would then mask the newly hot-plugged disk that reuses the same cXtYdZ name.
		// `ls -lL` dereferences: only names whose device node actually exists are listed as
		// block devices (dangling stale links print nothing and go to stderr).
		cmd = "ls -lL /dev/dsk/c*t*d*s2 2>/dev/null | awk '{print $NF}'"
	}
	rc, o, err := e.VM.Exec(cmd, 60*time.Second)
	if os.Getenv("VMFILEMOD_DEBUG") != "" {
		fmt.Fprintf(os.Stderr, "vmfilemod: diskSet(%s) cmd=%q rc=%d err=%v out=%q\n", e.FS.OS, cmd, rc, err, o)
	}
	switch e.FS.OS {
	case "netbsd", "openbsd":
		for _, part := range regexp.MustCompile(`[,\s]+`).Split(o, -1) {
			nm := strings.TrimPrefix(strings.Split(part, ":")[0], "/dev/")
			if (strings.HasPrefix(nm, "sd") || strings.HasPrefix(nm, "ld")) && len(nm) > 2 {
				out[nm] = true
			}
		}
	case "freebsd", "dragonfly":
		// freebsd: `ls -1` gives one per line; dragonfly: shell glob gives one space-separated line.
		// Only whole disks (daN): the glob also matches slices (da0s4) and GPT partitions (da0p1),
		// which must not be mistaken for the newly attached disk.
		daRe := regexp.MustCompile(`^(da|vtbd)[0-9]+$`)
		for _, nm := range strings.Fields(o) {
			base := strings.TrimPrefix(nm, "/dev/")
			if strings.HasPrefix(nm, "/dev/") && !strings.Contains(nm, "*") && daRe.MatchString(base) {
				out[base] = true
			}
		}
	case "illumos":
		// Each line is a path like /dev/dsk/c5t0d0s2 (only real block devices; stale links are
		// dropped by ls -L above). Require the cXtYdZ form.
		re := regexp.MustCompile(`^c[0-9]+t[0-9]+d[0-9]+$`)
		for _, ln := range strings.Split(o, "\n") {
			nm := strings.TrimSpace(ln)
			nm = strings.TrimPrefix(nm, "/dev/dsk/")
			nm = regexp.MustCompile(`s[0-9]+$`).ReplaceAllString(nm, "")
			if re.MatchString(nm) {
				out[nm] = true
			}
		}
	default:
		for _, f := range strings.Fields(o) {
			out[f] = true
		}
	}
	return out
}

func (e *Editor) devicePath(name string) string {
	if strings.HasPrefix(name, "/dev/") {
		return name
	}
	switch e.FS.OS {
	case "illumos":
		return "/dev/rdsk/" + name
	case "netbsd", "openbsd", "freebsd", "dragonfly", "linux":
		return "/dev/" + name
	}
	return "/dev/" + name
}

// DeviceForMount returns the device path to pass to mount (handles disklabel 'a' for BSD FFS).
func (e *Editor) DeviceForMount() string {
	d := e.Device
	switch e.FS.OS {
	case "netbsd", "openbsd":
		// FFS on disklabel partition 'a'
		return d + "a"
	case "freebsd":
		if e.FS.Name == "ufs" || e.FS.Name == "ufs2" {
			// UFS can mount the whole slice; if a GPT/label partition exists the caller supplies --partition
			return d
		}
	case "illumos":
		// mount(8) wants the block-device slice node (/dev/dsk/cXtYdZs2), not the whole-disk
		// raw node (/dev/rdsk/cXtYdZ) that mkfs/discovery use.
		base := strings.TrimPrefix(strings.TrimPrefix(d, "/dev/rdsk/"), "/dev/dsk/")
		base = strings.TrimPrefix(strings.TrimPrefix(base, "/dev/"), "/dev/")
		if !regexp.MustCompile(`[sp][0-9]+$`).MatchString(base) {
			base += "s2"
		}
		return "/dev/dsk/" + base
	}
	return d
}

// PartitionDevices enumerates partitions on the attached disk (for --partition).
func (e *Editor) PartitionDevices() []string {
	switch e.FS.OS {
	case "linux":
		base := strings.TrimPrefix(e.Device, "/dev/")
		_, o, _ := e.VM.Exec(fmt.Sprintf(
			"blockdev --rereadpt %s 2>/dev/null; partprobe %s 2>/dev/null; "+
				"for d in /sys/block/%s/%s[0-9]*/dev; do [ -e \"$d\" ] || continue; n=$(basename $(dirname \"$d\")); dev=$(cat \"$d\"); [ -e /dev/$n ] || mknod /dev/$n b ${dev%%:*} ${dev##*:}; done; "+
				"for d in /dev/%s[0-9]*; do [ -e \"$d\" ] && echo \"$d\"; done", e.Device, e.Device, base, base, base), 60*time.Second)
		return strings.Fields(o)
	case "freebsd":
		var out []string
		for i := 1; i <= 16; i++ {
			p := fmt.Sprintf("%sp%d", e.Device, i)
			if _, o, _ := e.VM.Exec("[ -e "+p+" ] && echo yes", 30*time.Second); strings.TrimSpace(o) == "yes" {
				out = append(out, p)
			}
		}
		return out
	case "netbsd":
		var out []string
		for _, c := range "abcdefghijklmnop" {
			p := e.Device + string(c)
			if _, o, _ := e.VM.Exec("[ -e "+p+" ] && echo yes", 30*time.Second); strings.TrimSpace(o) == "yes" {
				out = append(out, p)
			}
		}
		return out
	}
	return nil
}

func shellQuote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'"
}

// Mkfs creates the filesystem on the target device using the appliance's native tool.
func (e *Editor) Mkfs(label, extra string) error {
	if IsHostFS(e.FS.Name) {
		if e.host == nil || e.host.image == "" {
			return fmt.Errorf("no disk attached (Open first)")
		}
		return e.host.mkfs(label)
	}
	dev := e.Device
	if dev == "" && e.FS.Name != "apfs" {
		return fmt.Errorf("no disk attached (Open first)")
	}
	lab := ""
	if label != "" {
		lab = " -L " + shellQuote(label)
	}
	x := ""
	if extra != "" {
		x = " " + extra
	}
	var cmd string
	switch e.FS.Name {
	case "apfs":
		// Darwin ships no mkfs_apfs. Create the APFS container on the host with mkapfs
		// (apfsprogs), preserving the existing image size/contents, then re-attach so XNU
		// re-probes the media and publishes the synthesized container/volume devices.
		if label == "" {
			label = "FileOS"
		}
		mkapfs, err := exec.LookPath("mkapfs")
		if err != nil {
			return fmt.Errorf("apfs mkfs needs mkapfs (apfsprogs) on the host: %w", err)
		}
		if e.att == nil || e.att.Path == "" {
			return fmt.Errorf("apfs mkfs: no attached target image")
		}
		out, err := exec.Command(mkapfs, "-L", label, e.att.Path).CombinedOutput()
		if err != nil {
			return fmt.Errorf("mkapfs %s: %w: %s", e.att.Path, err, string(out))
		}
		path, format := e.att.Path, e.att.Format
		_ = e.att.Detach()
		e.att = nil
		time.Sleep(2 * time.Second)
		a, err := e.VM.Attach(path, format)
		if err != nil {
			return fmt.Errorf("apfs mkfs: re-attach after mkapfs: %w", err)
		}
		e.att = a
		e.Device = ""
		return nil
	case "ext4":
		cmd = fmt.Sprintf("mkfs.ext4 -F%s %s%s", lab, dev, x)
	case "xfs":
		cmd = fmt.Sprintf("mkfs.xfs -f%s %s%s", lab, dev, x)
	case "btrfs":
		cmd = fmt.Sprintf("mkfs.btrfs -f%s %s%s", lab, dev, x)
	case "vfat":
		cmd = fmt.Sprintf("mkfs.vfat%s %s%s", lab, dev, x)
	case "ffs":
		// NetBSD/OpenBSD newfs have no -L label flag.
		if e.FS.OS == "netbsd" {
			raw := strings.Replace(dev, "/dev/", "/dev/r", 1)
			base := strings.TrimPrefix(dev, "/dev/")
			cmd = fmt.Sprintf("cd /dev && (sh MAKEDEV %s %sa 2>/dev/null || true); disklabel -rw %s auto 2>/dev/null || true; newfs %sa%s", base, base, raw, raw, x)
		} else { // openbsd
			r := strings.Replace(dev, "/dev/sd", "/dev/rsd", 1)
			base := strings.TrimPrefix(dev, "/dev/")
			cmd = fmt.Sprintf("cd /dev && (sh MAKEDEV %s %sa %sc 2>/dev/null || true); disklabel -w -A %sc auto; newfs %sa%s", base, base, base, r, r, x)
		}
	case "ufs", "ufs2":
		cmd = fmt.Sprintf("newfs -U%s %s%s", lab, dev, x)
	case "hammer2":
		// newfs_hammer2 has no label option.
		cmd = fmt.Sprintf("newfs_hammer2 %s%s", dev, x)
	case "dragonfly-ufs":
		cmd = fmt.Sprintf("newfs -U %s%s", dev, x)
	case "illumos-ufs":
		// illumos newfs has no -L flag.
		base := strings.TrimPrefix(strings.TrimPrefix(dev, "/dev/rdsk/"), "/dev/dsk/")
		if !strings.Contains(base, "s") {
			base += "s2"
		}
		cmd = fmt.Sprintf("newfs /dev/rdsk/%s%s", base, x)
	case "zfs":
		// FreeBSD ZFS: create the pool over the whole target disk and mount its root dataset at
		// /mnt (the appliance's EVRP mount point). A stale pool named "tank" may be in the ZFS
		// cache; destroy/clear it first.
		cmd = fmt.Sprintf("zpool destroy -f tank 2>/dev/null; zpool labelclear -f %s 2>/dev/null; mkdir -p /mnt; zpool create -f tank %s && zfs set mountpoint=/mnt tank", dev, dev)
	case "illumos-zfs":
		base := strings.TrimPrefix(strings.TrimPrefix(dev, "/dev/rdsk/"), "/dev/dsk/")
		// The slim appliances carry a stale pool named "tank" in their ZFS cache from build
		// time; destroy/clear it before creating the target pool.
		cmd = fmt.Sprintf("zpool destroy -f tank 2>/dev/null; zpool labelclear -f /dev/rdsk/%s 2>/dev/null; zpool create -f%s tank %s%s", base, lab, base, x)
	default:
		return fmt.Errorf("no mkfs for %s", e.FS.Name)
	}
	_, err := e.Must(cmd, 2*time.Hour)
	return err
}

// Mount mounts the target filesystem at /mnt (or a given partition device / subvol).
func (e *Editor) Mount(partDevice, subvol string) error {
	if IsHostFS(e.FS.Name) {
		e.Mounted = true
		return nil
	}
	if _, err := e.Must("mkdir -p "+e.MountPt, time.Minute); err != nil {
		return err
	}
	dev := e.DeviceForMount()
	if partDevice != "" {
		dev = partDevice
	}
	if e.FS.Name == "apfs" {
		if e.Device == "" {
			dev = ""
		}
		return e.mountAPFS(dev)
	}
	if e.FS.Name == "btrfs" {
		return e.mountBtrfs(dev, subvol)
	}
	if e.FS.Name == "hammer2" {
		// HAMMER2 volumes are not UFS; mount(8) must be told the filesystem type explicitly.
		if _, err := e.Must(fmt.Sprintf("mount -t hammer2 %s %s", dev, e.MountPt), time.Minute); err != nil {
			return err
		}
		e.Mounted = true
		e.subvol = subvol
		return nil
	}
	if e.FS.OS == "openbsd" && strings.HasPrefix(dev, "/dev/sd") {
		base := strings.TrimPrefix(dev, "/dev/")
		base = strings.TrimSuffix(base, "a")
		_, _ = e.Must(fmt.Sprintf("cd /dev && (sh MAKEDEV %s 2>/dev/null || true); (sh MAKEDEV %sa 2>/dev/null || true)", base, base), time.Minute)
	}
	if _, err := e.Must(fmt.Sprintf("mount %s %s", dev, e.MountPt), time.Minute); err != nil {
		return err
	}
	e.Mounted = true
	e.subvol = subvol
	return nil
}

// mountAPFS finds the APFS volume on the hot-plugged disk and mounts it at MountPt.
// Darwin's diskarbitrationd often auto-mounts the volume at /Volumes/<label>; we unmount that
// first so our explicit mount owns the volume and Umount() can release it before detach.
func (e *Editor) mountAPFS(dev string) error {
	if dev == "" {
		// Wait for the synthesized APFS volume node (diskNsM) to appear after attach. Skip disk0
		// (the appliance root) and whole-disk nodes (disk1 / synthesized container disk2): only a
		// slice/volume node can be handed to mount -t apfs.
		volRe := regexp.MustCompile(`^/dev/disk[1-9][0-9]*s[0-9]+$`)
		deadline := time.Now().Add(60 * time.Second)
		for time.Now().Before(deadline) {
			_, o, _ := e.VM.Exec("ls /dev/disk*s* 2>/dev/null", 30*time.Second)
			for _, ln := range strings.Fields(o) {
				if volRe.MatchString(ln) {
					dev = ln
					break
				}
			}
			if dev != "" {
				break
			}
			time.Sleep(1 * time.Second)
		}
		if dev == "" {
			return fmt.Errorf("apfs: volume device never appeared")
		}
	}
	// Release any auto-mount (diskarbitrationd) of this volume.
	_, _ = e.Must("for v in /Volumes/*; do [ -L \"$v\" ] && continue; umount \"$v\" 2>/dev/null || true; done; true", time.Minute)
	if _, err := e.Must(fmt.Sprintf("mount -t apfs %s %s", dev, e.MountPt), time.Minute); err != nil {
		return err
	}
	e.Device = dev
	e.Mounted = true
	e.subvol = ""
	return nil
}

func (e *Editor) mountBtrfs(dev, subvol string) error {
	top := e.MountPt + "_top"
	if _, err := e.Must("mkdir -p "+top, time.Minute); err != nil {
		return err
	}
	if _, err := e.Must(fmt.Sprintf("mount %s %s", dev, top), time.Minute); err != nil {
		return err
	}
	if subvol == "" {
		for _, name := range []string{"@", "@root", "@rootfs", "root", "ROOT"} {
			if _, o, _ := e.VM.Exec(fmt.Sprintf("[ -d %s/%s/etc ] || [ -d %s/%s/usr ] && echo yes", top, name, top, name), 30*time.Second); strings.TrimSpace(o) == "yes" {
				subvol = name
				break
			}
		}
	}
	_, _ = e.Must("umount "+top, time.Minute)
	if subvol != "" {
		if _, err := e.Must(fmt.Sprintf("mount -o subvol=%s %s %s", subvol, dev, e.MountPt), time.Minute); err != nil {
			return err
		}
	} else {
		if _, err := e.Must(fmt.Sprintf("mount %s %s", dev, e.MountPt), time.Minute); err != nil {
			return err
		}
	}
	e.Mounted = true
	e.subvol = subvol
	return nil
}

// Umount unmounts the target.
func (e *Editor) Umount() error {
	if !e.Mounted {
		return nil
	}
	if IsHostFS(e.FS.Name) {
		e.Mounted = false
		return nil
	}
	// ZFS datasets are unmounted/exported by pool, not by mountpoint; a plain umount of /mnt fails
	// with "not in mnttab" when the pool was only imported without mounting (or already exported).
	if e.FS.Name == "illumos-zfs" || e.FS.Name == "zfs" {
		_, _, _ = e.VM.Exec("zfs unmount -f /mnt 2>/dev/null; umount /mnt 2>/dev/null; zpool export -f tank 2>/dev/null; true", time.Minute)
		e.Mounted = false
		return nil
	}
	_, err := e.Must("sync; umount "+e.MountPt, time.Minute)
	e.Mounted = false
	return err
}

func (e *Editor) targetPath(p string) string {
	if !strings.HasPrefix(p, "/") {
		p = "/" + p
	}
	return strings.TrimRight(e.MountPt, "/") + p
}

// Ls lists a directory inside the mounted target.
func (e *Editor) Ls(path string) ([]string, error) {
	if IsHostFS(e.FS.Name) {
		return e.host.ls(path)
	}
	if e.VM.IsEVRP() {
		return e.VM.EVRP().List(e.targetPath(path))
	}
	return e.VM.EVRP().List(e.targetPath(path))
}

// Read reads a file from the mounted target.
func (e *Editor) Read(path string) ([]byte, error) {
	if IsHostFS(e.FS.Name) {
		return e.host.read(path)
	}
	return e.VM.EVRP().ReadFile(e.targetPath(path))
}

// Write writes a file into the mounted target (creating parent dirs).
func (e *Editor) Write(path string, data []byte, mode uint32) error {
	if IsHostFS(e.FS.Name) {
		return e.host.write(path, data)
	}
	full := e.targetPath(path)
	parent := filepath.Dir(full)
	if _, err := e.Must("mkdir -p "+shellQuote(parent), time.Minute); err != nil {
		return err
	}
	// EVRP FS_WRITE has no mode argument; write then chmod through EXEC.
	if err := e.VM.EVRP().WriteFile(full, data); err != nil {
		return err
	}
	if mode != 0 {
		if _, err := e.Must(fmt.Sprintf("chmod %o %s", mode, shellQuote(full)), time.Minute); err != nil {
			return err
		}
	}
	return nil
}

// Chroot runs a shell command with the mounted target as root.
func (e *Editor) Chroot(command string, timeout time.Duration) (int, string, error) {
	if IsHostFS(e.FS.Name) {
		return -1, "", fmt.Errorf("chroot is not supported for host-edited filesystem %s", e.FS.Name)
	}
	return e.Run("chroot "+e.MountPt+" sh -c "+shellQuote(command), timeout)
}

// ---------------------------------------------------------------------------------------------
// JSON "script" convenience for the CLI: describe an edit as a sequence of operations.
// ---------------------------------------------------------------------------------------------

// Op is one edit operation.
type Op struct {
	Verb  string `json:"verb"` // mkfs | mount | umount | ls | read | write | run | chroot | stat | delete
	Path  string `json:"path,omitempty"`
	Data  string `json:"data,omitempty"`
	Mode  uint32 `json:"mode,omitempty"`
	Sh    string `json:"sh,omitempty"`
	Label string `json:"label,omitempty"`
	Part  string `json:"partition,omitempty"`
}

// Apply executes a JSON-encoded []Op script.
func (e *Editor) Apply(script []byte) ([]any, error) {
	var ops []Op
	if err := json.Unmarshal(script, &ops); err != nil {
		return nil, err
	}
	var results []any
	for _, op := range ops {
		switch op.Verb {
		case "mkfs":
			if err := e.Mkfs(op.Label, ""); err != nil {
				return results, err
			}
			results = append(results, map[string]any{"verb": "mkfs", "ok": true})
		case "mount":
			if err := e.Mount(op.Part, op.Label); err != nil {
				return results, err
			}
			results = append(results, map[string]any{"verb": "mount", "ok": true})
		case "umount":
			if err := e.Umount(); err != nil {
				return results, err
			}
		case "ls":
			ls, err := e.Ls(op.Path)
			if err != nil {
				return results, err
			}
			results = append(results, map[string]any{"verb": "ls", "path": op.Path, "entries": ls})
		case "read":
			b, err := e.Read(op.Path)
			if err != nil {
				return results, err
			}
			results = append(results, map[string]any{"verb": "read", "path": op.Path, "size": len(b), "data": string(b)})
		case "write":
			if err := e.Write(op.Path, []byte(op.Data), op.Mode); err != nil {
				return results, err
			}
			results = append(results, map[string]any{"verb": "write", "path": op.Path, "bytes": len(op.Data)})
		case "run":
			code, out, err := e.Run(op.Sh, 2*time.Hour)
			if err != nil {
				return results, err
			}
			results = append(results, map[string]any{"verb": "run", "code": code, "output": out})
			if code != 0 {
				return results, fmt.Errorf("run failed (%d): %s", code, out)
			}
		case "chroot":
			code, out, err := e.Chroot(op.Sh, 2*time.Hour)
			if err != nil {
				return results, err
			}
			results = append(results, map[string]any{"verb": "chroot", "code": code, "output": out})
		case "delete":
			if IsHostFS(e.FS.Name) {
				if err := e.host.remove(op.Path); err != nil {
					return results, err
				}
			} else {
				_, err := e.Must("rm -rf "+shellQuote(e.targetPath(op.Path)), time.Minute)
				if err != nil {
					return results, err
				}
			}
			results = append(results, map[string]any{"verb": "delete", "path": op.Path})
		default:
			return results, fmt.Errorf("unknown verb %q", op.Verb)
		}
	}
	return results, nil
}

// OpenHostFS re-opens a host-edited filesystem image for FUSE export (after mkfs/mount).
func (e *Editor) OpenHostFS(source, partition string) error {
	if !IsHostFS(e.FS.Name) {
		return fmt.Errorf("not a host-edited filesystem: %s", e.FS.Name)
	}
	if e.host == nil {
		if err := e.Start(); err != nil {
			return err
		}
	}
	e.host.image = source
	off, size := hostPartition(e.FS.Name, source, partition)
	e.host.offset = off
	e.host.size = size
	return nil
}

// HostFUSEBackend returns the FUSE backend for a host-edited filesystem (bfs/redoxfs).
func (e *Editor) HostFUSEBackend() fusefs.Backend {
	return e.host.fuseBackend()
}
