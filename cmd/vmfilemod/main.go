// vmfilemod — libguestfs-style host tool: boot a FileOS appliance VM (1 vCPU / 2 GiB), hot-plug a
// target disk image as USB mass storage, and edit its filesystem with the appliance's own tools.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/easydev-org/easy-vm-filemod/internal/filemod"
	"github.com/easydev-org/easy-vm-filemod/internal/fusefs"
	"github.com/easydev-org/easy-vm-filemod/internal/oci"
	"github.com/easydev-org/easy-vm-filemod/internal/vm"
)

const (
	defaultRepo = "ghcr.io/easydev-org/easy-vm-filemod"
	version     = "0.1.0"
)

func envOr(k, d string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return d
}

func usage() {
	fmt.Fprintf(os.Stderr, `vmfilemod — edit a disk image's filesystem from the host via a tiny appliance VM

Usage:
  vmfilemod pull <os>                      pull appliance disk from ghcr into cache
  vmfilemod info <fs>                      show which appliance OS / image serves a filesystem
  vmfilemod edit --fs <fs> --source <disk> [--source-format raw|qcow2|vmdk|vdi] [options]
  vmfilemod script --fs <fs> --source <disk> --script ops.json

Common options:
  --work <dir>          work dir (qemu logs, OVMF vars)   [VMFILEMOD_WORK]
  --cache <dir>         appliance cache dir               [VMFILEMOD_CACHE=/var/cache/easy-vm-filemod]
  --appliance <path>    local appliance raw/.zst (else cache/ghcr)
  --cpu <model>         QEMU CPU model (default qemu64; darwin/apfs pins GenuineIntel)
  --mem <MiB>           guest memory (default 2048)
  --smp <n>             vCPUs (default 1)
  --accel kvm|tcg       default kvm (TCG forbidden for CI but allowed for local debug)
  --ovmf-code/--ovmf-vars <path>
  --timeout <seconds>   boot/agent timeout (default 600)

edit options:
  --fs <name>           ext4|xfs|btrfs|vfat|ffs|ffs2|ufs|ufs2|hammer2|dragonfly-ufs|
                        zfs|illumos-ufs|illumos-zfs|redoxfs|bfs|apfs
  --source <file>       target disk (raw/qcow2/vmdk/vdi)
  --source-format <f>   default raw (or inferred from extension)
  --output <file>       copy edited source here (raw/qcow2) on close
  --output-format <f>   raw|qcow2 (default raw)
  --partition <N|auto>  mount a partition (or auto-detect root)
  --mkfs [--label X]    create the filesystem first
  --mount               mount (implied by --ls/--get/--put/--op/--chroot)
  --ls <path>           list a directory in the target
  --get <path>:<local>  copy a target file out
  --put <local>:<path>  copy a host file in
  --op <shell>          run a shell line in the appliance (repeatable)
  --chroot <cmd>        run a command with the target as root
  --script <file>       JSON array of ops (verb: mkfs/mount/ls/read/write/run/chroot/delete)
  --keep                leave the VM running after the edit (debug)

script:
  vmfilemod script --fs ext4 --source disk.raw --script ops.json [--output out.raw]

mount (FUSE: expose the mounted target filesystem as a host directory):
  vmfilemod mount --fs <fs> --source <disk> --mountpoint <dir> [--partition N|auto]
                   [--mkfs] [--ro] [--allow-other] [--keep]
  Requires root (CAP_SYS_ADMIN) and /dev/fuse on the host.
`)
}

func inferFormat(path string) string {
	switch strings.ToLower(filepath.Ext(path)) {
	case ".qcow2":
		return "qcow2"
	case ".vmdk":
		return "vmdk"
	case ".vdi":
		return "vdi"
	}
	return "raw"
}

type OsInfo struct {
	OS      string `json:"os"`
	Tag     string `json:"tag"`
	Image   string `json:"image"`
	NIC     string `json:"nic"`
	UsbCtrl string `json:"usb_ctrl"`
}

func applianceTag(osName string) string {
	return "disk-" + osName
}

func applianceCache(cacheDir, osName string) string {
	return filepath.Join(cacheDir, "disk-"+osName+".raw")
}

