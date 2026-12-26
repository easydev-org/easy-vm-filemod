// fileos-e2e runs the boot/verify flows of the e2e-fileos and e2e-scratch workflows.
//
// It replaces the earlier Python fileos.launch/evrp scripts: the VM launcher (internal/vm),
// EVRP client (internal/evrp) and QMP hotplug are all Go, like vmfilemod.
package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"github.com/easydev-org/easy-vm-filemod/internal/vm"
)

func envOr(k, d string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return d
}

func fatal(f string, a ...any) {
	fmt.Fprintf(os.Stderr, "fileos-e2e: "+f+"\n", a...)
	os.Exit(1)
}

func trunc(s string, n int) string {
	if len(s) <= n {
		return s
	}
	return s[:n]
}

func runCmd(name string, args ...string) error {
	cmd := exec.Command(name, args...)
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	return cmd.Run()
}

// sh runs a command in the guest, retrying EVRP timeouts (PureDarwin's ext4 root can log
// transient checkpoint failures while launchd settles). It fails on non-zero exit.
func sh(v *vm.VM, cmd string, timeout time.Duration) (string, error) {
	var out string
	var lastErr error
	for attempt := 0; attempt < 5; attempt++ {
		code, o, err := v.Exec(cmd, timeout)
		out = o
		if err == nil {
			fmt.Printf("[%d] %s\n%s\n", code, trunc(cmd, 110), trunc(strings.TrimSpace(o), 400))
			if code != 0 {
				return o, fmt.Errorf("command failed (%d): %s\n%s", code, trunc(cmd, 110), o)
			}
			return o, nil
		}
		lastErr = err
		if !strings.Contains(err.Error(), "timeout") {
			break
		}
		fmt.Printf("exec timeout, retrying in 5s: %s\n", trunc(cmd, 80))
		time.Sleep(5 * time.Second)
	}
	return out, fmt.Errorf("exec error: %v (%s)", lastErr, trunc(cmd, 110))
}

func mustSh(v *vm.VM, cmd string, timeout time.Duration) string {
	o, err := sh(v, cmd, timeout)
	if err != nil {
		fatal("%v", err)
	}
	return o
}

func assertContains(s, sub, what string) {
	if !strings.Contains(s, sub) {
		fatal("%s: expected %q in output:\n%s", what, sub, s)
	}
}

func mkSparse(path string, size int64) {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		fatal("%v", err)
	}
	f, err := os.Create(path)
	if err != nil {
		fatal("%v", err)
	}
	defer f.Close()
	if err := f.Truncate(size); err != nil {
		fatal("%v", err)
	}
}

func waitRoot(v *vm.VM, tries int) {
	for i := 0; i < tries; i++ {
		if _, err := v.EVRP().List("/"); err == nil {
			return
		}
		time.Sleep(time.Second)
	}
	fatal("root filesystem never became accessible")
}

// ---- e2e-fileos ----

func runFileos() {
	osname := envOr("OSNAME", "")
	cpu := envOr("CPU", "qemu64")
	usbc := envOr("USBC", "qemu-xhci")
	disk := "/tmp/e/" + osname + "/disk.raw"
	work := "/tmp/e/" + osname + "/run"
	if st, err := os.Stat(disk); err != nil || st.Size() != 512*1048576 {
		fatal("disk %s missing or not 512 MiB: %v", disk, err)
	}
	switch osname {
	case "redox", "haiku", "darwin":
		runFileosScratch(osname, cpu, disk, work)
	default:
		runFileosNative(osname, cpu, usbc, disk, work)
	}
}

