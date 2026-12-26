// Package evrp implements the host side of the private EVRP RPC protocol carried over a
// virtio-serial port (easy-vm-virtio's crates/virtio-core rpc.rs + rpc_server.rs).
//
// Wire format (little-endian):
//
//	magic "EVRP" | version u8 | kind u8 | seq u32 | len u32 | payload[len]
//
// It is the agent-replacement: the guest driver (evcore) exposes file/exec/power operations
// directly over the virtio-serial port, with no guest userspace daemon and no network.
package evrp

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"sync"
	"time"
)

const (
	headerLen = 14
	version   = 1
)

// Frame kinds (crates/virtio-core/src/rpc.rs).
const (
	KindPing       = 1
	KindInfo       = 2
	KindFSRead     = 3
	KindFSWrite    = 4
	KindFSStat     = 5
	KindFSList     = 6
	KindShutdown   = 7
	KindFSDelete   = 8
	KindExec       = 9
	KindExecStatus = 10
	KindJob        = 11
	KindKill       = 12
	KindAuth       = 13
)

// Shutdown modes.
const (
	ShutdownPoweroff = 0
	ShutdownHalt     = 1
	ShutdownReboot   = 2
)

// MaxData is the server's per-read/write payload cap (rpc_server.rs MAX_DATA).
const MaxData = 32768

// Client speaks EVRP over one stream (a QEMU chardev unix socket connected to the guest
// virtio-serial port named "fileos").
type Client struct {
	conn net.Conn
	mu   sync.Mutex
	seq  uint32
	tok  []byte
}

// NewClient wraps an established connection.
func NewClient(conn net.Conn) *Client {
	return &Client{conn: conn}
}

// Dial connects to the QEMU chardev unix socket (server=off: QEMU dials the host listener; the
// accepted connection is passed to NewClient by the listener code).
func Dial(path string, timeout time.Duration) (*Client, error) {
	deadline := time.Now().Add(timeout)
	var lastErr error
	for time.Now().Before(deadline) {
		c, err := net.DialTimeout("unix", path, 2*time.Second)
		if err == nil {
			return &Client{conn: c}, nil
		}
		lastErr = err
		time.Sleep(200 * time.Millisecond)
	}
	return nil, fmt.Errorf("evrp socket %s never appeared: %v", path, lastErr)
}

// SetToken sets the shared secret sent in an AUTH frame (optional).
func (c *Client) SetToken(tok string) { c.tok = []byte(tok) }

// Close closes the connection.
func (c *Client) Close() error { return c.conn.Close() }

// Frame encoding helpers.
func putU32(b []byte, v uint32) []byte {
	var t [4]byte
	binary.LittleEndian.PutUint32(t[:], v)
	return append(b, t[:]...)
}

func putU64(b []byte, v uint64) []byte {
	var t [8]byte
	binary.LittleEndian.PutUint64(t[:], v)
	return append(b, t[:]...)
}

func putI32(b []byte, v int32) []byte { return putU32(b, uint32(v)) }

func putBlob(b []byte, data []byte) []byte {
	b = putU32(b, uint32(len(data)))
	return append(b, data...)
}

func getU32(b []byte, off int) (uint32, int, error) {
	if off+4 > len(b) {
		return 0, off, io.ErrUnexpectedEOF
	}
	return binary.LittleEndian.Uint32(b[off:]), off + 4, nil
}

func getU64(b []byte, off int) (uint64, int, error) {
	if off+8 > len(b) {
		return 0, off, io.ErrUnexpectedEOF
	}
	return binary.LittleEndian.Uint64(b[off:]), off + 8, nil
}

func getI32(b []byte, off int) (int32, int, error) {
	v, n, err := getU32(b, off)
	return int32(v), n, err
}

func getBlob(b []byte, off int) ([]byte, int, error) {
	n, off, err := getU32(b, off)
	if err != nil {
		return nil, off, err
	}
	end := off + int(n)
	if end > len(b) {
		return nil, off, io.ErrUnexpectedEOF
	}
	return b[off:end], end, nil
}

