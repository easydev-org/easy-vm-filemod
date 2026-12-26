package filemod

import (
	"fmt"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"

	"github.com/easydev-org/easy-vm-filemod/internal/fusefs"
)

// hostFSBackend exposes a hostFS-edited image (BFS via bfs_shell, RedoxFS via redoxfs-tool)
// through the same fusefs.Backend interface as the appliance EVRP backend.
type hostFSBackend struct {
	h *hostFS
}

// FUSEBackend for host-edited filesystems (bfs/redoxfs): no appliance VM is involved.
func (h *hostFS) fuseBackend() fusefs.Backend {
	return &hostFSBackend{h: h}
}

var bfsPromptRe = regexp.MustCompile(`^fssh:[^>]*> ?`)

// stripBfsPrompt removes the bfs_shell prompt that precedes output on the same line.
func stripBfsPrompt(ln string) string {
	return strings.TrimSpace(bfsPromptRe.ReplaceAllString(strings.TrimSpace(ln), ""))
}

// redoxErr maps redoxfs-tool failures to the errno the FUSE layer expects.
func redoxErr(err error) error {
	if err == nil {
		return nil
	}
	m := strings.ToLower(err.Error())
	switch {
	case strings.Contains(m, "no such file"), strings.Contains(m, "lookup"), strings.Contains(m, "not found"), strings.Contains(m, "enoent"):
		return os.ErrNotExist
	case strings.Contains(m, "permission"), strings.Contains(m, "eacces"), strings.Contains(m, "access"):
		return os.ErrPermission
	case strings.Contains(m, "exist"), strings.Contains(m, "eexist"):
		return os.ErrExist
	}
	return err
}

func (b *hostFSBackend) Stat(p string) (fusefs.Attr, error) {
	p = normPath(p)
	if p == "/" {
		return fusefs.Attr{Mode: 0o040755, Nlink: 2, Blksize: 2048}, nil
	}
	if b.h.kind == "redoxfs" {
		out, err := b.h.redoxRun("stat", b.h.image, p)
		if err != nil {
			return fusefs.Attr{}, redoxErr(err)
		}
		cols := strings.Split(strings.TrimSpace(string(out)), "\t")
		if len(cols) < 10 {
			return fusefs.Attr{}, fmt.Errorf("redoxfs stat: bad output %q", out)
		}
		mode, _ := strconv.ParseUint(cols[0], 10, 32)
		size, _ := strconv.ParseUint(cols[1], 10, 64)
		mtime, _ := strconv.ParseUint(cols[2], 10, 64)
		atime, _ := strconv.ParseUint(cols[3], 10, 64)
		ctime, _ := strconv.ParseUint(cols[4], 10, 64)
		uid, _ := strconv.ParseUint(cols[5], 10, 32)
		gid, _ := strconv.ParseUint(cols[6], 10, 32)
		nlink, _ := strconv.ParseUint(cols[7], 10, 32)
		if nlink == 0 {
			nlink = 1
		}
		return fusefs.Attr{
			Mode: uint32(mode), Size: size, Atime: atime, Mtime: mtime, Ctime: ctime,
			UID: uint32(uid), GID: uint32(gid), Nlink: uint32(nlink), Blksize: 4096,
		}, nil
	}
	// BFS: `ls <path>` prints the entries of a directory (including "." and "..") or the
	// single line of a file/symlink. For a directory, report the directory's own metadata
	// (taken from the "." entry line).
	out, err := b.h.bfsRun([]string{"ls " + b.h.bfsPath(p)}, false)
	if err != nil {
		return fusefs.Attr{}, err
	}
	base := path.Base(p)
	isRootDir := p == "/"
	var dirLine string
	var dirFields []string
	for _, ln := range strings.Split(out, "\n") {
		ln = stripBfsPrompt(ln)
		if ln == "" || strings.HasSuffix(ln, ":") || strings.HasPrefix(ln, "fssh:") || strings.HasPrefix(ln, "bfs:") || strings.HasPrefix(ln, "Error:") {
			continue
		}
		f := strings.Fields(ln)
		if len(f) < 7 {
			continue
		}
		name := f[len(f)-1]
		if idx := strings.Index(ln, " -> "); idx >= 0 {
			left := strings.Fields(ln[:idx])
			if len(left) > 0 {
				name = left[len(left)-1]
			}
		}
		if name == "." {
			dirLine, dirFields = ln, f
			continue
		}
		want := name == base || name == b.h.bfsPath(p) || name == p || (isRootDir && name == ".") || name == "/myfs"+p
		if !want {
			continue
		}
		return b.bfsAttrFromLine(ln, f, name)
	}
	if dirLine != "" && dirFields != nil && len(dirFields[0]) > 0 && dirFields[0][0] == 'd' {
		// `ls <dir>` listed the directory's own "." entry: return the directory attributes.
		return b.bfsAttrFromLine(dirLine, dirFields, ".")
	}
	return fusefs.Attr{}, os.ErrNotExist
}

