package filemod

import (
	"encoding/binary"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

// hostFS edits a target image with a host-side tool instead of an appliance VM.
//
// Two filesystems are edited this way because their OS brings no usable mount tool:
//
//	bfs      Haiku's BFS, via Haiku's official host `bfs_shell` (mounts the BFS root at /myfs)
//	redoxfs  RedoxFS v6 (Redox OS 0.9), via `redoxfs-tool` (built from redoxfs 0.6.11)
type hostFS struct {
	kind   string // "bfs" | "redoxfs"
	image  string
	offset int64
	size   int64
	attrs  string // bfs_shell attribute dir
}

// hostTool locates a host tool: $VMFILEMOD_HOSTFS_DIR, then the repo's tools/hostfs, then
// next to the executable (install prefix ../tools/hostfs).
func hostTool(name string) (string, error) {
	var cands []string
	if d := os.Getenv("VMFILEMOD_HOSTFS_DIR"); d != "" {
		cands = append(cands, filepath.Join(d, name))
	}
	if exe, err := os.Executable(); err == nil {
		dir := filepath.Dir(exe)
		cands = append(cands,
			filepath.Join(dir, "tools", "hostfs", name),
			filepath.Join(dir, "..", "tools", "hostfs", name),
			filepath.Join(dir, "..", "..", "tools", "hostfs", name),
		)
	}
	if wd, err := os.Getwd(); err == nil {
		cands = append(cands, filepath.Join(wd, "tools", "hostfs", name))
	}
	cands = append(cands, filepath.Join("/usr/local/lib/easy-vm-filemod/hostfs", name))
	for _, c := range cands {
		if st, err := os.Stat(c); err == nil && !st.IsDir() {
			return c, nil
		}
	}
	return "", fmt.Errorf("host tool %q not found (set VMFILEMOD_HOSTFS_DIR or build with tools/hostfs/build.sh): tried %s",
		name, strings.Join(cands, ", "))
}

type partInfo struct {
	start int64 // bytes
	size  int64 // bytes
	typ   byte
}

// detectPartitions reads an MBR or GPT partition table.
func detectPartitions(path string) []partInfo {
	f, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	mbr := make([]byte, 512)
	if _, err := f.ReadAt(mbr, 0); err != nil {
		return nil
	}
	if mbr[510] != 0x55 || mbr[511] != 0xaa {
		return nil
	}
	var out []partInfo
	for i := 0; i < 4; i++ {
		e := mbr[446+i*16 : 446+(i+1)*16]
		pt := e[4]
		if pt == 0 {
			continue
		}
		start := int64(binary.LittleEndian.Uint32(e[8:12]))
		count := int64(binary.LittleEndian.Uint32(e[12:16]))
		if pt == 0xEE && start == 1 {
			hdr := make([]byte, 512)
			if _, err := f.ReadAt(hdr, 512); err != nil || string(hdr[:8]) != "EFI PART" {
				continue
			}
			partLBA := int64(binary.LittleEndian.Uint64(hdr[72:80]))
			num := int(binary.LittleEndian.Uint32(hdr[80:84]))
			esz := int(binary.LittleEndian.Uint32(hdr[84:88]))
			if esz < 56 || num == 0 {
				continue
			}
			if num > 128 {
				num = 128
			}
			for j := 0; j < num; j++ {
				pe := make([]byte, esz)
				if _, err := f.ReadAt(pe, partLBA*512+int64(j)*int64(esz)); err != nil {
					break
				}
				empty := true
				for _, b := range pe[:16] {
					if b != 0 {
						empty = false
						break
					}
				}
				if empty {
					continue
				}
				first := int64(binary.LittleEndian.Uint64(pe[32:40]))
				last := int64(binary.LittleEndian.Uint64(pe[40:48]))
				typ := byte(0x83)
				if j == 0 {
					typ = 0xEF
				}
				out = append(out, partInfo{start: first * 512, size: (last - first + 1) * 512, typ: typ})
			}
			continue
		}
		out = append(out, partInfo{start: start * 512, size: count * 512, typ: pt})
	}
	return out
}

// hostPartition picks the partition slice for a host-edited image.
//   - partition == "": a partition whose first bytes are the filesystem magic, else whole disk
//   - partition == "auto" or "N": that partition (1-based)
func hostPartition(kind, image, partition string) (int64, int64) {
	parts := detectPartitions(image)
	pick := func(idx int) (int64, int64) {
		if idx >= 1 && idx <= len(parts) {
			return parts[idx-1].start, parts[idx-1].size
		}
		return 0, 0
	}
	switch partition {
	case "":
		f, err := os.Open(image)
		if err != nil {
			return 0, 0
		}
		defer f.Close()
		for _, p := range parts {
			buf := make([]byte, 8)
			if _, err := f.ReadAt(buf, p.start); err == nil {
				if kind == "redoxfs" && string(buf) == "RedoxFS\x00" {
					return p.start, p.size
				}
			}
			if kind == "bfs" && p.typ != 0xEF && p.typ != 0xEE && p.typ != 0x0C && p.typ != 0x0B {
				return p.start, p.size
			}
		}
		return 0, 0
	case "auto":
		for i := range parts {
			if kind == "redoxfs" {
				f, err := os.Open(image)
				if err == nil {
					buf := make([]byte, 8)
					if _, err := f.ReadAt(buf, parts[i].start); err == nil && string(buf) == "RedoxFS\x00" {
						f.Close()
						return parts[i].start, parts[i].size
					}
					f.Close()
				}
			} else if parts[i].typ != 0xEF && parts[i].typ != 0xEE && parts[i].typ != 0x0C && parts[i].typ != 0x0B {
				return parts[i].start, parts[i].size
			}
		}
		return 0, 0
	default:
		n, err := strconv.Atoi(partition)
		if err != nil {
			return 0, 0
		}
		return pick(n)
	}
}

func (h *hostFS) bfsEnv() []string {
	env := os.Environ()
	toolDir := ""
	if p, err := hostTool("bfs_shell"); err == nil {
		toolDir = filepath.Dir(p)
	}
	out := make([]string, 0, len(env)+2)
	for _, kv := range env {
		if strings.HasPrefix(kv, "LD_LIBRARY_PATH=") && toolDir != "" {
			kv = "LD_LIBRARY_PATH=" + toolDir + ":" + strings.TrimPrefix(kv, "LD_LIBRARY_PATH=")
		}
		out = append(out, kv)
	}
	if toolDir != "" {
		has := false
		for _, kv := range out {
			if strings.HasPrefix(kv, "LD_LIBRARY_PATH=") {
				has = true
			}
		}
		if !has {
			out = append(out, "LD_LIBRARY_PATH="+toolDir)
		}
	}
	if h.attrs != "" {
		out = append(out, "TMPDIR="+h.attrs)
	}
	return out
}

func (h *hostFS) bfsRun(lines []string, check bool) (string, error) {
	tool, err := hostTool("bfs_shell")
	if err != nil {
		return "", err
	}
	args := []string{}
	if h.offset > 0 {
		args = append(args, "--start-offset", strconv.FormatInt(h.offset, 10))
	}
	args = append(args, h.image)
	cmd := exec.Command(tool, args...)
	cmd.Env = h.bfsEnv()
	cmd.Stdin = strings.NewReader(strings.Join(append(lines, "quit"), "\n") + "\n")
	outb, err := cmd.CombinedOutput()
	out := string(outb)
	if check && (err != nil || strings.Contains(out, "Error:")) {
		return out, fmt.Errorf("bfs_shell failed: %s", strings.TrimSpace(out))
	}
	return out, nil
}

func (h *hostFS) bfsPath(p string) string {
	p = "/" + strings.TrimPrefix(p, "/")
	if p == "/" {
		return "/myfs"
	}
	return "/myfs" + p
}

func (h *hostFS) bfsEnsureParents(path string) {
	parts := strings.Split(strings.Trim(path, "/"), "/")
	cur := ""
	for _, d := range parts[:len(parts)-1] {
		if d == "" {
			continue
		}
		cur += "/" + d
		_, _ = h.bfsRun([]string{"mkdir " + h.bfsPath(cur)}, false)
	}
}

func (h *hostFS) redoxRun(args ...string) ([]byte, error) {
	tool, err := hostTool("redoxfs-tool")
	if err != nil {
		return nil, err
	}
	a := []string{}
	if h.offset > 0 {
		a = append(a, "--offset", strconv.FormatInt(h.offset, 10))
	}
	if h.size > 0 {
		a = append(a, "--size", strconv.FormatInt(h.size, 10))
	}
	a = append(a, args...)
	cmd := exec.Command(tool, a...)
	var se strings.Builder
	cmd.Stderr = &se
	out, err := cmd.Output()
	if err != nil {
		return out, fmt.Errorf("redoxfs-tool %s: %s", args[0], strings.TrimSpace(se.String()))
	}
	return out, nil
}

// --- operations used by the Editor ---

func (h *hostFS) mkfs(label string) error {
	if h.kind == "redoxfs" {
		_, err := h.redoxRun("mkfs", h.image)
		return err
	}
	tool, err := hostTool("bfs_shell")
	if err != nil {
		return err
	}
	if label == "" {
		label = "FileOS"
	}
	args := []string{"--initialize"}
	if h.offset > 0 {
		args = append(args, "--start-offset", strconv.FormatInt(h.offset, 10))
		end := h.offset + h.size
		if h.size == 0 {
			if st, err := os.Stat(h.image); err == nil {
				end = st.Size()
			}
		}
		args = append(args, "--end-offset", strconv.FormatInt(end, 10))
	}
	args = append(args, h.image, label, "block_size 2048")
	cmd := exec.Command(tool, args...)
	cmd.Env = h.bfsEnv()
	cmd.Stdin = strings.NewReader("quit\n")
	outb, err := cmd.CombinedOutput()
	if err != nil || strings.Contains(string(outb), "Error:") {
		return fmt.Errorf("bfs initialize failed: %s", strings.TrimSpace(string(outb)))
	}
	return nil
}

var bfsLsRe = regexp.MustCompile(`\s\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\s+(.+)$`)

func (h *hostFS) ls(path string) ([]string, error) {
	if h.kind == "redoxfs" {
		out, err := h.redoxRun("ls", h.image, path)
		if err != nil {
			return nil, err
		}
		var names []string
		for _, ln := range strings.Split(string(out), "\n") {
			cols := strings.Split(ln, "\t")
			if len(cols) == 3 {
				names = append(names, cols[2])
			}
		}
		return names, nil
	}
	out, err := h.bfsRun([]string{"ls " + h.bfsPath(path)}, false)
	if err != nil {
		return nil, err
	}
	var names []string
	for _, ln := range strings.Split(out, "\n") {
		if m := bfsLsRe.FindStringSubmatch(strings.TrimSpace(ln)); m != nil {
			name := strings.TrimSpace(m[1])
			if name != "." && name != ".." {
				names = append(names, name)
			}
		}
	}
	return names, nil
}

func (h *hostFS) read(path string) ([]byte, error) {
	if h.kind == "redoxfs" {
		return h.redoxRun("cat", h.image, path)
	}
	tmp := filepath.Join(h.attrs, "out.bin")
	_ = os.Remove(tmp)
	if _, err := h.bfsRun([]string{fmt.Sprintf("cp %s :%s", h.bfsPath(path), tmp)}, true); err != nil {
		return nil, err
	}
	b, err := os.ReadFile(tmp)
	if err != nil {
		return nil, fmt.Errorf("bfs read %s: %w", path, err)
	}
	return b, nil
}

func (h *hostFS) write(path string, data []byte) error {
	if h.kind == "redoxfs" {
		tmp, err := os.CreateTemp("", "redoxfs-put-*")
		if err != nil {
			return err
		}
		defer os.Remove(tmp.Name())
		if _, err := tmp.Write(data); err != nil {
			tmp.Close()
			return err
		}
		tmp.Close()
		_, err = h.redoxRun("put", h.image, tmp.Name(), path)
		return err
	}
	h.bfsEnsureParents(path)
	tmp := filepath.Join(h.attrs, "in.bin")
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return err
	}
	_, err := h.bfsRun([]string{fmt.Sprintf("cp :%s %s", tmp, h.bfsPath(path))}, true)
	return err
}

