// Package agent implements the easy-hypervisor-agent protocol v2 client over the reverse TCP channel.
//
// The guest appliance runs `easy-hypervisor-agent -connect 10.0.2.2:47590`. QEMU user-mode networking maps
// 10.0.2.2 to the host loopback, so this package listens on 127.0.0.1:<port> and accepts the guest's
// dial-out. Wire format: varint(length) + protobuf Frame; see easydev-org/easyvm agent.proto.
//
// No external dependencies: the protobuf subset needed (info, exec, job, file_get, file_put,
// file_list, file_stat, shutdown, streamed file read/write) is encoded/decoded by hand below.
package agent

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"sync"
	"time"
)

// Frame / request / reply field numbers (agent.proto).
const (
	frameID    = 1
	frameReq   = 2
	frameReply = 3
	frameChunk = 4

	reqPing     = 10
	reqInfo     = 11
	reqExec     = 12
	reqExecStat = 13
	reqJob      = 14
	reqFileGet  = 16
	reqFilePut  = 17
	reqFileStat = 18
	reqFileList = 19
	reqShutdown = 24

	repPing     = 10
	repInfo     = 11
	repExec     = 12
	repExecStat = 13
	repJob      = 14
	repFileGet  = 15
	repFilePut  = 16
	repFileStat = 17
	repFileList = 18
	repShutdown = 21
)

// ---- protobuf primitives -------------------------------------------------------------

func appendVarint(b []byte, n uint64) []byte {
	for n >= 0x80 {
		b = append(b, byte(n)|0x80)
		n >>= 7
	}
	return append(b, byte(n))
}

func readVarint(b []byte) (uint64, int, error) {
	var v uint64
	var shift uint
	for i := 0; i < len(b); i++ {
		c := b[i]
		v |= uint64(c&0x7f) << shift
		if c < 0x80 {
			return v, i + 1, nil
		}
		shift += 7
		if shift >= 64 {
			return 0, 0, errors.New("varint overflow")
		}
	}
	return 0, 0, io.ErrUnexpectedEOF
}

func fieldVarint(field int, n uint64) []byte {
	b := appendVarint(nil, uint64(field)<<3|0)
	return appendVarint(b, n)
}

func fieldBytes(field int, data []byte) []byte {
	b := appendVarint(nil, uint64(field)<<3|2)
	b = appendVarint(b, uint64(len(data)))
	return append(b, data...)
}

func fieldString(field int, s string) []byte { return fieldBytes(field, []byte(s)) }

type kv struct {
	field int
	wire  int
	u     uint64
	b     []byte
}

// parse splits a protobuf message into fields. Nested messages stay as raw bytes.
func parse(b []byte) ([]kv, error) {
	var out []kv
	for len(b) > 0 {
		key, n, err := readVarint(b)
		if err != nil {
			return nil, err
		}
		b = b[n:]
		field, wire := int(key>>3), int(key&7)
		switch wire {
		case 0:
			u, n, err := readVarint(b)
			if err != nil {
				return nil, err
			}
			b = b[n:]
			out = append(out, kv{field, wire, u, nil})
		case 1:
			if len(b) < 8 {
				return nil, io.ErrUnexpectedEOF
			}
			out = append(out, kv{field, wire, 0, b[:8]})
			b = b[8:]
		case 2:
			l, n, err := readVarint(b)
			if err != nil {
				return nil, err
			}
			b = b[n:]
			if uint64(len(b)) < l {
				return nil, io.ErrUnexpectedEOF
			}
			out = append(out, kv{field, wire, 0, b[:l]})
			b = b[l:]
		case 5:
			if len(b) < 4 {
				return nil, io.ErrUnexpectedEOF
			}
			out = append(out, kv{field, wire, 0, b[:4]})
			b = b[4:]
		default:
			return nil, fmt.Errorf("unsupported wire type %d", wire)
		}
	}
	return out, nil
}

func getU(fs []kv, field int) (uint64, bool) {
	for _, f := range fs {
		if f.field == field && f.wire == 0 {
			return f.u, true
		}
	}
	return 0, false
}