// roundtrip sends one frame and waits for the reply with the same kind/seq.
func (c *Client) roundtrip(kind byte, payload []byte, timeout time.Duration) ([]byte, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.seq++
	seq := c.seq
	frame := make([]byte, 0, headerLen+len(payload))
	frame = append(frame, 'E', 'V', 'R', 'P', version, kind)
	frame = putU32(frame, seq)
	frame = putU32(frame, uint32(len(payload)))
	frame = append(frame, payload...)
	if timeout <= 0 {
		timeout = 60 * time.Second
	}
	_ = c.conn.SetDeadline(time.Now().Add(timeout))
	if _, err := c.conn.Write(frame); err != nil {
		return nil, fmt.Errorf("evrp write: %w", err)
	}
	hdr := make([]byte, headerLen)
	for {
		if _, err := io.ReadFull(c.conn, hdr); err != nil {
			return nil, fmt.Errorf("evrp read header: %w", err)
		}
		if string(hdr[:4]) != "EVRP" || hdr[4] != version {
			return nil, fmt.Errorf("evrp bad frame header %x", hdr[:6])
		}
		rk := hdr[5]
		rseq := binary.LittleEndian.Uint32(hdr[6:10])
		rlen := binary.LittleEndian.Uint32(hdr[10:14])
		body := make([]byte, rlen)
		if _, err := io.ReadFull(c.conn, body); err != nil {
			return nil, fmt.Errorf("evrp read body: %w", err)
		}
		if rk != kind || rseq != seq {
			continue // stale frame
		}
		return body, nil
	}
}

// Ping checks liveness.
func (c *Client) Ping() error {
	_, err := c.roundtrip(KindPing, nil, 5*time.Second)
	return err
}

// PingTimeout checks liveness with an explicit timeout (used while polling a booting guest).
func (c *Client) PingTimeout(d time.Duration) error {
	_, err := c.roundtrip(KindPing, nil, d)
	return err
}

// Info describes the guest driver.
type Info struct {
	OS         string
	Version    string
	Arch       string
	Privileged bool
	Ops        []string
}

// Info queries driver metadata.
func (c *Client) Info() (*Info, error) {
	b, err := c.roundtrip(KindInfo, nil, 15*time.Second)
	if err != nil {
		return nil, err
	}
	off := 0
	osn, off, err := getBlob(b, off)
	if err != nil {
		return nil, err
	}
	ver, off, err := getBlob(b, off)
	if err != nil {
		return nil, err
	}
	arch, off, err := getBlob(b, off)
	if err != nil {
		return nil, err
	}
	if off >= len(b) {
		return nil, io.ErrUnexpectedEOF
	}
	priv := b[off] != 0
	off++
	n, off, err := getU32(b, off)
	if err != nil {
		return nil, err
	}
	info := &Info{OS: string(osn), Version: string(ver), Arch: string(arch), Privileged: priv}
	for i := uint32(0); i < n; i++ {
		s, no, err := getBlob(b, off)
		if err != nil {
			return nil, err
		}
		off = no
		info.Ops = append(info.Ops, string(s))
	}
	return info, nil
}

// stat is the FS_STAT reply.
type stat struct {
	Size    uint64
	Mode    uint32
	Mtime   uint64
	IsDir   bool
	Symlink bool
}

func (c *Client) statRaw(path string) (stat, error) {
	b, err := c.roundtrip(KindFSStat, putBlob(nil, []byte(path)), 60*time.Second)
	if err != nil {
		return stat{}, err
	}
	off := 0
	rc, off, err := getI32(b, off)
	if err != nil {
		return stat{}, err
	}
	if rc < 0 {
		return stat{}, &StatusError{Op: "stat", Path: path, Code: int(rc)}
	}
	var st stat
	st.Size, off, err = getU64(b, off)
	if err != nil {
		return st, err
	}
	st.Mode, off, err = getU32(b, off)
	if err != nil {
		return st, err
	}
	st.Mtime, off, err = getU64(b, off)
	if err != nil {
		return st, err
	}
	if off+2 > len(b) {
		return st, io.ErrUnexpectedEOF
	}
	st.IsDir = b[off] != 0
	st.Symlink = b[off+1] != 0
	return st, nil
}

// StatusError is a negative errno-like status returned by the guest driver.
type StatusError struct {
	Op, Path string
	Code     int
}

func (e *StatusError) Error() string {
	return fmt.Sprintf("evrp %s %s: status %d", e.Op, e.Path, e.Code)
}

// ErrnoCode returns the raw negative errno-like status from the guest.
func (e *StatusError) ErrnoCode() int { return e.Code }

