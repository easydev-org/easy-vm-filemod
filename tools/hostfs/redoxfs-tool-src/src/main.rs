use std::env;
use std::fs;
use std::io::{Seek, SeekFrom, Write};
use std::process;
use std::time::{SystemTime, UNIX_EPOCH};

use redoxfs::{Disk, DiskCache, FileSystem, Node, TreeData, TreePtr};
use syscall::error::{Error, Result};

struct SliceDisk {
    file: fs::File,
    offset: u64,
    len: u64,
}

impl SliceDisk {
    fn open(path: &str, offset: u64, size: Option<u64>) -> std::io::Result<SliceDisk> {
        let mut file = fs::OpenOptions::new().read(true).write(true).open(path)?;
        let total = file.seek(SeekFrom::End(0))?;
        let len = match size {
            Some(n) if offset + n <= total => n,
            _ => total.saturating_sub(offset),
        };
        Ok(SliceDisk { file, offset, len })
    }
}

impl Disk for SliceDisk {
    unsafe fn read_at(&mut self, block: u64, buffer: &mut [u8]) -> Result<usize> {
        use std::os::unix::fs::FileExt;
        let n = self
            .file
            .read_at(buffer, self.offset + block * redoxfs::BLOCK_SIZE)
            .map_err(|e| Error::new(e.raw_os_error().unwrap_or(5)))?;
        Ok(n)
    }
    unsafe fn write_at(&mut self, block: u64, buffer: &[u8]) -> Result<usize> {
        use std::os::unix::fs::FileExt;
        let n = self
            .file
            .write_at(buffer, self.offset + block * redoxfs::BLOCK_SIZE)
            .map_err(|e| Error::new(e.raw_os_error().unwrap_or(5)))?;
        Ok(n)
    }
    fn size(&mut self) -> Result<u64> {
        Ok(self.len)
    }
}

type Fs = FileSystem<DiskCache<SliceDisk>>;

fn err(e: impl std::fmt::Display) -> ! {
    eprintln!("redoxfs-tool: {e}");
    process::exit(1)
}

fn now() -> (u64, u32) {
    match SystemTime::now().duration_since(UNIX_EPOCH) {
        Ok(d) => (d.as_secs(), d.subsec_nanos()),
        Err(_) => (0, 0),
    }
}

fn open_fs(disk: &str, offset: u64, size: Option<u64>) -> Fs {
    let sd = match SliceDisk::open(disk, offset, size) {
        Ok(s) => s,
        Err(e) => err(format!("open {disk}: {e}")),
    };
    match FileSystem::open(DiskCache::new(sd), None, None, true) {
        Ok(fs) => fs,
        Err(e) => err(format!("open filesystem on {disk}: {e}")),
    }
}

fn parts(path: &str) -> Vec<String> {
    path.split('/').filter(|p| !p.is_empty()).map(|s| s.to_string()).collect()
}

fn walk(fs: &mut Fs, path: &str, create_dirs: bool) -> std::result::Result<(TreePtr<Node>, Vec<String>), String> {
    let ps = parts(path);
    if ps.is_empty() {
        return Ok((TreePtr::root(), Vec::new()));
    }
    let dirs = &ps[..ps.len() - 1];
    let mut cur = TreePtr::root();
    for d in dirs {
        cur = fs
            .tx(|tx| match tx.find_node(cur, d) {
                Ok(n) => Ok(n.ptr()),
                Err(_) if create_dirs => Ok(tx.create_node(cur, d, Node::MODE_DIR | 0o755, now().0, now().1)?.ptr()),
                Err(e) => Err(e),
            })
            .map_err(|e| format!("lookup {path}: {e}"))?;
    }
    Ok((cur, ps))
}

