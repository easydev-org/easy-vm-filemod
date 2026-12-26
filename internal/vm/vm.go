// Package vm boots one of the FileOS appliance disks under QEMU (q35 + OVMF firmware),
// connects to its EVRP guest channel over virtio-serial (easy-vm-virtio evcore), and hot-plugs
// target disks over QMP as USB mass storage.
package vm

import (
	"bufio"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/easydev-org/easy-vm-filemod/internal/evrp"
	"github.com/easydev-org/easy-vm-filemod/internal/qmp"
)

// Profile describes how an appliance OS must be launched.
type Profile struct {
	OS        string
	UsbCtrl   string // qemu-xhci | usb-ehci
	UsbBus    string // xhci.0 | ehci.0
	NIC       string // virtio-net-pci | e1000
	NeedsXHCI bool
}

var Profiles = map[string]Profile{
	"linux":     {OS: "linux", UsbCtrl: "qemu-xhci", UsbBus: "xhci.0", NIC: "virtio-net-pci"},
	"netbsd":    {OS: "netbsd", UsbCtrl: "qemu-xhci", UsbBus: "xhci.0", NIC: "virtio-net-pci"},
	"openbsd":   {OS: "openbsd", UsbCtrl: "qemu-xhci", UsbBus: "xhci.0", NIC: "virtio-net-pci"},
	"freebsd":   {OS: "freebsd", UsbCtrl: "qemu-xhci", UsbBus: "xhci.0", NIC: "virtio-net-pci"},
	"dragonfly": {OS: "dragonfly", UsbCtrl: "usb-ehci", UsbBus: "ehci.0", NIC: "virtio-net-pci"},
	"illumos":   {OS: "illumos", UsbCtrl: "qemu-xhci", UsbBus: "xhci.0", NIC: "virtio-net-pci"},
	// PureDarwin (Darwin/XNU) appliance: OVMF + virtio-blk, e1000 NIC (the PureDarwin minimal image
	// has no virtio-net driver wired to configd). XNU's early AppleAPIC setup requires the
	// GenuineIntel vendor string; the caller (filemod) pins the CPU model when OS == "darwin".
	"darwin": {OS: "darwin", UsbCtrl: "qemu-xhci", UsbBus: "xhci.0", NIC: "e1000"},
	// redox/haiku are only booted directly by the e2e drivers (their target filesystems are
	// host-edited); they still have an EVRP channel and a USB controller for hotplug tests.
	"redox": {OS: "redox", UsbCtrl: "qemu-xhci", UsbBus: "xhci.0"},
	"haiku": {OS: "haiku", UsbCtrl: "qemu-xhci", UsbBus: "xhci.0"},
	// "scratch": generic profile for the e2e-scratch boot tests (OS is selected by the disk's
	// own bootloader, not by the profile).
	"scratch": {OS: "scratch", UsbCtrl: "qemu-xhci", UsbBus: "xhci.0"},
}

// DefaultCPU is the vendor-neutral x86-64 baseline (QEMU's generic model, no Intel-only SEP/TSX).
const DefaultCPU = "qemu64"