func ensureAppliance(cacheDir, osName, explicit string) (string, error) {
	if explicit != "" {
		return explicit, nil
	}
	raw := applianceCache(cacheDir, osName)
	if _, err := os.Stat(raw); err == nil {
		return raw, nil
	}
	repo := envOr("VMFILEMOD_REPO", defaultRepo)
	img := repo + ":" + applianceTag(osName)
	fmt.Fprintf(os.Stderr, "vmfilemod: pulling %s -> %s\n", img, raw)
	return oci.Pull(img, raw)
}

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	cmd := os.Args[1]
	args := os.Args[2:]
	switch cmd {
	case "help", "-h", "--help":
		usage()
		return
	case "info":
		if len(args) != 1 {
			fatal("info <fs>")
		}
		info(cmd, args[0], nil)
		return
	case "pull":
		if len(args) < 1 {
			fatal("pull <os>")
		}
		cache := os.Getenv("VMFILEMOD_CACHE")
		if cache == "" {
			cache = "/var/cache/easy-vm-filemod"
		}
		raw, err := ensureAppliance(cache, args[0], "")
		if err != nil {
			fatal("%v", err)
		}
		fmt.Println(raw)
		return
	case "edit":
		runEdit(args, false)
		return
	case "script":
		runEdit(args, true)
		return
	case "eval":
		runEval(args)
		return
	case "boot":
		runBoot(args)
		return
	case "mount":
		runMount(args)
		return
	default:
		usage()
		os.Exit(2)
	}
}

func fatal(f string, a ...any) {
	fmt.Fprintf(os.Stderr, "vmfilemod: "+f+"\n", a...)
	os.Exit(1)
}

func info(cmd, fsName string, fl *flag.FlagSet) {
	fs, ok := filemod.Supported[strings.ToLower(fsName)]
	if !ok {
		names := make([]string, 0)
		for k := range filemod.Supported {
			names = append(names, k)
		}
		fatal("unknown fs %q; known: %s", fsName, strings.Join(names, ", "))
	}
	prof := vm.Profiles[fs.OS]
	repo := envOr("VMFILEMOD_REPO", defaultRepo)
	info := OsInfo{OS: fs.OS, Tag: applianceTag(fs.OS), Image: repo + ":" + applianceTag(fs.OS), NIC: prof.NIC, UsbCtrl: prof.UsbCtrl}
	if filemod.IsHostFS(fs.Name) {
		info.Tag, info.Image, info.NIC, info.UsbCtrl = "", "host:"+fs.Name, "", ""
	}
	out, _ := json.MarshalIndent(info, "", "  ")
	fmt.Println(string(out))
}

