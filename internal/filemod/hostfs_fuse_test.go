package filemod

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/easydev-org/easy-vm-filemod/internal/fusefs"
)

func hostToolAvailable(t *testing.T, name string) string {
	t.Helper()
	p, err := hostTool(name)
	if err != nil {
		t.Skipf("host tool %s not available: %v", name, err)
	}
	return p
}

// TestHostFSFUSEBackend exercises the bfs/redoxfs FUSE backend methods directly against the
// host tools (no /dev/fuse needed).
func TestHostFSFUSEBackend(t *testing.T) {
	hostToolAvailable(t, "redoxfs-tool")
	hostToolAvailable(t, "bfs_shell")
	for _, kind := range []string{"redoxfs", "bfs"} {
		t.Run(kind, func(t *testing.T) {
			dir := t.TempDir()
			img := filepath.Join(dir, kind+".raw")
			f, err := os.Create(img)
			if err != nil {
				t.Fatal(err)
			}
			if err := f.Truncate(32 << 20); err != nil {
				t.Fatal(err)
			}
			f.Close()
			ed, err := New(kind, newTestConfig(dir))
			if err != nil {
				t.Fatal(err)
			}
			ed.Partition = ""
			if err := ed.Open(img, "raw"); err != nil {
				t.Fatal(err)
			}
			if err := ed.Mkfs("TEST", ""); err != nil {
				t.Fatalf("mkfs: %v", err)
			}
			if err := ed.OpenHostFS(img, ""); err != nil {
				t.Fatal(err)
			}
			b := ed.HostFUSEBackend()
			if err := b.Create("/hello.txt", 0644); err != nil {
				t.Fatalf("create: %v", err)
			}
			if _, err := b.WriteAt("/hello.txt", 0, []byte("hello-fuse\n")); err != nil {
				t.Fatalf("write: %v", err)
			}
			data, err := b.ReadAt("/hello.txt", 0, 100)
			if err != nil || string(data) != "hello-fuse\n" {
				t.Fatalf("read: %q %v", data, err)
			}
			if err := b.Mkdir("/dir", 0755); err != nil {
				t.Fatalf("mkdir: %v", err)
			}
			if err := b.Rename("/hello.txt", "/dir/moved.txt"); err != nil {
				t.Fatalf("rename: %v", err)
			}
			if err := b.Symlink("moved.txt", "/dir/link"); err != nil {
				t.Fatalf("symlink: %v", err)
			}
			if target, err := b.Readlink("/dir/link"); err != nil || target != "moved.txt" {
				t.Fatalf("readlink: %q %v", target, err)
			}
			if err := b.Truncate("/dir/moved.txt", 5); err != nil {
				t.Fatalf("truncate: %v", err)
			}
			data, _ = b.ReadAt("/dir/moved.txt", 0, 100)
			if string(data) != "hello" {
				t.Fatalf("after truncate: %q", data)
			}
			if err := b.Chmod("/dir/moved.txt", 0600); err != nil {
				t.Fatalf("chmod: %v", err)
			}
			a, err := b.Stat("/dir/moved.txt")
			if err != nil || a.Size != 5 || a.Mode&0o777 != 0600 {
				t.Fatalf("stat: %+v %v", a, err)
			}
			ents, err := b.List("/dir")
			if err != nil || len(ents) < 2 {
				t.Fatalf("list: %+v %v", ents, err)
			}
			if _, err := b.StatFS(); err != nil {
				t.Fatalf("statfs: %v", err)
			}
			if err := b.Unlink("/dir/link"); err != nil {
				t.Fatalf("unlink: %v", err)
			}
			if err := b.Unlink("/dir/moved.txt"); err != nil {
				t.Fatalf("unlink2: %v", err)
			}
			if err := b.Rmdir("/dir"); err != nil {
				t.Fatalf("rmdir: %v", err)
			}
			_ = fusefs.Attr{}
		})
	}
}