// Config configures one appliance VM.
type Config struct {
	OS          string
	Appliance   string // raw disk (path; .zst accepted and auto-decompressed)
	WorkDir     string
	CPU         string
	MemMiB      int
	SMount      int // unused; kept for clarity of struct size
	SMP         int
	Accel       string
	OVMFCode    string
	OVMFVars    string
	BootTimeout time.Duration
	Quiet       bool
	// EvrpSocket: override the EVRP chardev socket path (default <WorkDir>/evrp.sock).
	EvrpSocket string

	// Machine overrides the default "-machine q35,accel=<Accel>,vmport=off".
	Machine string
	// BootMode: "firmware" (default, OVMF pflash), "bios" (no firmware pflash, e.g. Haiku),
	// or "direct" (-kernel <Kernel> -append <Append>, no firmware).
	BootMode string
	Kernel   string
	Append   string
	// ExtraArgs are appended to the QEMU command line.
	ExtraArgs []string
	// UsbCtrl overrides the profile's USB controller (e.g. "usb-ehci" for DragonFly).
	UsbCtrl string
	// NoUSB omits the USB controller device entirely.
	NoUSB bool
	// RootBus: "virtio" (default), "ahci" (ide-hd on ahci.0) or "ide" (ide-hd on ide.0).
	RootBus string
	// NoSnapshot disables snapshot=on on the appliance root disk.
	NoSnapshot bool
	// ExtraDisks are attached at QEMU launch (used by the e2e drivers).
	ExtraDisks []DiskSpec
	// BootKey is a QMP qcode key sent every second while waiting for EVRP (e.g. "ret" to
	// dismiss a bootloader menu on Redox/Haiku).
	BootKey      string
	BootKeyDelay time.Duration
	// NIC overrides the NIC: "" = profile default (only illumos/darwin have one), "-" = no NIC,
	// anything else = device model with a user netdev (e.g. "virtio-net-pci").
	NIC string
}

// DiskSpec describes a disk attached at QEMU launch.
type DiskSpec struct {
	Path      string
	Format    string // default raw
	Bus       string // "usb" | "ahci" | "ide" | "virtio"
	Index     int    // bus index for ahci/ide (default 1)
	BootIndex int    // for virtio
}

// VM is a running appliance.
type VM struct {
	cfg          Config
	prof         Profile
	work         string
	cmd          *exec.Cmd
	qmp          *qmp.Client
	evrp         *evrp.Client
	evrpListener net.Listener
	console      string
	seq          int
	closed       bool
}

func ovmfDefaults(c *Config) {
	if c.OVMFCode == "" {
		c.OVMFCode = firstExisting("/usr/share/OVMF/OVMF_CODE_4M.fd", "/usr/share/OVMF/OVMF_CODE.fd", "/usr/share/ovmf/OVMF_CODE.fd")
	}
	if c.OVMFVars == "" {
		c.OVMFVars = firstExisting("/usr/share/OVMF/OVMF_VARS_4M.fd", "/usr/share/OVMF/OVMF_VARS.fd", "/usr/share/ovmf/OVMF_VARS.fd")
	}
}

func firstExisting(ps ...string) string {
	for _, p := range ps {
		if st, err := os.Stat(p); err == nil && !st.IsDir() {
			return p
		}
	}
	return ""
}

