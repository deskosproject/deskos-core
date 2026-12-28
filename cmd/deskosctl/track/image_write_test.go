package track

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

func newCheckQuayServer(t *testing.T) (*httptest.Server, string, string) {
	t.Helper()
	configBody := `{"architecture":"amd64","os":"linux","config":{"Labels":{"org.opencontainers.image.version":"10.3.20261224.0"}}}`
	configDigest := dg(configBody)
	manifestBody := `{"mediaType":"` + ociManifestMediaType + `","config":{"digest":"` + configDigest + `"}}`
	amdDigest := dg(manifestBody)
	oldBody := `{"mediaType":"` + ociIndexMediaType + `","manifests":[` +
		`{"digest":"` + amdDigest + `","platform":{"os":"linux","architecture":"amd64"}}],"annotations":{"build":"old"}}`
	newBody := `{"mediaType":"` + ociIndexMediaType + `","manifests":[` +
		`{"digest":"` + amdDigest + `","platform":{"os":"linux","architecture":"amd64"}}],"annotations":{"build":"new"}}`
	oldDigest := dg(oldBody)
	newDigest := dg(newBody)
	mux := http.NewServeMux()
	authHandler(mux)
	serveManifest(mux, "10", ociIndexMediaType, newBody)
	serveManifest(mux, newDigest, ociIndexMediaType, newBody)
	serveManifest(mux, oldDigest, ociIndexMediaType, oldBody)
	serveManifest(mux, amdDigest, ociManifestMediaType, manifestBody)
	serveConfig(mux, configBody)
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	return srv, oldDigest, newDigest
}

func TestMissingPinnedDigestIsReported(t *testing.T) {
	srv, _, _ := newCheckQuayServer(t)
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}
	path := platformFileWithDigest(t, dg("missing"))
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
	srv, _, newDigest := newCheckQuayServer(t)
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}
	path := platformFileWithDigest(t, newDigest)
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
	srv, oldDigest, newDigest := newCheckQuayServer(t)
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}
	path := platformFileWithDigest(t, oldDigest)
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
	if r.LatestDigest != newDigest || r.LatestDigestType != "index" || r.LatestVersionLabel != "10.3.20261224.0" || r.ResolvedOn != "2026-12-27" {
		t.Fatalf("resolution = %+v", r)
	}
	if r.NeedsEntitledConfirmation {
		t.Fatal("a quay change was marked for entitled confirmation")
	}
	if got := readFile(t, path); got != before {
		t.Fatalf("track without --write changed the file:\n%s", got)
	}
}

