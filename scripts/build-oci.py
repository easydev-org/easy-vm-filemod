#!/usr/bin/env python3
"""Build an OCI image layout for one FileOS appliance disk.

Single layer = raw.zst bytes with a custom mediaType, so vmfilemod's oci.Pull can
stream-decompress it directly. The image config carries the
org.opencontainers.image.source label, which links the GHCR package to this
repository (and makes it public when pushed from Actions with GITHUB_TOKEN).
"""
import hashlib
import json
import os
import shutil
import sys

SOURCE = "https://github.com/easydev-org/easy-vm-filemod"


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_layout(src_zst, title, outdir):
    if os.path.exists(outdir):
        shutil.rmtree(outdir)
    blobs = os.path.join(outdir, "blobs", "sha256")
    os.makedirs(blobs)
    size = os.path.getsize(src_zst)
    digest = sha256_file(src_zst)
    shutil.copyfile(src_zst, os.path.join(blobs, digest))
    layer = {
        "mediaType": "application/vnd.easydev.artifact",
        "digest": "sha256:" + digest,
        "size": size,
        "annotations": {"org.opencontainers.image.title": title},
    }
    config = {
        "architecture": "amd64",
        "os": "linux",
        "config": {"Labels": {"org.opencontainers.image.source": SOURCE}},
        "rootfs": {"type": "layers", "diff_ids": ["sha256:" + digest]},
    }
    cfg_bytes = json.dumps(config, separators=(",", ":")).encode()
    cfg_digest = hashlib.sha256(cfg_bytes).hexdigest()
    with open(os.path.join(blobs, cfg_digest), "wb") as f:
        f.write(cfg_bytes)
    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                   "digest": "sha256:" + cfg_digest, "size": len(cfg_bytes)},
        "layers": [layer],
    }
    man_bytes = json.dumps(manifest, separators=(",", ":")).encode()
    man_digest = hashlib.sha256(man_bytes).hexdigest()
    with open(os.path.join(blobs, man_digest), "wb") as f:
        f.write(man_bytes)
    index = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [{"mediaType": "application/vnd.oci.image.manifest.v1+json",
                       "digest": "sha256:" + man_digest, "size": len(man_bytes)}],
    }
    with open(os.path.join(outdir, "index.json"), "w") as f:
        json.dump(index, f, separators=(",", ":"))
    with open(os.path.join(outdir, "oci-layout"), "w") as f:
        json.dump({"imageLayoutVersion": "1.0.0"}, f)
    print("OK %s -> %s (blob %d bytes, sha256:%s)" % (title, outdir, size, digest[:16]))


if __name__ == "__main__":
    build_layout(sys.argv[1], sys.argv[2], sys.argv[3])