// runFileosScratch covers the from-empty-disk OSes whose minimal userland has no chroot/mkfs
// (Redox, Haiku, PureDarwin): verify EVRP + native userland + writable root + hotplug storage.
func runFileosScratch(osname, cpu, disk, work string) {
	mkSparse(filepath.Join(work, "target.raw"), 64*1024*1024)
	cfg := vm.Config{
		OS: osname, Appliance: disk, WorkDir: work, CPU: cpu, Accel: "kvm",
		BootTimeout: 300 * time.Second, Machine: "q35,accel=kvm,vmport=off",
		NoSnapshot: true, UsbCtrl: "qemu-xhci", BootMode: "firmware", NIC: "-",
	}
	switch osname {
	case "redox":
		hp := filepath.Join(work, "hp.redoxfs")
		mkSparse(hp, 64*1024*1024)
		if err := runCmd("tools/hostfs/redoxfs-tool", "mkfs", hp); err != nil {
			fatal("redoxfs-tool mkfs: %v", err)
		}
		cfg.RootBus = "ahci"
		cfg.MemMiB = 1024
		cfg.SMP = 2
		cfg.BootKey = "ret"
		cfg.BootKeyDelay = 8 * time.Second
		cfg.ExtraArgs = []string{"-vga", "std"}
		cfg.ExtraDisks = []vm.DiskSpec{
			{Path: filepath.Join(work, "target.raw"), Bus: "ahci", Index: 1},
			{Path: hp, Bus: "usb"},
		}
	case "haiku":
		cfg.RootBus = "ide"
		cfg.MemMiB = 1024
		cfg.SMP = 2
		cfg.BootMode = "bios"
		cfg.BootKey = "ret"
		cfg.ExtraDisks = []vm.DiskSpec{{Path: filepath.Join(work, "target.raw"), Bus: "ide", Index: 1}}
	case "darwin":
		cfg.CPU = "Skylake-Client-v4,vendor=GenuineIntel,-pdpe1gb,+invtsc"
		cfg.MemMiB = 4096
		cfg.SMP = 4
		cfg.NIC = "e1000"
	}
	v, err := vm.Start(cfg)
	if err != nil {
		fatal("start %s: %v", osname, err)
	}
	defer v.Stop()
	info, err := v.EVRP().Info()
	if err != nil {
		fatal("info: %v", err)
	}
	fmt.Printf("%s INFO: %+v\n", strings.ToUpper(osname), info)
	if info.OS != osname {
		fatal("wrong EVRP OS: got %q want %q", info.OS, osname)
	}
	if osname == "darwin" {
		waitRoot(v, 90)
	}
	var o string
	if osname == "redox" {
		o = mustSh(v, "export PATH=/bin; uname -a", 90*time.Second)
	} else {
		o = mustSh(v, "uname -a", 90*time.Second)
	}
	expect := map[string]string{"redox": "Redox", "haiku": "Haiku", "darwin": "Darwin"}[osname]
	assertContains(o, expect, "uname")
	fmt.Printf("=== EVRP OK (profile=%s cpu=%s) ===\n", os.Getenv("PROFILE"), cpu)

	switch osname {
	case "redox":
		mustSh(v, "export PATH=/bin; echo hello | wc -l; for i in 1 2 3; do echo loop$i; done; x=5; echo var=$x", 90*time.Second)
		mustSh(v, "export PATH=/bin; echo abcdef > /tmp/f && cp /tmp/f /tmp/g && cat /tmp/g && md5sum /tmp/g && grep abc /tmp/g", 90*time.Second)
		mustSh(v, "export PATH=/bin; cd /tmp && tar cf t.tar f g && mkdir -p x && cd x && tar xf ../t.tar && cat f", 90*time.Second)
		mustSh(v, "export PATH=/bin; echo scratch-persist > /root/marker && cat /root/marker", 90*time.Second)
		o = mustSh(v, "export PATH=/bin; ls /scheme/disk.pci-00-00-03.0_ahci", 90*time.Second)
		assertContains(o, "1", "second AHCI disk")
		dev := ""
		for i := 0; i < 20 && dev == ""; i++ {
			o = mustSh(v, "export PATH=/bin; ls /scheme 2>&1", 90*time.Second)
			for _, tok := range strings.Fields(o) {
				if strings.HasPrefix(tok, "disk.usb-") {
					dev = "/scheme/" + tok
				}
			}
			if dev == "" {
				time.Sleep(2 * time.Second)
			}
		}
		if dev == "" {
			fatal("usb-storage scheme not found: %s", o)
		}
		mustSh(v, fmt.Sprintf("export PATH=/bin; mkdir -p /mnt; /usr/bin/redoxfs %s/0 /mnt >/tmp/redoxfs.log 2>&1 & sleep 5; echo usb-persist > /mnt/marker.txt; cat /mnt/marker.txt; ls -la /mnt; sleep 1", dev), 90*time.Second)
		mustSh(v, "export PATH=/bin; cat /mnt/marker.txt", 90*time.Second)
		fmt.Println("=== USB xHCI RedoxFS PASSED ===")
	case "haiku":
		mustSh(v, "/boot/system/bin/sh -c 'export PATH=/boot/system/bin:$PATH; echo hello | wc -l; for i in 1 2 3; do echo loop$i; done; x=5; echo var=$x'", 90*time.Second)
		mustSh(v, "export PATH=/boot/system/bin:$PATH; echo abcdef > /tmp/f && cp /tmp/f /tmp/g && cat /tmp/g && md5sum /tmp/g && grep abc /tmp/g", 90*time.Second)
		mustSh(v, "export PATH=/boot/system/bin:$PATH; cd /tmp && tar cf t.tar f g && mkdir -p x && cd x && tar xf ../t.tar && cat f", 90*time.Second)
		mustSh(v, "echo scratch-persist > /boot/home/marker && sync && cat /boot/home/marker", 90*time.Second)
		o = mustSh(v, "ls /dev/disk/scsi/0/1/0", 90*time.Second)
		assertContains(o, "raw", "second IDE disk")
		mustSh(v, "mkdir -p /tmp/cr/boot/system/bin /tmp/cr/boot/system/lib; cp /boot/system/runtime_loader /tmp/cr/boot/system/; cp /boot/system/bin/sh /tmp/cr/boot/system/bin/; cp /boot/system/lib/*.so* /tmp/cr/boot/system/lib/ 2>/dev/null; /boot/system/bin/chroot /tmp/cr /boot/system/bin/sh -c \"echo CHROOT_OK\"", 90*time.Second)
		hp := filepath.Join(work, "hp.bfs")
		mkSparse(hp, 128*1024*1024)
		bfsDir, _ := filepath.Abs("tools/hostfs")
		cmd := exec.Command(filepath.Join(bfsDir, "bfs_shell"), "--initialize", hp, "FILEOSBFS", "block_size 2048")
		cmd.Env = append(os.Environ(), "LD_LIBRARY_PATH="+bfsDir)
		if err := cmd.Run(); err != nil {
			fatal("bfs_shell --initialize: %v", err)
		}
		fmt.Println("haiku: attaching usb-storage on xhci")
		att, err := v.AttachUSB(hp, "raw")
		if err != nil {
			fatal("attach usb: %v", err)
		}
		defer att.Detach()
		time.Sleep(10 * time.Second)
		mustSh(v, "ls /dev/disk/usb/0/0", 90*time.Second)
		mustSh(v, "mkdir -p /mnt", 90*time.Second)
		ok := false
		for i := 0; i < 10; i++ {
			o = mustSh(v, "mount /dev/disk/usb/0/0/raw /mnt 2>&1; echo mrc=$?", 90*time.Second)
			if strings.Contains(o, "mrc=0") {
				ok = true
				break
			}
			time.Sleep(2 * time.Second)
		}
		if !ok {
			fatal("hotplug USB BFS mount failed: %s", o)
		}
		mustSh(v, "echo hotplug-persist > /mnt/marker.txt && sync && cat /mnt/marker.txt", 90*time.Second)
		mustSh(v, "sync; unmount /mnt 2>&1; echo urc=$?", 90*time.Second)
		fmt.Println("=== USB hotplug BFS PASSED ===")
	case "darwin":
		mustSh(v, "/bin/sh -c 'echo hello | wc -l; for i in 1 2 3; do echo loop$i; done; x=5; echo var=$x'", 90*time.Second)
		mustSh(v, "echo abcdef > /tmp/f && cp /tmp/f /tmp/g && cat /tmp/g && md5sum /tmp/g && sed -n 's/abc/XYZ/p' /tmp/f && grep abc /tmp/f", 90*time.Second)
		mustSh(v, "cd /tmp && tar cf t.tar f g && mkdir -p x && cd x && tar xf ../t.tar && cat f", 90*time.Second)
		mustSh(v, "echo scratch-persist > /tmp/marker; sync; cat /tmp/marker", 90*time.Second)
		o = mustSh(v, "ls /dev/disk*", 90*time.Second)
		assertContains(o, "/dev/disk0", "root disk")
		hp := filepath.Join(work, "hp.img")
		mkSparse(hp, 128*1024*1024)
		if err := runCmd("mkapfs", "-L", "FILEOSAPFS", hp); err != nil {
			fatal("mkapfs: %v", err)
		}
		fmt.Println("darwin: attaching usb-storage on xhci")
		att, err := v.AttachUSB(hp, "raw")
		if err != nil {
			fatal("attach usb: %v", err)
		}
		defer att.Detach()
		time.Sleep(8 * time.Second)
		mustSh(v, "mkdir -p /mnt", 90*time.Second)
		vol := ""
		re := regexp.MustCompile(`disk[1-9]\d*s\d+$`)
		for i := 0; i < 20 && vol == ""; i++ {
			o = mustSh(v, "ls /dev/disk* /dev/disk*s* 2>&1", 90*time.Second)
			for _, tok := range strings.Fields(o) {
				parts := strings.Split(tok, "/")
				tail := parts[len(parts)-1]
				if re.MatchString(tail) {
					vol = "/dev/" + tail
				}
			}
			if vol == "" {
				time.Sleep(2 * time.Second)
			}
		}
		if vol == "" {
			fatal("hotplug usb-storage APFS volume node not found")
		}
		ok := false
		for i := 0; i < 10; i++ {
			o = mustSh(v, fmt.Sprintf("mount -t apfs %s /mnt 2>&1; echo mrc=$?", vol), 90*time.Second)
			if strings.Contains(o, "mrc=0") {
				ok = true
				break
			}
			time.Sleep(2 * time.Second)
		}
		if !ok {
			fatal("hotplug APFS mount failed: %s", o)
		}
		mustSh(v, "echo hotplug-persist > /mnt/marker.txt && sync && cat /mnt/marker.txt", 90*time.Second)
		mustSh(v, "sync; umount /mnt", 90*time.Second)
		fmt.Println("=== USB hotplug APFS PASSED ===")
	}
	fmt.Println("=== userland/root/disk PASSED ===")
	fmt.Printf("ALL PASSED for %s (from-empty-disk FileOS)\n", osname)
}

