#!/bin/sh
# Rebuild the host-side filesystem tools:
#   redoxfs-tool  — RedoxFS v6 (Redox OS 0.9) image editor, built from the redoxfs 0.6.11 crate
#   bfs_shell     — Haiku's official BFS shell (host build, needs libroot_build.so)
# The prebuilt binaries live next to this script and are published in the `scratch-support-v2`
# release as `redoxfs-tool-linux-amd64` / `bfs_shell-linux-amd64` + `libroot_build.so`.
set -eu
cd "$(dirname "$0")"
if [ ! -d redoxfs-v6 ]; then
  git clone --depth 1 --branch 0.6.11 https://github.com/redox-os/redoxfs.git redoxfs-v6
fi
# redoxfs 0.6.11 defaults pull in fuser (needs libfuse3 headers). We only need the library, so
# disable the fuse feature and provide a stub mount().
python3 - <<'PY'
import pathlib
p = pathlib.Path("redoxfs-v6/src/mount/mod.rs")
p.write_text('''#[cfg(all(not(target_os = "redox"), feature = "fuse"))]
mod fuse;
#[cfg(all(not(target_os = "redox"), feature = "fuse"))]
pub use self::fuse::mount;
#[cfg(all(not(target_os = "redox"), not(feature = "fuse")))]
mod stub;
#[cfg(all(not(target_os = "redox"), not(feature = "fuse")))]
pub use self::stub::mount;
#[cfg(target_os = "redox")]
mod redox;
#[cfg(target_os = "redox")]
pub use self::redox::mount;
''')
stub = pathlib.Path("redoxfs-v6/src/mount/stub.rs")
if not stub.exists():
    stub.write_text('''use std::io;
use std::path::Path;
use crate::{Disk, FileSystem};
pub fn mount<D, P, T, F>(_filesystem: FileSystem<D>, _mountpoint: P, _callback: F) -> io::Result<T>
where D: Disk, P: AsRef<Path>, F: FnOnce(&Path) -> T {
    Err(io::Error::new(io::ErrorKind::Unsupported, "fuse disabled"))
}
''')
PY
(cd redoxfs-tool-src && cargo build --release)
cp redoxfs-tool-src/target/release/redoxfs-tool ./redoxfs-tool
echo "built $(pwd)/redoxfs-tool"
