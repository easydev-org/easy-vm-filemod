// Package vm boots one of the seven FileOS appliance disks under QEMU (q35 + OVMF firmware),
// connects to its easy-hypervisor-agent over the reverse TCP channel, and hot-plugs target disks over QMP
// as USB mass storage.
package vm

import (
	"bufio"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/easydev-org/easy-vm-filemod/internal/agent"
	"github.com/easydev-org/easy-vm-filemod/internal/qmp"
)

const (
	// GuestAgentPort is baked into the appliance images (`easy-hypervisor-agent -connect 10.0.2.2:47590`).
	// QEMU user-net maps 10.0.2.2 to host loopback at the SAME port, so the reverse listener must
	// bind 127.0.0.1:47590. Only one appliance per host at a time.
	GuestAgentPort = 47590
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
	// Solaris 11.4: vtionet does not attach to virtio-net-pci (no network -> agent never dials out)
	// -> e1000. QEMU's xHCI does not enumerate a runtime-hotplugged usb-storage device on Solaris
	// 11.4 (no PCI function appears at all), but EHCI (USB2) does: storage@1 -> scsa2usb ->
	// /dev/rdsk/cXtYdZ after devfsadm. So Solaris uses usb-ehci.
	"solaris": {OS: "solaris", UsbCtrl: "usb-ehci", UsbBus: "ehci.0", NIC: "e1000"},
	// PureDarwin (Darwin/XNU) appliance: OVMF + virtio-blk, e1000 NIC (the PureDarwin minimal image
	// has no virtio-net driver wired to configd). XNU's early AppleAPIC setup requires the
	// GenuineIntel vendor string; the caller (filemod) pins the CPU model when OS == "darwin".
	"darwin": {OS: "darwin", UsbCtrl: "qemu-xhci", UsbBus: "xhci.0", NIC: "e1000"},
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
	AgentPort   int
	BootTimeout time.Duration
	Quiet       bool
	// Mode selects the reverse-channel transport:
	//   "unix" (default): host listens on a per-instance Unix socket; QEMU's user-net guestfwd at
	//           10.0.2.2:47590 connects to it. No fixed host TCP port -> many appliances can run in
	//           parallel on one host. Requires a `socat` (or equivalent) helper on the host.
	//   "tcp":  host listens on 127.0.0.1:47590 (one appliance per host; no helper required).
	AgentMode string
}