// Start launches QEMU and waits for the EVRP guest channel.
func Start(cfg Config) (*VM, error) {
	prof, ok := Profiles[cfg.OS]
	if !ok {
		return nil, fmt.Errorf("unknown OS %q", cfg.OS)
	}
	if cfg.OS == "darwin" {
		// XNU keys early AppleAPIC setup off the GenuineIntel vendor string; the vendor-neutral
		// qemu64 model (and AMD models) panic before launchd. Pin a modern Intel model with the
		// GenuineIntel vendor (no AVX-512; matches the e2e-scratch Darwin VM).
		if cfg.CPU == "" || !strings.Contains(cfg.CPU, "vendor=GenuineIntel") {
			cfg.CPU = "Skylake-Client-v4,vendor=GenuineIntel,-pdpe1gb,+invtsc"
		}
	} else if cfg.CPU == "" {
		cfg.CPU = DefaultCPU
	}
	if cfg.MemMiB == 0 {
		cfg.MemMiB = 2048
	}
	if cfg.SMP == 0 {
		cfg.SMP = 1
	}
	if cfg.OS == "darwin" && cfg.SMP < 4 {
		// PureDarwin's boot races at 1 vCPU: the root device stays "Still waiting for root
		// device" when evcore attaches (measured 1/1 at 4 vCPUs, 0/2 at 1 vCPU).
		cfg.SMP = 4
	}
	if cfg.Accel == "" {
		cfg.Accel = "kvm"
	}
	if cfg.BootTimeout == 0 {
		cfg.BootTimeout = 600 * time.Second
	}
	if cfg.BootMode == "" {
		cfg.BootMode = "firmware"
	}
	if cfg.BootMode == "firmware" {
		ovmfDefaults(&cfg)
		if cfg.OVMFCode == "" || cfg.OVMFVars == "" {
			return nil, fmt.Errorf("OVMF firmware not found; set VMFILEMOD_OVMF_CODE / VMFILEMOD_OVMF_VARS")
		}
	}
	if cfg.WorkDir == "" {
		d, err := os.MkdirTemp("", "vmfilemod-")
		if err != nil {
			return nil, err
		}
		cfg.WorkDir = d
	}
	if err := os.MkdirAll(cfg.WorkDir, 0o755); err != nil {
		return nil, err
	}
	if cfg.Accel == "kvm" {
		if _, err := os.Stat("/dev/kvm"); err != nil {
			return nil, fmt.Errorf("/dev/kvm not available: %v (KVM is required for accel=kvm; pass --accel tcg to allow TCG)", err)
		}
	}
	raw, cleanup, err := resolveAppliance(cfg.Appliance, cfg.WorkDir)
	if err != nil {
		return nil, err
	}
	_ = cleanup // keep decompressed cache in workdir

	var vars string
	if cfg.BootMode == "firmware" {
		vars = filepath.Join(cfg.WorkDir, "OVMF_VARS.fd")
		if _, err := os.Stat(vars); err != nil {
			if err := copyFile(cfg.OVMFVars, vars); err != nil {
				return nil, err
			}
		}
	}
	qmpPath := filepath.Join(cfg.WorkDir, "qmp.sock")
	_ = os.Remove(qmpPath)
	console := filepath.Join(cfg.WorkDir, "console.log")
	_ = os.Remove(console)

	// EVRP over virtio-serial is the only guest control channel: every appliance disk ships the
	// evcore driver (easy-vm-virtio): no guest agent, no guestfwd/NIC for control, no fixed port.
	evSock := cfg.EvrpSocket
	if evSock == "" {
		evSock = filepath.Join(cfg.WorkDir, "evrp.sock")
	}
	_ = os.Remove(evSock)
	// Listen BEFORE qemu starts: the chardev uses server=off, so qemu dials this socket at startup.
	evrpListener, err := net.Listen("unix", evSock)
	if err != nil {
		return nil, fmt.Errorf("evrp listen %s: %w", evSock, err)
	}

	machine := cfg.Machine
	if machine == "" {
		machine = "q35,accel=" + cfg.Accel + ",vmport=off"
	}
	args := []string{
		"-machine", machine,
		"-cpu", cfg.CPU,
		"-smp", fmt.Sprint(cfg.SMP),
		"-m", fmt.Sprint(cfg.MemMiB),
		"-serial", "file:" + console,
		"-display", "none",
		"-qmp", "unix:" + qmpPath + ",server=on,wait=off",
	}
	switch cfg.BootMode {
	case "firmware":
		args = append(args,
			"-drive", "if=pflash,format=raw,readonly=on,file="+cfg.OVMFCode,
			"-drive", "if=pflash,format=raw,file="+vars)
	case "direct":
		if cfg.Kernel == "" {
			evrpListener.Close()
			return nil, fmt.Errorf("boot-mode direct requires --kernel")
		}
		args = append(args, "-kernel", cfg.Kernel)
		if cfg.Append != "" {
			args = append(args, "-append", cfg.Append)
		}
	case "bios":
		// no firmware pflash
	default:
		evrpListener.Close()
		return nil, fmt.Errorf("unknown boot-mode %q", cfg.BootMode)
	}
	rootDrive := "file=" + raw + ",if=none,format=raw,discard=unmap,id=appl"
	if !cfg.NoSnapshot {
		rootDrive += ",snapshot=on"
	}
	args = append(args, "-drive", rootDrive)
	switch cfg.RootBus {
	case "", "virtio":
		args = append(args, "-device", "virtio-blk-pci,drive=appl,bootindex=0")
	case "ahci":
		args = append(args,
			"-device", "ich9-ahci,id=ahci",
			"-device", "ide-hd,drive=appl,bus=ahci.0,bootindex=0")
	case "ide":
		args = append(args, "-device", "ide-hd,drive=appl,bus=ide.0,bootindex=0")
	default:
		evrpListener.Close()
		return nil, fmt.Errorf("unknown root-bus %q", cfg.RootBus)
	}
	// illumos's net0 waits for DHCP and PureDarwin's boot waits for its e1000 network to come up
	// (configd) before IOKit quiesces; keep the NIC (no guestfwd) for those two.
	nic := cfg.NIC
	if nic == "" {
		if prof.NIC != "" && (prof.OS == "illumos" || prof.OS == "darwin") {
			nic = prof.NIC
		} else if cfg.BootMode == "firmware" {
			// Firmware-booted appliances (illumos especially) expect a NIC at boot; the old
			// Python launcher always added virtio-net-pci in firmware mode.
			nic = "virtio-net-pci"
		}
	}
	if nic == "-" {
		nic = ""
	}
	if nic != "" {
		args = append(args,
			"-netdev", "user,id=agentnet",
			"-device", nic+",netdev=agentnet",
		)
	}
	usbCtrl := prof.UsbCtrl
	if cfg.UsbCtrl != "" {
		usbCtrl = cfg.UsbCtrl
	}
	usbBus := prof.UsbBus
	if strings.Contains(usbCtrl, "ehci") {
		usbBus = "ehci.0"
	} else if strings.Contains(usbCtrl, "xhci") {
		usbBus = "xhci.0"
	}
	if !cfg.NoUSB {
		args = append(args, "-device", usbCtrl+",id="+strings.TrimSuffix(usbBus, ".0"))
	}
	if prof.OS == "freebsd" {
		// A PCIe root port gives the FreeBSD target disk a hot-plug slot for virtio-blk-pci
		// (q35's pcie.0 root bus itself does not support hotplug).
		args = append(args, "-device", "pcie-root-port,id=hpbus,chassis=1")
	}
	for i, d := range cfg.ExtraDisks {
		fmtName := d.Format
		if fmtName == "" {
			fmtName = "raw"
		}
		node := fmt.Sprintf("ex%d", i)
		args = append(args, "-drive", "file="+d.Path+",if=none,format="+fmtName+",discard=unmap,id="+node)
		switch d.Bus {
		case "usb":
			args = append(args, "-device", "usb-storage,bus="+usbBus+",drive="+node+",id=usb-"+node)
		case "ahci":
			idx := d.Index
			if idx == 0 {
				idx = 1
			}
			args = append(args, "-device", fmt.Sprintf("ide-hd,drive=%s,bus=ahci.%d", node, idx))
		case "ide":
			idx := d.Index
			if idx == 0 {
				idx = 1
			}
			args = append(args, "-device", fmt.Sprintf("ide-hd,drive=%s,bus=ide.%d", node, idx))
		case "virtio":
			dev := "virtio-blk-pci,drive=" + node
			if d.BootIndex > 0 {
				dev += fmt.Sprintf(",bootindex=%d", d.BootIndex)
			}
			args = append(args, "-device", dev)
		default:
			evrpListener.Close()
			return nil, fmt.Errorf("unknown extra-disk bus %q", d.Bus)
		}
	}
	args = append(args, cfg.ExtraArgs...)
	// QEMU dials our unix listener (server=off) and bridges the bytes to the guest port.
	args = append(args,
		"-chardev", "socket,id=evrp,path="+evSock+",server=off",
		"-device", "virtio-serial-pci-non-transitional",
		"-device", "virtserialport,chardev=evrp,name=fileos",
	)
	v := &VM{cfg: cfg, prof: prof, work: cfg.WorkDir, console: console}
	v.cmd = exec.Command("qemu-system-x86_64", args...)
	if qf, err := os.Create(filepath.Join(cfg.WorkDir, "qemu.log")); err == nil {
		v.cmd.Stdout, v.cmd.Stderr = qf, qf
	}
	if err := v.cmd.Start(); err != nil {
		evrpListener.Close()
		return nil, fmt.Errorf("start qemu: %w", err)
	}

	type acceptRes struct {
		c   net.Conn
		err error
	}
	ach := make(chan acceptRes, 1)
	go func() {
		c, err := evrpListener.Accept()
		ach <- acceptRes{c, err}
	}()
	type qmpRes struct {
		c   *qmp.Client
		err error
	}
	qch := make(chan qmpRes, 1)
	go func() {
		c, err := qmp.Dial(qmpPath, 30*time.Second)
		qch <- qmpRes{c, err}
	}()

	startedAt := time.Now()
	var conn net.Conn
	var ev *evrp.Client
	var qc *qmp.Client
	var qerr error
	deadline := time.Now().Add(cfg.BootTimeout)
	lastKey := time.Time{}
	var lastErr error
	for time.Now().Before(deadline) {
		select {
		case ar := <-ach:
			if ar.err != nil {
				lastErr = ar.err
			} else {
				conn = ar.c
			}
		case qr := <-qch:
			qc, qerr = qr.c, qr.err
		default:
		}
		if conn != nil && ev == nil {
			ev = evrp.NewClient(conn)
		}
		if ev != nil {
			if err := ev.Ping(); err == nil {
				lastErr = nil
				break
			} else {
				lastErr = err
			}
		}
		if cfg.BootKey != "" && qc != nil && time.Since(startedAt) >= cfg.BootKeyDelay && time.Since(lastKey) >= time.Second {
			_ = v.sendKeyOn(qc, cfg.BootKey)
			lastKey = time.Now()
		}
		time.Sleep(500 * time.Millisecond)
	}
	if lastErr != nil || ev == nil {
		tail := v.ConsoleTail(4000)
		if ev != nil {
			ev.Close()
		}
		evrpListener.Close()
		if qc != nil {
			qc.Close()
		}
		v.Stop()
		return nil, fmt.Errorf("evrp guest never answered within %s: %v\n%s", cfg.BootTimeout, lastErr, tail)
	}
	if qc == nil {
		// QMP socket can appear a moment after QEMU starts; wait for the dial goroutine.
		select {
		case qr := <-qch:
			qc, qerr = qr.c, qr.err
		case <-time.After(30 * time.Second):
			qerr = fmt.Errorf("qmp socket %s never appeared", qmpPath)
		}
	}
	if qerr != nil || qc == nil {
		ev.Close()
		evrpListener.Close()
		v.Stop()
		return nil, fmt.Errorf("qmp: %v", qerr)
	}
	v.evrp = ev
	v.evrpListener = evrpListener
	v.qmp = qc
	return v, nil
}