func (b *hostFSBackend) bfsAttrFromLine(ln string, f []string, name string) (fusefs.Attr, error) {
	{
		perm := 0
		for _, ch := range f[0] {
			switch ch {
			case 'r':
				perm |= 4
			case 'w':
				perm |= 2
			case 'x':
				perm |= 1
			}
		}
		// fields: perms uid gid size date time name
		modeType := uint32(0o100000)
		switch f[0][0] {
		case 'd':
			modeType = 0o040000
		case 'l':
			modeType = 0o120000
		}
		uid, _ := strconv.ParseUint(f[1], 10, 32)
		gid, _ := strconv.ParseUint(f[2], 10, 32)
		size, _ := strconv.ParseUint(f[3], 10, 64)
		// the permission string is printed as three groups: f[0] has 10 chars e.g. drwxr-xr-x
		pm := uint32(0)
		if len(f[0]) >= 10 {
			pm = parseBfsPerm(f[0])
		} else {
			pm = uint32(perm)
		}
		return fusefs.Attr{Mode: modeType | pm, Size: size, UID: uint32(uid), GID: uint32(gid), Nlink: 1, Blksize: 2048}, nil
	}
}

func parseBfsPerm(s string) uint32 {
	var m uint32
	if len(s) < 10 {
		return m
	}
	for i, bit := range []uint32{0o400, 0o200, 0o100, 0o040, 0o020, 0o010, 0o004, 0o002, 0o001} {
		ch := s[1+i]
		if ch == 'r' || ch == 'w' || ch == 'x' {
			m |= bit
		}
	}
	return m
}

func (b *hostFSBackend) Readlink(p string) (string, error) {
	p = normPath(p)
	if b.h.kind == "redoxfs" {
		out, err := b.h.redoxRun("readlink", b.h.image, p)
		if err != nil {
			return "", redoxErr(err)
		}
		return string(out), nil
	}
	// bfs_shell `ls <symlink>` prints "lrwxrwxrwx ... name -> target"
	out, err := b.h.bfsRun([]string{"ls " + b.h.bfsPath(p)}, false)
	if err != nil {
		return "", err
	}
	for _, ln := range strings.Split(out, "\n") {
		ln = stripBfsPrompt(ln)
		if i := strings.Index(ln, " -> "); i >= 0 {
			return strings.TrimSpace(ln[i+4:]), nil
		}
	}
	return "", fmt.Errorf("bfs readlink %s: no target", p)
}