fn cmd_ls(disk: &str, offset: u64, size: Option<u64>, path: &str) {
    let mut fs = open_fs(disk, offset, size);
    let (parent, ps) = match walk(&mut fs, path, false) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    let target = if ps.is_empty() {
        TreePtr::root()
    } else {
        let name = &ps[ps.len() - 1];
        match fs.tx(|tx| tx.find_node(parent, name)) {
            Ok(n) => n.ptr(),
            Err(e) => err(format!("lookup {path}: {e}")),
        }
    };
    let entries = match fs.tx(|tx| {
        let mut v = Vec::new();
        tx.child_nodes(target, &mut v)?;
        Ok(v)
    }) {
        Ok(v) => v,
        Err(e) => err(format!("list {path}: {e}")),
    };
    for e in entries {
        let name = e.name().unwrap_or("?");
        let (mode, sz, mtime, uid, gid) = match fs.tx(|tx| {
            let n = tx.read_tree(e.node_ptr())?;
            Ok((n.data().mode(), n.data().size(), n.data().mtime().0, n.data().uid(), n.data().gid()))
        }) {
            Ok(v) => v,
            Err(_) => (0, 0, 0, 0, 0),
        };
        println!("{}\t{}\t{}\t{}\t{}\t{}\t{}", mode, sz, mtime, uid, gid, e.node_ptr().id(), name);
    }
}

fn cmd_cat(disk: &str, offset: u64, size: Option<u64>, path: &str) {
    let mut fs = open_fs(disk, offset, size);
    let (parent, ps) = match walk(&mut fs, path, false) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    if ps.is_empty() {
        err("cat: path is directory");
    }
    let name = &ps[ps.len() - 1];
    let node = match fs.tx(|tx| tx.find_node(parent, name)) {
        Ok(n) => n,
        Err(e) => err(format!("lookup {path}: {e}")),
    };
    let sz = node.data().size() as usize;
    let ptr = node.ptr();
    let mut out = vec![0u8; sz];
    let mut off = 0u64;
    while (off as usize) < sz {
        let (a, b) = now();
        let want = (sz - off as usize).min(1 << 20);
        let n = match fs.tx(|tx| tx.read_node(ptr, off, &mut out[off as usize..off as usize + want], a, b)) {
            Ok(n) => n,
            Err(e) => err(format!("read {path}: {e}")),
        };
        if n == 0 {
            break;
        }
        off += n as u64;
    }
    out.truncate(off as usize);
    let mut so = std::io::stdout();
    let _ = so.write_all(&out);
}

fn cmd_put(disk: &str, offset: u64, size: Option<u64>, local: &str, path: &str) {
    let data = match fs::read(local) {
        Ok(d) => d,
        Err(e) => err(format!("read {local}: {e}")),
    };
    let mut fs = open_fs(disk, offset, size);
    let (parent, ps) = match walk(&mut fs, path, true) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    if ps.is_empty() {
        err("put: target is a directory");
    }
    let name = ps[ps.len() - 1].clone();
    let (sec, nsec) = now();
    let res = fs.tx(|tx| {
        let ptr = match tx.find_node(parent, &name) {
            Ok(n) => {
                if n.data().is_dir() {
                    return Err(Error::new(21));
                }
                tx.truncate_node(n.ptr(), 0, sec, nsec)?;
                n.ptr()
            }
            Err(_) => tx.create_node(parent, &name, Node::MODE_FILE | 0o644, sec, nsec)?.ptr(),
        };
        let n = tx.write_node(ptr, 0, &data, sec, nsec)?;
        if n != data.len() {
            return Err(Error::new(5));
        }
        Ok(())
    });
    if let Err(e) = res {
        err(format!("put {path}: {e}"));
    }
}

fn cmd_mkdir(disk: &str, offset: u64, size: Option<u64>, path: &str) {
    let mut fs = open_fs(disk, offset, size);
    let (parent, ps) = match walk(&mut fs, path, true) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    if ps.is_empty() {
        return;
    }
    let name = ps[ps.len() - 1].clone();
    let (sec, nsec) = now();
    let res = fs.tx(|tx| {
        if tx.find_node(parent, &name).is_ok() {
            return Ok(());
        }
        tx.create_node(parent, &name, Node::MODE_DIR | 0o755, sec, nsec)?;
        Ok(())
    });
    if let Err(e) = res {
        err(format!("mkdir {path}: {e}"));
    }
}