func TestCheckRHELChangeNeedsEntitledConfirmation(t *testing.T) {
	oldDigest := dg("rhel-old")
	newDigest := dg("rhel-new")
	repoPath := "/api/containers/v1/repositories/registry/registry.access.redhat.com/repository/rhel10/rhel-bootc/images"
	mux := http.NewServeMux()
	mux.HandleFunc(repoPath, func(w http.ResponseWriter, r *http.Request) {
		filter := r.URL.Query().Get("filter")
		makeRow := func(digest string) catalogImage {
			return exactCatalogImage("amd64", digest, dg("list"), true, catalogHost, "rhel10/rhel-bootc", "10.3")
		}
		var resp catalogResponse
		switch filter {
		case "repositories.tags.name==10.3":
			resp = catalogTagResponse(makeRow(newDigest))
		case "repositories.manifest_schema2_digest==" + oldDigest:
			resp = catalogTagResponse(makeRow(oldDigest))
		case "repositories.manifest_schema2_digest==" + newDigest:
			resp = catalogTagResponse(makeRow(newDigest))
		default:
			resp = catalogTagResponse()
		}
		_ = json.NewEncoder(w).Encode(resp)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}
	dir := t.TempDir()
	path := write(t, dir, "rhel.yaml", `apiVersion: core.deskos.org/v1alpha1
kind: Platform
metadata:
  name: rhel-demo
spec:
  bootc:
    image: registry.redhat.io/rhel10/rhel-bootc:10.3
    # 10.3 linux/amd64, resolved 2026-12-24, version 10.3.
    digest: `+oldDigest+`
`)
	results, err := Check([]string{path}, Options{
		Client: client,
		Fresh:  true,
		Now:    time.Date(2026, 12, 27, 0, 0, 0, 0, time.UTC),
		Images: []ImageRule{{Match: "registry.redhat.io/rhel10/rhel-bootc", Digest: "linux/amd64"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(results) != 1 || !results[0].Movable() {
		t.Fatalf("results = %+v", results)
	}
	r := results[0]
	if !r.NeedsEntitledConfirmation || r.LatestDigest != newDigest {
		t.Fatalf("RHEL change = %+v", r)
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
		DigestOK:           true,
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
		DigestOK:         true,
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

func TestApplyImagePreservesCRLFAndSpaces(t *testing.T) {
	oldDigest := dg("old")
	newDigest := dg("new")
	before := "kind: Platform\r\nspec:\r\n  bootc:\r\n    # Manual prose.\r\n    image:   quay.io/test/repo:10\r\n    # 10 index, resolved 2026-12-24.\r\n    digest:   " + oldDigest + "  # keep\r\n  distribution:\r\n    redistributable: true\r\n"
	path := write(t, t.TempDir(), "platform.yaml", before)
	pins, err := Find([]string{path})
	if err != nil || len(pins) != 1 {
		t.Fatalf("pins: %+v %v", pins, err)
	}
	r := Result{
		Pin:              pins[0],
		DigestOK:         true,
		LatestDigest:     newDigest,
		LatestDigestType: "index",
		ResolvedOn:       "2026-12-28",
	}
	if _, err := Apply([]Result{r}); err != nil {
		t.Fatal(err)
	}
	want := "kind: Platform\r\nspec:\r\n  bootc:\r\n    # Manual prose.\r\n    image:   quay.io/test/repo:10\r\n    # 10 index, resolved 2026-12-28.\r\n    digest:   " + newDigest + "  # keep\r\n  distribution:\r\n    redistributable: true\r\n"
	if got := readFile(t, path); got != want {
		t.Fatalf("CRLF or spaces changed\ngot:  %q\nwant: %q", got, want)
	}

	// Insertion with CRLF also uses CRLF for the generated line.
	before = "kind: Platform\r\nspec:\r\n  bootc:\r\n    image: quay.io/test/repo:10\r\n    digest: " + oldDigest + "\r\n"
	path = write(t, t.TempDir(), "platform.yaml", before)
	pins, err = Find([]string{path})
	if err != nil || len(pins) != 1 {
		t.Fatalf("pins: %+v %v", pins, err)
	}
	r.Pin = pins[0]
	if _, err := Apply([]Result{r}); err != nil {
		t.Fatal(err)
	}
	want = "kind: Platform\r\nspec:\r\n  bootc:\r\n    image: quay.io/test/repo:10\r\n    # 10 index, resolved 2026-12-28.\r\n    digest: " + newDigest + "\r\n"
	if got := readFile(t, path); got != want {
		t.Fatalf("CRLF insertion differs\ngot:  %q\nwant: %q", got, want)
	}
}

func TestApplyImageRejectsUnsupportedShapesWithoutWriting(t *testing.T) {
	oldDigest := dg("old")
	newDigest := dg("new")
	cases := []struct {
		name string
		body string
		want string
	}{
		{
			"flow bootc",
			"kind: Platform\nspec:\n  bootc: {image: quay.io/test/repo:10, digest: " + oldDigest + "}\n",
			"block mapping",
		},
		{
			"block scalar digest",
			"kind: Platform\nspec:\n  bootc:\n    image: quay.io/test/repo:10\n    digest: |\n      " + oldDigest + "\n",
			"plain scalar",
		},
		{
			"quoted digest",
			"kind: Platform\nspec:\n  bootc:\n    image: quay.io/test/repo:10\n    digest: \"" + oldDigest + "\"\n",
			"plain scalar",
		},
		{
			"block scalar image",
			"kind: Platform\nspec:\n  bootc:\n    image: |\n      quay.io/test/repo:10\n    digest: " + oldDigest + "\n",
			"plain scalar",
		},
		{
			"duplicate generated lines",
			"kind: Platform\nspec:\n  bootc:\n    image: quay.io/test/repo:10\n    # 10 index, resolved 2026-12-24.\n    # 10 index, resolved 2026-12-23.\n    digest: " + oldDigest + "\n",
			"duplicate generated",
		},
		{
			"displaced generated line",
			"kind: Platform\nspec:\n  bootc:\n    image: quay.io/test/repo:10\n    # 10 index, resolved 2026-12-24.\n    # Manual prose between marker and digest.\n    digest: " + oldDigest + "\n",
			"not immediately above digest",
		},
		{
			"displaced marker across outdented comment",
			"kind: Platform\nspec:\n  bootc:\n    image: quay.io/centos-bootc/centos-bootc:stream10\n  # Operator note\n    # stream10 index, resolved 2026-12-27, version 10.\n    # Manual note\n    digest: " + oldDigest + "\n",
			"not immediately above digest",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			path := write(t, t.TempDir(), "platform.yaml", tc.body)
			pins, err := Find([]string{path})
			if err != nil || len(pins) != 1 {
				t.Fatalf("pins: %+v %v", pins, err)
			}
			r := Result{
				Pin:              pins[0],
				DigestOK:         true,
				LatestDigest:     newDigest,
				LatestDigestType: "index",
				ResolvedOn:       "2026-12-28",
			}
			_, err = Apply([]Result{r})
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("error = %v, want %q", err, tc.want)
			}
			if got := readFile(t, path); got != tc.body {
				t.Fatalf("unsupported form changed the file:\n%s", got)
			}
		})
	}
}

func TestApplyImageRequiresVerifiedPin(t *testing.T) {
	oldDigest := dg("old")
	newDigest := dg("new")
	path := write(t, t.TempDir(), "platform.yaml", "kind: Platform\nspec:\n  bootc:\n    image: quay.io/test/repo:10\n    digest: "+oldDigest+"\n")
	pins, err := Find([]string{path})
	if err != nil || len(pins) != 1 {
		t.Fatalf("pins: %+v %v", pins, err)
	}
	before := readFile(t, path)
	r := Result{
		Pin:              pins[0],
		DigestOK:         false,
		LatestDigest:     newDigest,
		LatestDigestType: "index",
		ResolvedOn:       "2026-12-28",
	}
	moved, err := Apply([]Result{r})
	if err != nil {
		t.Fatal(err)
	}
	if moved != 0 {
		t.Fatalf("moved = %d, want 0", moved)
	}
	if got := readFile(t, path); got != before {
		t.Fatalf("unverified pin changed the file:\n%s", got)
	}
}

func TestApplyImageRejectsPinChangedOnSameLine(t *testing.T) {
	oldDigest := dg("old")
	newDigest := dg("new")
	onDisk := dg("on-disk")
	cases := []struct {
		name string
		body string
		orig string
		next string
		want string
	}{
		{
			"digest changed",
			"kind: Platform\nspec:\n  bootc:\n    image: quay.io/test/repo:10\n    digest: " + oldDigest + "\n",
			oldDigest,
			onDisk,
			"digest changed since it was verified",
		},
		{
			"image changed",
			"kind: Platform\nspec:\n  bootc:\n    image: quay.io/test/repo:10\n    digest: " + oldDigest + "\n",
			"quay.io/test/repo:10",
			"quay.io/test/repo:11",
			"image changed since it was verified",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			path := write(t, t.TempDir(), "platform.yaml", tc.body)
			pins, err := Find([]string{path})
			if err != nil || len(pins) != 1 {
				t.Fatalf("pins: %+v %v", pins, err)
			}
			changed := strings.Replace(tc.body, tc.orig, tc.next, 1)
			if err := os.WriteFile(path, []byte(changed), 0o644); err != nil {
				t.Fatal(err)
			}
			r := Result{
				Pin:              pins[0],
				DigestOK:         true,
				LatestDigest:     newDigest,
				LatestDigestType: "index",
				ResolvedOn:       "2026-12-28",
			}
			_, err = Apply([]Result{r})
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("error = %v, want %q", err, tc.want)
			}
			if got := readFile(t, path); got != changed {
				t.Fatalf("failed write changed the file:\n%s", got)
			}
		})
	}
}
