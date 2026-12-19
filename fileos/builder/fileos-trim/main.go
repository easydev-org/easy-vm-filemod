// fileos-trim — dependency-closure-aware rootfs trimmer for Solaris/illumos appliances.
// Static Go binary. Keeps: everything matched by -keep (exact path / glob) and -always (dlopen libs),
// plus the transitive DT_NEEDED closure of all kept ELF files and symlink targets.
// Everything else under -cand dirs (ELF binaries, libs, symlinks, scripts) is deleted.
package main

import (
	"debug/elf"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

type fileInfo struct {
	path    string
	size    int64
	elf     bool
	class64 bool
	hasCls  bool
	isLink  bool
	linkTgt string
	needed  []string
}

func main() {
	root := flag.String("root", "/", "root dir")
	keepFile := flag.String("keep", "", "tokens: exact path / glob / dir subtree (ending with '/') to keep")
	alwaysFile := flag.String("always", "", "tokens: globs for dlopen-only libs to force keep (+closure)")
	junkFile := flag.String("junk", "", "tokens: globs to delete unconditionally")
	candDirs := flag.String("cand", "usr/bin,usr/sbin,usr/lib,lib,usr/libexec,usr/gcc", "candidate dirs for deletion")
	scanDirs := flag.String("scan", "", "dirs whose text files referencing /usr/... paths add keep entries")
	apply := flag.Bool("apply", false, "actually delete")
	flag.Parse()

	rootAbs, _ := filepath.Abs(*root)
	keepExact := readTokens(*keepFile)
	always := readTokens(*alwaysFile)
	junk := readTokens(*junkFile)
	if *scanDirs != "" {
		for _, sd := range strings.Split(*scanDirs, ",") {
			scanPaths(rootAbs, sd, &keepExact)
		}
	}
	var keepTrees, keepGlobs, keepPaths []string
	for _, t := range keepExact {
		t = strings.TrimPrefix(t, "/")
		switch {
		case strings.HasSuffix(t, "/"):
			keepTrees = append(keepTrees, strings.TrimSuffix(t, "/"))
		case strings.ContainsAny(t, "*?"):
			keepGlobs = append(keepGlobs, t)
		default:
			keepPaths = append(keepPaths, t)
		}
	}
	inTree := func(rel string) bool {
		for _, t := range keepTrees {
			if rel == t || strings.HasPrefix(rel, t+"/") {
				return true
			}
		}
		return false
	}

	// index ALL files by basename for dependency lookup
	all := map[string]*fileInfo{}
	byName := map[string][]string{}
	skipTop := map[string]bool{"proc": true, "dev": true, "devices": true, "system": true, "tmp": true, "mnt": true, "export": true, "a": true, "aa": true}
	filepath.WalkDir(rootAbs, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		rel, _ := filepath.Rel(rootAbs, p)
		rel = filepath.ToSlash(rel)
		if rel == "." {
			return nil
		}
		// never walk pseudo-filesystems / huge runtime state / other mounts
		top := rel
		if i := strings.Index(rel, "/"); i >= 0 {
			top = rel[:i]
		}
		if skipTop[top] {
			if d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if d.IsDir() {
			return nil
		}
		fi, err := os.Lstat(p)
		if err != nil {
			return nil
		}
		f := &fileInfo{path: rel, size: fi.Size()}
		if fi.Mode()&os.ModeSymlink != 0 {
			f.isLink = true
			f.linkTgt, _ = os.Readlink(p)
		} else if fi.Mode().IsRegular() {
			f.elf, f.needed, f.class64, f.hasCls = elfNeeded(p)
		}
		all[rel] = f
		n := filepath.Base(rel)
		byName[n] = append(byName[n], rel)
		return nil
	})

	candSet := map[string]bool{}
	for _, cd := range strings.Split(*candDirs, ",") {
		if cd != "" {
			candSet[cd] = true
		}
	}
	isCand := func(rel string) bool {
		parts := strings.Split(rel, "/")
		for i := 1; i < len(parts); i++ {
			if candSet[strings.Join(parts[:i], "/")] {
				return true
			}
		}
		return false
	}
	matched := func(rel string, globs []string) bool {
		for _, g := range globs {
			g = strings.TrimPrefix(g, "/")
			if ok, _ := filepath.Match(g, rel); ok {
				return true
			}
			if !strings.Contains(g, "/") {
				if ok, _ := filepath.Match(g, filepath.Base(rel)); ok {
					return true
				}
			}
		}
		return false
	}

	// ---- seed the keep set ----
	keep := map[string]bool{}
	var queue []string
	mark := func(rel string) {
		if rel == "" || keep[rel] {
			return
		}
		if _, ok := all[rel]; !ok {
			return
		}
		keep[rel] = true
		queue = append(queue, rel)
	}
	// 1) subtree keeps: every file under them (and enqueue so their DT_NEEDED closure is kept too)
	for rel := range all {
		if inTree(rel) {
			keep[rel] = true
			queue = append(queue, rel)
		}
	}
	// 2) exact paths and globs
	for rel := range all {
		if inTree(rel) {
			continue
		}
		for _, kp := range keepPaths {
			if rel == kp {
				mark(rel)
			}
		}
		if matched(rel, keepGlobs) || matched(rel, always) {
			mark(rel)
		}
	}
	// all dirs listed in keepTrees count as existing even if empty; also keep symlinks that point into kept trees
	// ---- closure ----
	for len(queue) > 0 {
		rel := queue[0]
		queue = queue[1:]
		f := all[rel]
		if f == nil {
			continue
		}
		if f.isLink {
			tgt := resolveLink(rel, f.linkTgt)
			if _, ok := all[tgt]; ok {
				mark(tgt)
			} else if c := byName[filepath.Base(tgt)]; len(c) > 0 {
				mark(pick(c, rel, byName, all))
			}
			continue
		}
		for _, n := range f.needed {
			cands := byName[n]
			if len(cands) == 0 {
				continue
			}
			mark(pick(cands, rel, byName, all))
		}
	}

	// ---- collect deletions: candidates not kept ----
	var del []string
	var freed int64
	for rel, f := range all {
		if keep[rel] || !isCand(rel) || inTree(rel) {
			continue
		}
		// never delete dirs; single files only
		del = append(del, rel)
		freed += f.size
	}
	// junk globs
	var junkHit []string
	var junkBytes int64
	for _, pat := range junk {
		pat = strings.TrimPrefix(pat, "/")
		matches, _ := filepath.Glob(filepath.Join(rootAbs, pat))
		for _, m := range matches {
			rel, _ := filepath.Rel(rootAbs, m)
			rel = filepath.ToSlash(rel)
			inKeep := false
			for r := range keep {
				if r == rel || strings.HasPrefix(r, rel+"/") {
					inKeep = true
					break
				}
			}
			if inKeep && !strings.ContainsAny(pat, "*") {
				// a junk dir that contains kept files: leave as-is
				continue
			}
			if fi, err := os.Lstat(m); err == nil && fi.IsDir() {
				filepath.WalkDir(m, func(p string, d os.DirEntry, err error) error {
					if err == nil && d.Type().IsRegular() {
						if info, e := d.Info(); e == nil {
							junkBytes += info.Size()
						}
					}
					return nil
				})
			} else {
				junkBytes += 0
			}
			junkHit = append(junkHit, rel)
		}
	}
	if os.Getenv("TRIM_LIST") != "" {
		for _, d := range del {
			fmt.Println("DEL", d)
		}
	}
	if os.Getenv("TRIM_KEPT") != "" {
		for rel := range keep {
			if all[rel] != nil {
				fmt.Printf("KEPT %d %s\n", all[rel].size, rel)
			}
		}
	}
	if dbg := os.Getenv("TRIM_DEBUG"); dbg != "" {
		for rel := range all {
			if strings.Contains(rel, dbg) {
				fmt.Fprintf(os.Stderr, "DEBUG %s keep=%v cand=%v elf=%v\n", rel, keep[rel], isCand(rel), all[rel].elf)
			}
		}
	}
	sort.Strings(del)
	sort.Strings(junkHit)
	fmt.Printf("ELF files: %d, kept: %d, to-delete: %d (%.1f MiB), junk paths: %d\n",
		len(all), len(keep), len(del), float64(freed)/(1<<20), len(junkHit))
	byDir := map[string][2]int64{}
	for _, d := range del {
		v := byDir[filepath.Dir(d)]
		byDir[filepath.Dir(d)] = [2]int64{v[0] + 1, v[1] + all[d].size}
	}
	var dirs []string
	for d := range byDir {
		dirs = append(dirs, d)
	}
	sort.Slice(dirs, func(i, j int) bool { return byDir[dirs[i]][1] > byDir[dirs[j]][1] })
	for i, d := range dirs {
		if i >= 20 {
			break
		}
		fmt.Printf("  del %-32s %4d files %.1f MiB\n", d, byDir[d][0], float64(byDir[d][1])/(1<<20))
	}
	for _, j := range junkHit {
		fmt.Println("  junk", j)
	}
	if !*apply {
		return
	}
	for _, d := range del {
		os.Remove(filepath.Join(rootAbs, d))
	}
	for _, j := range junkHit {
		os.RemoveAll(filepath.Join(rootAbs, j))
	}
	if os.Getenv("TRIM_NO_STRIP") == "" {
		// strip non-allocated symbol/CTF sections from the remaining ELF files.  They are never
		// mapped at run time; clearing them makes the files smaller on disk and in the raw image.
		var stripped int
		for rel := range keep {
			// never strip kernel modules / the kernel: illumos krtld resolves module symbols
			// through .symtab, not .dynsym.
			if strings.HasPrefix(rel, "kernel/") || strings.HasPrefix(rel, "platform/") ||
				strings.HasPrefix(rel, "usr/kernel/") {
				continue
			}
			if all[rel] != nil && all[rel].elf && !all[rel].isLink {
				if stripELFSections(filepath.Join(rootAbs, rel)) {
					stripped++
				}
			}
		}
		fmt.Printf("STRIPPED %d ELF files\n", stripped)
	}
	fmt.Println("APPLIED")
}

// pick chooses the dependency file for `neededBy`: prefer same-arch lib dir (amd64/64 when the
// requester is 64-bit, else non-64), prefer lib/ or usr/lib/ canonical location.
func pick(cands []string, neededBy string, byName map[string][]string, all map[string]*fileInfo) string {
	// Match the ELF class of the requester: a 32-bit binary must link the 32-bit copy
	// (lib/foo.so), a 64-bit binary the 64-bit copy (lib/amd64/foo.so).
	want64 := false
	known := false
	if f := all[neededBy]; f != nil && f.hasCls {
		want64 = f.class64
		known = true
	}
	if !known {
		want64 = strings.Contains(neededBy, "/amd64/") || strings.Contains(neededBy, "/64/")
	}
	best := ""
	bestScore := -1
	for _, c := range cands {
		is64 := strings.Contains(c, "/amd64/") || strings.Contains(c, "/64/")
		score := 0
		if strings.HasPrefix(c, "lib/") {
			score += 4
		} else if strings.HasPrefix(c, "usr/lib/") {
			score += 2
		}
		if want64 == is64 {
			score += 8
		}
		if score > bestScore {
			bestScore = score
			best = c
		}
	}
	return best
}

func resolveLink(rel, tgt string) string {
	if strings.HasPrefix(tgt, "/") {
		return strings.TrimPrefix(filepath.ToSlash(filepath.Clean(tgt)), "/")
	}
	return filepath.ToSlash(filepath.Clean(filepath.Join(filepath.Dir(rel), tgt)))
}

func readTokens(p string) []string {
	if p == "" {
		return nil
	}
	b, err := os.ReadFile(p)
	if err != nil {
		return nil
	}
	var out []string
	for _, l := range strings.Split(string(b), "\n") {
		l = strings.TrimSpace(l)
		if l == "" || strings.HasPrefix(l, "#") {
			continue
		}
		for _, tok := range strings.Fields(l) {
			out = append(out, tok)
		}
	}
	return out
}

func elfNeeded(p string) (bool, []string, bool, bool) {
	f, err := elf.Open(p)
	if err != nil {
		return false, nil, false, false
	}
	defer f.Close()
	class64 := f.Class == elf.ELFCLASS64
	sec := f.SectionByType(elf.SHT_DYNAMIC)
	if sec == nil {
		return true, nil, class64, true
	}
	data, err := sec.Data()
	if err != nil {
		return true, nil, class64, true
	}
	ds := f.Section(".dynstr")
	var dynstr []byte
	if ds != nil {
		dynstr, _ = ds.Data()
	}
	if dynstr == nil {
		return true, nil, class64, true
	}
	bo := f.ByteOrder
	var need []string
	// Elf32_Dyn is 8 bytes (4-byte tag + 4-byte val); Elf64_Dyn is 16.
	entSize := 16
	if !class64 {
		entSize = 8
	}
	for i := 0; i+entSize <= len(data); i += entSize {
		var tag, val uint64
		if class64 {
			tag = bo.Uint64(data[i:])
			val = bo.Uint64(data[i+8:])
		} else {
			tag = uint64(bo.Uint32(data[i:]))
			val = uint64(bo.Uint32(data[i+4:]))
		}
		if tag == uint64(elf.DT_NULL) {
			break
		}
		if tag == uint64(elf.DT_NEEDED) && val < uint64(len(dynstr)) {
			end := val
			for end < uint64(len(dynstr)) && dynstr[end] != 0 {
				end++
			}
			need = append(need, string(dynstr[val:end]))
		}
	}
	return true, need, class64, true
}

func scanPaths(rootAbs, dir string, toks *[]string) {
	base := filepath.Join(rootAbs, dir)
	filepath.WalkDir(base, func(p string, d os.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return nil
		}
		fi, err := d.Info()
		if err != nil || fi.Size() > 2<<20 || !fi.Mode().IsRegular() {
			return nil
		}
		b, err := os.ReadFile(p)
		if err != nil {
			return nil
		}
		for _, c := range b {
			if c == 0 {
				return nil // binary
			}
		}
		for _, m := range pathToken.FindAllString(string(b), -1) {
			*toks = append(*toks, strings.TrimPrefix(m, "/"))
		}
		return nil
	})
}