fn cmd_rm(disk: &str, offset: u64, size: Option<u64>, path: &str, recursive: bool) {
    let mut fs = open_fs(disk, offset, size);
    let (parent, ps) = match walk(&mut fs, path, false) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    if ps.is_empty() {
        err("rm: cannot remove root");
    }
    let name = ps[ps.len() - 1].clone();
    let res = fs.tx(|tx| {
        let n = tx.find_node(parent, &name)?;
        if n.data().is_dir() {
            let mut ch = Vec::new();
            tx.child_nodes(n.ptr(), &mut ch)?;
            if !ch.is_empty() && !recursive {
                return Err(Error::new(39));
            }
        }
        tx.remove_node(parent, &name, n.data().mode() & Node::MODE_TYPE)?;
        Ok(())
    });
    if let Err(e) = res {
        err(format!("rm {path}: {e}"));
    }
}

fn cmd_mv(disk: &str, offset: u64, size: Option<u64>, src: &str, dst: &str) {
    let mut fs = open_fs(disk, offset, size);
    let (sp, sps) = match walk(&mut fs, src, false) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    let (dp, dps) = match walk(&mut fs, dst, true) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    if sps.is_empty() || dps.is_empty() {
        err("mv: invalid path");
    }
    let sn = sps[sps.len() - 1].clone();
    let dn = dps[dps.len() - 1].clone();
    if let Err(e) = fs.tx(|tx| tx.rename_node(sp, &sn, dp, &dn)) {
        err(format!("mv {src} -> {dst}: {e}"));
    }
}

fn cmd_mkfs(disk: &str, offset: u64, size: Option<u64>) {
    let sd = match SliceDisk::open(disk, offset, size) {
        Ok(s) => s,
        Err(e) => err(format!("open {disk}: {e}")),
    };
    let (sec, nsec) = now();
    let mut fs = match FileSystem::create(DiskCache::new(sd), None, sec, nsec) {
        Ok(f) => f,
        Err(e) => err(format!("mkfs {disk}: {e}")),
    };
}

fn find<'a>(fs: &mut Fs, path: &str) -> std::result::Result<(TreePtr<Node>, TreeData<Node>, String), String> {
    let (parent, ps) = walk(fs, path, false)?;
    if ps.is_empty() {
        return Err(format!("{path}: is root"));
    }
    let name = ps[ps.len() - 1].clone();
    let n = fs.tx(|tx| tx.find_node(parent, &name)).map_err(|e| format!("lookup {path}: {e}"))?;
    Ok((parent, n, name))
}

fn cmd_stat(disk: &str, offset: u64, size: Option<u64>, path: &str) {
    let mut fs = open_fs(disk, offset, size);
    let (mode, sz, mtime, atime, ctime, uid, gid, links, is_dir, is_link) = match find(&mut fs, path) {
        Ok((_, n, _)) => {
            let d = n.data();
            (d.mode(), d.size(), d.mtime().0, d.atime().0, d.ctime().0, d.uid(), d.gid(), d.links(),
             d.is_dir(), d.is_symlink())
        }
        Err(e) => {
            // root
            if path.trim_matches('/').is_empty() {
                (Node::MODE_DIR | 0o755, 0, now().0, now().0, now().0, 0, 0, 0, true, false)
            } else {
                err(e)
            }
        }
    };
    println!("{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}", mode, sz, mtime, atime, ctime, uid, gid, links, is_dir as u8, is_link as u8);
}

fn cmd_readlink(disk: &str, offset: u64, size: Option<u64>, path: &str) {
    let mut fs = open_fs(disk, offset, size);
    let (_, node, _) = match find(&mut fs, path) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    if !node.data().is_symlink() {
        err(format!("readlink {path}: not a symlink"));
    }
    let sz = node.data().size() as usize;
    let ptr = node.ptr();
    let mut out = vec![0u8; sz];
    let mut off = 0u64;
    while (off as usize) < sz {
        let (a, b) = now();
        let want = (sz - off as usize).min(1 << 20);
        let n = match fs.tx(|tx| tx.read_node(ptr, off, &mut out[off as usize..off as usize + want], a, b)) {
            Ok(n) => n,
            Err(e) => err(format!("read {path}: {e}")),
        };
        if n == 0 { break; }
        off += n as u64;
    }
    out.truncate(off as usize);
    let mut so = std::io::stdout();
    let _ = so.write_all(&out);
}

