// Package fusefs implements a minimal Linux FUSE (low-level /dev/fuse wire protocol) server in
// pure Go, without libfuse. It exposes a Backend (e.g. a mounted image inside the FileOS
// appliance, reached over EVRP) as a normal host directory.
//
// The protocol structures match <linux/fuse.h> (7.38+); only the operations needed for a
// read/write filesystem are implemented. Mounting requires CAP_SYS_ADMIN (root) and /dev/fuse.
package fusefs

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
	"sync"
	"syscall"
	"time"
)

// FUSE opcodes (linux/fuse.h).
const (
	opLookup      = 1
	opForget      = 2
	opGetattr     = 3
	opSetattr     = 4
	opReadlink    = 5
	opSymlink     = 6
	opMknod       = 8
	opMkdir       = 9
	opUnlink      = 10
	opRmdir       = 11
	opRename      = 12
	opLink        = 13
	opOpen        = 14
	opRead        = 15
	opWrite       = 16
	opStatfs      = 17
	opRelease     = 18
	opFsync       = 20
	opSetxattr    = 21
	opGetxattr    = 22
	opListxattr   = 23
	opRemovexattr = 24
	opFlush       = 25
	opInit        = 26
	opOpendir     = 27
	opReaddir     = 28
	opReleasedir  = 29
	opFsyncdir    = 30
	opAccess      = 34
	opCreate      = 35
	opInterrupt   = 36
	opDestroy     = 38
	opBatchForget = 42
	opFallocate   = 43
	opReaddirplus = 44
	opRename2     = 45
	opLseek       = 46
)

// Init flags.
const (
	flagAsyncRead      = 1 << 0
	flagBigWrites      = 1 << 5
	flagAutoInvalData  = 1 << 12
	flagParallelDirops = 1 << 18
)

// Setattr valid bits.
const (
	fattrMode  = 1 << 0
	fattrUID   = 1 << 1
	fattrGID   = 1 << 2
	fattrSize  = 1 << 3
	fattrAtime = 1 << 4
	fattrMtime = 1 << 5
	fattrFh    = 1 << 6
	fattrCtime = 1 << 10
)

// Fopen flags.
const (
	fopenDirectIO  = 1 << 0
	fopenKeepCache = 1 << 1
)

const (
	rootID     = 1
	maxRead    = 131072
	maxWrite   = 131072
	outBufSize = 1<<20 + 65536
)

// Attr is the stat subset carried by FUSE.
type Attr struct {
	Size    uint64
	Blocks  uint64
	Atime   uint64
	Mtime   uint64
	Ctime   uint64
	Mode    uint32 // full st_mode (type bits + permission bits)
	Nlink   uint32
	UID     uint32
	GID     uint32
	Rdev    uint32
	Blksize uint32
}

// Entry is a directory entry returned by Backend.List.
type Entry struct {
	Name string
	Type uint32 // DT_* (4 = dir, 8 = reg, 10 = symlink)
}

// StatFS is the filesystem statistics returned by Backend.StatFS.
type StatFS struct {
	Blocks  uint64
	Bfree   uint64
	Bavail  uint64
	Files   uint64
	Ffree   uint64
	Bsize   uint32
	Namelen uint32
	Frsize  uint32
}

// Backend is the filesystem implementation behind the FUSE mount point. Paths are absolute
// paths inside the mounted filesystem (e.g. "/etc/passwd").
type Backend interface {
	Stat(path string) (Attr, error)
	Readlink(path string) (string, error)
	List(path string) ([]Entry, error)
	ReadAt(path string, off int64, size int) ([]byte, error)
	WriteAt(path string, off int64, data []byte) (int, error)
	Create(path string, mode uint32) error
	Mkdir(path string, mode uint32) error
	Unlink(path string) error
	Rmdir(path string) error
	Rename(oldPath, newPath string) error
	Symlink(target, path string) error
	Link(oldPath, newPath string) error
	Truncate(path string, size int64) error
	Chmod(path string, mode uint32) error
	Chown(path string, uid, gid uint32) error
	Utime(path string, atime, mtime int64) error
	StatFS() (StatFS, error)
	Sync() error
}