// runFileosNative covers linux/netbsd/openbsd/freebsd/dragonfly/illumos: chroot + in-guest
// mkfs/mount + runtime USB hotplug.
func runFileosNative(osname, cpu, usbc, disk, work string) {
	cfg := vm.Config{
		OS: osname, Appliance: disk, WorkDir: work, CPU: cpu, MemMiB: 2048, SMP: 1,
		Accel: "kvm", BootTimeout: 600 * time.Second, Machine: "q35,accel=kvm,vmport=off",
		NoSnapshot: true, UsbCtrl: usbc, BootMode: "firmware", NIC: "-",
	}
	v, err := vm.Start(cfg)
	if err != nil {
		fatal("start %s: %v", osname, err)
	}
	defer v.Stop()
	fmt.Printf("=== EVRP OK (profile=%s cpu=%s) ===\n", os.Getenv("PROFILE"), cpu)
	mustSh(v, "uname -a; hostname", 300*time.Second)
	mustSh(v, "dmesg 2>/dev/null | grep -iE 'cpu0:|AuthenticAMD|GenuineIntel' | head -4; prtconf 2>/dev/null | grep -i 'Model Name' || true", 300*time.Second)

	ch := map[string]string{
		"linux":     "rm -rf /c; mkdir -p /c/bin /c/lib; cp /bin/busybox /c/bin/; cp -L /lib/ld-musl-x86_64.so.1 /c/lib/; chroot /c /bin/busybox echo CHROOT_OK",
		"netbsd":    "rm -rf /c; mkdir -p /c/bin /c/lib /c/libexec; cp /bin/sh /c/bin/; ldd /bin/sh|grep -oE '/(lib|usr/lib)/[a-zA-Z0-9_.-]+\\.so[0-9.]*'|while read l; do d=/c$(dirname $l); mkdir -p $d; cp -L $l $d/ 2>/dev/null; done; cp -L /libexec/ld.elf_so /c/libexec/; chroot /c /bin/sh -c 'echo CHROOT_OK'",
		"openbsd":   "rm -rf /c; mkdir -p /c/bin /c/lib /c/usr/lib; cp /bin/ksh /c/bin/sh 2>/dev/null||cp /bin/sh /c/bin/; ldd /bin/sh 2>/dev/null|awk '{print $7}'|grep '^/'|while read l; do d=/c$(dirname $l); mkdir -p $d; cp -L $l $d/ 2>/dev/null; done; chroot /c /bin/sh -c 'echo CHROOT_OK'",
		"freebsd":   "rm -rf /c; mkdir -p /c/bin /c/lib /c/libexec; cp /bin/sh /c/bin/; for l in libedit.so.8 libc.so.7 libtinfow.so.9 libsys.so.7; do cp /lib/$l /c/lib/ 2>/dev/null; done; cp /libexec/ld-elf.so.1 /c/libexec/; chroot /c /bin/sh -c 'echo CHROOT_OK'",
		"dragonfly": "rm -rf /c; mkdir -p /c/bin /c/lib /c/libexec; cp /bin/sh /c/bin/; ldd /bin/sh 2>/dev/null|awk '/=>/{print $3}'|grep '^/'|while read l; do d=/c$(dirname $l); mkdir -p $d; cp -L $l $d/ 2>/dev/null; done; cp /libexec/ld-elf.so.2 /c/libexec/; chroot /c /bin/sh -c 'echo CHROOT_OK'",
		"illumos":   "rm -rf /c; mkdir -p /c/bin /c/lib/64 /c/usr/lib/64 /c/usr/lib/amd64; cp /bin/sh /c/bin/sh; cp /usr/lib/amd64/ld.so.1 /c/usr/lib/amd64/; for l in /lib/64/libc.so.1 /lib/64/libumem.so.1 /lib/64/libm.so.2 /lib/64/libnsl.so.1 /lib/64/libsocket.so.1 /lib/64/libmp.so.2 /lib/64/libmd.so.1 /lib/64/libcmdutils.so.1 /lib/64/libgen.so.1 /lib/64/libnvpair.so.1 /lib/64/libuutil.so.1 /lib/64/libavl.so.1; do cp $l /c/lib/64/ 2>/dev/null; done; for l in /usr/lib/64/libshell.so.1 /usr/lib/64/libcmd.so.1 /usr/lib/64/libast.so.1 /usr/lib/64/libsum.so.1 /usr/lib/64/libdll.so.1; do cp $l /c/usr/lib/64/ 2>/dev/null; done; chroot /c /bin/sh -c 'echo CHROOT_OK'",
	}
	o := mustSh(v, ch[osname], 300*time.Second)
	assertContains(o, "CHROOT_OK", "chroot")
	fmt.Println("=== chroot PASSED ===")

	fs := map[string]string{
		"linux":     "dd if=/dev/zero of=/tmp/e.img bs=1M count=32 2>/dev/null; /sbin/losetup /dev/loop0 /tmp/e.img && mkfs.ext4 -q -F /dev/loop0 && mkdir -p /mnt/t && mount /dev/loop0 /mnt/t && echo FSW > /mnt/t/x && umount /mnt/t && /sbin/losetup -d /dev/loop0 && echo FS_OK; rm -f /tmp/e.img",
		"netbsd":    "dd if=/dev/zero of=/tmp/e.img bs=1048576 count=32 2>/dev/null; vndconfig vnd0 /tmp/e.img; printf 'a a\\n0\\n*\\n4.2BSD\\nw\\nq\\n'|disklabel -E vnd0 >/dev/null 2>&1; newfs /dev/rvnd0a >/dev/null 2>&1; mkdir -p /mnt/t && mount /dev/vnd0a /mnt/t && echo FSW > /mnt/t/x && umount /mnt/t && echo FS_OK; vndconfig -u vnd0; rm -f /tmp/e.img",
		"openbsd":   "dd if=/dev/zero of=/tmp/e.img bs=1048576 count=32 2>/dev/null; vnconfig vnd0 /tmp/e.img; printf 'a a\\n0\\n*\\n4.2BSD\\nw\\nq\\n'|disklabel -E vnd0 >/dev/null 2>&1; newfs /dev/rvnd0a >/dev/null 2>&1; mkdir -p /mnt/t && mount /dev/vnd0a /mnt/t && echo FSW > /mnt/t/x && umount /mnt/t && echo FS_OK; vnconfig -u vnd0; rm -f /tmp/e.img",
		"freebsd":   "dd if=/dev/zero of=/tmp/e.img bs=1m count=32 2>/dev/null; mdconfig -a -t vnode -f /tmp/e.img >/dev/null 2>&1; newfs -U /dev/md0 >/dev/null 2>&1; mkdir -p /mnt/t && mount /dev/md0 /mnt/t && echo FSW > /mnt/t/x && umount /mnt/t && echo FS_OK; mdconfig -d -u 0 2>/dev/null; rm -f /tmp/e.img",
		"dragonfly": "dd if=/dev/zero of=/root/e.img bs=1m count=32 2>/dev/null; mdconfig -a -t vnode -f /root/e.img >/dev/null 2>&1; newfs /dev/md0 >/dev/null 2>&1; mkdir -p /mnt/t && mount /dev/md0 /mnt/t && echo FSW > /mnt/t/x && umount /mnt/t && echo FS_OK; mdconfig -d -u 0 2>/dev/null; rm -f /root/e.img",
		"illumos":   "modload /kernel/drv/amd64/lofi 2>/dev/null; devfsadm -i lofi 2>/dev/null; dd if=/dev/zero of=/tmp/e.img bs=1048576 count=32 2>/dev/null; lofiadm -a /tmp/e.img >/dev/null && newfs /dev/lofi/1 >/dev/null 2>&1 && mkdir -p /mnt/t && mount /dev/lofi/1 /mnt/t && echo FSW > /mnt/t/x && umount /mnt/t && echo FS_OK; lofiadm -d /dev/lofi/1 2>/dev/null; rm -f /tmp/e.img",
	}
	o = mustSh(v, fs[osname], 400*time.Second)
	assertContains(o, "FS_OK", "fs")
	fmt.Println("=== fs PASSED ===")

	hp := "/tmp/e/" + osname + "/hp.raw"
	mkSparse(hp, 256*1024*1024)
	att, err := v.AttachUSB(hp, "raw")
	if err != nil {
		fatal("hotplug: %v", err)
	}
	defer att.Detach()
	fmt.Println("hotplug attached:", att.Path)
	time.Sleep(10 * time.Second)
	devname := map[string]string{"linux": "sd", "netbsd": "sd", "openbsd": "sd", "freebsd": "da", "dragonfly": "da", "illumos": "c"}[osname]
	mustSh(v, fmt.Sprintf("ls /dev/%s* /dev/vd* /dev/c*t*d* 2>/dev/null | head -6", devname), 300*time.Second)
	fmt.Println("=== hotplug devices listed ===")
	fmt.Printf("ALL PASSED for %s\n", osname)
}