func runEdit(args []string, scriptMode bool) {
	fs := flag.NewFlagSet("edit", flag.ExitOnError)
	fsName := fs.String("fs", "", "target filesystem")
	source := fs.String("source", "", "target disk image")
	sourceFormat := fs.String("source-format", "", "raw|qcow2|vmdk|vdi (default: by extension)")
	output := fs.String("output", "", "copy edited image to this file")
	outputFormat := fs.String("output-format", "raw", "raw|qcow2")
	partition := fs.String("partition", "", "N or auto")
	mkfs := fs.Bool("mkfs", false, "mkfs the target first")
	label := fs.String("label", "", "mkfs label")
	mount := fs.Bool("mount", false, "mount target")
	lsPath := fs.String("ls", "", "list a directory")
	get := multiFlag{}
	put := multiFlag{}
	ops := multiFlag{}
	chroot := fs.String("chroot", "", "chroot command")
	script := fs.String("script", "", "JSON ops script file")
	work := fs.String("work", envOr("VMFILEMOD_WORK", ""), "work dir")
	cache := fs.String("cache", envOr("VMFILEMOD_CACHE", "/var/cache/easy-vm-filemod"), "appliance cache dir")
	appliance := fs.String("appliance", "", "local appliance raw or .zst")
	cpu := fs.String("cpu", envOr("VMFILEMOD_CPU", ""), "CPU model (default: qemu64; darwin/apfs: Skylake-Client-v4 with GenuineIntel)")
	mem := fs.Int("mem", 2048, "memory MiB")
	smp := fs.Int("smp", 1, "vCPUs")
	accel := fs.String("accel", envOr("VMFILEMOD_ACCEL", "kvm"), "kvm|tcg")
	_ = fs.String("agent-mode", "evrp", "deprecated/ignored: only EVRP over virtio-serial is supported")
	ovmfCode := fs.String("ovmf-code", os.Getenv("VMFILEMOD_OVMF_CODE"), "OVMF code pflash")
	ovmfVars := fs.String("ovmf-vars", os.Getenv("VMFILEMOD_OVMF_VARS"), "OVMF vars pflash")
	timeout := fs.Int("timeout", 600, "agent boot timeout seconds")
	keep := fs.Bool("keep", false, "keep the VM running after the edit")
	_ = scriptMode
	fs.Var(&get, "get", "target-path:local")
	fs.Var(&put, "put", "local:target-path")
	fs.Var(&ops, "op", "appliance shell line")
	fs.Parse(args)

	if *fsName == "" {
		fatal("--fs is required")
	}
	if *source == "" {
		fatal("--source is required")
	}
	fsLower := strings.ToLower(*fsName)
	fsInfo, ok := filemod.Supported[fsLower]
	if !ok {
		fatal("unknown fs %q", *fsName)
	}
	workDir := *work
	if workDir == "" {
		d, err := os.MkdirTemp("", "vmfilemod-")
		if err != nil {
			fatal("%v", err)
		}
		workDir = d
	}
	rawAppliance := *appliance
	hostFS := filemod.IsHostFS(fsInfo.Name)
	if !hostFS {
		var err error
		rawAppliance, err = ensureAppliance(*cache, fsInfo.OS, *appliance)
		if err != nil {
			fatal("%v", err)
		}
	}
	format := *sourceFormat
	if format == "" {
		format = inferFormat(*source)
	}
	ed, err := filemod.New(fsLower, vm.Config{
		OS:          fsInfo.OS,
		Appliance:   rawAppliance,
		WorkDir:     workDir,
		CPU:         *cpu,
		MemMiB:      *mem,
		SMP:         *smp,
		Accel:       *accel,
		OVMFCode:    *ovmfCode,
		OVMFVars:    *ovmfVars,
		BootTimeout: time.Duration(*timeout) * time.Second,
	})
	if err != nil {
		fatal("%v", err)
	}
	if hostFS {
		ed.Partition = *partition
	}
	// For ZFS targets, "mount" means importing the pool and setting mountpoint.
	if err := ed.Open(*source, format); err != nil {
		fatal("open: %v", err)
	}
	defer func() {
		ed.Close()
		if !*keep {
			ed.Stop()
		}
	}()
	if *mkfs {
		fmt.Fprintf(os.Stderr, "vmfilemod: mkfs %s on %s\n", fsInfo.Name, ed.Device)
		if err := ed.Mkfs(*label, ""); err != nil {
			fatal("mkfs: %v", err)
		}
	}
	needMount := *mount || *lsPath != "" || len(get) > 0 || len(put) > 0 || *chroot != "" || *script != ""
	if hostFS && *partition != "" {
		// Host-edited filesystems already resolved the partition in Editor.Open (ed.Partition).
	} else if needMount && *partition != "" {
		if err := mountWithPartition(ed, *partition, *label); err != nil {
			fatal("mount: %v", err)
		}
	} else if needMount {
		if fsInfo.Name == "illumos-zfs" || fsInfo.Name == "zfs" {
			// import/create and use dataset mount
			if err := mountZFS(ed); err != nil {
				fatal("mount zfs: %v", err)
			}
		} else if err := ed.Mount("", *label); err != nil {
			fatal("mount: %v", err)
		}
	}
	for _, op := range ops {
		code, out, err := ed.Run(op, 2*time.Hour)
		fmt.Print(out)
		if err != nil {
			fatal("op: %v", err)
		}
		if code != 0 {
			fatal("op failed (%d): %s", code, op)
		}
	}
	if *lsPath != "" {
		entries, err := ed.Ls(*lsPath)
		if err != nil {
			fatal("ls: %v", err)
		}
		for _, n := range entries {
			fmt.Println(n)
		}
	}
	for _, pair := range put {
		parts := strings.SplitN(pair, ":", 2)
		if len(parts) != 2 {
			fatal("--put wants local:path, got %q", pair)
		}
		b, err := os.ReadFile(parts[0])
		if err != nil {
			fatal("%v", err)
		}
		if err := ed.Write(parts[1], b, 0o644); err != nil {
			fatal("put: %v", err)
		}
	}
	for _, pair := range get {
		parts := strings.SplitN(pair, ":", 2)
		if len(parts) != 2 {
			fatal("--get wants path:local, got %q", pair)
		}
		b, err := ed.Read(parts[0])
		if err != nil {
			fatal("get: %v", err)
		}
		if err := os.WriteFile(parts[1], b, 0o644); err != nil {
			fatal("%v", err)
		}
	}
	if *chroot != "" {
		code, out, err := ed.Chroot(*chroot, 2*time.Hour)
		fmt.Print(out)
		if err != nil {
			fatal("chroot: %v", err)
		}
		if code != 0 {
			fatal("chroot failed (%d)", code)
		}
	}
	if *script != "" {
		b, err := os.ReadFile(*script)
		if err != nil {
			fatal("%v", err)
		}
		results, err := ed.Apply(b)
		enc, _ := json.MarshalIndent(results, "", "  ")
		fmt.Println(string(enc))
		if err != nil {
			fatal("script: %v", err)
		}
	}
	if needMount && *script == "" {
		if err := ed.Umount(); err != nil {
			fatal("umount: %v", err)
		}
	}
	ed.Close()
	if *output != "" {
		if err := exportOutput(*source, format, *output, *outputFormat); err != nil {
			fatal("output: %v", err)
		}
	}
}