// Options controls mount behaviour.
type Options struct {
	UID         uint32
	GID         uint32
	AllowOther  bool
	ReadOnly    bool
	DefaultPerm bool
	Debug       bool
	Logger      func(format string, args ...any)
}

// Server is a mounted FUSE filesystem.
type Server struct {
	backend Backend
	opts    Options
	fd      int
	mnt     string

	mu      sync.Mutex
	byID    map[uint64]string
	byPath  map[string]uint64
	nextID  uint64
	handles map[uint64]*handle
	nextFH  uint64
	done    chan struct{}
}

type handle struct {
	path string
	dir  bool
}

// Mount mounts backend at mnt and returns a running server. Call Unmount (or Serve in a
// goroutine) to serve requests. Mount itself starts the serve loop in a goroutine.
func Mount(backend Backend, mnt string, opts Options) (*Server, error) {
	fd, err := syscall.Open("/dev/fuse", syscall.O_RDWR|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, fmt.Errorf("open /dev/fuse: %w", err)
	}
	uid, gid := opts.UID, opts.GID
	if uid == 0 && gid == 0 {
		uid = uint32(os.Getuid())
		gid = uint32(os.Getgid())
	}
	flags := "fd=%d,rootmode=40000,user_id=%d,group_id=%d,max_read=%d"
	data := fmt.Sprintf(flags, fd, uid, gid, maxRead)
	if opts.DefaultPerm {
		data += ",default_permissions"
	}
	if opts.AllowOther {
		data += ",allow_other"
	}
	if opts.ReadOnly {
		data += ",ro"
	}
	if err := os.MkdirAll(mnt, 0o755); err != nil {
		syscall.Close(fd)
		return nil, err
	}
	mflags := uintptr(syscall.MS_NOSUID | syscall.MS_NODEV)
	if opts.ReadOnly {
		mflags |= syscall.MS_RDONLY
	}
	if err := syscall.Mount("fuse", mnt, "fuse", mflags, data); err != nil {
		syscall.Close(fd)
		return nil, fmt.Errorf("mount fuse at %s: %w", mnt, err)
	}
	s := &Server{
		backend: backend,
		opts:    opts,
		fd:      fd,
		mnt:     mnt,
		byID:    map[uint64]string{rootID: "/"},
		byPath:  map[string]uint64{"/": rootID},
		nextID:  2,
		handles: map[uint64]*handle{},
		nextFH:  1,
		done:    make(chan struct{}),
	}
	go s.serve()
	return s, nil
}

// MountPoint returns the mounted path.
func (s *Server) MountPoint() string { return s.mnt }

// Unmount unmounts the filesystem and closes the FUSE device.
func (s *Server) Unmount() error {
	// Retry briefly: a caller may still hold a reference while a shell command finishes.
	var err error
	for i := 0; i < 20; i++ {
		err = syscall.Unmount(s.mnt, 0)
		if err == nil {
			break
		}
		time.Sleep(100 * time.Millisecond)
	}
	syscall.Close(s.fd)
	return err
}

func (s *Server) logf(format string, args ...any) {
	if s.opts.Debug && s.opts.Logger != nil {
		s.opts.Logger(format, args...)
	}
}

// Done is closed when the FUSE session ends (e.g. the filesystem was unmounted externally
// and the kernel closed /dev/fuse).
func (s *Server) Done() <-chan struct{} { return s.done }

func (s *Server) serve() {
	defer close(s.done)
	buf := make([]byte, outBufSize)
	for {
		n, err := syscall.Read(s.fd, buf)
		if err != nil {
			if errors.Is(err, syscall.EINTR) {
				continue
			}
			return
		}
		if n <= 0 {
			return
		}
		s.handleRequest(buf[:n])
	}
}