func (h *hostFS) mkdir(path string) error {
	if h.kind == "redoxfs" {
		_, err := h.redoxRun("mkdir", h.image, path)
		return err
	}
	path = "/" + strings.Trim(path, "/")
	parent, name := "/", path
	if i := strings.LastIndex(path, "/"); i >= 0 {
		parent, name = path[:i], path[i+1:]
	}
	if parent == "" {
		parent = "/"
	}
	entries, _ := h.ls(parent)
	for _, e := range entries {
		if e == name {
			return nil
		}
	}
	h.bfsEnsureParents(path + "/x")
	_, err := h.bfsRun([]string{"mkdir " + h.bfsPath(path)}, true)
	return err
}

func (h *hostFS) remove(path string) error {
	if h.kind == "redoxfs" {
		_, err := h.redoxRun("rm", h.image, path, "-r")
		return err
	}
	_, err := h.bfsRun([]string{"rm -r " + h.bfsPath(path)}, true)
	return err
}

func (h *hostFS) rename(src, dst string) error {
	if h.kind == "redoxfs" {
		_, err := h.redoxRun("mv", h.image, src, dst)
		return err
	}
	_, err := h.bfsRun([]string{fmt.Sprintf("mv %s %s", h.bfsPath(src), h.bfsPath(dst))}, true)
	return err
}