// List returns directory entry names.
func (c *Client) List(path string) ([]string, error) {
	b, err := c.roundtrip(KindFSList, putBlob(nil, []byte(path)), 60*time.Second)
	if err != nil {
		return nil, err
	}
	off := 0
	rc, off, err := getI32(b, off)
	if err != nil {
		return nil, err
	}
	if rc < 0 {
		return nil, &StatusError{Op: "list", Path: path, Code: int(rc)}
	}
	blob, _, err := getBlob(b, off)
	if err != nil {
		return nil, err
	}
	n, boff, err := getU32(blob, 0)
	if err != nil {
		return nil, err
	}
	var out []string
	for i := uint32(0); i < n; i++ {
		name, no, err := getBlob(blob, boff)
		if err != nil {
			return nil, err
		}
		boff = no
		out = append(out, string(name))
	}
	return out, nil
}

// ReadFile reads a whole file in MaxData chunks.
func (c *Client) ReadFile(path string) ([]byte, error) {
	var out []byte
	var off uint64
	for {
		req := putBlob(nil, []byte(path))
		req = putU64(req, off)
		req = putU32(req, MaxData)
		b, err := c.roundtrip(KindFSRead, req, 5*time.Minute)
		if err != nil {
			return nil, err
		}
		ro := 0
		rc, ro, err := getI32(b, ro)
		if err != nil {
			return nil, err
		}
		if rc < 0 {
			return nil, &StatusError{Op: "read", Path: path, Code: int(rc)}
		}
		data, _, err := getBlob(b, ro)
		if err != nil {
			return nil, err
		}
		if len(data) == 0 {
			return out, nil
		}
		out = append(out, data...)
		off += uint64(len(data))
		if len(data) < MaxData {
			return out, nil
		}
		st, err := c.statRaw(path)
		if err != nil {
			return out, nil
		}
		if off >= st.Size {
			return out, nil
		}
	}
}

// WriteFile writes data at offset 0 in MaxData chunks.
func (c *Client) WriteFile(path string, data []byte) error {
	var off uint64
	for {
		end := int(off) + MaxData
		if end > len(data) {
			end = len(data)
		}
		chunk := data[off:end]
		req := putBlob(nil, []byte(path))
		req = putU64(req, off)
		req = putBlob(req, chunk)
		b, err := c.roundtrip(KindFSWrite, req, 5*time.Minute)
		if err != nil {
			return err
		}
		ro := 0
		rc, ro, err := getI32(b, ro)
		if err != nil {
			return err
		}
		if rc < 0 {
			return &StatusError{Op: "write", Path: path, Code: int(rc)}
		}
		n, _, err := getU32(b, ro)
		if err != nil {
			return err
		}
		off += uint64(n)
		if n == 0 && len(chunk) > 0 {
			return fmt.Errorf("evrp write %s: short write", path)
		}
		if int(off) >= len(data) {
			return nil
		}
	}
}

// ReadAt reads up to max bytes at offset from a guest file. Returns the bytes read
// (empty at EOF).
func (c *Client) ReadAt(path string, off uint64, max uint32) ([]byte, error) {
	if max == 0 || max > MaxData {
		max = MaxData
	}
	req := putBlob(nil, []byte(path))
	req = putU64(req, off)
	req = putU32(req, max)
	b, err := c.roundtrip(KindFSRead, req, 5*time.Minute)
	if err != nil {
		return nil, err
	}
	rc, ro, err := getI32(b, 0)
	if err != nil {
		return nil, err
	}
	if rc < 0 {
		return nil, &StatusError{Op: "read", Path: path, Code: int(rc)}
	}
	data, _, err := getBlob(b, ro)
	if err != nil {
		return nil, err
	}
	return data, nil
}

// WriteAt writes data at offset and returns the number of bytes written.
func (c *Client) WriteAt(path string, off uint64, data []byte) (int, error) {
	if len(data) > MaxData {
		data = data[:MaxData]
	}
	req := putBlob(nil, []byte(path))
	req = putU64(req, off)
	req = putBlob(req, data)
	b, err := c.roundtrip(KindFSWrite, req, 5*time.Minute)
	if err != nil {
		return 0, err
	}
	rc, ro, err := getI32(b, 0)
	if err != nil {
		return 0, err
	}
	if rc < 0 {
		return 0, &StatusError{Op: "write", Path: path, Code: int(rc)}
	}
	n, _, err := getU32(b, ro)
	if err != nil {
		return 0, err
	}
	return int(n), nil
}

// StatRaw returns the FS_STAT fields for a guest path.
func (c *Client) StatRaw(path string) (StatInfo, error) {
	st, err := c.statRaw(path)
	if err != nil {
		return StatInfo{}, err
	}
	return StatInfo{Size: st.Size, Mode: st.Mode, Mtime: st.Mtime, IsDir: st.IsDir, Symlink: st.Symlink}, nil
}