// EVRP returns the connected EVRP client.
func (v *VM) EVRP() *evrp.Client { return v.evrp }

// sendKeyOn sends a QMP send-key event using an explicit client.
func (v *VM) sendKeyOn(c *qmp.Client, key string) error {
	_, err := c.Execute("send-key", map[string]any{
		"keys": []any{map[string]any{"type": "qcode", "data": key}},
	})
	return err
}

// SendKey sends one key press (QKeyCode name, e.g. "ret") to the guest.
func (v *VM) SendKey(key string) error {
	if v.qmp == nil {
		return fmt.Errorf("qmp not connected")
	}
	return v.sendKeyOn(v.qmp, key)
}

// QMP executes one raw QMP command on the running VM.
func (v *VM) QMP(cmd string, args map[string]any) error {
	if v.qmp == nil {
		return fmt.Errorf("qmp not connected")
	}
	_, err := v.qmp.Execute(cmd, args)
	return err
}

// ConsolePath returns the path of the serial console log.
func (v *VM) ConsolePath() string { return v.console }

// WorkDir returns the VM work directory.
func (v *VM) WorkDir() string { return v.work }

// IsEVRP reports whether this VM uses the virtio-serial EVRP channel (always true).
func (v *VM) IsEVRP() bool { return v.evrp != nil }