func (b *hostFSBackend) List(p string) ([]fusefs.Entry, error) {
	p = normPath(p)
	if b.h.kind == "redoxfs" {
		out, err := b.h.redoxRun("ls", b.h.image, p)
		if err != nil {
			return nil, redoxErr(err)
		}
		var ents []fusefs.Entry
		for _, ln := range strings.Split(string(out), "\n") {
			cols := strings.Split(ln, "\t")
			if len(cols) >= 7 {
				mode, _ := strconv.ParseUint(cols[0], 10, 32)
				ents = append(ents, fusefs.Entry{Name: cols[6], Type: dtOf(uint32(mode))})
			}
		}
		return ents, nil
	}
	out, err := b.h.bfsRun([]string{"ls " + b.h.bfsPath(p)}, false)
	if err != nil {
		return nil, err
	}
	var ents []fusefs.Entry
	for _, ln := range strings.Split(out, "\n") {
		ln = stripBfsPrompt(ln)
		if ln == "" || strings.HasSuffix(ln, ":") || strings.HasPrefix(ln, "fssh:") || strings.HasPrefix(ln, "bfs:") || strings.HasPrefix(ln, "Error:") {
			continue
		}
		f := strings.Fields(ln)
		if len(f) < 7 {
			continue
		}
		name := f[len(f)-1]
		if name == "." || name == ".." {
			continue
		}
		if i := strings.Index(ln, " -> "); i >= 0 {
			rest := strings.TrimSpace(ln[i+4:])
			name = strings.TrimSpace(rest)
		}
		// for symlinks the displayed name is before " -> "; recover it from the field before "->"
		if idx := indexOf(ln, " -> "); idx >= 0 {
			left := strings.Fields(ln[:idx])
			if len(left) > 0 {
				name = left[len(left)-1]
			}
		}
		t := uint32(0)
		switch f[0][0] {
		case 'd':
			t = 4
		case 'l':
			t = 10
		case '-':
			t = 8
		}
		ents = append(ents, fusefs.Entry{Name: name, Type: t})
	}
	return ents, nil
}

func indexOf(s, sub string) int {
	return strings.Index(s, sub)
}

func dtOf(mode uint32) uint32 {
	switch mode & 0o170000 {
	case 0o040000:
		return 4
	case 0o120000:
		return 10
	default:
		return 8
	}
}

func (b *hostFSBackend) ReadAt(p string, off int64, size int) ([]byte, error) {
	p = normPath(p)
	if off != 0 || size < 0 {
		// Read whole then slice (tools read whole files).
	}
	data, err := b.h.read(p)
	if err != nil {
		return nil, err
	}
	if off >= int64(len(data)) {
		return nil, nil
	}
	end := int(off) + size
	if end > len(data) {
		end = len(data)
	}
	return data[off:end], nil
}

func (b *hostFSBackend) WriteAt(p string, off int64, data []byte) (int, error) {
	p = normPath(p)
	cur, err := b.h.read(p)
	if err != nil {
		cur = nil
	}
	end := int(off) + len(data)
	if end < len(cur) {
		end = len(cur)
	}
	buf := make([]byte, end)
	copy(buf, cur)
	copy(buf[off:], data)
	if err := b.h.write(p, buf); err != nil {
		return 0, err
	}
	return len(data), nil
}

func (b *hostFSBackend) Create(p string, mode uint32) error {
	p = normPath(p)
	if mode == 0 {
		mode = 0o644
	}
	if err := b.h.write(p, nil); err != nil {
		return err
	}
	return b.Chmod(p, mode)
}

func (b *hostFSBackend) Mkdir(p string, mode uint32) error {
	p = normPath(p)
	if err := b.h.mkdir(p); err != nil {
		return err
	}
	if mode != 0 {
		return b.Chmod(p, mode)
	}
	return nil
}

func (b *hostFSBackend) Unlink(p string) error {
	p = normPath(p)
	if b.h.kind == "redoxfs" {
		_, err := b.h.redoxRun("rm", b.h.image, p)
		return redoxErr(err)
	}
	_, err := b.h.bfsRun([]string{"rm " + b.h.bfsPath(p)}, true)
	return err
}

func (b *hostFSBackend) Rmdir(p string) error {
	p = normPath(p)
	if b.h.kind == "redoxfs" {
		_, err := b.h.redoxRun("rm", b.h.image, p)
		return redoxErr(err)
	}
	// bfs_shell has no rmdir; `rm -r` removes an empty dir too (refuses non-empty without -r).
	_, err := b.h.bfsRun([]string{"rm -r " + b.h.bfsPath(p)}, true)
	return err
}

func (b *hostFSBackend) Rename(oldPath, newPath string) error {
	return b.h.rename(normPath(oldPath), normPath(newPath))
}

func (b *hostFSBackend) Symlink(target, p string) error {
	p = normPath(p)
	if b.h.kind == "redoxfs" {
		_, err := b.h.redoxRun("symlink", b.h.image, target, p)
		return err
	}
	b.h.bfsEnsureParents(p)
	_, err := b.h.bfsRun([]string{"ln -s " + target + " " + b.h.bfsPath(p)}, true)
	return err
}