func getB(fs []kv, field int) ([]byte, bool) {
	for _, f := range fs {
		if f.field == field && f.wire == 2 {
			return f.b, true
		}
	}
	return nil, false
}

func getAllB(fs []kv, field int) [][]byte {
	var out [][]byte
	for _, f := range fs {
		if f.field == field && f.wire == 2 {
			out = append(out, f.b)
		}
	}
	return out
}

// ---- frame ---------------------------------------------------------------------------

func frame(id uint64, bodyField int, body []byte) []byte {
	msg := append(fieldVarint(frameID, id), fieldBytes(bodyField, body)...)
	return append(appendVarint(nil, uint64(len(msg))), msg...)
}

func request(id uint64, auth string, opField int, opBody []byte) []byte {
	var req []byte
	if auth != "" {
		req = append(req, fieldString(1, auth)...)
	}
	req = append(req, fieldBytes(opField, opBody)...)
	return frame(id, frameReq, req)
}

// ---- client --------------------------------------------------------------------------

// Error is a refusal by the guest agent.
type Error struct {
	Code string
	Msg  string
}

func (e *Error) Error() string { return fmt.Sprintf("agent refused: %s: %s", e.Code, e.Msg) }

// Client talks to one connected guest agent.
type Client struct {
	conn net.Conn
	auth string
	mu   sync.Mutex
	id   uint64
	rbuf []byte
}

// NewClient wraps an accepted connection.
func NewClient(c net.Conn, auth string) *Client { return &Client{conn: c, auth: auth} }

func (c *Client) readFrame() ([]byte, error) {
	// read varint length byte by byte, then the payload
	var n uint64
	var shift uint
	var one [1]byte
	for {
		if _, err := io.ReadFull(c.conn, one[:]); err != nil {
			return nil, err
		}
		n |= uint64(one[0]&0x7f) << shift
		if one[0] < 0x80 {
			break
		}
		shift += 7
		if shift >= 32 {
			return nil, errors.New("bad frame length")
		}
	}
	if n == 0 || n > 64<<20 {
		return nil, fmt.Errorf("bad frame length %d", n)
	}
	buf := make([]byte, n)
	if _, err := io.ReadFull(c.conn, buf); err != nil {
		return nil, err
	}
	return buf, nil
}

func (c *Client) roundtrip(opField int, body []byte, timeout time.Duration) ([]kv, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.id++
	id := c.id
	_ = c.conn.SetDeadline(time.Now().Add(timeout))
	if _, err := c.conn.Write(request(id, c.auth, opField, body)); err != nil {
		return nil, err
	}
	for {
		fr, err := c.readFrame()
		if err != nil {
			return nil, err
		}
		fs, err := parse(fr)
		if err != nil {
			return nil, err
		}
		fid, _ := getU(fs, frameID)
		if fid != id {
			continue
		}
		reply, ok := getB(fs, frameReply)
		if !ok {
			return nil, errors.New("frame is not a Reply")
		}
		rf, err := parse(reply)
		if err != nil {
			return nil, err
		}
		oke, _ := getU(rf, 1)
		if oke == 0 {
			code, msg := "", ""
			if eb, ok := getB(rf, 2); ok {
				ef, _ := parse(eb)
				if b, ok := getB(ef, 1); ok {
					code = string(b)
				}
				if b, ok := getB(ef, 2); ok {
					msg = string(b)
				}
			}
			return nil, &Error{Code: code, Msg: msg}
		}
		return rf, nil
	}
}

// Ping returns true when the agent answers.
func (c *Client) Ping() bool {
	return c.PingErr() == nil
}

// PingErr pings the agent and returns the error, if any.
func (c *Client) PingErr() error {
	_, err := c.roundtrip(reqPing, nil, 5*time.Second)
	return err
}

// Info describes the guest agent.
type Info struct {
	Version    string
	Protocol   uint32
	OS, Arch   string
	Privileged bool
	Ops        []string
}