// ConsoleTail returns the last n bytes of the serial console log.
func (v *VM) ConsoleTail(n int) string {
	b, err := os.ReadFile(v.console)
	if err != nil {
		return "(no console output)"
	}
	if len(b) > n {
		b = b[len(b)-n:]
	}
	return string(b)
}

// Exec runs a shell command in the guest.
func (v *VM) Exec(line string, timeout time.Duration) (int, string, error) {
	if os.Getenv("VMFILEMOD_DEBUG") != "" {
		fmt.Fprintf(os.Stderr, "vmfilemod: exec %q (timeout %s)\n", line[:min(len(line), 60)], timeout)
	}
	defer func(t0 time.Time) {
		if os.Getenv("VMFILEMOD_DEBUG") != "" {
			fmt.Fprintf(os.Stderr, "vmfilemod: exec done in %s\n", time.Since(t0))
		}
	}(time.Now())
	return v.evrp.Exec(line, timeout)
}

// MustExec runs a shell command in the guest and errors on non-zero exit.
func (v *VM) MustExec(line string, timeout time.Duration) (string, error) {
	code, out, err := v.Exec(line, timeout)
	if err != nil {
		return out, err
	}
	if code != 0 {
		return out, fmt.Errorf("command failed (%d): %s", code, out)
	}
	return out, nil
}

