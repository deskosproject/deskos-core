package track

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func dg(s string) string { return "sha256:" + sha(s) }

func TestFindPlatformImagePin(t *testing.T) {
	dir := t.TempDir()
	write(t, dir, "platform.yaml", `apiVersion: core.deskos.org/v1alpha1
kind: Platform
metadata:
  name: demo
spec:
  bootc:
    # Manual note above the image.
    image: quay.io/test/repo:10
    # 10 index, resolved 2026-12-24.
    digest: `+dg("platform")+`
  gnome:
    extensions:
      - name: dock
        source:
          version: "1"
          url: https://example.test/dock.zip
          sha256: `+sha("dock")+`
`)
	pins, err := Find([]string{dir})
	if err != nil {
		t.Fatal(err)
	}
	if len(pins) != 2 {
		t.Fatalf("got %d pins, want 2: %+v", len(pins), pins)
	}
	var image, artifact *Pin
	for i := range pins {
		switch pins[i].Kind {
		case ImagePin:
			image = &pins[i]
		case ArtifactPin:
			artifact = &pins[i]
		}
	}
	if image == nil || artifact == nil {
		t.Fatalf("missing pin kind: %+v", pins)
	}
	if image.Image != "quay.io/test/repo:10" || image.Tag != "10" || image.Digest != dg("platform") {
		t.Fatalf("image pin = %+v", *image)
	}
	if image.VersionLine() == 0 {
		t.Fatal("the image pin has no line")
	}
	if artifact.URL != "https://example.test/dock.zip" {
		t.Fatalf("artifact pin = %+v", *artifact)
	}
}

func TestResolveQuayIndexAndAMD64(t *testing.T) {
	indexDigest := dg("index")
	amdDigest := dg("amd64")
	armDigest := dg("arm64")
	configDigest := dg("config")
	indexBody := `{"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[` +
		`{"digest":"` + amdDigest + `","platform":{"os":"linux","architecture":"amd64"}},` +
		`{"digest":"` + armDigest + `","platform":{"os":"linux","architecture":"arm64"}}]}`
	manifestBody := `{"mediaType":"application/vnd.oci.image.manifest.v1+json","config":{"digest":"` + configDigest + `"}}`
	configBody := `{"architecture":"amd64","os":"linux","config":{"Labels":{"org.opencontainers.image.version":"10.3.20261224.0"}}}`

	mux := http.NewServeMux()
	mux.HandleFunc("/v2/auth", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("service") != "quay.io" || r.URL.Query().Get("scope") != "repository:test/repo:pull" {
			http.Error(w, "bad auth query", http.StatusBadRequest)
			return
		}
		_, _ = w.Write([]byte(`{"token":"test-token"}`))
	})
	serveManifest := func(ref, digest, mediaType, body string) {
		mux.HandleFunc("/v2/test/repo/manifests/"+ref, func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("Authorization") != "Bearer test-token" {
				http.Error(w, "unauthorized", http.StatusUnauthorized)
				return
			}
			w.Header().Set("Content-Type", mediaType)
			w.Header().Set("Docker-Content-Digest", digest)
			_, _ = w.Write([]byte(body))
		})
	}
	serveManifest("10", indexDigest, "application/vnd.oci.image.index.v1+json", indexBody)
	serveManifest(indexDigest, indexDigest, "application/vnd.oci.image.index.v1+json", indexBody)
	serveManifest(amdDigest, amdDigest, "application/vnd.oci.image.manifest.v1+json", manifestBody)
	mux.HandleFunc("/v2/test/repo/blobs/"+configDigest, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test-token" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		_, _ = w.Write([]byte(configBody))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}

	got, err := resolveImage(client, "quay.io", "test/repo", "10", "index")
	if err != nil {
		t.Fatal(err)
	}
	if got.Digest != indexDigest || got.Type != "index" || got.VersionLabel != "10.3.20261224.0" {
		t.Fatalf("index resolution = %+v", got)
	}

	got, err = resolveImage(client, "quay.io", "test/repo", "10", "linux/amd64")
	if err != nil {
		t.Fatal(err)
	}
	if got.Digest != amdDigest || got.Type != "linux/amd64" || got.VersionLabel != "10.3.20261224.0" {
		t.Fatalf("amd64 resolution = %+v", got)
	}
}