// VM is a running appliance.
type VM struct {
	cfg     Config
	prof    Profile
	work    string
	cmd     *exec.Cmd
	qmp     *qmp.Client
	rev     *agent.Server
	agent   *agent.Client
	console string
	seq     int
	closed  bool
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

// Start launches QEMU and waits for the guest agent.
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
	if cfg.Accel == "" {
		cfg.Accel = "kvm"
	}
	if cfg.AgentPort == 0 {
		cfg.AgentPort = GuestAgentPort
	}
	if cfg.BootTimeout == 0 {
		cfg.BootTimeout = 600 * time.Second
	}
	ovmfDefaults(&cfg)
	if cfg.OVMFCode == "" || cfg.OVMFVars == "" {
		return nil, fmt.Errorf("OVMF firmware not found; set VMFILEMOD_OVMF_CODE / VMFILEMOD_OVMF_VARS")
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
	if _, err := os.Stat("/dev/kvm"); err != nil {
		return nil, fmt.Errorf("/dev/kvm not available: %v (KVM is required; TCG fallback is forbidden)", err)
	}
	raw, cleanup, err := resolveAppliance(cfg.Appliance, cfg.WorkDir)
	if err != nil {
		return nil, err
	}
	_ = cleanup // keep decompressed cache in workdir

	vars := filepath.Join(cfg.WorkDir, "OVMF_VARS.fd")
	if _, err := os.Stat(vars); err != nil {
		if err := copyFile(cfg.OVMFVars, vars); err != nil {
			return nil, err
		}
	}
	qmpPath := filepath.Join(cfg.WorkDir, "qmp.sock")
	_ = os.Remove(qmpPath)
	console := filepath.Join(cfg.WorkDir, "console.log")
	_ = os.Remove(console)

	mode := cfg.AgentMode
	if mode == "" {
		mode = "unix"
	}
	var rev *agent.Server
	var guestfwd string
	if mode == "unix" {
		sock := filepath.Join(cfg.WorkDir, "agent.sock")
		rev, err = agent.ListenUnix(sock, "")
		if err != nil {
			return nil, err
		}
		// QEMU's user-net forwards guest->10.0.2.2:47590 to our unix socket by spawning a helper that
		// bridges stdio <-> socket. Traffic is the agent's reverse TCP connection.
		helper := os.Getenv("VMFILEMOD_GUESTFWD_HELPER")
		if helper == "" {
			helper = "socat - UNIX-CONNECT:" + sock
		}
		guestfwd = ",guestfwd=tcp:10.0.2.2:" + fmt.Sprint(cfg.AgentPort) + "-cmd:" + helper
	} else {
		rev, err = agent.Listen(cfg.AgentPort, "")
		if err != nil {
			return nil, err
		}
	}

	// unix mode: guestfwd intercepts the guest's dial to 10.0.2.2:47590 and bridges it to our
	// per-instance unix socket. QEMU rejects a guestfwd rule whose IP equals the slirp host alias
	// (default 10.0.2.2), so move the host alias to 10.0.2.1.
	netdev := "user,id=agentnet,net=10.0.2.0/24,host=10.0.2.1"
	if mode != "unix" {
		// tcp mode: keep the default slirp host alias 10.0.2.2 (the guest dials 10.0.2.2:<port>,
		// which slirp maps to host loopback at the same port; no hostfwd rule needed).
		netdev = "user,id=agentnet"
	}
	args := []string{
		"-machine", "q35,accel=" + cfg.Accel + ",vmport=off",
		"-cpu", cfg.CPU,
		"-smp", fmt.Sprint(cfg.SMP),
		"-m", fmt.Sprint(cfg.MemMiB),
		"-serial", "file:" + console,
		"-display", "none",
		"-qmp", "unix:" + qmpPath + ",server=on,wait=off",
		"-drive", "if=pflash,format=raw,readonly=on,file=" + cfg.OVMFCode,
		"-drive", "if=pflash,format=raw,file=" + vars,
		// snapshot=on: each VM gets a private writable qcow2 overlay on top of the shared read-only
		// appliance raw, so several appliance instances can share one cached image concurrently.
		"-drive", "file=" + raw + ",if=none,format=raw,discard=unmap,id=appl,snapshot=on",
		"-device", "virtio-blk-pci,drive=appl,bootindex=0",
		// hostfwd kept for legacy HTTP agents; the reverse agent dials 10.0.2.2:47590 directly.
		"-netdev", netdev + guestfwd,
		"-device", prof.NIC + ",netdev=agentnet",
		"-device", prof.UsbCtrl + ",id=" + strings.TrimSuffix(prof.UsbBus, ".0"),
	}
	v := &VM{cfg: cfg, prof: prof, work: cfg.WorkDir, rev: rev, console: console}
	v.cmd = exec.Command("qemu-system-x86_64", args...)
	if qf, err := os.Create(filepath.Join(cfg.WorkDir, "qemu.log")); err == nil {
		v.cmd.Stdout, v.cmd.Stderr = qf, qf
	}
	if err := v.cmd.Start(); err != nil {
		rev.Close()
		return nil, fmt.Errorf("start qemu: %w", err)
	}
	// Wait for agent
	cl, err := rev.WaitClient(cfg.BootTimeout)
	if err != nil {
		tail := v.ConsoleTail(4000)
		v.Stop()
		return nil, fmt.Errorf("agent never answered on :%d within %s: %w\n%s", cfg.AgentPort, cfg.BootTimeout, err, tail)
	}
	v.agent = cl
	// Wait for QMP
	qc, err := qmp.Dial(qmpPath, 30*time.Second)
	if err != nil {
		v.Stop()
		return nil, err
	}
	v.qmp = qc
	return v, nil
}

// Agent returns the connected guest agent client.
func (v *VM) Agent() *agent.Client { return v.agent }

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
	cl := v.agent
	if v.rev != nil {
		if cur := v.rev.Current(); cur != nil {
			cl = cur
		}
	}
	return cl.Exec(line, timeout)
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

// Stop shuts the VM down (agent shutdown -> qmp quit -> kill).
func (v *VM) Stop() {
	if v.closed {
		return
	}
	v.closed = true
	if v.agent != nil {
		v.agent.Shutdown()
	}
	if v.cmd != nil && v.cmd.Process != nil {
		done := make(chan struct{})
		go func() { _ = v.cmd.Wait(); close(done) }()
		// Solaris/illumos clean shutdown takes 30-60s; give it time so the disk is not left dirty.
		waitShutdown := 20 * time.Second
		if v.prof.OS == "solaris" || v.prof.OS == "illumos" {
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
	v.rev.Close()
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