// StatInfo is the exported form of FS_STAT.
type StatInfo struct {
	Size    uint64
	Mode    uint32
	Mtime   uint64
	IsDir   bool
	Symlink bool
}

// Remove deletes a path (recursive when recursive).
func (c *Client) Remove(path string, recursive bool) error {
	req := putBlob(nil, []byte(path))
	rec := byte(0)
	if recursive {
		rec = 1
	}
	req = append(req, rec)
	b, err := c.roundtrip(KindFSDelete, req, 60*time.Second)
	if err != nil {
		return err
	}
	rc, _, err := getI32(b, 0)
	if err != nil {
		return err
	}
	if rc < 0 {
		return &StatusError{Op: "delete", Path: path, Code: int(rc)}
	}
	return nil
}

// Exec runs a shell (or argv) job to completion and returns exit code and combined output.
func (c *Client) Exec(line string, timeout time.Duration) (int, string, error) {
	return c.ExecArgs(nil, line, "", nil, timeout)
}

// ExecArgs runs either argv (when non-empty) or a shell line (via /bin/sh -c).
// defaultEnv is sent when the caller passes no environment: the guest shells (NetBSD sh,
// busybox ash without a login profile) default to a PATH without /sbin:/usr/sbin, which hides
// newfs/mount.
var defaultEnv = []string{
	"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
	"HOME=/root",
}

func (c *Client) ExecArgs(argv []string, shell, cwd string, env []string, timeout time.Duration) (int, string, error) {
	if len(env) == 0 {
		env = defaultEnv
	}
	secs := uint32(0)
	if timeout > 0 {
		secs = uint32(timeout / time.Second)
	}
	req := putBlob(nil, []byte(shell))
	req = putU32(req, uint32(len(argv)))
	for _, a := range argv {
		req = putBlob(req, []byte(a))
	}
	req = putBlob(req, []byte(cwd))
	req = putU32(req, uint32(len(env)))
	for _, e := range env {
		req = putBlob(req, []byte(e))
	}
	req = putU32(req, secs)
	// Spawning under a heavily loaded guest (e.g. illumos ZFS ioctls holding locks) can take
	// longer than a minute; the spawn itself is a single synchronous request.
	b, err := c.roundtrip(KindExec, req, 5*time.Minute)
	if err != nil {
		return -1, "", err
	}
	rc, off, err := getI32(b, 0)
	if err != nil {
		return -1, "", err
	}
	pid, _, err := getU64(b, off)
	if err != nil {
		return -1, "", err
	}
	if rc < 0 {
		return -1, "", &StatusError{Op: "exec", Code: int(rc)}
	}
	// Poll JOB (wait=0) so the guest poll thread never blocks on a long-running command.
	deadline := time.Now().Add(timeout)
	if timeout <= 0 {
		deadline = time.Now().Add(30 * time.Minute)
	}
	for {
		jreq := putU64(nil, pid)
		jreq = append(jreq, 0) // wait=0
		// Do NOT resend the request on a slow reply: the guest frees a finished job slot
		// as soon as it answers, so a resend would get ESRCH. Wait longer for the reply
		// instead (a guest busy in a ZFS ioctl can take ~1 min to answer a poll).
		jb, err := c.roundtrip(KindJob, jreq, 5*time.Minute)
		if err != nil {
			return -1, "", err
		}
		jo := 0
		jrc, jo, err := getI32(jb, jo)
		if err != nil {
			return -1, "", err
		}
		if jrc < 0 {
			return -1, "", &StatusError{Op: "job", Code: int(jrc)}
		}
		state, jo, err := getBlob(jb, jo)
		if err != nil {
			return -1, "", err
		}
		code, jo, err := getI32(jb, jo)
		if err != nil {
			return -1, "", err
		}
		stdout, jo, err := getBlob(jb, jo)
		if err != nil {
			return -1, "", err
		}
		stderr, _, err := getBlob(jb, jo)
		if err != nil {
			return -1, "", err
		}
		if string(state) == "exited" {
			return int(code), string(stdout) + string(stderr), nil
		}
		if time.Now().After(deadline) {
			_, _ = c.roundtrip(KindKill, putU64(nil, pid), 10*time.Second)
			return -1, string(stdout) + string(stderr), errors.New("evrp exec: timeout")
		}
		time.Sleep(50 * time.Millisecond)
	}
}

// Shutdown asks the guest to power off / halt / reboot.
func (c *Client) Shutdown(mode byte) error {
	_, err := c.roundtrip(KindShutdown, []byte{mode}, 10*time.Second)
	return err
}
