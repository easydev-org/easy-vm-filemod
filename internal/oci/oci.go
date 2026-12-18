// Package oci pulls a published FileOS appliance disk (single-layer OCI artifact) from ghcr.io and
// decompresses the .zst layer to a local raw image.
package oci

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

// Ref identifies an image: Registry/Repository:Tag
type Ref struct {
	Registry   string // ghcr.io
	Repository string // easydev-org/easy-vm-filemod
	Tag        string // disk-linux
}

// ParseRef parses "ghcr.io/owner/repo:tag".
func ParseRef(s string) (Ref, error) {
	r := Ref{Registry: "ghcr.io"}
	rest := s
	if i := strings.Index(s, "/"); i > 0 {
		r.Registry = s[:i]
		rest = s[i+1:]
	}
	if i := strings.LastIndex(rest, ":"); i > 0 {
		r.Tag = rest[i+1:]
		rest = rest[:i]
	}
	r.Repository = rest
	if r.Repository == "" || r.Tag == "" {
		return r, fmt.Errorf("bad image ref %q (want registry/owner/repo:tag)", s)
	}
	return r, nil
}

var client = &http.Client{Timeout: 30 * time.Minute}

func envOr(k, d string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return os.Getenv(d)
}

func getToken(ref Ref) (string, error) {
	u := fmt.Sprintf("https://%s/token?scope=repository:%s:pull&service=%s", ref.Registry, ref.Repository, ref.Registry)
	req, _ := http.NewRequest("GET", u, nil)
	// Private ghcr packages need credentials; CI provides GITHUB_TOKEN (or GH_TOKEN).
	// ghcr's token endpoint wants Basic auth (username, token). In Actions the username is the
	// actor; locally fall back to "x-access-token".
	if tok := envOr("GITHUB_TOKEN", "GH_TOKEN"); tok != "" {
		user := envOr("GITHUB_ACTOR", "x-access-token")
		req.SetBasicAuth(user, tok)
	}
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 300))
		return "", fmt.Errorf("token: HTTP %d %s", resp.StatusCode, b)
	}
	var doc struct {
		Token string `json:"token"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&doc); err != nil {
		return "", err
	}
	return doc.Token, nil
}

// Pull downloads the image and decompresses its single layer to outRaw. Returns outRaw.
func Pull(image string, outRaw string) (string, error) {
	ref, err := ParseRef(image)
	if err != nil {
		return "", err
	}
	tok, err := getToken(ref)
	if err != nil {
		return "", err
	}
	auth := "Bearer " + tok
	manURL := fmt.Sprintf("https://%s/v2/%s/manifests/%s", ref.Registry, ref.Repository, ref.Tag)
	req, _ := http.NewRequest("GET", manURL, nil)
	req.Header.Set("Authorization", auth)
	req.Header.Set("Accept", "application/vnd.oci.image.manifest.v1+json")
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 300))
		return "", fmt.Errorf("manifest %s: HTTP %d %s", image, resp.StatusCode, b)
	}
	var man struct {
		Layers []struct {
			Digest string `json:"digest"`
			Size   int64  `json:"size"`
		} `json:"layers"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&man); err != nil {
		return "", err
	}
	if len(man.Layers) == 0 {
		return "", fmt.Errorf("manifest %s has no layers", image)
	}
	digest := man.Layers[0].Digest

	if _, err := os.Stat(outRaw); err == nil {
		return outRaw, nil // cached
	}
	if err := os.MkdirAll(filepath.Dir(outRaw), 0o755); err != nil {
		return "", err
	}
	tmpZst := outRaw + ".zst.part"
	blobURL := fmt.Sprintf("https://%s/v2/%s/blobs/%s", ref.Registry, ref.Repository, digest)
	req, _ = http.NewRequest("GET", blobURL, nil)
	req.Header.Set("Authorization", auth)
	resp, err = client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 300))
		return "", fmt.Errorf("blob %s: HTTP %d %s", digest, resp.StatusCode, b)
	}
	f, err := os.Create(tmpZst)
	if err != nil {
		return "", err
	}
	if _, err := io.Copy(f, resp.Body); err != nil {
		f.Close()
		return "", err
	}
	f.Close()
	if _, err := exec.LookPath("zstd"); err != nil {
		return "", fmt.Errorf("zstd not found in PATH")
	}
	cmd := exec.Command("zstd", "-d", "-q", "-f", "--sparse", tmpZst, "-o", outRaw)
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	if err := cmd.Run(); err != nil {
		return "", fmt.Errorf("zstd -d: %w", err)
	}
	_ = os.Remove(tmpZst)
	return outRaw, nil
}