var pathToken = regexpMust()

func regexpMust() interface{ FindAllString(string, int) []string } {
	return newPathRe()
}

// stripELFSections zeroes the contents of non-allocated debug/symbol sections (.symtab, .strtab,
// .SUNW_ctf, .comment, .debug*) in place, keeping the section headers valid (the loader never maps
// them).  This keeps the file's layout/addrs intact while shrinking its on-disk footprint.
// Returns true if anything was changed.
func stripELFSections(path string) bool {
	f, err := elf.Open(path)
	if err != nil {
		return false
	}
	type span struct{ off, size int64 }
	var spans []span
	for _, s := range f.Sections {
		if s.Type == elf.SHT_NULL || s.Type == elf.SHT_NOBITS {
			continue
		}
		if s.Flags&elf.SHF_ALLOC != 0 {
			continue
		}
		n := s.Name
		if n == ".symtab" || n == ".strtab" || n == ".SUNW_ctf" || n == ".comment" ||
			strings.HasPrefix(n, ".debug") || strings.HasPrefix(n, ".zdebug") {
			if s.Size > 0 && s.Offset > 0 {
				spans = append(spans, span{int64(s.Offset), int64(s.Size)})
			}
		}
	}
	f.Close()
	if len(spans) == 0 {
		return false
	}
	w, err := os.OpenFile(path, os.O_WRONLY, 0)
	if err != nil {
		return false
	}
	defer w.Close()
	// use a hole (seek + truncate-free sparse write): write zeros only over the chunk boundaries
	buf := make([]byte, 1<<20)
	for _, sp := range spans {
		off, left := sp.off, sp.size
		for left > 0 {
			n := int64(len(buf))
			if left < n {
				n = left
			}
			if _, err := w.WriteAt(buf[:n], off); err != nil {
				return false
			}
			off += n
			left -= n
		}
	}
	return true
}