func mountWithPartition(ed *filemod.Editor, partition, subvol string) error {
	if partition == "auto" {
		// try lsblk/blkid; simplest: iterate partitions and try ro mount for /etc
		devs := ed.PartitionDevices()
		for _, d := range devs {
			if _, o, _ := ed.Run("mkdir -p /tmp/_p; umount /tmp/_p 2>/dev/null; mount -o ro "+d+" /tmp/_p 2>/dev/null && ([ -d /tmp/_p/etc ] || [ -d /tmp/_p/usr ]) && echo CAND; umount /tmp/_p 2>/dev/null; true", time.Minute); strings.Contains(o, "CAND") {
				return ed.Mount(d, subvol)
			}
		}
		return fmt.Errorf("auto partition: no root-like partition on %s", ed.Device)
	}
	devs := ed.PartitionDevices()
	for _, d := range devs {
		if strings.HasSuffix(d, partition) || strings.HasSuffix(d, "p"+partition) {
			return ed.Mount(d, subvol)
		}
	}
	return ed.Mount(ed.Device+partition, subvol)
}

func mountZFS(ed *filemod.Editor) error {
	// target device path
	dev := ed.Device
	if strings.HasPrefix(dev, "/dev/rdsk/") || strings.HasPrefix(dev, "/dev/dsk/") {
		// illumos: zpool accepts the short raw-device name (cXtYdZ)
		base := strings.TrimPrefix(strings.TrimPrefix(dev, "/dev/rdsk/"), "/dev/dsk/")
		base = strings.TrimPrefix(strings.TrimPrefix(base, "/dev/"), "/dev/")
		dev = base
	}
	cmd := fmt.Sprintf("mkdir -p /mnt; zpool import -f -N tank 2>/dev/null || zpool import -f -N $(zpool import 2>/dev/null | awk '/pool:/{print $2; exit}') 2>/dev/null; " +
		"zfs list 2>/dev/null | head; zfs set mountpoint=/mnt tank 2>/dev/null || zfs set mountpoint=/mnt $(zfs list -H -o name 2>/dev/null | head -1) 2>/dev/null; zfs mount -a 2>/dev/null; true")
	_, _, _ = ed.Run(cmd, 2*time.Minute)
	// An empty pool root at /mnt also makes `ls /mnt` empty, so probe the pool itself
	// rather than the mountpoint contents.
	if code, o, _ := ed.Run("zpool list -H -o name tank 2>/dev/null", time.Minute); code != 0 || strings.TrimSpace(o) == "" {
		// create a fresh pool if none exists
		if code, out, err := ed.Run("zpool create -f tank "+dev+" && zfs set mountpoint=/mnt tank", 2*time.Minute); err != nil || code != 0 {
			return fmt.Errorf("zpool create: %v %s", err, out)
		}
	}
	ed.Mounted = true
	return nil
}