fn cmd_chmod(disk: &str, offset: u64, size: Option<u64>, path: &str, mode: u16) {
    let mut fs = open_fs(disk, offset, size);
    let (_, node, _) = match find(&mut fs, path) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    let newmode = (node.data().mode() & Node::MODE_TYPE) | (mode & Node::MODE_PERM);
    let ptr = node.ptr();
    if let Err(e) = fs.tx(|tx| {
        let mut n = tx.read_tree(ptr)?;
        n.data_mut().set_mode(newmode);
        tx.sync_tree(n)
    }) {
        err(format!("chmod {path}: {e}"));
    }
}

fn cmd_chown(disk: &str, offset: u64, size: Option<u64>, path: &str, uid: Option<u32>, gid: Option<u32>) {
    let mut fs = open_fs(disk, offset, size);
    let (_, node, _) = match find(&mut fs, path) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    let ptr = node.ptr();
    if let Err(e) = fs.tx(|tx| {
        let mut n = tx.read_tree(ptr)?;
        if let Some(u) = uid { n.data_mut().set_uid(u); }
        if let Some(g) = gid { n.data_mut().set_gid(g); }
        tx.sync_tree(n)
    }) {
        err(format!("chown {path}: {e}"));
    }
}

fn cmd_touch(disk: &str, offset: u64, size: Option<u64>, path: &str, mtime: u64) {
    let mut fs = open_fs(disk, offset, size);
    let (parent, ps) = match walk(&mut fs, path, true) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    if ps.is_empty() { err("touch: root"); }
    let name = ps[ps.len() - 1].clone();
    let (sec, nsec) = now();
    if let Err(e) = fs.tx(|tx| {
        let ptr = match tx.find_node(parent, &name) {
            Ok(n) => n.ptr(),
            Err(_) => tx.create_node(parent, &name, Node::MODE_FILE | 0o644, sec, nsec)?.ptr(),
        };
        let mut n = tx.read_tree(ptr)?;
        n.data_mut().set_mtime(mtime, 0);
        n.data_mut().set_atime(mtime, 0);
        tx.sync_tree(n)
    }) {
        err(format!("touch {path}: {e}"));
    }
}

fn cmd_truncate(disk: &str, offset: u64, size: Option<u64>, path: &str, len: u64) {
    let mut fs = open_fs(disk, offset, size);
    let (_, node, _) = match find(&mut fs, path) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    let ptr = node.ptr();
    let (sec, nsec) = now();
    if let Err(e) = fs.tx(|tx| tx.truncate_node(ptr, len, sec, nsec)) {
        err(format!("truncate {path}: {e}"));
    }
}

fn cmd_symlink(disk: &str, offset: u64, size: Option<u64>, target: &str, path: &str) {
    let mut fs = open_fs(disk, offset, size);
    let (parent, ps) = match walk(&mut fs, path, true) {
        Ok(v) => v,
        Err(e) => err(e),
    };
    if ps.is_empty() { err("symlink: root"); }
    let name = ps[ps.len() - 1].clone();
    let (sec, nsec) = now();
    let data = target.as_bytes();
    if let Err(e) = fs.tx(|tx| {
        let ptr = tx.create_node(parent, &name, Node::MODE_SYMLINK | 0o777, sec, nsec)?.ptr();
        let n = tx.write_node(ptr, 0, data, sec, nsec)?;
        if n != data.len() { return Err(Error::new(5)); }
        Ok(())
    }) {
        err(format!("symlink {path}: {e}"));
    }
}

fn cmd_df(disk: &str, offset: u64, size: Option<u64>) {
    let fs = open_fs(disk, offset, size);
    let total = fs.header.size() / redoxfs::BLOCK_SIZE;
    let free = fs.allocator().free();
    println!("{}\t{}\t{}\t{}", total, free, total - free, redoxfs::BLOCK_SIZE);
}

