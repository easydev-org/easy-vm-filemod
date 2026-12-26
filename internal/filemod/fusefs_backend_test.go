package filemod

import (
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/easydev-org/easy-vm-filemod/internal/evrp"
	"github.com/easydev-org/easy-vm-filemod/internal/fusefs"
)

// fakeGuest speaks EVRP on one side of a socketpair and executes a small subset of
// FS_READ/FS_WRITE/FS_STAT/FS_LIST/EXEC against a host directory. It lets the EVRP FUSE
// backend be tested without a VM.
func fakeGuest(t *testing.T, root string, conn net.Conn) {
	defer conn.Close()
	hdr := make([]byte, 14)
	for {
		if _, err := io.ReadFull(conn, hdr); err != nil {
			return
		}
		kind := hdr[5]
		seq := uint32(hdr[6]) | uint32(hdr[7])<<8 | uint32(hdr[8])<<16 | uint32(hdr[9])<<24
		n := uint32(hdr[10]) | uint32(hdr[11])<<8 | uint32(hdr[12])<<16 | uint32(hdr[13])<<24
		body := make([]byte, n)
		if _, err := io.ReadFull(conn, body); err != nil {
			return
		}
		resp := fakeHandle(root, kind, body)
		out := make([]byte, 14+len(resp))
		copy(out, "EVRP")
		out[4] = 1
		out[5] = kind
		out[6] = byte(seq)
		out[7] = byte(seq >> 8)
		out[8] = byte(seq >> 16)
		out[9] = byte(seq >> 24)
		out[10] = byte(len(resp))
		out[11] = byte(len(resp) >> 8)
		out[12] = byte(len(resp) >> 16)
		out[13] = byte(len(resp) >> 24)
		copy(out[14:], resp)
		if _, err := conn.Write(out); err != nil {
			return
		}
	}
}

func put32(b []byte, v uint32) []byte {
	return append(b, byte(v), byte(v>>8), byte(v>>16), byte(v>>24))
}
func put64(b []byte, v uint64) []byte {
	return put32(put32(b, uint32(v)), uint32(v>>32))
}
func putBlob(b []byte, d []byte) []byte { return append(put32(b, uint32(len(d))), d...) }
func rd32(b []byte, off int) (uint32, int) {
	return uint32(b[off]) | uint32(b[off+1])<<8 | uint32(b[off+2])<<16 | uint32(b[off+3])<<24, off + 4
}
func rd64(b []byte, off int) (uint64, int) {
	lo, off := rd32(b, off)
	hi, off := rd32(b, off)
	return uint64(lo) | uint64(hi)<<32, off
}
func rdBlob(b []byte, off int) ([]byte, int) {
	n, off := rd32(b, off)
	return b[off : off+int(n)], off + int(n)
}

func fakeHandle(root string, kind byte, body []byte) []byte {
	off := 0
	pathb, off := rdBlob(body, off)
	path := string(pathb)
	host := func(p string) string {
		p = strings.TrimPrefix(p, "/mnt")
		if p == "" || p == "/" {
			return root
		}
		return root + p
	}
	switch kind {
	case evrp.KindPing:
		return nil
	case evrp.KindFSRead:
		o, off := rd64(body, off)
		n, _ := rd32(body, off)
		f, err := os.Open(host(path))
		if err != nil {
			return append(put32(nil, 0xfffffffe), put32(nil, 0)...)
		}
		defer f.Close()
		buf := make([]byte, n)
		got, _ := f.ReadAt(buf, int64(o))
		r := put32(nil, 0)
		return putBlob(r, buf[:got])
	case evrp.KindFSWrite:
		o, off := rd64(body, off)
		data, _ := rdBlob(body, off)
		f, err := os.OpenFile(host(path), os.O_WRONLY|os.O_CREATE, 0644)
		if err != nil {
			return append(put32(nil, 0xfffffffe), put32(nil, 0)...)
		}
		defer f.Close()
		n, err := f.WriteAt(data, int64(o))
		if err != nil {
			return append(put32(nil, 0xfffffffb), put32(nil, 0)...)
		}
		return append(put32(nil, 0), put32(nil, uint32(n))...)
	case evrp.KindFSStat:
		st, err := os.Lstat(host(path))
		if err != nil {
			return append(put32(nil, 0xfffffffe), make([]byte, 8+4+8+2)...)
		}
		isDir, isLink := uint32(0), uint32(0)
		if st.IsDir() {
			isDir = 1
		}
		if st.Mode()&os.ModeSymlink != 0 {
			isLink = 1
		}
		r := put32(nil, 0)
		r = put64(r, uint64(st.Size()))
		r = put32(r, uint32(st.Mode()))
		r = put64(r, uint64(st.ModTime().Unix()))
		r = append(r, byte(isDir), byte(isLink))
		return r
	case evrp.KindFSList:
		des, err := os.ReadDir(host(path))
		if err != nil {
			return append(put32(nil, 0xfffffffe), put32(nil, 0)...)
		}
		blob := put32(nil, uint32(len(des)))
		for _, d := range des {
			blob = putBlob(blob, []byte(d.Name()))
		}
		return putBlob(put32(nil, 0), blob)
	case evrp.KindJob:
		// immediate "exited, code 0, empty output"
		r := put32(nil, 0)
		r = putBlob(r, []byte("exited"))
		r = put32(r, uint32(fakeCode))
		fakeCode = 0
		r = putBlob(r, []byte(fakeOut))
		fakeOut = ""
		r = putBlob(r, nil)
		r = append(r, 0, 0)
		return r
	case evrp.KindExec:
		// Run a tiny in-process shell for the metadata commands the backend emits.
		// (the generic path parse above consumed the shell blob, so re-read from 0)
		sh, off := rdBlob(body, 0)
		argc, off := rd32(body, off)
		var args []string
		for i := uint32(0); i < argc; i++ {
			a, no := rdBlob(body, off)
			off = no
			args = append(args, string(a))
		}
		fakeOut = ""
		fakeCode = 0
		if len(args) >= 3 && args[0] == "-c" {
			runFakeShell(root, args[2])
		} else if string(sh) != "" {
			runFakeShell(root, string(sh))
		}
		return put64(put32(nil, 0), 1)
	default:
		println("fakeGuest unhandled kind", int(kind))
		return put32(nil, 0xffffffda)
	}
}