// AttachUSB hot-plugs a disk image as usb-storage on the profile's USB bus (used by tests and
// generic callers that want the USB path on every OS, including FreeBSD).
func (v *VM) AttachUSB(path, format string) (*Attached, error) {
	if format == "" {
		format = "raw"
	}
	v.seq++
	node := fmt.Sprintf("hp%d", v.seq)
	if _, err := v.qmp.Execute("blockdev-add", map[string]any{
		"driver":    format,
		"node-name": node,
		"file":      map[string]any{"driver": "file", "filename": path},
	}); err != nil {
		return nil, fmt.Errorf("blockdev-add %s (%s): %w", path, format, err)
	}
	devID := "usb-" + node
	if _, err := v.qmp.Execute("device_add", map[string]any{
		"driver": "usb-storage",
		"bus":    v.prof.UsbBus,
		"drive":  node,
		"id":     devID,
	}); err != nil {
		_, _ = v.qmp.Execute("blockdev-del", map[string]any{"node-name": node})
		return nil, fmt.Errorf("device_add usb-storage: %w", err)
	}
	a := &Attached{vm: v, Path: path, Format: format, node: node, devID: devID}
	if err := a.waitDevice(); err != nil {
		_ = a.Detach()
		return nil, err
	}
	return a, nil
}

