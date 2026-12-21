import json, os, sys, urllib.request, urllib.error, concurrent.futures, pathlib, time, random
repo = sys.argv[1]; tag = sys.argv[2]; out = pathlib.Path(sys.argv[3])

def _req(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    return urllib.request.urlopen(req, timeout=120)

def get_token():
    for attempt in range(8):
        try:
            return json.load(_req("https://ghcr.io/token?service=ghcr.io&scope=repository:%s:pull" % repo))["token"]
        except urllib.error.HTTPError as ex:
            if ex.code == 429 and attempt < 7:
                time.sleep(2 ** attempt + random.random()); continue
            raise

class Auth:
    def __init__(self):
        self.tok = get_token()
        self.lock = __import__("threading").Lock()
    def headers(self, extra=None):
        with self.lock:
            tok = self.tok
        h = {"Authorization": "Bearer " + tok}
        if extra: h.update(extra)
        return h
    def refresh(self):
        with self.lock:
            self.tok = get_token()

auth = Auth()
man = None
for attempt in range(8):
    try:
        man = json.load(_req("https://ghcr.io/v2/%s/manifests/%s" % (repo, tag), auth.headers({"Accept": "application/vnd.oci.image.manifest.v1+json"})))
        break
    except urllib.error.HTTPError as ex:
        if ex.code in (429, 401) and attempt < 7:
            auth.refresh(); time.sleep(1.5 ** attempt + random.random()); continue
        raise
layer = man["layers"][0]; digest = layer["digest"]; size = layer["size"]
print("layer", digest, size, flush=True)
CH = 8 << 20
n = (size + CH - 1) // CH
parts = pathlib.Path(str(out) + ".parts"); parts.mkdir(exist_ok=True)

def fetch(i):
    p = parts / ("%05d" % i)
    if p.exists() and p.stat().st_size == min(CH, size - i*CH): return i
    s = i*CH; e = min(size, s+CH) - 1
    last = None
    for attempt in range(10):
        try:
            r = _req("https://ghcr.io/v2/%s/blobs/%s" % (repo, digest), auth.headers({"Range": "bytes=%d-%d" % (s, e)}))
            d = r.read()
            if len(d) != e-s+1: raise IOError("short %d" % len(d))
            p.write_bytes(d); return i
        except urllib.error.HTTPError as ex:
            last = ex
            if ex.code == 401:
                auth.refresh()
            if ex.code in (429, 500, 502, 503, 504, 401) and attempt < 9:
                time.sleep(min(30.0, (1.5 ** attempt) + random.random() * 2)); continue
            raise
        except Exception as ex:
            last = ex
            if attempt < 9:
                time.sleep(min(30.0, (1.5 ** attempt) + random.random() * 2)); continue
            raise
    raise last

with concurrent.futures.ThreadPoolExecutor(12) as ex:
    done = 0
    for i in ex.map(fetch, range(n)):
        done += 1
        if done % 50 == 0: print("parts", done, "/", n, flush=True)
with open(out, "wb") as f:
    for i in range(n):
        f.write((parts / ("%05d" % i)).read_bytes())
print("done", out, out.stat().st_size, flush=True)