func (b *hostFSBackend) Link(oldPath, newPath string) error {
	oldPath, newPath = normPath(oldPath), normPath(newPath)
	if b.h.kind == "redoxfs" {
		_, err := b.h.redoxRun("link", b.h.image, oldPath, newPath)
		return err
	}
	b.h.bfsEnsureParents(newPath)
	_, err := b.h.bfsRun([]string{"ln " + b.h.bfsPath(oldPath) + " " + b.h.bfsPath(newPath)}, true)
	return err
}

func (b *hostFSBackend) Truncate(p string, size int64) error {
	p = normPath(p)
	if size < 0 {
		size = 0
	}
	if b.h.kind == "redoxfs" {
		_, err := b.h.redoxRun("truncate", b.h.image, p, strconv.FormatInt(size, 10))
		return err
	}
	// bfs_shell has no truncate: rewrite the file with the new length.
	data, err := b.h.read(p)
	if err != nil {
		data = nil
	}
	if int64(len(data)) > size {
		data = data[:size]
	} else if int64(len(data)) < size {
		data = append(data, make([]byte, size-int64(len(data)))...)
	}
	return b.h.write(p, data)
}

func (b *hostFSBackend) Chmod(p string, mode uint32) error {
	p = normPath(p)
	if b.h.kind == "redoxfs" {
		_, err := b.h.redoxRun("chmod", b.h.image, fmt.Sprintf("%o", mode&0o7777), p)
		return err
	}
	_, err := b.h.bfsRun([]string{"chmod " + fmt.Sprintf("%o", mode&0o7777) + " " + b.h.bfsPath(p)}, true)
	return err
}

func (b *hostFSBackend) Chown(p string, uid, gid uint32) error {
	p = normPath(p)
	u, g := "-1", "-1"
	if uid != 0xffffffff {
		u = strconv.FormatUint(uint64(uid), 10)
	}
	if gid != 0xffffffff {
		g = strconv.FormatUint(uint64(gid), 10)
	}
	if b.h.kind == "redoxfs" {
		_, err := b.h.redoxRun("chown", b.h.image, u+":"+g, p)
		return err
	}
	return nil
}

func (b *hostFSBackend) Utime(p string, atime, mtime int64) error {
	p = normPath(p)
	if b.h.kind == "redoxfs" {
		_, err := b.h.redoxRun("touch", b.h.image, p, strconv.FormatInt(mtime, 10))
		return err
	}
	return nil
}

func (b *hostFSBackend) StatFS() (fusefs.StatFS, error) {
	if b.h.kind == "redoxfs" {
		out, err := b.h.redoxRun("df", b.h.image)
		if err != nil {
			return fusefs.StatFS{}, err
		}
		cols := strings.Split(strings.TrimSpace(string(out)), "\t")
		if len(cols) < 4 {
			return fusefs.StatFS{}, fmt.Errorf("redoxfs df: bad output %q", out)
		}
		total, _ := strconv.ParseUint(cols[0], 10, 64)
		free, _ := strconv.ParseUint(cols[1], 10, 64)
		bsize, _ := strconv.ParseUint(cols[3], 10, 64)
		return fusefs.StatFS{Blocks: total, Bfree: free, Bavail: free, Bsize: uint32(bsize), Frsize: uint32(bsize), Namelen: 255}, nil
	}
	st, err := os.Stat(b.h.image)
	if err != nil {
		return fusefs.StatFS{}, err
	}
	blocks := uint64(st.Size() / 2048)
	return fusefs.StatFS{Blocks: blocks, Bfree: blocks / 2, Bavail: blocks / 2, Bsize: 2048, Frsize: 2048, Namelen: 255}, nil
}

func (b *hostFSBackend) Sync() error {
	if b.h.kind == "bfs" {
		_, _ = b.h.bfsRun([]string{"sync"}, false)
	}
	return nil
}

func normPath(p string) string {
	if p == "" {
		return "/"
	}
	p = path.Clean("/" + strings.TrimPrefix(p, "/"))
	return p
}

var _ = exec.Command
var _ = filepath.Join