// Info queries agent metadata.
func (c *Client) Info() (*Info, error) {
	rf, err := c.roundtrip(reqInfo, nil, 15*time.Second)
	if err != nil {
		return nil, err
	}
	body, _ := getB(rf, repInfo)
	f, _ := parse(body)
	info := &Info{}
	if b, ok := getB(f, 1); ok {
		info.Version = string(b)
	}
	if u, ok := getU(f, 2); ok {
		info.Protocol = uint32(u)
	}
	if b, ok := getB(f, 3); ok {
		info.OS = string(b)
	}
	if b, ok := getB(f, 4); ok {
		info.Arch = string(b)
	}
	if u, ok := getU(f, 5); ok {
		info.Privileged = u != 0
	}
	for _, op := range getAllB(f, 6) {
		info.Ops = append(info.Ops, string(op))
	}
	return info, nil
}

// Exec runs a shell line in the guest and returns exit code and combined output.
func (c *Client) Exec(line string, timeout time.Duration) (int, string, error) {
	if timeout <= 0 {
		timeout = 30 * 60 * time.Second
	}
	req := fieldString(1, line)
	req = append(req, fieldVarint(5, uint64(timeout/time.Second))...)
	rf, err := c.roundtrip(reqExec, req, timeout+30*time.Second)
	if err != nil {
		return -1, "", err
	}
	eb, ok := getB(rf, repExec)
	if !ok {
		return -1, "", errors.New("no exec reply body")
	}
	ef, _ := parse(eb)
	pid, _ := getU(ef, 1)
	if pid == 0 {
		return -1, "", errors.New("exec: no pid")
	}
	jreq := append(fieldVarint(1, pid), fieldVarint(2, 1)...)
	jrf, err := c.roundtrip(reqJob, jreq, timeout+30*time.Second)
	if err != nil {
		return -1, "", err
	}
	jb, ok := getB(jrf, repJob)
	if !ok {
		return -1, "", errors.New("no job reply body")
	}
	jf, _ := parse(jb)
	state, _ := getB(jf, 1)
	code, _ := getU(jf, 2)
	stdout, _ := getB(jf, 3)
	stderr, _ := getB(jf, 4)
	if string(state) != "exited" {
		return -1, string(stdout) + string(stderr), fmt.Errorf("exec: job state %q after wait", string(state))
	}
	return int(int32(code)), string(stdout) + string(stderr), nil
}

// Must runs a shell line and errors on a non-zero exit status.
func (c *Client) Must(line string, timeout time.Duration) (string, error) {
	code, out, err := c.Exec(line, timeout)
	if err != nil {
		return out, err
	}
	if code != 0 {
		tail := out
		if len(tail) > 4000 {
			tail = tail[len(tail)-4000:]
		}
		return out, fmt.Errorf("command failed (%d): %s\n%s", code, line, tail)
	}
	return out, nil
}

// List returns directory entry names.
func (c *Client) List(path string) ([]string, error) {
	rf, err := c.roundtrip(reqFileList, fieldString(1, path), 60*time.Second)
	if err != nil {
		return nil, err
	}
	body, ok := getB(rf, repFileList)
	if !ok {
		return nil, fmt.Errorf("ls %s: no file_list body", path)
	}
	f, _ := parse(body)
	var out []string
	for _, eb := range getAllB(f, 1) {
		ef, _ := parse(eb)
		if b, ok := getB(ef, 1); ok {
			out = append(out, string(b))
		}
	}
	return out, nil
}

// ReadFile fetches a small file (whole file via file_get).
func (c *Client) ReadFile(path string) ([]byte, error) {
	rf, err := c.roundtrip(reqFileGet, fieldString(1, path), 5*time.Minute)
	if err != nil {
		return nil, err
	}
	body, ok := getB(rf, repFileGet)
	if !ok {
		return nil, fmt.Errorf("read %s: no file_get body", path)
	}
	f, _ := parse(body)
	data, _ := getB(f, 1)
	if data == nil {
		data = []byte{}
	}
	return data, nil
}

// WriteFile writes a small file (whole file via file_put).
func (c *Client) WriteFile(path string, data []byte, mode uint32) error {
	if mode == 0 {
		mode = 0o644
	}
	req := append(fieldString(1, path), fieldBytes(2, data)...)
	req = append(req, fieldVarint(3, uint64(mode))...)
	rf, err := c.roundtrip(reqFilePut, req, 5*time.Minute)
	if err != nil {
		return err
	}
	if _, ok := getB(rf, repFilePut); !ok {
		return fmt.Errorf("write %s: no file_put body", path)
	}
	return nil
}

