package filemod

import (
	"fmt"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/easydev-org/easy-vm-filemod/internal/evrp"
	"github.com/easydev-org/easy-vm-filemod/internal/fusefs"
)

// evrpBackend implements fusefs.Backend on top of a mounted target inside the appliance.
// File data uses the native EVRP FS_READ/FS_WRITE offset ops; metadata uses EVRP EXEC
// (busybox/BSD coreutils) until the EVRP protocol grows native POSIX metadata operations.
type evrpBackend struct {
	c       *evrp.Client
	mountPt string

	mu    sync.Mutex
	links map[string]string // paths created as symlinks through this backend
}

// FUSEBackend returns a FUSE backend for the currently mounted target (after Mount).
func (e *Editor) FUSEBackend() (fusefs.Backend, error) {
	if e.VM == nil || !e.Mounted || e.VM.EVRP() == nil {
		return nil, fmt.Errorf("FUSE backend requires a mounted appliance target")
	}
	return NewEVRPBackend(e.VM.EVRP(), e.MountPt), nil
}

// NewEVRPBackend builds a FUSE backend over an EVRP connection whose guest mount point is
// mountPt. File data uses FS_READ/FS_WRITE; metadata uses EXEC in the guest.
func NewEVRPBackend(c *evrp.Client, mountPt string) fusefs.Backend {
	if mountPt == "" {
		mountPt = "/mnt"
	}
	return &evrpBackend{c: c, mountPt: mountPt, links: map[string]string{}}
}

func (b *evrpBackend) guestPath(p string) string {
	if !strings.HasPrefix(p, "/") {
		p = "/" + p
	}
	return strings.TrimRight(b.mountPt, "/") + p
}

func (b *evrpBackend) run(cmd string) (string, error) {
	code, out, err := b.c.Exec(cmd, 2*time.Minute)
	if err != nil {
		fmt.Fprintf(os.Stderr, "vmfilemod: guest exec error: %s: %v\n", cmd, err)
		return out, err
	}
	if code != 0 {
		fmt.Fprintf(os.Stderr, "vmfilemod: guest command failed (%d): %s\n  output: %s\n", code, cmd, strings.TrimSpace(out))
		return out, fmt.Errorf("guest command failed (%d): %s", code, strings.TrimSpace(out))
	}
	return out, nil
}

func (b *evrpBackend) Stat(path string) (fusefs.Attr, error) {
	b.mu.Lock()
	if target, ok := b.links[path]; ok {
		b.mu.Unlock()
		return fusefs.Attr{Size: uint64(len(target)), Mode: 0o120777, Nlink: 1, Blksize: 4096}, nil
	}
	b.mu.Unlock()
	gp := b.guestPath(path)
	st, err := b.c.StatRaw(gp)
	if err != nil {
		return fusefs.Attr{}, err
	}
	a := fusefs.Attr{
		Size:    st.Size,
		Mode:    st.Mode,
		Mtime:   st.Mtime,
		Atime:   st.Mtime,
		Ctime:   st.Mtime,
		Nlink:   1,
		Blksize: 4096,
	}
	if st.IsDir {
		a.Nlink = 2
	}
	if st.Mode&0o170000 == 0 {
		if st.IsDir {
			a.Mode |= 0o040000
		} else if st.Symlink {
			a.Mode |= 0o120000
		} else {
			a.Mode |= 0o100000
		}
	}
	return a, nil
}

func (b *evrpBackend) Readlink(path string) (string, error) {
	out, err := b.run("readlink " + shellQuote(b.guestPath(path)))
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(out), nil
}

func (b *evrpBackend) List(path string) ([]fusefs.Entry, error) {
	names, err := b.c.List(b.guestPath(path))
	if err != nil {
		return nil, err
	}
	out := make([]fusefs.Entry, 0, len(names))
	for _, n := range names {
		// EVRP FS_LIST carries names only; DT_UNKNOWN makes the kernel do a LOOKUP.
		out = append(out, fusefs.Entry{Name: n, Type: 0})
	}
	return out, nil
}

func (b *evrpBackend) ReadAt(path string, off int64, size int) ([]byte, error) {
	if off < 0 {
		return nil, fmt.Errorf("negative offset")
	}
	var out []byte
	remaining := size
	cur := uint64(off)
	for remaining > 0 {
		want := remaining
		if want > 32768 {
			want = 32768
		}
		chunk, err := b.c.ReadAt(b.guestPath(path), cur, uint32(want))
		if err != nil {
			return nil, err
		}
		if len(chunk) == 0 {
			break
		}
		out = append(out, chunk...)
		cur += uint64(len(chunk))
		remaining -= len(chunk)
		if len(chunk) < want {
			break
		}
	}
	return out, nil
}

func (b *evrpBackend) WriteAt(path string, off int64, data []byte) (int, error) {
	if off < 0 {
		return 0, fmt.Errorf("negative offset")
	}
	total := 0
	cur := uint64(off)
	for len(data) > 0 {
		chunk := data
		if len(chunk) > 32768 {
			chunk = chunk[:32768]
		}
		n, err := b.c.WriteAt(b.guestPath(path), cur, chunk)
		if err != nil {
			return total, err
		}
		if n <= 0 {
			return total, fmt.Errorf("short write")
		}
		total += n
		cur += uint64(n)
		data = data[n:]
	}
	return total, nil
}