// ---- e2e-scratch ----

func runScratch() {
	osname := envOr("OS", "")
	src := "work/scratch/" + osname + "-scratch.raw"
	if _, err := os.Stat(src); err != nil {
		fatal("no built disk %s: %v", src, err)
	}
	work := "/tmp/scratch-boot"
	if err := os.RemoveAll(work); err != nil {
		fatal("%v", err)
	}
	if err := os.MkdirAll(work, 0o755); err != nil {
		fatal("%v", err)
	}
	disk := filepath.Join(work, "disk.raw")
	if err := runCmd("cp", "--sparse=always", src, disk); err != nil {
		fatal("copy disk: %v", err)
	}
	usbc := "qemu-xhci"
	if osname == "dragonfly" {
		usbc = "usb-ehci"
	}

	switch osname {
	case "redox":
		cfg := vm.Config{
			OS: "scratch", Appliance: disk, WorkDir: filepath.Join(work, "vm"),
			CPU: "host", MemMiB: 1024, SMP: 2, Accel: "kvm", BootTimeout: 240 * time.Second,
			Machine: "q35,accel=kvm,vmport=off", NoSnapshot: true, UsbCtrl: "qemu-xhci",
			BootMode: "firmware", NIC: "-", RootBus: "ahci", BootKey: "ret",
			BootKeyDelay: 8 * time.Second, ExtraArgs: []string{"-vga", "std"},
		}
		v, err := vm.Start(cfg)
		if err != nil {
			fatal("start redox: %v", err)
		}
		defer v.Stop()
		info, err := v.EVRP().Info()
		if err != nil || info.OS != "redox" {
			fatal("wrong EVRP OS: %+v %v", info, err)
		}
		fmt.Printf("REDOX INFO: %+v\n", info)
		o := mustSh(v, "PATH=/bin ls /usr/bin /bin", 60*time.Second)
		if strings.Contains(o, "fileos-userland") {
			fatal("FileOS userland present")
		}
		o = mustSh(v, "PATH=/bin uname -a", 60*time.Second)
		assertContains(o, "Redox", "uname")
		o = mustSh(v, "/bin/sh -c 'export PATH=/bin; echo hello | wc -l; for i in 1 2 3; do echo loop$i; done; x=5; echo var=$x; echo $(printf sub)'", 60*time.Second)
		assertContains(o, "loop3", "shell")
		assertContains(o, "var=5", "shell")
		assertContains(o, "sub", "shell")
		o = mustSh(v, "export PATH=/bin; echo abcdef > /tmp/f && cp /tmp/f /tmp/g && cat /tmp/g && md5sum /tmp/g && grep abc /tmp/g", 60*time.Second)
		assertContains(o, "abcdef", "applets")
		assertContains(o, "5ab557c937e38f15291c04b7e99544ad", "applets md5")
		o = mustSh(v, "export PATH=/bin; cd /tmp && tar cf t.tar f g && mkdir -p x && cd x && tar xf ../t.tar && cat f", 60*time.Second)
		assertContains(o, "abcdef", "tar")
		o = mustSh(v, "export PATH=/bin; echo scratch-persist > /root/marker && cat /root/marker", 60*time.Second)
		assertContains(o, "scratch-persist", "writable root")
		fmt.Println("ALL PASSED: scratch FileOS redox native userland")
		return

	case "haiku":
		cfg := vm.Config{
			OS: "scratch", Appliance: disk, WorkDir: filepath.Join(work, "vm"),
			CPU: "Skylake-Client-v4", MemMiB: 1024, SMP: 2, Accel: "kvm", BootTimeout: 240 * time.Second,
			Machine: "q35,accel=kvm,vmport=off", NoSnapshot: true, UsbCtrl: "qemu-xhci",
			BootMode: "bios", NIC: "-", RootBus: "ide", BootKey: "ret",
		}
		v, err := vm.Start(cfg)
		if err != nil {
			fatal("start haiku: %v", err)
		}
		defer v.Stop()
		info, err := v.EVRP().Info()
		if err != nil || info.OS != "haiku" {
			fatal("wrong EVRP OS: %+v %v", info, err)
		}
		fmt.Printf("HAIKU INFO: %+v\n", info)
		o := mustSh(v, "ls /boot/system/bin /boot/system/servers", 60*time.Second)
		if strings.Contains(o, "fileos-userland") {
			fatal("FileOS userland present")
		}
		o = mustSh(v, "uname -a", 60*time.Second)
		assertContains(o, "Haiku", "uname")
		o = mustSh(v, "/boot/system/bin/sh -c 'export PATH=/boot/system/bin:$PATH; echo hello | wc -l; for i in 1 2 3; do echo loop$i; done; x=5; echo var=$x; echo $(printf sub)'", 60*time.Second)
		assertContains(o, "loop3", "shell")
		assertContains(o, "var=5", "shell")
		assertContains(o, "sub", "shell")
		o = mustSh(v, "export PATH=/boot/system/bin:$PATH; echo abcdef > /tmp/f && cp /tmp/f /tmp/g && cat /tmp/g && md5sum /tmp/g && sed -n 's/abc/XYZ/p' /tmp/f && grep abc /tmp/f", 60*time.Second)
		assertContains(o, "abcdef", "applets")
		assertContains(o, "XYZdef", "applets sed")
		assertContains(o, "5ab557c937e38f15291c04b7e99544ad", "applets md5")
		o = mustSh(v, "export PATH=/boot/system/bin:$PATH; cd /tmp && tar cf t.tar f g && mkdir -p x && cd x && tar xf ../t.tar && cat f", 60*time.Second)
		assertContains(o, "abcdef", "tar")
		o = mustSh(v, "echo scratch-persist > /boot/home/marker && sync && cat /boot/home/marker", 60*time.Second)
		assertContains(o, "scratch-persist", "writable root")
		fmt.Println("ALL PASSED: scratch FileOS haiku native userland")
		return

	case "darwin":
		runScratchDarwin(disk, work)
		return
	}

	// linux/netbsd/openbsd/freebsd/dragonfly/illumos
	cfg := vm.Config{
		OS: "scratch", Appliance: disk, WorkDir: filepath.Join(work, "vm"),
		CPU: "qemu64", MemMiB: 1024, SMP: 1, Accel: "kvm", BootTimeout: 300 * time.Second,
		Machine: "q35,accel=kvm,vmport=off", NoSnapshot: true, UsbCtrl: usbc,
		BootMode: "firmware", NIC: "-",
	}
	v, err := vm.Start(cfg)
	if err != nil {
		fatal("start %s: %v", osname, err)
	}
	defer v.Stop()
	fmt.Println("BOOT_OK: evcore EVRP connected -> native init mounted pseudo-fs, net, evcore")
	o := mustSh(v, "ls -l /sbin/init /bin/sh; uname -a", 60*time.Second)
	expect := map[string]string{"linux": "Linux", "freebsd": "FreeBSD", "netbsd": "NetBSD",
		"openbsd": "OpenBSD", "dragonfly": "DragonFly", "illumos": "SunOS"}[osname]
	assertContains(o, expect, "uname")
	o = mustSh(v, "test ! -e /bin/fileos-userland && test ! -e /usr/local/bin/fileos-userland && test ! -e /sbin/fileos-userland && echo NONE", 60*time.Second)
	assertContains(o, "NONE", "FileOS userland present")
	o = mustSh(v, "/bin/sh -c 'echo hello | wc -l; for i in 1 2 3; do echo loop$i; done; x=5; echo var=$x; echo $(printf sub)'", 60*time.Second)
	assertContains(o, "loop3", "shell")
	assertContains(o, "var=5", "shell")
	assertContains(o, "sub", "shell")
	o = mustSh(v, "echo abcdef > /tmp/f && cp /tmp/f /tmp/g && cat /tmp/g && (md5sum /tmp/g 2>/dev/null || md5 /tmp/g) && sed -n 's/abc/XYZ/p' /tmp/f && grep abc /tmp/g", 60*time.Second)
	assertContains(o, "abcdef", "applets")
	assertContains(o, "XYZdef", "applets sed")
	assertContains(o, "5ab557c937e38f15291c04b7e99544ad", "applets md5")
	o = mustSh(v, "cd /tmp && tar cf t.tar f g && mkdir -p x && cd x && tar xf ../t.tar && cat f", 60*time.Second)
	assertContains(o, "abcdef", "tar")
	o = mustSh(v, "echo scratch-persist > /root/marker && sync && cat /root/marker", 60*time.Second)
	assertContains(o, "scratch-persist", "writable root")
	fmt.Printf("ALL PASSED: scratch native-root FileOS %s native userland\n", osname)
}