func (s *Server) nodeID(path string) uint64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	if id, ok := s.byPath[path]; ok {
		return id
	}
	id := s.nextID
	s.nextID++
	s.byID[id] = path
	s.byPath[path] = id
	return id
}

func (s *Server) lookupPath(id uint64) (string, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	p, ok := s.byID[id]
	return p, ok
}

func (s *Server) forgetID(id uint64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if p, ok := s.byID[id]; ok {
		delete(s.byPath, p)
		delete(s.byID, id)
	}
}

func (s *Server) renameNode(oldPath, newPath string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for id, p := range s.byID {
		if p == oldPath {
			delete(s.byPath, oldPath)
			s.byID[id] = newPath
			s.byPath[newPath] = id
		} else if len(p) > len(oldPath) && p[:len(oldPath)] == oldPath && p[len(oldPath)] == '/' {
			np := newPath + p[len(oldPath):]
			delete(s.byPath, p)
			s.byID[id] = np
			s.byPath[np] = id
		}
	}
}

func (s *Server) newHandle(path string, dir bool) uint64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	fh := s.nextFH
	s.nextFH++
	s.handles[fh] = &handle{path: path, dir: dir}
	return fh
}

func (s *Server) getHandle(fh uint64) (*handle, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	h, ok := s.handles[fh]
	return h, ok
}

func (s *Server) delHandle(fh uint64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.handles, fh)
}

// errnoOf maps an error to a positive errno.
func errnoOf(err error) int32 {
	if err == nil {
		return 0
	}
	var e syscall.Errno
	if errors.As(err, &e) {
		return -int32(e)
	}
	var se interface{ ErrnoCode() int }
	if errors.As(err, &se) {
		c := se.ErrnoCode()
		if c < 0 {
			return int32(c)
		}
		if c > 0 {
			return -int32(c)
		}
	}
	if errors.Is(err, os.ErrNotExist) {
		return -int32(syscall.ENOENT)
	}
	if errors.Is(err, os.ErrPermission) {
		return -int32(syscall.EACCES)
	}
	if errors.Is(err, os.ErrExist) {
		return -int32(syscall.EEXIST)
	}
	return -int32(syscall.EIO)
}

// reply writes one FUSE reply (error is a negative errno, 0 on success).
func (s *Server) reply(unique uint64, errno int32, payload []byte) {
	hdr := make([]byte, 16, 16+len(payload))
	binary.LittleEndian.PutUint32(hdr[0:4], uint32(16+len(payload)))
	binary.LittleEndian.PutUint32(hdr[4:8], uint32(errno))
	binary.LittleEndian.PutUint64(hdr[8:16], unique)
	// A FUSE reply must be delivered by one write(2): concatenate header + payload.
	buf := make([]byte, 0, 16+len(payload))
	buf = append(buf, hdr...)
	buf = append(buf, payload...)
	_, _ = syscall.Write(s.fd, buf)
}

func putAttr(b []byte, a Attr, ino uint64) {
	le := binary.LittleEndian
	le.PutUint64(b[0:8], ino)
	le.PutUint64(b[8:16], a.Size)
	le.PutUint64(b[16:24], a.Blocks)
	le.PutUint64(b[24:32], a.Atime)
	le.PutUint64(b[32:40], a.Mtime)
	le.PutUint64(b[40:48], a.Ctime)
	le.PutUint32(b[48:52], 0)
	le.PutUint32(b[52:56], 0)
	le.PutUint32(b[56:60], 0)
	le.PutUint32(b[60:64], a.Mode)
	nlink := a.Nlink
	if nlink == 0 {
		nlink = 1
	}
	le.PutUint32(b[64:68], nlink)
	le.PutUint32(b[68:72], a.UID)
	le.PutUint32(b[72:76], a.GID)
	le.PutUint32(b[76:80], a.Rdev)
	blksize := a.Blksize
	if blksize == 0 {
		blksize = 4096
	}
	le.PutUint32(b[80:84], blksize)
	le.PutUint32(b[84:88], 0)
}