var fakeOut string
var fakeCode int

func runFakeShell(root, script string) {
	for _, part := range strings.Split(script, "&&") {
		part = strings.TrimSpace(part)
		f := strings.Fields(part)
		if len(f) < 2 {
			continue
		}
		arg := func(i int) string {
			if i < len(f) {
				v := strings.Trim(f[i], "'\"")
				return strings.TrimPrefix(v, "/mnt")
			}
			return ""
		}
		p := filepath.Join(root, arg(len(f)-1))
		switch f[0] {
		case "mkdir":
			if err := os.Mkdir(p, 0755); err != nil {
				fakeCode = 1
			}
		case "rmdir":
			if err := os.Remove(p); err != nil {
				fakeCode = 1
			}
		case "rm":
			_ = os.RemoveAll(p)
		case "chmod":
			if len(f) >= 3 {
				var m uint32
				fmt.Sscanf(f[1], "%o", &m)
				_ = os.Chmod(filepath.Join(root, arg(2)), os.FileMode(m))
			}
		case "truncate":
			if len(f) >= 4 && f[1] == "-s" {
				var sz int64
				fmt.Sscanf(f[2], "%d", &sz)
				_ = os.Truncate(filepath.Join(root, arg(3)), sz)
			}
		case "ln":
			if len(f) >= 4 && f[1] == "-s" {
				target := strings.Trim(f[2], "'\"")
				_ = os.Symlink(target, filepath.Join(root, arg(3)))
			}
		case "mv":
			if len(f) >= 3 {
				_ = os.Rename(filepath.Join(root, arg(1)), filepath.Join(root, arg(2)))
			}
		case "touch":
			_ = os.Chtimes(p, time.Now(), time.Now())
		case "readlink":
			if t, err := os.Readlink(filepath.Join(root, arg(1))); err == nil {
				fakeOut = t + "\n"
			}
		case "sync", "chown":
		}
	}
}

func TestEVRPBackendStatAndRead(t *testing.T) {
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "a.txt"), []byte("hello"), 0644); err != nil {
		t.Fatal(err)
	}
	clientSide, guestSide := net.Pipe()
	go fakeGuest(t, root, guestSide)
	defer clientSide.Close()
	b := NewEVRPBackend(evrp.NewClient(clientSide), "/mnt")
	st, err := b.Stat("/a.txt")
	if err != nil {
		t.Fatal(err)
	}
	if st.Size != 5 || st.Mode&0o170000 != 0o100000 {
		t.Fatalf("bad stat: %+v", st)
	}
	data, err := b.ReadAt("/a.txt", 0, 5)
	if err != nil || string(data) != "hello" {
		t.Fatalf("read: %q %v", data, err)
	}
	if _, err := b.WriteAt("/a.txt", 5, []byte("!")); err != nil {
		t.Fatal(err)
	}
	got, _ := os.ReadFile(filepath.Join(root, "a.txt"))
	if string(got) != "hello!" {
		t.Fatalf("write: %q", got)
	}
	ents, err := b.List("/")
	if err != nil || len(ents) != 1 || ents[0].Name != "a.txt" {
		t.Fatalf("list: %+v %v", ents, err)
	}
	// metadata operations through the EXEC fallback
	if err := b.Mkdir("/dir", 0755); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	if err := b.Rename("/a.txt", "/dir/moved.txt"); err != nil {
		t.Fatalf("rename: %v", err)
	}
	if err := b.Symlink("moved.txt", "/dir/link"); err != nil {
		t.Fatalf("symlink: %v", err)
	}
	if target, err := b.Readlink("/dir/link"); err != nil || target != "moved.txt" {
		t.Fatalf("readlink: %q %v", target, err)
	}
	if err := b.Truncate("/dir/moved.txt", 3); err != nil {
		t.Fatalf("truncate: %v", err)
	}
	if err := b.Chmod("/dir/moved.txt", 0600); err != nil {
		t.Fatalf("chmod: %v", err)
	}
	got, _ = os.ReadFile(filepath.Join(root, "dir", "moved.txt"))
	if string(got) != "hel" {
		t.Fatalf("after metadata ops: %q", got)
	}
	if err := b.Unlink("/dir/link"); err != nil {
		t.Fatalf("unlink: %v", err)
	}
	if err := b.Rmdir("/dir"); err == nil {
		t.Fatalf("rmdir on non-empty dir should fail")
	}
	if err := b.Unlink("/dir/moved.txt"); err != nil {
		t.Fatalf("unlink2: %v", err)
	}
	if err := b.Rmdir("/dir"); err != nil {
		t.Fatalf("rmdir: %v", err)
	}
}

func TestFUSEFSCompiles(t *testing.T) {
	_ = fusefs.Attr{}
	_ = strings.TrimSpace
	_ = time.Second
}
