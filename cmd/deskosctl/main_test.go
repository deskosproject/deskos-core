package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func runCLI(args ...string) (int, string, string) {
	var out, errOut bytes.Buffer
	code := run(args, &out, &errOut)
	return code, out.String(), errOut.String()
}

func TestValidate(t *testing.T) {
	// The embedded Core is loaded by default.
	code, out, errOut := runCLI("validate", "--no-core", "../../resources")
	if code != exitOK {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if !strings.Contains(out, "deskos-core-centos-stream-10") {
		t.Errorf("unexpected output: %s", out)
	}
	// --no-core drops it, so a workstation that references Core alone cannot
	// resolve it.
	overlay := t.TempDir()
	ws := "apiVersion: core.deskos.org/v1alpha1\nkind: Workstation\nmetadata:\n  name: overlay-ws\nspec:\n  platformRef: centos-stream-10\n  profiles: [deskos-core]\n"
	if err := os.WriteFile(filepath.Join(overlay, "ws.yaml"), []byte(ws), 0o644); err != nil {
		t.Fatal(err)
	}
	code, _, errOut = runCLI("validate", "--no-core", overlay)
	if code != exitInvalid || !strings.Contains(errOut, "Profile/deskos-core, which is not defined") {
		t.Errorf("exit %d: %s", code, errOut)
	}
	// With --no-core, the same tree works when Core is passed explicitly.
	if code, _, errOut := runCLI("validate", "--no-core", "../../resources", overlay); code != exitOK {
		t.Fatalf("exit %d: %s", code, errOut)
	}
}

func TestCoreExport(t *testing.T) {
	dir := t.TempDir()
	code, out, errOut := runCLI("core", "export", dir)
	if code != exitOK {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if !strings.Contains(out, "embedded DeskOS Core") {
		t.Errorf("unexpected output: %s", out)
	}
	for _, f := range []string{"resources/platforms/centos-stream-10.yaml", "resources/assets/deskos"} {
		if _, err := os.Stat(filepath.Join(dir, f)); err != nil {
			t.Errorf("exported Core lacks %s: %v", f, err)
		}
	}
}

func TestPlanFlagsAfterRoots(t *testing.T) {
	code, out, errOut := runCLI("plan", "--workstation", "deskos-core-centos-stream-10")
	if code != exitOK {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	for _, want := range []string{"WORKSTATION", "PLATFORM", "quay.io/centos-bootc/centos-bootc", "PROFILES", "foundation:", "ARTIFACT", "PROVISIONING", "ENROLLMENT"} {
		if !strings.Contains(out, want) {
			t.Errorf("plan output lacks %q", want)
		}
	}
	code, out, _ = runCLI("plan", "--format", "json", "--workstation", "deskos-core-centos-stream-10", "../../resources", "--no-core")
	if code != exitOK {
		t.Fatalf("exit %d", code)
	}
	var p map[string]any
	if err := json.Unmarshal([]byte(out), &p); err != nil || p["format"] != "plan.deskos.org/v1alpha1" {
		t.Fatalf("invalid JSON plan: %v", err)
	}
}

func TestUsageErrors(t *testing.T) {
	for _, args := range [][]string{{}, {"frobnicate"}, {"plan", "../../resources"}, {"render", "../../resources", "--workstation", "x"}, {"plan", "--format", "yaml", "--workstation", "x", "."}} {
		if code, _, _ := runCLI(args...); code != exitUsage {
			t.Errorf("%v: exit %d, want %d", args, code, exitUsage)
		}
	}
}

func TestRender(t *testing.T) {
	out := filepath.Join(t.TempDir(), "ctx")
	code, _, errOut := runCLI("render", "--workstation", "deskos-core-centos-stream-10", "--backend", "containerfile", "--output", out)
	if code != exitOK {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	for _, f := range []string{"Containerfile", "plan.json", "generated-manifest.json", "rootfs/etc/dconf/db/distro.d/50-deskos", "rootfs/usr/lib/systemd/system/fstrim.service.d/10-sysroot.conf"} {
		if _, err := os.Stat(filepath.Join(out, f)); err != nil {
			t.Errorf("missing %s", f)
		}
	}
	manifest, err := os.ReadFile(filepath.Join(out, "generated-manifest.json"))
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(manifest, []byte(`"path": "rootfs/usr/lib/systemd/system/fstrim.service.d/10-sysroot.conf"`)) {
		t.Errorf("generated manifest does not list the system_files tree:\n%s", manifest)
	}
	// A second render into the same directory must see the same files.
	if code, _, errOut := runCLI("render", "--workstation", "deskos-core-centos-stream-10", "--backend", "containerfile", "--output", out); code != exitOK {
		t.Fatalf("second render: exit %d: %s", code, errOut)
	}
	code, _, errOut = runCLI("render", "--workstation", "deskos-core-centos-stream-10", "--backend", "other", "--output", out)
	if code != exitUsage {
		t.Errorf("unknown backend: exit %d: %s", code, errOut)
	}
}

func TestSBOM(t *testing.T) {
	code, out, errOut := runCLI("sbom", "--workstation", "deskos-core-centos-stream-10")
	if code != exitOK {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	var doc map[string]any
	if err := json.Unmarshal([]byte(out), &doc); err != nil || doc["bomFormat"] != "CycloneDX" {
		t.Fatalf("invalid SBOM: %v\n%s", err, out)
	}
	outFile := filepath.Join(t.TempDir(), "sbom.json")
	if code, _, errOut := runCLI("sbom", "--workstation", "deskos-core-centos-stream-10", "--output", outFile); code != exitOK {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	if _, err := os.Stat(outFile); err != nil {
		t.Errorf("missing %s", outFile)
	}
	if code, _, _ := runCLI("sbom", "../../resources"); code != exitUsage {
		t.Errorf("sbom without --workstation: exit %d, want %d", code, exitUsage)
	}
}

func TestValidatePrintsMaskedDockWarnings(t *testing.T) {
	dir := t.TempDir()
	files := map[string]string{
		"platform.yaml": `apiVersion: core.deskos.org/v1alpha1
kind: Platform
metadata: {name: p}
spec:
  displayName: P
  family: test
  release: "1"
  architectures: [x86_64]
  packageManager: rpm
  bootc: {image: example.org/p/bootc:1, digest: "sha256:` + strings.Repeat("0", 64) + `"}
  distribution: {redistributable: true, requiresSubscription: false}
  gnome:
    dconfDatabase: distro
    enabledExtensions: [background-logo@fedorahosted.org]
    extensions:
      - {name: dash-to-dock, package: gnome-shell-extension-dash-to-dock, uuid: dash-to-dock@micxgx.gmail.com}
  flatpak: {preinstall: false}
`,
		"ws.yaml":    "apiVersion: core.deskos.org/v1alpha1\nkind: Workstation\nmetadata: {name: ws}\nspec: {platformRef: p, profiles: [core, org]}\n",
		"core.yaml":  "apiVersion: core.deskos.org/v1alpha1\nkind: Profile\nmetadata: {name: core}\nspec:\n  layer: foundation\n  resources: [{kind: GnomeProfile, name: lower}]\n",
		"org.yaml":   "apiVersion: core.deskos.org/v1alpha1\nkind: Profile\nmetadata: {name: org}\nspec:\n  layer: organization\n  resources: [{kind: GnomeProfile, name: off}]\n",
		"lower.yaml": "apiVersion: desktop.deskos.org/v1alpha1\nkind: GnomeProfile\nmetadata: {name: lower}\nspec:\n  defaults:\n    shell: {extensions: [{uuid: dash-to-dock@micxgx.gmail.com, enabled: true}]}\n    dock: {position: left}\n",
		"off.yaml":   "apiVersion: desktop.deskos.org/v1alpha1\nkind: GnomeProfile\nmetadata: {name: off}\nspec:\n  defaults:\n    shell: {extensions: [{uuid: dash-to-dock@micxgx.gmail.com, enabled: false}]}\n",
	}
	for name, content := range files {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	code, out, errOut := runCLI("validate", "--no-core", dir)
	if code != exitOK {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	want := "warning: Workstation/ws: dock.position from foundation layer is masked: dash-to-dock@micxgx.gmail.com is false at organization layer (GnomeProfile/off)\n"
	if errOut != want {
		t.Errorf("stderr = %q, want %q", errOut, want)
	}
	if !strings.Contains(out, "ok: 1 workstation(s)") {
		t.Errorf("stdout = %q", out)
	}

	_, _, errOut = runCLI("validate", "--no-core", "../../resources")
	if strings.Contains(errOut, "masked") {
		t.Errorf("current resources report masked dock options:\n%s", errOut)
	}
}

func TestVersion(t *testing.T) {
	code, out, _ := runCLI("version")
	if code != exitOK || !strings.HasPrefix(out, "deskosctl dev (commit ") {
		t.Errorf("exit %d: %q", code, out)
	}
	defer func(v, c string) { version, commit = v, c }(version, commit)
	version, commit = "v1.2.3", "0123456789abcdef"
	if _, out, _ = runCLI("version"); out != "deskosctl v1.2.3 (commit 0123456789abcdef)\n" {
		t.Errorf("release build output %q", out)
	}
	if code, _, _ = runCLI("version", "extra"); code != exitUsage {
		t.Errorf("version with an argument: exit %d", code)
	}
}

type cliRewrite struct{ to string }

func (h cliRewrite) RoundTrip(req *http.Request) (*http.Response, error) {
	u := *req.URL
	u.Scheme = "http"
	u.Host = strings.TrimPrefix(h.to, "http://")
	req2 := req.Clone(req.Context())
	req2.URL = &u
	return http.DefaultTransport.RoundTrip(req2)
}

func serveCLIRewrite(t *testing.T, srv *httptest.Server) {
	t.Helper()
	old := http.DefaultClient.Transport
	http.DefaultClient.Transport = cliRewrite{to: srv.URL}
	t.Cleanup(func() { http.DefaultClient.Transport = old })
}

func cliDigest(s string) string {
	sum := sha256.Sum256([]byte(s))
	return "sha256:" + hex.EncodeToString(sum[:])
}

func cliQuayBodies() (configBody, configDigest, manifestBody, amdDigest, indexBody, indexDigest string) {
	configBody = `{"architecture":"amd64","os":"linux","config":{"Labels":{"org.opencontainers.image.version":"10.3.20261224.0"}}}`
	configDigest = cliDigest(configBody)
	manifestBody = `{"mediaType":"application/vnd.oci.image.manifest.v1+json","config":{"digest":"` + configDigest + `"}}`
	amdDigest = cliDigest(manifestBody)
	indexBody = `{"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[{"digest":"` + amdDigest + `","platform":{"os":"linux","architecture":"amd64"}}]}`
	indexDigest = cliDigest(indexBody)
	return
}

func cliQuayMux() *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("/v2/auth", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"token":"test-token"}`))
	})
	return mux
}

func serveCLIManifest(mux *http.ServeMux, ref, contentType, body string) {
	digest := cliDigest(body)
	mux.HandleFunc("/v2/test/repo/manifests/"+ref, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", contentType)
		w.Header().Set("Docker-Content-Digest", digest)
		_, _ = w.Write([]byte(body))
	})
}

func cliPlatformFile(t *testing.T, digest string) (string, string) {
	t.Helper()
	dir := t.TempDir()
	path := filepath.Join(dir, "platform.yaml")
	body := `apiVersion: core.deskos.org/v1alpha1
kind: Platform
metadata:
  name: demo
spec:
  bootc:
    image: quay.io/test/repo:10
    # 10 index, resolved 2026-12-24, version 10.3.20261224.0.
    digest: ` + digest + `
`
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	rules := filepath.Join(dir, "track.yaml")
	if err := os.WriteFile(rules, []byte("images:\n  - match: quay.io/test/repo\n    digest: index\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	return dir, rules
}

func TestTrackCLIWriteFailClosedOnPinLookupFailure(t *testing.T) {
	configBody, configDigest, manifestBody, amdDigest, indexBody, indexDigest := cliQuayBodies()
	mux := cliQuayMux()
	serveCLIManifest(mux, "10", "application/vnd.oci.image.index.v1+json", indexBody)
	serveCLIManifest(mux, indexDigest, "application/vnd.oci.image.index.v1+json", indexBody)
	serveCLIManifest(mux, amdDigest, "application/vnd.oci.image.manifest.v1+json", manifestBody)
	mux.HandleFunc("/v2/test/repo/blobs/"+configDigest, func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(configBody))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	serveCLIRewrite(t, srv)

	pinned := cliDigest("missing-pin")
	dir, rules := cliPlatformFile(t, pinned)
	before, err := os.ReadFile(filepath.Join(dir, "platform.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	code, out, errOut := runCLI("track", "--fresh", "--write", "--rules", rules, dir)
	if code == exitOK {
		t.Fatalf("track exited 0 on a failed pin lookup: %s", out)
	}
	if !strings.Contains(out, "DIGEST MISSING") {
		t.Fatalf("output lacks the pin failure: %s", out)
	}
	if !strings.Contains(errOut, "refusing to write") {
		t.Fatalf("stderr = %s", errOut)
	}
	after, err := os.ReadFile(filepath.Join(dir, "platform.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != string(before) {
		t.Fatalf("failed pin lookup changed the file:\n%s", after)
	}
}

func TestTrackCLIWriteFailClosedOnResolutionFailure(t *testing.T) {
	configBody, configDigest, manifestBody, amdDigest, indexBody, indexDigest := cliQuayBodies()
	mux := cliQuayMux()
	serveCLIManifest(mux, indexDigest, "application/vnd.oci.image.index.v1+json", indexBody)
	serveCLIManifest(mux, amdDigest, "application/vnd.oci.image.manifest.v1+json", manifestBody)
	mux.HandleFunc("/v2/test/repo/blobs/"+configDigest, func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(configBody))
	})
	mux.HandleFunc("/v2/test/repo/manifests/10", func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "tag lookup failed", http.StatusInternalServerError)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	serveCLIRewrite(t, srv)

	dir, rules := cliPlatformFile(t, indexDigest)
	before, err := os.ReadFile(filepath.Join(dir, "platform.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	code, out, errOut := runCLI("track", "--fresh", "--write", "--rules", rules, dir)
	if code == exitOK {
		t.Fatalf("track exited 0 on a failed tag lookup: %s", out)
	}
	if !strings.Contains(out, "upstream unknown") {
		t.Fatalf("output lacks the lookup failure: %s", out)
	}
	if !strings.Contains(errOut, "refusing to write") {
		t.Fatalf("stderr = %s", errOut)
	}
	after, err := os.ReadFile(filepath.Join(dir, "platform.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != string(before) {
		t.Fatalf("failed tag lookup changed the file:\n%s", after)
	}
}

func TestTrackCLIRHELChangeMarksNeedsEntitledConfirmation(t *testing.T) {
	oldDigest := cliDigest("rhel-old")
	newDigest := cliDigest("rhel-new")
	listDigest := cliDigest("rhel-list")
	repoPath := "/api/containers/v1/repositories/registry/registry.access.redhat.com/repository/rhel10/rhel-bootc/images"
	row := func(digest string) map[string]any {
		return map[string]any{
			"architecture": "amd64",
			"repositories": []map[string]any{{
				"registry":                "registry.access.redhat.com",
				"repository":              "rhel10/rhel-bootc",
				"published":               true,
				"manifest_schema2_digest": digest,
				"manifest_list_digest":    listDigest,
				"tags":                    []map[string]any{{"name": "10.3"}},
			}},
			"parsed_data": map[string]any{"labels": []map[string]any{{"name": "org.opencontainers.image.version", "value": "10.3"}}},
		}
	}
	mux := http.NewServeMux()
	mux.HandleFunc(repoPath, func(w http.ResponseWriter, r *http.Request) {
		filter := r.URL.Query().Get("filter")
		data := []map[string]any{}
		switch filter {
		case "repositories.tags.name==10.3":
			data = append(data, row(newDigest))
		case "repositories.manifest_schema2_digest==" + oldDigest, "repositories.manifest_schema2_digest==" + newDigest:
			data = append(data, row(strings.TrimPrefix(filter, "repositories.manifest_schema2_digest==")))
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"data": data, "page": 0, "page_size": 100, "total": len(data)})
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	serveCLIRewrite(t, srv)

	dir := t.TempDir()
	path := filepath.Join(dir, "rhel.yaml")
	body := `apiVersion: core.deskos.org/v1alpha1
kind: Platform
metadata:
  name: rhel-demo
spec:
  bootc:
    image: registry.redhat.io/rhel10/rhel-bootc:10.3
    # 10.3 linux/amd64, resolved 2026-12-24, version 10.3.
    digest: ` + oldDigest + `
`
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	rules := filepath.Join(dir, "track.yaml")
	if err := os.WriteFile(rules, []byte("images:\n  - match: registry.redhat.io/rhel10/rhel-bootc\n    digest: linux/amd64\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	movesOut := filepath.Join(t.TempDir(), "dir with space", "moves.json")
	if err := os.MkdirAll(filepath.Dir(movesOut), 0o755); err != nil {
		t.Fatal(err)
	}
	code, out, errOut := runCLI("track", "--fresh", "--write", "--moves-out", movesOut, "--rules", rules, dir)
	if code != exitOK {
		t.Fatalf("exit %d: %s\n%s", code, out, errOut)
	}
	if !strings.Contains(out, "needs-entitled-confirmation") {
		t.Fatalf("output lacks the confirmation marker: %s", out)
	}
	movesJSON, err := os.ReadFile(movesOut)
	if err != nil {
		t.Fatal(err)
	}
	var moves []map[string]any
	if err := json.Unmarshal(movesJSON, &moves); err != nil {
		t.Fatalf("moves JSON: %v\n%s", err, movesJSON)
	}
	if len(moves) != 1 {
		t.Fatalf("moves = %s", movesJSON)
	}
	if moves[0]["kind"] != "platform" || moves[0]["name"] != "rhel-demo" ||
		moves[0]["image"] != "registry.redhat.io/rhel10/rhel-bootc:10.3" ||
		moves[0]["old_value"] != oldDigest || moves[0]["new_value"] != newDigest ||
		moves[0]["digest_type"] != "linux/amd64" || moves[0]["needs_entitled_confirmation"] != true {
		t.Fatalf("unexpected move: %s", movesJSON)
	}
	after, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(after), "digest: "+newDigest) {
		t.Fatalf("RHEL digest was not written:\n%s", after)
	}
}

func TestTrackCLIWriteFailClosedOnAmbiguousIndex(t *testing.T) {
	_, _, _, amdDigest, oldBody, oldDigest := cliQuayBodies()
	ambiguous := `{"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[` +
		`{"digest":"` + amdDigest + `","platform":{"os":"linux","architecture":"amd64"}},` +
		`{"digest":"` + amdDigest + `","platform":{"os":"linux","architecture":"amd64"}}]}`
	mux := cliQuayMux()
	serveCLIManifest(mux, oldDigest, "application/vnd.oci.image.index.v1+json", oldBody)
	mux.HandleFunc("/v2/test/repo/manifests/10", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/vnd.oci.image.index.v1+json")
		w.Header().Set("Docker-Content-Digest", cliDigest(ambiguous))
		_, _ = w.Write([]byte(ambiguous))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	serveCLIRewrite(t, srv)

	dir, rules := cliPlatformFile(t, oldDigest)
	before, err := os.ReadFile(filepath.Join(dir, "platform.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	code, out, errOut := runCLI("track", "--fresh", "--write", "--rules", rules, dir)
	if code == exitOK {
		t.Fatalf("track exited 0 on an ambiguous index: %s", out)
	}
	if !strings.Contains(out, "ambiguous") {
		t.Fatalf("output lacks the ambiguity: %s", out)
	}
	if !strings.Contains(errOut, "refusing to write") {
		t.Fatalf("stderr = %s", errOut)
	}
	after, err := os.ReadFile(filepath.Join(dir, "platform.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != string(before) {
		t.Fatalf("ambiguous index changed the file:\n%s", after)
	}
}

func TestOpenMovesOutCreatesOnlyNewRegularFiles(t *testing.T) {
	dir := t.TempDir()
	valid := filepath.Join(dir, "moves.json")
	file, err := openMovesOut(valid)
	if err != nil {
		t.Fatalf("new path rejected: %v", err)
	}
	if err := file.Close(); err != nil {
		t.Fatal(err)
	}
	if info, err := os.Lstat(valid); err != nil || !info.Mode().IsRegular() {
		t.Fatalf("created output stat = %v %v", info, err)
	}
	if _, err := openMovesOut(valid); err == nil || !strings.Contains(err.Error(), "file exists") {
		t.Fatalf("existing output error = %v", err)
	}
	neighbor := filepath.Join(dir, "report.json")
	if err := os.WriteFile(neighbor, []byte("sentinel\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := openMovesOut(neighbor + string(os.PathSeparator)); err == nil || !strings.Contains(err.Error(), "path separator") {
		t.Fatalf("trailing separator error = %v", err)
	}
	if _, err := openMovesOut(filepath.Join(dir, "missing", "moves.json")); err == nil || !strings.Contains(err.Error(), "no such file or directory") {
		t.Fatalf("missing parent error = %v", err)
	}
	link := filepath.Join(dir, "link.json")
	if err := os.Symlink(neighbor, link); err != nil {
		t.Fatal(err)
	}
	if _, err := openMovesOut(link); err == nil || !strings.Contains(err.Error(), "file exists") {
		t.Fatalf("symlink output error = %v", err)
	}
	dangling := filepath.Join(dir, "dangling.json")
	if err := os.Symlink(filepath.Join(dir, "absent.json"), dangling); err != nil {
		t.Fatal(err)
	}
	if _, err := openMovesOut(dangling); err == nil || !strings.Contains(err.Error(), "file exists") {
		t.Fatalf("dangling symlink error = %v", err)
	}
	literal := dir + string(os.PathSeparator) + `scratch\report.json`
	file, err = openMovesOut(literal)
	if err != nil {
		t.Fatalf("literal backslash path rejected: %v", err)
	}
	if err := file.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(literal); err != nil {
		t.Fatalf("literal backslash name was not created: %v", err)
	}
	if data, err := os.ReadFile(neighbor); err != nil || string(data) != "sentinel\n" {
		t.Fatalf("neighbor changed: %v %s", err, data)
	}
}

func TestTrackCLIMovesOutRejectsBadPathBeforeApply(t *testing.T) {
	dir, rules := cliPlatformFile(t, cliDigest("old"))
	path := filepath.Join(dir, "platform.yaml")
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	code, _, errOut := runCLI("track", "--fresh", "--write", "--moves-out", filepath.Join(dir, "missing", "moves.json"), "--rules", rules, dir)
	if code == exitOK {
		t.Fatal("track accepted a moves-out path in a missing directory")
	}
	if !strings.Contains(errOut, "--moves-out") || !strings.Contains(errOut, "no such file or directory") {
		t.Fatalf("stderr = %s", errOut)
	}
	code, _, errOut = runCLI("track", "--fresh", "--write", "--moves-out", rules, "--rules", rules, dir)
	if code == exitOK {
		t.Fatal("track accepted moves-out equal to its rules input")
	}
	if !strings.Contains(errOut, "--moves-out") || !strings.Contains(errOut, "file exists") {
		t.Fatalf("stderr = %s", errOut)
	}
	after, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != string(before) {
		t.Fatalf("invalid moves-out changed the platform:\n%s", after)
	}
	if data, err := os.ReadFile(rules); err != nil || string(data) != "images:\n  - match: quay.io/test/repo\n    digest: index\n" {
		t.Fatalf("rules input changed: %v %s", err, data)
	}
}

func TestTrackCLIListPinsJSONWithoutNetworkOrWrite(t *testing.T) {
	dir, rules := cliPlatformFile(t, cliDigest("old"))
	before, err := os.ReadFile(filepath.Join(dir, "platform.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	code, out, errOut := runCLI("track", "--list-pins-json", "--rules", rules, dir)
	if code != exitOK {
		t.Fatalf("exit %d: %s", code, errOut)
	}
	var records []map[string]any
	if err := json.Unmarshal([]byte(out), &records); err != nil {
		t.Fatalf("pin list is not JSON: %v\n%s", err, out)
	}
	if len(records) != 1 || records[0]["kind"] != "platform" || records[0]["name"] != "demo" ||
		records[0]["image"] != "quay.io/test/repo:10" || records[0]["digest"] != cliDigest("old") ||
		records[0]["digest_type"] != "index" {
		t.Fatalf("unexpected pin list: %s", out)
	}
	after, err := os.ReadFile(filepath.Join(dir, "platform.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if string(before) != string(after) {
		t.Fatalf("--list-pins-json changed the platform:\n%s", after)
	}
}

func TestTrackCLIMovesOutCreatesOnlyNewFiles(t *testing.T) {
	configBody, configDigest, manifestBody, amdDigest, indexBody, indexDigest := cliQuayBodies()
	oldIndexBody := `{"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[{"digest":"` + amdDigest + `","platform":{"os":"linux","architecture":"amd64"}}],"annotations":{"build":"old"}}`
	oldDigest := cliDigest(oldIndexBody)
	mux := cliQuayMux()
	serveCLIManifest(mux, "10", "application/vnd.oci.image.index.v1+json", indexBody)
	serveCLIManifest(mux, indexDigest, "application/vnd.oci.image.index.v1+json", indexBody)
	serveCLIManifest(mux, oldDigest, "application/vnd.oci.image.index.v1+json", oldIndexBody)
	serveCLIManifest(mux, amdDigest, "application/vnd.oci.image.manifest.v1+json", manifestBody)
	mux.HandleFunc("/v2/test/repo/blobs/"+configDigest, func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(configBody))
	})
	hits := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits++
		mux.ServeHTTP(w, r)
	}))
	defer srv.Close()
	serveCLIRewrite(t, srv)

	root := t.TempDir()
	resources := filepath.Join(root, "resources")
	sub := filepath.Join(resources, "sub")
	scratch := filepath.Join(root, "scratch")
	for _, path := range []string{resources, sub, scratch} {
		if err := os.MkdirAll(path, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	rulesPath := filepath.Join(root, "track.yaml")
	platformPath := filepath.Join(resources, "platform.yaml")
	workstationPath := filepath.Join(resources, "workstation.yaml")
	subPinlessPath := filepath.Join(sub, "pinless.yaml")
	platformBody := `kind: Platform
metadata:
  name: demo
spec:
  bootc:
    image: quay.io/test/repo:10
    # 10 index, resolved 2026-12-24.
    digest: ` + oldDigest + `
`
	rulesBody := "images:\n  - match: quay.io/test/repo\n    digest: index\n"
	workstationBody := "kind: Workstation\nmetadata:\n  name: demo-workstation\n"
	subPinlessBody := "kind: Workstation\nmetadata:\n  name: sub-workstation\n"
	for path, body := range map[string]string{
		rulesPath:       rulesBody,
		platformPath:    platformBody,
		workstationPath: workstationBody,
		subPinlessPath:  subPinlessBody,
	} {
		if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	hardPath := filepath.Join(scratch, "hard.yaml")
	if err := os.Link(workstationPath, hardPath); err != nil {
		t.Fatal(err)
	}
	symlinkPath := filepath.Join(scratch, "link.yaml")
	if err := os.Symlink(workstationPath, symlinkPath); err != nil {
		t.Fatal(err)
	}
	danglingPath := filepath.Join(scratch, "dangling.json")
	if err := os.Symlink(filepath.Join(scratch, "missing-target.json"), danglingPath); err != nil {
		t.Fatal(err)
	}
	rulesLink := filepath.Join(scratch, "rules-link")
	if err := os.Symlink(resources, rulesLink); err != nil {
		t.Fatal(err)
	}
	aliasRules := rulesLink + string(os.PathSeparator) + ".." + string(os.PathSeparator) + "track.yaml"
	neighborPath := filepath.Join(scratch, "report.json")
	neighborBody := "sentinel report\n"
	if err := os.WriteFile(neighborPath, []byte(neighborBody), 0o644); err != nil {
		t.Fatal(err)
	}
	originals := map[string][]byte{}
	for _, path := range []string{rulesPath, platformPath, workstationPath, subPinlessPath, neighborPath} {
		data, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		originals[path] = data
	}
	cases := []struct {
		name     string
		target   string
		rulesArg string
	}{
		{"platform", platformPath, rulesPath},
		{"rules", rulesPath, rulesPath},
		{"rules alias destination", aliasRules, rulesPath},
		{"rules alias input", rulesPath, aliasRules},
		{"pinless", workstationPath, rulesPath},
		{"sub pinless", subPinlessPath, rulesPath},
		{"hard link", hardPath, rulesPath},
		{"symlink", symlinkPath, rulesPath},
		{"dangling symlink", danglingPath, rulesPath},
		{"trailing separator", neighborPath + string(os.PathSeparator), rulesPath},
	}
	for _, tc := range cases {
		hits = 0
		code, _, errOut := runCLI("track", "--fresh", "--write", "--moves-out", tc.target, "--rules", tc.rulesArg, resources)
		if code == exitOK {
			t.Fatalf("%s: track accepted existing or unsafe moves-out %s", tc.name, tc.target)
		}
		if hits != 0 {
			t.Fatalf("%s: reached the network before rejection: %d requests", tc.name, hits)
		}
		if !strings.Contains(errOut, "--moves-out") {
			t.Fatalf("%s: stderr = %s", tc.name, errOut)
		}
		for path, want := range originals {
			got, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != string(want) {
				t.Fatalf("%s: input %s changed on refusal: %s", tc.name, path, got)
			}
		}
		if info, err := os.Lstat(danglingPath); err != nil || info.Mode()&os.ModeSymlink == 0 {
			t.Fatalf("%s: dangling symlink changed: %v %v", tc.name, info, err)
		}
		if _, err := os.Stat(filepath.Join(scratch, "missing-target.json")); !os.IsNotExist(err) {
			t.Fatalf("%s: dangling symlink target was created: %v", tc.name, err)
		}
	}

	literalPath := root + string(os.PathSeparator) + `scratch\report.json`
	hits = 0
	code, _, errOut := runCLI("track", "--fresh", "--write", "--moves-out", literalPath, "--rules", rulesPath, resources)
	if code != exitOK {
		t.Fatalf("literal backslash output failed: %s", errOut)
	}
	if hits == 0 {
		t.Fatal("literal backslash run did not exercise the movable platform")
	}
	if info, err := os.Lstat(literalPath); err != nil || !info.Mode().IsRegular() {
		t.Fatalf("literal backslash file missing: %v %v", info, err)
	}
	data, err := os.ReadFile(literalPath)
	if err != nil {
		t.Fatal(err)
	}
	var moves []map[string]any
	if err := json.Unmarshal(data, &moves); err != nil || len(moves) != 1 || moves[0]["kind"] != "platform" {
		t.Fatalf("literal backslash moves JSON = %v\n%s", err, data)
	}
	if got, err := os.ReadFile(neighborPath); err != nil || string(got) != neighborBody {
		t.Fatalf("neighbor changed after literal backslash run: %v %q", err, got)
	}
}

func TestTrackCLIMovesOutRemovesEmptyFileBeforeWriteFailure(t *testing.T) {
	mux := cliQuayMux()
	srv := httptest.NewServer(mux)
	defer srv.Close()
	serveCLIRewrite(t, srv)
	root := t.TempDir()
	resources := filepath.Join(root, "resources")
	if err := os.MkdirAll(resources, 0o755); err != nil {
		t.Fatal(err)
	}
	rulesPath := filepath.Join(root, "track.yaml")
	platformPath := filepath.Join(resources, "platform.yaml")
	platformBody := `kind: Platform
metadata:
  name: demo
spec:
  bootc:
    image: quay.io/test/repo:10
    # 10 index, resolved 2026-12-24.
    digest: ` + cliDigest("missing") + `
`
	if err := os.WriteFile(rulesPath, []byte("images:\n  - match: quay.io/test/repo\n    digest: index\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(platformPath, []byte(platformBody), 0o644); err != nil {
		t.Fatal(err)
	}
	outDir := filepath.Join(root, "out")
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(outDir, "moves.json")
	code, _, errOut := runCLI("track", "--fresh", "--write", "--moves-out", target, "--rules", rulesPath, resources)
	if code == exitOK {
		t.Fatal("track succeeded despite a failed pin lookup")
	}
	if !strings.Contains(errOut, "refusing to write") {
		t.Fatalf("stderr = %s", errOut)
	}
	if _, err := os.Lstat(target); !os.IsNotExist(err) {
		t.Fatalf("empty moves-out file was not removed: %v", err)
	}
	after, err := os.ReadFile(platformPath)
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != platformBody {
		t.Fatalf("platform changed on failed run:\n%s", after)
	}
}