func exportOutput(source, sourceFormat, output, outputFormat string) error {
	if outputFormat == sourceFormat && outputFormat == "raw" && filepath.Clean(source) == filepath.Clean(output) {
		return nil
	}
	if sourceFormat == outputFormat && outputFormat == "raw" && filepath.Clean(source) != filepath.Clean(output) {
		// sparse copy
		if err := os.MkdirAll(filepath.Dir(output), 0o755); err != nil {
			return err
		}
		return runCmd("cp", "--sparse=always", source, output)
	}
	args := []string{"convert", "-f", sourceFormat, "-O", outputFormat}
	if outputFormat == "raw" {
		args = append(args, "-S", "4k")
	} else {
		args = append(args, "-c")
	}
	args = append(args, source, output)
	return runCmd("qemu-img", args...)
}

func runCmd(name string, args ...string) error {
	fmt.Fprintf(os.Stderr, "+ %s %s\n", name, strings.Join(args, " "))
	cmd := execCommand(name, args...)
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	return cmd.Run()
}

type multiFlag []string

func (m *multiFlag) String() string     { return strings.Join(*m, ",") }
func (m *multiFlag) Set(v string) error { *m = append(*m, v); return nil }

// helper indirection so main.go doesn't import os/exec directly at top (keeps imports tidy)

func execCommand(name string, args ...string) *exec.Cmd { return exec.Command(name, args...) }

func runEval(args []string) {
	fs := flag.NewFlagSet("eval", flag.ExitOnError)
	osName := fs.String("os", "", "appliance OS")
	appliance := fs.String("appliance", "", "appliance raw disk (default: pull ghcr disk-<os>)")
	work := fs.String("work", "", "work dir")
	cache := fs.String("cache", envOr("VMFILEMOD_CACHE", "/var/cache/easy-vm-filemod"), "cache dir")
	script := fs.String("script", "", "shell script to run in the appliance")
	upload := fs.String("upload", "", "local file:guest-path")
	cpu := fs.String("cpu", envOr("VMFILEMOD_CPU", vm.DefaultCPU), "CPU model")
	mem := fs.Int("mem", 2048, "memory MiB")
	smp := fs.Int("smp", 1, "vCPUs")
	accel := fs.String("accel", envOr("VMFILEMOD_ACCEL", "kvm"), "kvm|tcg")
	_ = fs.String("agent-mode", "evrp", "deprecated/ignored: only EVRP over virtio-serial is supported")
	timeout := fs.Int("timeout", 600, "boot timeout seconds")
	fs.Parse(args)
	if *osName == "" || *script == "" {
		fatal("eval requires --os and --script")
	}
	raw, err := ensureAppliance(*cache, *osName, *appliance)
	if err != nil {
		fatal("%v", err)
	}
	workDir := *work
	if workDir == "" {
		d, _ := os.MkdirTemp("", "vmfilemod-eval-")
		workDir = d
	}
	v, err := vm.Start(vm.Config{
		OS: *osName, Appliance: raw, WorkDir: workDir, CPU: *cpu, MemMiB: *mem, SMP: *smp,
		Accel: *accel, BootTimeout: time.Duration(*timeout) * time.Second,
	})
	if err != nil {
		fatal("start: %v", err)
	}
	defer v.Stop()
	if *upload != "" {
		parts := strings.SplitN(*upload, ":", 2)
		if len(parts) != 2 {
			fatal("--upload wants local:guest")
		}
		b, err := os.ReadFile(parts[0])
		if err != nil {
			fatal("%v", err)
		}
		if err := v.EVRP().WriteFile(parts[1], b); err != nil {
			fatal("upload: %v", err)
		}
	}
	b, err := os.ReadFile(*script)
	if err != nil {
		fatal("%v", err)
	}
	code, out, err := v.Exec(string(b), 2*time.Hour)
	fmt.Print(out)
	if err != nil {
		fatal("eval: %v", err)
	}
	if code != 0 {
		fatal("eval failed (%d)", code)
	}
}