// Attach hot-plugs a disk image into the running VM as USB mass storage and returns a handle.
// format is a QEMU block driver: raw, qcow2, vmdk, vdi, ...
func (v *VM) Attach(path, format string) (*Attached, error) {
	if format == "" {
		format = "raw"
	}
	v.seq++
	node := fmt.Sprintf("hp%d", v.seq)
	args := map[string]any{
		"driver":    format,
		"node-name": node,
		"file":      map[string]any{"driver": "file", "filename": path},
	}
	if format == "qcow2" {
		// no cache tweaks needed; defaults are safe
	}
	if _, err := v.qmp.Execute("blockdev-add", args); err != nil {
		return nil, fmt.Errorf("blockdev-add %s (%s): %w", path, format, err)
	}
	devID := "usb-" + node
	// FreeBSD: hot-plug the target as a second virtio-blk-pci disk (/dev/vtbd1) instead of
	// usb-storage. Its xhci(4)+umass(4) path caps bulk transfers at 64 KiB in practice (larger
	// WRITE(10) CDBs fail with a CAM CCB error and retry for minutes), which breaks ZFS pool
	// label/vdev writes (128 KiB+). The appliance kernel already has native virtio_blk for
	// its root disk, so a second virtio-blk is both faster and avoids the USB path entirely.
	if v.prof.OS == "freebsd" {
		devID = "vblk-" + node
		if _, err := v.qmp.Execute("device_add", map[string]any{
			"driver": "virtio-blk-pci",
			"bus":    "hpbus",
			"drive":  node,
			"id":     devID,
		}); err != nil {
			_, _ = v.qmp.Execute("blockdev-del", map[string]any{"node-name": node})
			return nil, fmt.Errorf("device_add virtio-blk-pci: %w", err)
		}
	} else if _, err := v.qmp.Execute("device_add", map[string]any{
		"driver": "usb-storage",
		"bus":    v.prof.UsbBus,
		"drive":  node,
		"id":     devID,
	}); err != nil {
		_, _ = v.qmp.Execute("blockdev-del", map[string]any{"node-name": node})
		return nil, fmt.Errorf("device_add usb-storage: %w", err)
	}
	a := &Attached{vm: v, Path: path, Format: format, node: node, devID: devID}
	if err := a.waitDevice(); err != nil {
		_ = a.Detach()
		return nil, err
	}
	return a, nil
}

// Stop shuts the VM down (EVRP shutdown -> qmp quit -> kill).
func (v *VM) Stop() {
	if v.closed {
		return
	}
	v.closed = true
	if v.evrp != nil {
		_ = v.evrp.Shutdown(evrp.ShutdownPoweroff)
	}
	if v.cmd != nil && v.cmd.Process != nil {
		done := make(chan struct{})
		go func() { _ = v.cmd.Wait(); close(done) }()
		// illumos clean shutdown takes 30-60s; give it time so the disk is not left dirty.
		waitShutdown := 20 * time.Second
		if v.prof.OS == "illumos" {
			waitShutdown = 90 * time.Second
		}
		select {
		case <-done:
		case <-time.After(waitShutdown):
			if v.qmp != nil {
				_, _ = v.qmp.Execute("quit", nil)
			}
			select {
			case <-done:
			case <-time.After(10 * time.Second):
				_ = v.cmd.Process.Kill()
			}
		}
	}
	if v.qmp != nil {
		v.qmp.Close()
	}
	if v.evrp != nil {
		_ = v.evrp.Close()
	}
	if v.evrpListener != nil {
		_ = v.evrpListener.Close()
	}
	// wait for the fixed port to be released
	time.Sleep(700 * time.Millisecond)
}

func resolveAppliance(path, work string) (string, func(), error) {
	if path == "" {
		return "", nil, fmt.Errorf("appliance disk path is required")
	}
	if st, err := os.Stat(path); err != nil {
		return "", nil, err
	} else if st.IsDir() {
		return "", nil, fmt.Errorf("appliance %s is a directory", path)
	}
	if strings.HasSuffix(path, ".zst") {
		out := filepath.Join(work, "appliance.raw")
		if _, err := os.Stat(out); err != nil {
			if _, err := exec.LookPath("zstd"); err != nil {
				return "", nil, fmt.Errorf("appliance is .zst and zstd not found in PATH")
			}
			cmd := exec.Command("zstd", "-d", "-q", "-f", "--sparse", path, "-o", out)
			cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
			if err := cmd.Run(); err != nil {
				return "", nil, fmt.Errorf("zstd -d %s: %w", path, err)
			}
		}
		return out, nil, nil
	}
	return path, nil, nil
}

func copyFile(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(dst, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	defer out.Close()
	bw := bufio.NewWriterSize(out, 1<<20)
	if _, err := bw.ReadFrom(in); err != nil {
		return err
	}
	return bw.Flush()
}