func (s *Server) replyAttr(unique uint64, ino uint64, a Attr) {
	out := make([]byte, 104)
	// attr_valid / attr_valid_nsec = 0, dummy = 0
	putAttr(out[16:104], a, ino)
	s.reply(unique, 0, out)
}

func (s *Server) replyEntry(unique uint64, id uint64, a Attr) {
	out := make([]byte, 128)
	binary.LittleEndian.PutUint64(out[0:8], id)
	putAttr(out[40:128], a, id)
	s.reply(unique, 0, out)
}

func (s *Server) handleRequest(buf []byte) {
	if len(buf) < 40 {
		return
	}
	le := binary.LittleEndian
	opcode := le.Uint32(buf[4:8])
	unique := le.Uint64(buf[8:16])
	nodeid := le.Uint64(buf[16:24])
	in := buf[40:]
	s.logf("fuse: op=%d node=%d len=%d", opcode, nodeid, len(buf))

	switch opcode {
	case opInit:
		out := make([]byte, 64)
		le.PutUint32(out[0:4], 7)
		minor := uint32(38)
		if len(in) >= 8 {
			if m := le.Uint32(in[4:8]); m < minor {
				minor = m
			}
		}
		le.PutUint32(out[4:8], minor)
		le.PutUint32(out[8:12], maxRead)
		le.PutUint32(out[12:16], flagAsyncRead|flagBigWrites|flagParallelDirops|flagAutoInvalData)
		le.PutUint16(out[16:18], 16)
		le.PutUint16(out[18:20], 12)
		le.PutUint32(out[20:24], maxWrite)
		le.PutUint32(out[24:28], 1)
		le.PutUint16(out[28:30], 32)
		s.reply(unique, 0, out)

	case opDestroy:
		s.reply(unique, 0, nil)

	case opForget:
		s.forgetID(nodeid)

	case opBatchForget:
		if len(in) >= 8 {
			count := le.Uint32(in[0:4])
			for i := uint32(0); i < count; i++ {
				off := 8 + int(i)*16
				if off+16 <= len(in) {
					s.forgetID(le.Uint64(in[off : off+8]))
				}
			}
		}

	case opGetattr:
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		a, err := s.backend.Stat(path)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		s.replyAttr(unique, nodeid, a)

	case opLookup:
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		name := cstring(in)
		if name == "" || name == "." || name == ".." || containsSlash(name) {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		child := joinPath(path, name)
		a, err := s.backend.Stat(child)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		id := s.nodeID(child)
		s.replyEntry(unique, id, a)

	case opSetattr:
		if len(in) < 88 {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		valid := le.Uint32(in[0:4])
		size := int64(le.Uint64(in[16:24]))
		atime := int64(le.Uint64(in[32:40]))
		mtime := int64(le.Uint64(in[40:48]))
		mode := le.Uint32(in[68:72])
		uid := le.Uint32(in[76:80])
		gid := le.Uint32(in[80:84])
		var err error
		if valid&fattrMode != 0 {
			if err = s.backend.Chmod(path, mode&07777); err != nil {
				s.reply(unique, errnoOf(err), nil)
				return
			}
		}
		if valid&(fattrUID|fattrGID) != 0 {
			u, g := uint32(0xffffffff), uint32(0xffffffff)
			if valid&fattrUID != 0 {
				u = uid
			}
			if valid&fattrGID != 0 {
				g = gid
			}
			if err = s.backend.Chown(path, u, g); err != nil {
				s.reply(unique, errnoOf(err), nil)
				return
			}
		}
		if valid&fattrSize != 0 {
			if err = s.backend.Truncate(path, size); err != nil {
				s.reply(unique, errnoOf(err), nil)
				return
			}
		}
		if valid&(fattrAtime|fattrMtime) != 0 {
			if err = s.backend.Utime(path, atime, mtime); err != nil {
				s.reply(unique, errnoOf(err), nil)
				return
			}
		}
		a, err := s.backend.Stat(path)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		s.replyAttr(unique, nodeid, a)

	case opReadlink:
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		target, err := s.backend.Readlink(path)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		s.reply(unique, 0, []byte(target))

	case opSymlink:
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		// payload: name\0target\0 (the new name first, then the link target).
		parts := splitCStrings(in, 2)
		if len(parts) != 2 {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		child := joinPath(path, parts[0])
		if err := s.backend.Symlink(parts[1], child); err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		a, err := s.backend.Stat(child)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		id := s.nodeID(child)
		s.replyEntry(unique, id, a)

	case opMknod:
		if len(in) < 16 {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		mode := le.Uint32(in[0:4])
		name := cstring(in[16:])
		child := joinPath(path, name)
		if err := s.backend.Create(child, mode); err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		a, err := s.backend.Stat(child)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		id := s.nodeID(child)
		s.replyEntry(unique, id, a)

	case opMkdir:
		if len(in) < 8 {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		mode := le.Uint32(in[0:4])
		name := cstring(in[8:])
		child := joinPath(path, name)
		if err := s.backend.Mkdir(child, mode); err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		a, err := s.backend.Stat(child)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		id := s.nodeID(child)
		s.replyEntry(unique, id, a)

	case opUnlink:
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		child := joinPath(path, cstring(in))
		if err := s.backend.Unlink(child); err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		s.forgetID(s.nodeID(child))
		s.reply(unique, 0, nil)

	case opRmdir:
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		child := joinPath(path, cstring(in))
		if err := s.backend.Rmdir(child); err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		s.forgetID(s.nodeID(child))
		s.reply(unique, 0, nil)

	case opRename, opRename2:
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		var newdir uint64
		var rest []byte
		if opcode == opRename2 {
			if len(in) < 16 {
				s.reply(unique, -int32(syscall.EINVAL), nil)
				return
			}
			newdir = le.Uint64(in[0:8])
			rest = in[16:]
		} else {
			if len(in) < 8 {
				s.reply(unique, -int32(syscall.EINVAL), nil)
				return
			}
			newdir = le.Uint64(in[0:8])
			rest = in[8:]
		}
		parts := splitCStrings(rest, 2)
		if len(parts) != 2 {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		newPath, ok := s.lookupPath(newdir)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		oldChild := joinPath(path, parts[0])
		newChild := joinPath(newPath, parts[1])
		if err := s.backend.Rename(oldChild, newChild); err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		s.renameNode(oldChild, newChild)
		s.reply(unique, 0, nil)

	case opLink:
		if len(in) < 8 {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		oldID := le.Uint64(in[0:8])
		oldPath, ok := s.lookupPath(oldID)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		newChild := joinPath(path, cstring(in[8:]))
		if err := s.backend.Link(oldPath, newChild); err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		a, err := s.backend.Stat(newChild)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		id := s.nodeID(newChild)
		s.replyEntry(unique, id, a)

	case opOpen:
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		if len(in) < 8 {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		flags := le.Uint32(in[0:4])
		if flags&syscall.O_TRUNC != 0 && flags&(syscall.O_WRONLY|syscall.O_RDWR) != 0 {
			if err := s.backend.Truncate(path, 0); err != nil {
				s.reply(unique, errnoOf(err), nil)
				return
			}
		}
		fh := s.newHandle(path, false)
		out := make([]byte, 16)
		le.PutUint64(out[0:8], fh)
		le.PutUint32(out[8:12], fopenKeepCache)
		s.reply(unique, 0, out)

	case opOpendir:
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		fh := s.newHandle(path, true)
		out := make([]byte, 16)
		le.PutUint64(out[0:8], fh)
		s.reply(unique, 0, out)

	case opRead:
		if len(in) < 40 {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		fh := le.Uint64(in[0:8])
		off := int64(le.Uint64(in[8:16]))
		size := int(le.Uint32(in[16:20]))
		h, ok := s.getHandle(fh)
		if !ok {
			s.reply(unique, -int32(syscall.EBADF), nil)
			return
		}
		if size > maxRead {
			size = maxRead
		}
		data, err := s.backend.ReadAt(h.path, off, size)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		s.reply(unique, 0, data)

	case opWrite:
		if len(in) < 40 {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		fh := le.Uint64(in[0:8])
		off := int64(le.Uint64(in[8:16]))
		size := int(le.Uint32(in[16:20]))
		if 40+size > len(in) {
			size = len(in) - 40
		}
		data := in[40 : 40+size]
		h, ok := s.getHandle(fh)
		if !ok {
			s.reply(unique, -int32(syscall.EBADF), nil)
			return
		}
		n, err := s.backend.WriteAt(h.path, off, data)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		out := make([]byte, 8)
		le.PutUint32(out[0:4], uint32(n))
		s.reply(unique, 0, out)

	case opCreate:
		if len(in) < 16 {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		flags := le.Uint32(in[0:4])
		mode := le.Uint32(in[4:8])
		name := cstring(in[16:])
		child := joinPath(path, name)
		if err := s.backend.Create(child, mode); err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		a, err := s.backend.Stat(child)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		id := s.nodeID(child)
		if flags&syscall.O_TRUNC != 0 {
			_ = s.backend.Truncate(child, 0)
		}
		fh := s.newHandle(child, false)
		out := make([]byte, 144)
		le.PutUint64(out[0:8], id)
		putAttr(out[40:128], a, id)
		le.PutUint64(out[128:136], fh)
		le.PutUint32(out[136:140], fopenKeepCache)
		s.reply(unique, 0, out)

	case opRelease:
		if len(in) >= 8 {
			s.delHandle(le.Uint64(in[0:8]))
		}
		s.reply(unique, 0, nil)

	case opReleasedir:
		if len(in) >= 8 {
			s.delHandle(le.Uint64(in[0:8]))
		}
		s.reply(unique, 0, nil)

	case opReaddir:
		if len(in) < 40 {
			s.reply(unique, -int32(syscall.EINVAL), nil)
			return
		}
		fh := le.Uint64(in[0:8])
		off := int64(le.Uint64(in[8:16]))
		size := int(le.Uint32(in[16:20]))
		h, ok := s.getHandle(fh)
		if !ok {
			s.reply(unique, -int32(syscall.EBADF), nil)
			return
		}
		entries, err := s.backend.List(h.path)
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		all := make([]Entry, 0, len(entries)+2)
		all = append(all, Entry{Name: ".", Type: 4}, Entry{Name: "..", Type: 4})
		all = append(all, entries...)
		out := make([]byte, 0, size)
		for i := int(off); i < len(all); i++ {
			e := all[i]
			rec := direntSize(e.Name)
			if len(out)+rec > size {
				break
			}
			child := joinPath(h.path, e.Name)
			var ino uint64
			if e.Name == "." || e.Name == ".." {
				ino = 0
			} else {
				s.mu.Lock()
				ino = s.byPath[child]
				s.mu.Unlock()
			}
			recb := make([]byte, rec)
			le.PutUint64(recb[0:8], ino)
			le.PutUint64(recb[8:16], uint64(i+1))
			le.PutUint32(recb[16:20], uint32(len(e.Name)))
			le.PutUint32(recb[20:24], e.Type)
			copy(recb[24:], e.Name)
			out = append(out, recb...)
		}
		s.reply(unique, 0, out)

	case opFlush:
		s.reply(unique, 0, nil)

	case opFsync, opFsyncdir:
		_ = s.backend.Sync()
		s.reply(unique, 0, nil)

	case opStatfs:
		st, err := s.backend.StatFS()
		if err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		out := make([]byte, 80)
		le.PutUint64(out[0:8], st.Blocks)
		le.PutUint64(out[8:16], st.Bfree)
		le.PutUint64(out[16:24], st.Bavail)
		le.PutUint64(out[24:32], st.Files)
		le.PutUint64(out[32:40], st.Ffree)
		le.PutUint32(out[40:44], st.Bsize)
		le.PutUint32(out[44:48], st.Namelen)
		le.PutUint32(out[48:52], st.Frsize)
		s.reply(unique, 0, out)

	case opAccess:
		path, ok := s.lookupPath(nodeid)
		if !ok {
			s.reply(unique, -int32(syscall.ENOENT), nil)
			return
		}
		if _, err := s.backend.Stat(path); err != nil {
			s.reply(unique, errnoOf(err), nil)
			return
		}
		s.reply(unique, 0, nil)

	case opFallocate:
		s.reply(unique, 0, nil)

	case opGetxattr, opListxattr:
		if opcode == opGetxattr && len(in) >= 8 {
			size := le.Uint32(in[0:4])
			if size == 0 {
				out := make([]byte, 8)
				le.PutUint32(out[0:4], 0)
				s.reply(unique, 0, out)
				return
			}
		}
		s.reply(unique, 0, nil)

	case opSetxattr, opRemovexattr:
		s.reply(unique, 0, nil)

	case opInterrupt:
		// no reply

	default:
		s.reply(unique, -int32(syscall.ENOSYS), nil)
	}
}

func cstring(b []byte) string {
	for i, c := range b {
		if c == 0 {
			return string(b[:i])
		}
	}
	return string(b)
}

func splitCStrings(b []byte, n int) []string {
	var out []string
	start := 0
	for i := 0; i < len(b) && len(out) < n; i++ {
		if b[i] == 0 {
			out = append(out, string(b[start:i]))
			start = i + 1
		}
	}
	if len(out) < n && start < len(b) {
		out = append(out, string(b[start:]))
	}
	return out
}

func containsSlash(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] == '/' {
			return true
		}
	}
	return false
}

func joinPath(dir, name string) string {
	if dir == "/" {
		return "/" + name
	}
	if name == "" {
		return dir
	}
	return dir + "/" + name
}

func direntSize(name string) int {
	n := 24 + len(name)
	return (n + 7) &^ 7
}

// LocalDir is a simple host-directory Backend used to validate the FUSE server without an
// appliance (and as a test fixture).
type LocalDir struct {
	Root string
}

func (l *LocalDir) host(p string) string {
	if p == "/" {
		return l.Root
	}
	return l.Root + p
}

func attrFromInfo(fi os.FileInfo) Attr {
	st, _ := fi.Sys().(*syscall.Stat_t)
	a := Attr{
		Size:    uint64(fi.Size()),
		Mode:    uint32(fi.Mode().Perm()),
		Blksize: 4096,
		Nlink:   1,
	}
	if fi.IsDir() {
		a.Mode |= syscall.S_IFDIR
	}
	switch fi.Mode() & os.ModeType {
	case os.ModeSymlink:
		a.Mode |= syscall.S_IFLNK
	case os.ModeNamedPipe:
		a.Mode |= syscall.S_IFIFO
	case os.ModeSocket:
		a.Mode |= syscall.S_IFSOCK
	case os.ModeDevice:
		a.Mode |= syscall.S_IFBLK
	case os.ModeCharDevice:
		a.Mode |= syscall.S_IFCHR
	default:
		if !fi.IsDir() {
			a.Mode |= syscall.S_IFREG
		}
	}
	if st != nil {
		a.Blocks = uint64(st.Blocks)
		a.Atime = uint64(st.Atim.Sec)
		a.Mtime = uint64(st.Mtim.Sec)
		a.Ctime = uint64(st.Ctim.Sec)
		a.UID = st.Uid
		a.GID = st.Gid
		a.Rdev = uint32(st.Rdev)
		a.Nlink = uint32(st.Nlink)
	}
	return a
}

func (l *LocalDir) Stat(path string) (Attr, error) {
	fi, err := os.Lstat(l.host(path))
	if err != nil {
		return Attr{}, err
	}
	return attrFromInfo(fi), nil
}

func (l *LocalDir) Readlink(path string) (string, error) {
	return os.Readlink(l.host(path))
}

func (l *LocalDir) List(path string) ([]Entry, error) {
	des, err := os.ReadDir(l.host(path))
	if err != nil {
		return nil, err
	}
	out := make([]Entry, 0, len(des))
	for _, d := range des {
		var t uint32 = 8
		if d.IsDir() {
			t = 4
		} else if d.Type()&os.ModeSymlink != 0 {
			t = 10
		}
		out = append(out, Entry{Name: d.Name(), Type: t})
	}
	return out, nil
}

func (l *LocalDir) ReadAt(path string, off int64, size int) ([]byte, error) {
	f, err := os.Open(l.host(path))
	if err != nil {
		return nil, err
	}
	defer f.Close()
	buf := make([]byte, size)
	n, err := f.ReadAt(buf, off)
	if err != nil && err != io.EOF {
		return nil, err
	}
	return buf[:n], nil
}

func (l *LocalDir) WriteAt(path string, off int64, data []byte) (int, error) {
	f, err := os.OpenFile(l.host(path), os.O_WRONLY, 0)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	return f.WriteAt(data, off)
}

func (l *LocalDir) Create(path string, mode uint32) error {
	f, err := os.OpenFile(l.host(path), os.O_CREATE|os.O_EXCL|os.O_WRONLY, os.FileMode(mode&07777))
	if err != nil {
		return err
	}
	return f.Close()
}

func (l *LocalDir) Mkdir(path string, mode uint32) error {
	return os.Mkdir(l.host(path), os.FileMode(mode&07777))
}
func (l *LocalDir) Unlink(path string) error { return os.Remove(l.host(path)) }
func (l *LocalDir) Rmdir(path string) error  { return syscall.Rmdir(l.host(path)) }
func (l *LocalDir) Rename(a, b string) error { return os.Rename(l.host(a), l.host(b)) }
func (l *LocalDir) Symlink(target, path string) error {
	return os.Symlink(target, l.host(path))
}
func (l *LocalDir) Link(a, b string) error { return os.Link(l.host(a), l.host(b)) }
func (l *LocalDir) Truncate(path string, size int64) error {
	return os.Truncate(l.host(path), size)
}
func (l *LocalDir) Chmod(path string, mode uint32) error {
	return os.Chmod(l.host(path), os.FileMode(mode&07777))
}
func (l *LocalDir) Chown(path string, uid, gid uint32) error {
	u, g := int(uid), int(gid)
	if uid == 0xffffffff {
		u = -1
	}
	if gid == 0xffffffff {
		g = -1
	}
	return os.Lchown(l.host(path), u, g)
}
func (l *LocalDir) Utime(path string, atime, mtime int64) error {
	ts := []syscall.Timespec{{Sec: atime}, {Sec: mtime}}
	return syscall.UtimesNano(l.host(path), ts)
}
func (l *LocalDir) StatFS() (StatFS, error) {
	var st syscall.Statfs_t
	if err := syscall.Statfs(l.host("/"), &st); err != nil {
		return StatFS{}, err
	}
	return StatFS{
		Blocks:  st.Blocks,
		Bfree:   st.Bfree,
		Bavail:  st.Bavail,
		Files:   st.Files,
		Ffree:   st.Ffree,
		Bsize:   uint32(st.Bsize),
		Namelen: uint32(st.Namelen),
		Frsize:  uint32(st.Frsize),
	}, nil
}
func (l *LocalDir) Sync() error { return nil }

var _ = time.Second