fn main() {
    let mut args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() {
        eprintln!("usage: redoxfs-tool [--offset N] [--size N] <ls|stat|cat|put|mkdir|rm|mv|mkfs|readlink|chmod|chown|touch|truncate|symlink|df> ...");
        process::exit(2);
    }
    let mut offset = 0u64;
    let mut size: Option<u64> = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--offset" => { offset = args[i + 1].parse().unwrap(); args.drain(i..i + 2); }
            "--size" => { size = Some(args[i + 1].parse().unwrap()); args.drain(i..i + 2); }
            _ => break,
        }
    }
    if args.is_empty() {
        eprintln!("missing command");
        process::exit(2);
    }
    let cmd = args.remove(0);
    let disk = if !args.is_empty() { args.remove(0) } else { String::new() };
    let rest: Vec<String> = args;
    match cmd.as_str() {
        "ls" => cmd_ls(&disk, offset, size, rest.first().map(|s| s.as_str()).unwrap_or("/")),
        "cat" => { let p = rest.first().map(|s| s.as_str()).unwrap_or(""); cmd_cat(&disk, offset, size, p) }
        "put" => {
            if rest.len() < 2 { err("put needs LOCAL TARGET"); }
            cmd_put(&disk, offset, size, &rest[0], &rest[1])
        }
        "mkdir" => { let p = rest.first().map(|s| s.as_str()).unwrap_or(""); cmd_mkdir(&disk, offset, size, p) }
        "rm" => {
            let recursive = rest.iter().any(|a| a == "-r" || a == "-rf");
            let paths: Vec<&str> = rest.iter().filter(|a| !a.starts_with('-')).map(|s| s.as_str()).collect();
            if paths.is_empty() { err("rm needs PATH"); }
            for p in paths { cmd_rm(&disk, offset, size, p, recursive) }
        }
        "mv" => {
            if rest.len() < 2 { err("mv needs SRC DST"); }
            cmd_mv(&disk, offset, size, &rest[0], &rest[1])
        }
        "stat" => { let p = rest.first().map(|s| s.as_str()).unwrap_or(""); cmd_stat(&disk, offset, size, p) }
        "readlink" => { let p = rest.first().map(|s| s.as_str()).unwrap_or(""); cmd_readlink(&disk, offset, size, p) }
        "chmod" => {
            if rest.len() < 2 { err("chmod needs MODE PATH"); }
            let mode = u16::from_str_radix(rest[0].trim_start_matches('0'), 8).unwrap_or_else(|_| err("bad mode"));
            cmd_chmod(&disk, offset, size, &rest[1], mode)
        }
        "chown" => {
            if rest.len() < 2 { err("chown needs UID:GID PATH"); }
            let mut sp = rest[0].split(':');
            let uid = sp.next().and_then(|v| if v.is_empty() { None } else { v.parse().ok() });
            let gid = sp.next().and_then(|v| if v.is_empty() { None } else { v.parse().ok() });
            cmd_chown(&disk, offset, size, &rest[1], uid, gid)
        }
        "touch" => {
            if rest.is_empty() { err("touch needs PATH [MTIME]"); }
            let mt = rest.get(1).and_then(|v| v.parse().ok()).unwrap_or_else(|| now().0);
            cmd_touch(&disk, offset, size, &rest[0], mt)
        }
        "truncate" => {
            if rest.len() < 2 { err("truncate needs PATH SIZE"); }
            let len: u64 = rest[1].parse().unwrap_or_else(|_| err("bad size"));
            cmd_truncate(&disk, offset, size, &rest[0], len)
        }
        "symlink" => {
            if rest.len() < 2 { err("symlink needs TARGET PATH"); }
            cmd_symlink(&disk, offset, size, &rest[0], &rest[1])
        }
        "df" => cmd_df(&disk, offset, size),
        "mkfs" => cmd_mkfs(&disk, offset, size),
        other => err(format!("unknown command {other}")),
    }
}