// runBoot boots an appliance and runs the given shell command(s) (helper for userland tests).
func runBoot(args []string) {
	// alias of eval without file script: --os X --cmd '...'
	var rest []string
	var cmd string
	scriptFile := ""
	for i := 0; i < len(args); i++ {
		if args[i] == "--cmd" && i+1 < len(args) {
			cmd = args[i+1]
			i++
			continue
		}
		if args[i] == "--script" && i+1 < len(args) {
			scriptFile = args[i+1]
			i++
			continue
		}
		rest = append(rest, args[i])
	}
	if scriptFile != "" {
		rest = append(rest, "--script", scriptFile)
		runEval(rest)
		return
	}
	tmp, _ := os.CreateTemp("", "vmfilemod-cmd-*.sh")
	tmp.WriteString(cmd)
	tmp.Close()
	defer os.Remove(tmp.Name())
	rest = append(rest, "--script", tmp.Name())
	runEval(rest)
}

func runMount(args []string) {
	fs := flag.NewFlagSet("mount", flag.ExitOnError)
	fsName := fs.String("fs", "", "target filesystem")
	source := fs.String("source", "", "target disk image")
	sourceFormat := fs.String("source-format", "", "raw|qcow2|vmdk|vdi (default: by extension)")
	partition := fs.String("partition", "", "N or auto")
	mkfs := fs.Bool("mkfs", false, "mkfs the target first")
	label := fs.String("label", "", "mkfs label")
	mountpoint := fs.String("mountpoint", "", "host directory to mount on")
	work := fs.String("work", envOr("VMFILEMOD_WORK", ""), "work dir")
	cache := fs.String("cache", envOr("VMFILEMOD_CACHE", "/var/cache/easy-vm-filemod"), "appliance cache dir")
	appliance := fs.String("appliance", "", "local appliance raw or .zst")
	cpu := fs.String("cpu", envOr("VMFILEMOD_CPU", ""), "CPU model")
	mem := fs.Int("mem", 2048, "memory MiB")
	smp := fs.Int("smp", 1, "vCPUs")
	accel := fs.String("accel", envOr("VMFILEMOD_ACCEL", "kvm"), "kvm|tcg")
	ovmfCode := fs.String("ovmf-code", os.Getenv("VMFILEMOD_OVMF_CODE"), "OVMF code pflash")
	ovmfVars := fs.String("ovmf-vars", os.Getenv("VMFILEMOD_OVMF_VARS"), "OVMF vars pflash")
	timeout := fs.Int("timeout", 600, "boot timeout seconds")
	ro := fs.Bool("ro", false, "mount read-only")
	allowOther := fs.Bool("allow-other", false, "allow other users to access the mount")
	uid := fs.Int("uid", -1, "owner uid for the FUSE mount (default: $SUDO_UID or current uid)")
	gid := fs.Int("gid", -1, "owner gid for the FUSE mount (default: $SUDO_GID or current gid)")
	debug := fs.Bool("debug", false, "log FUSE requests to stderr")
	keep := fs.Bool("keep", false, "keep the appliance VM running after unmount")
	fs.Parse(args)
	if *fsName == "" || *source == "" || *mountpoint == "" {
		fatal("mount requires --fs, --source and --mountpoint")
	}
	fsLower := strings.ToLower(*fsName)
	fsInfo, ok := filemod.Supported[fsLower]
	if !ok {
		fatal("unknown fs %q", *fsName)
	}
	workDir := *work
	if workDir == "" {
		d, err := os.MkdirTemp("", "vmfilemod-mount-")
		if err != nil {
			fatal("%v", err)
		}
		workDir = d
	}
	rawAppliance := *appliance
	hostFS := filemod.IsHostFS(fsInfo.Name)
	if !hostFS {
		var err error
		rawAppliance, err = ensureAppliance(*cache, fsInfo.OS, *appliance)
		if err != nil {
			fatal("%v", err)
		}
	}
	format := *sourceFormat
	if format == "" {
		format = inferFormat(*source)
	}
	ed, err := filemod.New(fsLower, vm.Config{
		OS: fsInfo.OS, Appliance: rawAppliance, WorkDir: workDir, CPU: *cpu, MemMiB: *mem,
		SMP: *smp, Accel: *accel, OVMFCode: *ovmfCode, OVMFVars: *ovmfVars,
		BootTimeout: time.Duration(*timeout) * time.Second,
	})
	if err != nil {
		fatal("%v", err)
	}
	if hostFS {
		ed.Partition = *partition
	}
	if err := ed.Open(*source, format); err != nil {
		fatal("open: %v", err)
	}
	if hostFS && *mkfs {
		// hostFS Open does not resolve the partition after mkfs; Mkfs initializes the slice.
		if err := ed.Mkfs(*label, ""); err != nil {
			fatal("mkfs: %v", err)
		}
		*mkfs = false
	}
	defer func() {
		ed.Close()
		if !*keep {
			ed.Stop()
		}
	}()
	if *mkfs {
		fmt.Fprintf(os.Stderr, "vmfilemod: mkfs %s on %s\n", fsInfo.Name, ed.Device)
		if err := ed.Mkfs(*label, ""); err != nil {
			fatal("mkfs: %v", err)
		}
	}
	if *partition != "" && !hostFS {
		if err := mountWithPartition(ed, *partition, *label); err != nil {
			fatal("mount: %v", err)
		}
	} else if fsInfo.Name == "illumos-zfs" || fsInfo.Name == "zfs" {
		if err := mountZFS(ed); err != nil {
			fatal("mount zfs: %v", err)
		}
	} else if err := ed.Mount("", *label); err != nil {
		fatal("mount: %v", err)
	}
	var backend fusefs.Backend
	if hostFS {
		// Host-edited filesystems (bfs/redoxfs): expose the image through the host tools.
		if err := ed.OpenHostFS(*source, *partition); err != nil {
			fatal("%v", err)
		}
		backend = ed.HostFUSEBackend()
	} else {
		backend, err = ed.FUSEBackend()
		if err != nil {
			fatal("%v", err)
		}
	}
	mountUID, mountGID := uint32(*uid), uint32(*gid)
	if *uid < 0 {
		if v, err := strconv.Atoi(os.Getenv("SUDO_UID")); err == nil {
			mountUID = uint32(v)
		} else {
			mountUID = uint32(os.Getuid())
		}
	}
	if *gid < 0 {
		if v, err := strconv.Atoi(os.Getenv("SUDO_GID")); err == nil {
			mountGID = uint32(v)
		} else {
			mountGID = uint32(os.Getgid())
		}
	}
	srv, err := fusefs.Mount(backend, *mountpoint, fusefs.Options{
		UID:         mountUID,
		GID:         mountGID,
		ReadOnly:    *ro,
		AllowOther:  *allowOther,
		DefaultPerm: false,
		Debug:       *debug,
		Logger:      func(f string, a ...any) { fmt.Fprintf(os.Stderr, f+"\n", a...) },
	})
	if err != nil {
		fatal("fuse mount: %v", err)
	}
	fmt.Fprintf(os.Stderr, "vmfilemod: %s mounted at %s (Ctrl-C to unmount)\n", fsInfo.Name, *mountpoint)
	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGINT, syscall.SIGTERM)
	select {
	case <-sig:
		if err := srv.Unmount(); err != nil {
			fmt.Fprintf(os.Stderr, "vmfilemod: unmount: %v\n", err)
		}
	case <-srv.Done():
		// The filesystem was unmounted externally (e.g. `umount`/`fusermount -u`); the kernel
		// closed /dev/fuse, so just exit and let the deferred Close/Stop flush the guest.
	}
}