func TestResolveRHELCatalog(t *testing.T) {
	rhelAmd := dg("rhel-amd64")
	rhelIndex := dg("rhel-index")
	rhelArm := dg("rhel-arm64")
	catalogPath := "/api/containers/v1/repositories/registry/registry.access.redhat.com/repository/rhel10/rhel-bootc/images"
	mux := http.NewServeMux()
	mux.HandleFunc(catalogPath, func(w http.ResponseWriter, r *http.Request) {
		filter := r.URL.Query().Get("filter")
		switch filter {
		case "repositories.tags.name==10.3":
			fmt.Fprintf(w, `{"data":[`+
				`{"architecture":"amd64","image_id":"%s","repositories":[{"repository":"rhel10/rhel-bootc","manifest_list_digest":"%s","manifest_schema2_digest":"%s","tags":[{"name":"10.3"}]}],"parsed_data":{"labels":[{"name":"org.opencontainers.image.version","value":"10.3"}]}},`+
				`{"architecture":"arm64","image_id":"%s","repositories":[{"repository":"rhel10/rhel-bootc","manifest_list_digest":"%s","manifest_schema2_digest":"%s","tags":[{"name":"10.3"}]}]}`+
				`],"total":2}`, rhelAmd, rhelIndex, rhelAmd, rhelArm, rhelIndex, rhelArm)
		case "repositories.tags.name==10.4":
			fmt.Fprintf(w, `{"data":[{"architecture":"amd64","repositories":[{"repository":"rhel10/rhel-bootc","manifest_list_digest":"%s","tags":[{"name":"10.4"}]}]}],"total":1}`, rhelIndex)
		case "repositories.manifest_schema2_digest==" + rhelAmd:
			_, _ = w.Write([]byte(`{"data":[{"architecture":"amd64"}],"total":1}`))
		case "repositories.manifest_list_digest==" + rhelIndex:
			_, _ = w.Write([]byte(`{"data":[{"architecture":"amd64"}],"total":1}`))
		default:
			_, _ = w.Write([]byte(`{"data":[],"total":0}`))
		}
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}

	got, err := resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", "linux/amd64")
	if err != nil {
		t.Fatal(err)
	}
	if got.Digest != rhelAmd || got.Type != "linux/amd64" || got.VersionLabel != "10.3" {
		t.Fatalf("RHEL amd64 resolution = %+v", got)
	}

	got, err = resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", "index")
	if err != nil {
		t.Fatal(err)
	}
	if got.Digest != rhelIndex || got.Type != "index" {
		t.Fatalf("RHEL index resolution = %+v", got)
	}

	_, err = resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.4", "linux/amd64")
	if err == nil || !strings.Contains(err.Error(), "linux/amd64 digest") {
		t.Fatalf("missing catalog digest error = %v", err)
	}

	ok, err := verifyRHELDigest(client, "rhel10/rhel-bootc", rhelAmd)
	if err != nil || !ok {
		t.Fatalf("verify RHEL digest = %v, %v", ok, err)
	}
	ok, err = verifyRHELDigest(client, "rhel10/rhel-bootc", dg("missing"))
	if err == nil || ok {
		t.Fatalf("missing RHEL digest = %v, %v", ok, err)
	}
}

func quayTestServer(t *testing.T) *httptest.Server {
	t.Helper()
	indexDigest := dg("index")
	amdDigest := dg("amd64")
	configDigest := dg("config")
	oldDigest := dg("old")
	indexBody := `{"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[{"digest":"` + amdDigest + `","platform":{"os":"linux","architecture":"amd64"}}]}`
	manifestBody := `{"mediaType":"application/vnd.oci.image.manifest.v1+json","config":{"digest":"` + configDigest + `"}}`
	configBody := `{"architecture":"amd64","os":"linux","config":{"Labels":{"org.opencontainers.image.version":"10.3.20261224.0"}}}`
	mux := http.NewServeMux()
	mux.HandleFunc("/v2/auth", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"token":"test-token"}`))
	})
	serve := func(ref, digest, contentType, body string) {
		mux.HandleFunc("/v2/test/repo/manifests/"+ref, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", contentType)
			w.Header().Set("Docker-Content-Digest", digest)
			_, _ = w.Write([]byte(body))
		})
	}
	serve("10", indexDigest, "application/vnd.oci.image.index.v1+json", indexBody)
	serve(indexDigest, indexDigest, "application/vnd.oci.image.index.v1+json", indexBody)
	serve(oldDigest, oldDigest, "application/vnd.oci.image.index.v1+json", indexBody)
	serve(amdDigest, amdDigest, "application/vnd.oci.image.manifest.v1+json", manifestBody)
	mux.HandleFunc("/v2/test/repo/blobs/"+configDigest, func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(configBody))
	})
	return httptest.NewServer(mux)
}

func platformFile(t *testing.T, digest string) string {
	t.Helper()
	dir := t.TempDir()
	return write(t, dir, "platform.yaml", `apiVersion: core.deskos.org/v1alpha1
kind: Platform
metadata:
  name: demo
spec:
  bootc:
    image: quay.io/test/repo:10
    # 10 index, resolved 2026-12-24, version 10.3.20261224.0.
    digest: `+digest+`
`)
}

func TestMissingPinnedDigestIsReported(t *testing.T) {
	srv := quayTestServer(t)
	defer srv.Close()
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}
	path := platformFile(t, dg("missing"))
	before := readFile(t, path)

	results, err := Check([]string{path}, Options{Client: client})
	if err != nil {
		t.Fatal(err)
	}
	if len(results) != 1 {
		t.Fatalf("got %d results", len(results))
	}
	if results[0].DigestOK || results[0].DigestErr == nil {
		t.Fatalf("missing digest result = %+v", results[0])
	}
	if !strings.Contains(results[0].DigestErr.Error(), "404") {
		t.Fatalf("error does not name the status: %v", results[0].DigestErr)
	}
	if got := readFile(t, path); got != before {
		t.Fatalf("track without --write changed the file:\n%s", got)
	}
}

func TestPlatformTagWithoutRuleIsReportedAndNotMoved(t *testing.T) {
	srv := quayTestServer(t)
	defer srv.Close()
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}
	path := platformFile(t, dg("index"))
	before := readFile(t, path)

	results, err := Check([]string{path}, Options{Client: client, Fresh: true})
	if err != nil {
		t.Fatal(err)
	}
	if len(results) != 1 || !results[0].DigestOK {
		t.Fatalf("results = %+v", results)
	}
	if results[0].Movable() || results[0].LatestDigest != "" {
		t.Fatalf("a pin without a rule moved: %+v", results[0])
	}
	if !strings.Contains(results[0].Note, "no image rule") {
		t.Fatalf("note = %q", results[0].Note)
	}
	if got := readFile(t, path); got != before {
		t.Fatalf("track without --write changed the file:\n%s", got)
	}
}

func TestCheckWithoutWriteLeavesPlatformFileUntouched(t *testing.T) {
	srv := quayTestServer(t)
	defer srv.Close()
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}
	path := platformFile(t, dg("old"))
	before := readFile(t, path)
	now := time.Date(2026, 12, 27, 12, 0, 0, 0, time.UTC)

	results, err := Check([]string{path}, Options{
		Client: client,
		Fresh:  true,
		Now:    now,
		Images: []ImageRule{{Match: "quay.io/test/repo", Digest: "index"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(results) != 1 || !results[0].DigestOK || !results[0].Movable() {
		t.Fatalf("results = %+v", results)
	}
	r := results[0]
	if r.LatestDigest != dg("index") || r.LatestDigestType != "index" || r.LatestVersionLabel != "10.3.20261224.0" || r.ResolvedOn != "2026-12-27" {
		t.Fatalf("resolution = %+v", r)
	}
	if got := readFile(t, path); got != before {
		t.Fatalf("track without --write changed the file:\n%s", got)
	}
}

func TestApplyImageRewritesOnlyDigestAndGeneratedComment(t *testing.T) {
	oldDigest := dg("old")
	newDigest := dg("new")
	path := write(t, t.TempDir(), "platform.yaml", `apiVersion: core.deskos.org/v1alpha1
kind: Platform
metadata:
  name: demo
spec:
  bootc:
    # Manual prose that stays above the image.
    # Second line with details.
    image: quay.io/test/repo:10
    # 10 index, resolved 2026-12-24, version 10.3.20261224.0.
    digest: `+oldDigest+`
  distribution:
    redistributable: true

# trailing comment
`)
	pins, err := Find([]string{path})
	if err != nil || len(pins) != 1 {
		t.Fatalf("pins: %+v %v", pins, err)
	}
	r := Result{
		Pin:                pins[0],
		LatestDigest:       newDigest,
		LatestDigestType:   "index",
		LatestVersionLabel: "10.3.20261228.0",
		ResolvedOn:         "2026-12-28",
	}
	moved, err := Apply([]Result{r})
	if err != nil {
		t.Fatal(err)
	}
	if moved != 1 {
		t.Fatalf("moved = %d, want 1", moved)
	}
	want := `apiVersion: core.deskos.org/v1alpha1
kind: Platform
metadata:
  name: demo
spec:
  bootc:
    # Manual prose that stays above the image.
    # Second line with details.
    image: quay.io/test/repo:10
    # 10 index, resolved 2026-12-28, version 10.3.20261228.0.
    digest: ` + newDigest + `
  distribution:
    redistributable: true

# trailing comment
`
	if got := readFile(t, path); got != want {
		t.Fatalf("file differs\ngot:\n%s\nwant:\n%s", got, want)
	}
}

func TestApplyImageInsertsGeneratedCommentAboveDigest(t *testing.T) {
	oldDigest := dg("old")
	newDigest := dg("new")
	path := write(t, t.TempDir(), "platform.yaml", `kind: Platform
spec:
  bootc:
    image: quay.io/test/repo:10
    # Manual prose before the pin.
    digest: `+oldDigest+`
`)
	pins, err := Find([]string{path})
	if err != nil || len(pins) != 1 {
		t.Fatalf("pins: %+v %v", pins, err)
	}
	r := Result{
		Pin:              pins[0],
		LatestDigest:     newDigest,
		LatestDigestType: "index",
		ResolvedOn:       "2026-12-28",
	}
	if _, err := Apply([]Result{r}); err != nil {
		t.Fatal(err)
	}
	want := `kind: Platform
spec:
  bootc:
    image: quay.io/test/repo:10
    # Manual prose before the pin.
    # 10 index, resolved 2026-12-28.
    digest: ` + newDigest + `
`
	if got := readFile(t, path); got != want {
		t.Fatalf("file differs\ngot:\n%s\nwant:\n%s", got, want)
	}
}

func TestLoadConfigReadsImageRules(t *testing.T) {
	path := write(t, t.TempDir(), "track.yaml", `rules:
  - match: github.com/o/r
    version_from_tag: v
images:
  - match: quay.io/centos-bootc/centos-bootc
    digest: index
  - match: registry.redhat.io/rhel10/rhel-bootc
    digest: linux/amd64
`)
	cfg, err := LoadConfig(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(cfg.Rules) != 1 || len(cfg.Images) != 2 {
		t.Fatalf("config = %+v", cfg)
	}
	if rule, ok := imageRuleFor(cfg.Images, "quay.io/centos-bootc/centos-bootc:stream10"); !ok || rule.Digest != "index" {
		t.Fatalf("image rule = %+v %v", rule, ok)
	}
	if _, ok := imageRuleFor(cfg.Images, "quay.io/other/repo:1"); ok {
		t.Fatal("an image rule matched another repository")
	}

	bad := write(t, t.TempDir(), "bad.yaml", `images:
  - match: quay.io/o/r
    digest: linux/arm64
`)
	if _, err := LoadConfig(bad); err == nil || !strings.Contains(err.Error(), "unknown digest") {
		t.Fatalf("bad config error = %v", err)
	}
}