func runScratchDarwin(disk, work string) {
	cfg := vm.Config{
		OS: "scratch", Appliance: disk, WorkDir: filepath.Join(work, "vm"),
		CPU: "Skylake-Client-v4,vendor=GenuineIntel,-pdpe1gb,+invtsc", MemMiB: 4096, SMP: 4,
		Accel: "kvm", BootTimeout: 300 * time.Second, Machine: "q35,accel=kvm,vmport=off",
		NoSnapshot: true, UsbCtrl: "qemu-xhci", BootMode: "firmware", NIC: "e1000",
	}
	v, err := vm.Start(cfg)
	if err != nil {
		fatal("start darwin: %v", err)
	}
	info, err := v.EVRP().Info()
	if err != nil || (info.OS != "macos" && info.OS != "darwin") {
		v.Stop()
		fatal("wrong EVRP OS: %+v %v", info, err)
	}
	fmt.Printf("DARWIN INFO: %+v\n", info)
	waitRoot(v, 120)
	for i := 0; i < 30; i++ {
		if code, _, err := v.Exec("/bin/sh -c 'echo ready'", 30*time.Second); err == nil && code == 0 {
			break
		}
		time.Sleep(2 * time.Second)
	}
	o := mustSh(v, "uname -a; ls /usr/local/bin", 60*time.Second)
	assertContains(o, "Darwin", "uname")
	if strings.Contains(o, "fileos-userland") {
		fatal("FileOS userland present")
	}
	o = mustSh(v, "/bin/sh -c 'echo hello | wc -l; for i in 1 2 3; do echo loop$i; done; x=5; echo var=$x; echo $(printf sub)'", 60*time.Second)
	assertContains(o, "loop3", "shell")
	assertContains(o, "var=5", "shell")
	assertContains(o, "sub", "shell")
	o = mustSh(v, "echo abcdef > /tmp/f && cp /tmp/f /tmp/g && cat /tmp/g && md5sum /tmp/g && sed -n 's/abc/XYZ/p' /tmp/f && grep abc /tmp/f", 60*time.Second)
	assertContains(o, "abcdef", "applets")
	assertContains(o, "XYZdef", "applets sed")
	assertContains(o, "5ab557c937e38f15291c04b7e99544ad", "applets md5")
	o = mustSh(v, "cd /tmp && tar cf t.tar f g && mkdir -p x && cd x && tar xf ../t.tar && cat f", 60*time.Second)
	assertContains(o, "abcdef", "tar")
	o = mustSh(v, "echo persist > /tmp/marker; sync; cat /tmp/marker", 60*time.Second)
	assertContains(o, "persist", "writable root")
	fmt.Println("ALL PASSED: scratch FileOS darwin (PureDarwin) native userland via launchd")
	v.Stop()

	// APFS target: the PureDarwin disk ships Apple's APFS kext; create a fresh container with
	// mkapfs (apfsprogs) and mount/write/read it through the Darwin VM.
	img := filepath.Join(work, "apfs-target.img")
	mkSparse(img, 128*1024*1024)
	if err := runCmd("mkapfs", "-L", "FILEOSAPFS", img); err != nil {
		fatal("mkapfs: %v", err)
	}
	cfg2 := cfg
	cfg2.WorkDir = filepath.Join(work, "apfs")
	cfg2.ExtraDisks = []vm.DiskSpec{{Path: img, Bus: "virtio", BootIndex: 1}}
	v2, err := vm.Start(cfg2)
	if err != nil {
		fatal("start darwin apfs: %v", err)
	}
	defer v2.Stop()
	waitRoot(v2, 90)
	sh2 := func(cmd string, timeout time.Duration) string {
		o, err := sh(v2, cmd, timeout)
		if err != nil {
			fatal("%v", err)
		}
		return o
	}
	sh2("mkdir -p /mnt", 120*time.Second)
	re := regexp.MustCompile(`disk[1-9]\d*s\d+$`)
	vol := ""
	var o2 string
	for i := 0; i < 40 && vol == ""; i++ {
		o2 = sh2("ls -la /dev/disk* /dev/disk*s* 2>&1", 120*time.Second)
		for _, tok := range strings.Fields(o2) {
			parts := strings.Split(tok, "/")
			tail := parts[len(parts)-1]
			if re.MatchString(tail) {
				vol = "/dev/" + tail
				break
			}
		}
		if vol == "" {
			time.Sleep(2 * time.Second)
		}
	}
	if vol == "" {
		fatal("apfs: no /dev/diskNsM volume node appeared: %s", o2)
	}
	fmt.Println("apfs volume device:", vol)
	ok := false
	for i := 0; i < 30; i++ {
		sh2("for v in /Volumes/*; do [ -L \"$v\" ] && continue; umount \"$v\" 2>/dev/null || true; done; true", 120*time.Second)
		o2 = sh2(fmt.Sprintf("mount -t apfs %s /mnt 2>&1; echo mrc=$?; mount", vol), 120*time.Second)
		if strings.Contains(o2, "mrc=0") {
			ok = true
			break
		}
		time.Sleep(2 * time.Second)
	}
	if !ok {
		fatal("apfs mount failed: %s", o2)
	}
	sh2("echo apfs-persist > /mnt/marker.txt && sync && cat /mnt/marker.txt", 120*time.Second)
	sh2("sync; umount /mnt", 120*time.Second)
	ok = false
	for i := 0; i < 20; i++ {
		o2 = sh2(fmt.Sprintf("mount -t apfs %s /mnt 2>&1; echo mrc=$?; cat /mnt/marker.txt 2>/dev/null", vol), 120*time.Second)
		if strings.Contains(o2, "apfs-persist") {
			ok = true
			break
		}
		time.Sleep(2 * time.Second)
	}
	if !ok {
		fatal("apfs persisted write failed: %s", o2)
	}
	sh2("sync; umount /mnt 2>/dev/null || true", 120*time.Second)
	fmt.Println("ALL PASSED: apfs mount/write/read on PureDarwin")
}

func main() {
	if len(os.Args) < 2 {
		fatal("usage: fileos-e2e <fileos|scratch>")
	}
	switch os.Args[1] {
	case "fileos":
		runFileos()
	case "scratch":
		runScratch()
	default:
		fatal("unknown subcommand %q", os.Args[1])
	}
}