// Shutdown asks the guest to power off.
func (c *Client) Shutdown() {
	_, _ = c.roundtrip(reqShutdown, fieldVarint(1, 0), 10*time.Second)
}

// ---- reverse server ------------------------------------------------------------------

// Server accepts the guest agent's reverse connection. It can listen on a per-instance Unix socket
// (recommended: no host-wide fixed port, many appliances can run at once) or on 127.0.0.1:<port>.
type Server struct {
	ln      net.Listener
	mu      sync.Mutex
	conn    net.Conn
	client  *Client
	closed  chan struct{}
	auth    string
	onAgent chan *Client
	addr    string
}

// Listen starts the reverse-channel listener on 127.0.0.1:<port>.
func Listen(port int, auth string) (*Server, error) {
	ln, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", port))
	if err != nil {
		return nil, fmt.Errorf("cannot bind 127.0.0.1:%d for agent reverse channel: %w", port, err)
	}
	return newServer(ln, auth), nil
}

// ListenUnix starts the reverse-channel listener on a Unix socket path (one per appliance instance).
func ListenUnix(path string, auth string) (*Server, error) {
	_ = osRemove(path)
	ln, err := net.Listen("unix", path)
	if err != nil {
		return nil, fmt.Errorf("cannot bind unix socket %s for agent reverse channel: %w", path, err)
	}
	return newServer(ln, auth), nil
}

func newServer(ln net.Listener, auth string) *Server {
	s := &Server{ln: ln, closed: make(chan struct{}), auth: auth, onAgent: make(chan *Client, 1), addr: ln.Addr().String()}
	go s.acceptLoop()
	return s
}

func (s *Server) acceptLoop() {
	for {
		c, err := s.ln.Accept()
		if err != nil {
			select {
			case <-s.closed:
				return
			default:
				continue
			}
		}
		if tc, ok := c.(*net.TCPConn); ok {
			_ = tc.SetNoDelay(true)
		}
		if os.Getenv("VMFILEMOD_DEBUG") != "" {
			fmt.Fprintf(os.Stderr, "vmfilemod: agent accepted on %s\n", s.addr)
		}
		cl := NewClient(c, s.auth)
		s.mu.Lock()
		old := s.conn
		s.conn, s.client = c, cl
		s.mu.Unlock()
		if old != nil {
			_ = old.Close()
		}
		select {
		case s.onAgent <- cl:
		default:
		}
	}
}

// WaitClient blocks until the guest agent connects or the timeout expires.
func (s *Server) WaitClient(timeout time.Duration) (*Client, error) {
	deadline := time.After(timeout)
	for {
		s.mu.Lock()
		cl := s.client
		s.mu.Unlock()
		if cl != nil {
			if err := cl.PingErr(); err == nil {
				return cl, nil
			} else if os.Getenv("VMFILEMOD_DEBUG") != "" {
				fmt.Fprintf(os.Stderr, "vmfilemod: agent ping failed: %v\n", err)
			}
		}
		select {
		case cl := <-s.onAgent:
			if cl.Ping() {
				return cl, nil
			}
		case <-time.After(500 * time.Millisecond):
		case <-deadline:
			return nil, fmt.Errorf("agent never answered on %s", s.addr)
		case <-s.closed:
			return nil, errors.New("server closed")
		}
	}
}

// Current returns the most recently accepted agent connection (the guest agent reconnects when its
// link bounces, so callers must not cache an older *Client forever).
func (s *Server) Current() *Client {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.client
}

// Close stops listening and drops the connection.
func (s *Server) Close() {
	select {
	case <-s.closed:
	default:
		close(s.closed)
	}
	s.mu.Lock()
	c := s.conn
	s.mu.Unlock()
	if c != nil {
		_ = c.Close()
	}
	_ = s.ln.Close()
}

// unused guard so binary import stays when build tags trim
func osRemove(p string) error { return os.Remove(p) }

var _ = binary.LittleEndian
var _ = exec.Command
