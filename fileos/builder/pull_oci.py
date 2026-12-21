import json, os, sys, urllib.request, concurrent.futures, pathlib
repo = sys.argv[1]; tag = sys.argv[2]; out = pathlib.Path(sys.argv[3])
def get(url, headers=None, data=None):
    req = urllib.request.Request(url, headers=headers or {}, data=data)
    return urllib.request.urlopen(req, timeout=120)
tok = json.load(get("https://ghcr.io/token?service=ghcr.io&scope=repository:%s:pull" % repo))["token"]
H = {"Authorization": "Bearer " + tok}
man = json.load(get("https://ghcr.io/v2/%s/manifests/%s" % (repo, tag), {"Authorization": "Bearer " + tok, "Accept": "application/vnd.oci.image.manifest.v1+json"}))
layer = man["layers"][0]; digest = layer["digest"]; size = layer["size"]
print("layer", digest, size, flush=True)
CH = 8 << 20
n = (size + CH - 1) // CH
parts = pathlib.Path(str(out) + ".parts"); parts.mkdir(exist_ok=True)
def fetch(i):
    p = parts / ("%05d" % i)
    if p.exists() and p.stat().st_size == min(CH, size - i*CH): return i
    s = i*CH; e = min(size, s+CH) - 1
    for attempt in range(5):
        try:
            r = get("https://ghcr.io/v2/%s/blobs/%s" % (repo, digest), {**H, "Range": "bytes=%d-%d" % (s, e)})
            d = r.read()
            if len(d) != e-s+1: raise IOError("short %d" % len(d))
            p.write_bytes(d); return i
        except Exception as ex:
            if attempt == 4: raise
with concurrent.futures.ThreadPoolExecutor(48) as ex:
    done = 0
    for i in ex.map(fetch, range(n)):
        done += 1
        if done % 50 == 0: print("parts", done, "/", n, flush=True)
with open(out, "wb") as f:
    for i in range(n):
        f.write((parts / ("%05d" % i)).read_bytes())
print("done", out, out.stat().st_size, flush=True)