func (b *evrpBackend) Create(path string, mode uint32) error {
	gp := b.guestPath(path)
	if mode == 0 {
		mode = 0o644
	}
	_, err := b.run(fmt.Sprintf(": > %s && chmod %o %s", shellQuote(gp), mode&0o7777, shellQuote(gp)))
	return err
}

func (b *evrpBackend) Mkdir(path string, mode uint32) error {
	gp := b.guestPath(path)
	if mode == 0 {
		mode = 0o755
	}
	_, err := b.run(fmt.Sprintf("mkdir %s && chmod %o %s", shellQuote(gp), mode&0o7777, shellQuote(gp)))
	return err
}

func (b *evrpBackend) Unlink(path string) error {
	if _, err := b.run("rm -f " + shellQuote(b.guestPath(path))); err != nil {
		return err
	}
	b.mu.Lock()
	delete(b.links, path)
	b.mu.Unlock()
	return nil
}

func (b *evrpBackend) Rmdir(path string) error {
	_, err := b.run("rmdir " + shellQuote(b.guestPath(path)))
	return err
}

func (b *evrpBackend) Rename(oldPath, newPath string) error {
	if _, err := b.run(fmt.Sprintf("mv %s %s", shellQuote(b.guestPath(oldPath)), shellQuote(b.guestPath(newPath)))); err != nil {
		return err
	}
	b.mu.Lock()
	if t, ok := b.links[oldPath]; ok {
		delete(b.links, oldPath)
		b.links[newPath] = t
	}
	b.mu.Unlock()
	return nil
}

func (b *evrpBackend) Symlink(target, path string) error {
	if _, err := b.run(fmt.Sprintf("ln -s %s %s", shellQuote(target), shellQuote(b.guestPath(path)))); err != nil {
		return err
	}
	b.mu.Lock()
	b.links[path] = target
	b.mu.Unlock()
	return nil
}

func (b *evrpBackend) Link(oldPath, newPath string) error {
	_, err := b.run(fmt.Sprintf("ln %s %s", shellQuote(b.guestPath(oldPath)), shellQuote(b.guestPath(newPath))))
	return err
}

func (b *evrpBackend) Truncate(path string, size int64) error {
	gp := b.guestPath(path)
	if size < 0 {
		size = 0
	}
	// truncate(1) is present in busybox and BSD base; fall back to dd where it is missing.
	cmd := fmt.Sprintf("truncate -s %d %s 2>/dev/null || dd if=/dev/zero of=%s bs=1 count=0 seek=%d 2>/dev/null",
		size, shellQuote(gp), shellQuote(gp), size)
	_, err := b.run(cmd)
	return err
}

func (b *evrpBackend) Chmod(path string, mode uint32) error {
	_, err := b.run(fmt.Sprintf("chmod %o %s", mode&0o7777, shellQuote(b.guestPath(path))))
	return err
}

func (b *evrpBackend) Chown(path string, uid, gid uint32) error {
	u, g := "-1", "-1"
	if uid != 0xffffffff {
		u = strconv.FormatUint(uint64(uid), 10)
	}
	if gid != 0xffffffff {
		g = strconv.FormatUint(uint64(gid), 10)
	}
	// Best effort: chown needs root in the guest (the appliance runs as root).
	_, _ = b.run(fmt.Sprintf("chown %s:%s %s 2>/dev/null || true", u, g, shellQuote(b.guestPath(path))))
	return nil
}

func (b *evrpBackend) Utime(path string, atime, mtime int64) error {
	gp := b.guestPath(path)
	// busybox touch supports -d @<epoch>; BSD/illumos touch may not, so ignore failures.
	_, _ = b.run(fmt.Sprintf("touch -d @%d %s 2>/dev/null || true", mtime, shellQuote(gp)))
	return nil
}

var dfLineRe = regexp.MustCompile(`^(\S+)\s+(\d+)\s+(\d+)\s+(\d+)\s+\d+%\s+(\S+)`)

func (b *evrpBackend) StatFS() (fusefs.StatFS, error) {
	out, err := b.run("df -kP " + shellQuote(b.guestPath("/")))
	if err != nil {
		return fusefs.StatFS{}, err
	}
	lines := strings.Split(strings.TrimSpace(out), "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		if m := dfLineRe.FindStringSubmatch(strings.TrimSpace(lines[i])); m != nil {
			blocks, _ := strconv.ParseUint(m[2], 10, 64)
			used, _ := strconv.ParseUint(m[3], 10, 64)
			avail, _ := strconv.ParseUint(m[4], 10, 64)
			return fusefs.StatFS{
				Blocks:  blocks,
				Bfree:   blocks - used,
				Bavail:  avail,
				Bsize:   1024,
				Frsize:  1024,
				Namelen: 255,
			}, nil
		}
	}
	return fusefs.StatFS{}, fmt.Errorf("cannot parse df output: %q", out)
}

func (b *evrpBackend) Sync() error {
	_, _ = b.run("sync")
	return nil
}
