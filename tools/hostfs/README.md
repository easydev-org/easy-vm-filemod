# Host-side filesystem tools (BFS, RedoxFS)

Haiku's BFS and Redox's RedoxFS v6 are edited **on the host** by small upstream tools instead of
an appliance VM: Haiku's minimal scratch image has no `mount` utility, and Redox OS has no
`mount(8)` (its `redoxfs` daemon only mounts inside Redox).

| tool | filesystem | source | notes |
|---|---|---|---|
| `bfs_shell` (+ `libroot_build.so`) | BFS (Haiku) | Haiku `src/tools/bfs_shell` (host build, ships in `scratch-support-v2`) | mounts the BFS root at `/myfs`; supports `ls/cat/cp/mkdir/mv/rm/checkfs/--initialize` |
| `redoxfs-tool` | RedoxFS v6 (Redox OS 0.9) | `redoxfs-tool/` built against redoxfs **0.6.11** (`VERSION = 6`) | `ls/cat/put/mkdir/rm/mv/mkfs`, `--offset/--size` for a partition slice |

## Rebuild redoxfs-tool

```sh
./build.sh
```

`redoxfs 0.6.11`'s default features pull `fuser` (needs `libfuse3-dev`); the build script disables
the `fuse` feature and adds a stub `mount()`, since only the library API is used. Redox OS 0.9 ships
RedoxFS **v6** (the 0.6.x series); the 0.7+ crate bumped the on-disk format (v7/v8) and cannot read
the 0.9 images.

## How the editors use them

* `internal/filemod/hostfs.go` (Go, `--fs bfs|redoxfs`)
* `fileos/hostfs.py` (Python `fileos.Editor`)

Both auto-detect the partition slice from an MBR/GPT partition table (RedoxFS: the partition whose
first sector is `RedoxFS\0`; BFS: the non-EFI partition, e.g. Haiku's `0xeb` partition), and fall
back to the whole image when it is a bare filesystem volume.
