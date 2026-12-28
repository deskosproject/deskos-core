package track

import (
	"encoding/json"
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

func serveManifest(mux *http.ServeMux, ref, contentType, body string) {
	digest := dg(body)
	mux.HandleFunc("/v2/test/repo/manifests/"+ref, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test-token" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", contentType)
		w.Header().Set("Docker-Content-Digest", digest)
		_, _ = w.Write([]byte(body))
	})
}

func serveConfig(mux *http.ServeMux, body string) {
	digest := dg(body)
	mux.HandleFunc("/v2/test/repo/blobs/"+digest, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test-token" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		_, _ = w.Write([]byte(body))
	})
}

func authHandler(mux *http.ServeMux) {
	mux.HandleFunc("/v2/auth", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("service") != "quay.io" || r.URL.Query().Get("scope") != "repository:test/repo:pull" {
			http.Error(w, "bad auth query", http.StatusBadRequest)
			return
		}
		_, _ = w.Write([]byte(`{"token":"test-token"}`))
	})
}

func TestResolveQuayIndexAndAMD64(t *testing.T) {
	configBody := `{"architecture":"amd64","os":"linux","config":{"Labels":{"org.opencontainers.image.version":"10.3.20261224.0"}}}`
	configDigest := dg(configBody)
	manifestBody := `{"mediaType":"` + ociManifestMediaType + `","config":{"digest":"` + configDigest + `"}}`
	amdDigest := dg(manifestBody)
	armDigest := dg("arm-manifest")
	indexBody := `{"mediaType":"` + ociIndexMediaType + `","manifests":[` +
		`{"digest":"` + amdDigest + `","platform":{"os":"linux","architecture":"amd64"}},` +
		`{"digest":"` + armDigest + `","platform":{"os":"linux","architecture":"arm64"}}]}`
	indexDigest := dg(indexBody)

	mux := http.NewServeMux()
	authHandler(mux)
	serveManifest(mux, "10", ociIndexMediaType, indexBody)
	serveManifest(mux, indexDigest, ociIndexMediaType, indexBody)
	serveManifest(mux, amdDigest, ociManifestMediaType, manifestBody)
	serveConfig(mux, configBody)
	srv := httptest.NewServer(mux)
	defer srv.Close()
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}

	got, err := resolveImage(client, "quay.io", "test/repo", "10", ImageRule{Match: "quay.io/test/repo", Digest: "index"})
	if err != nil {
		t.Fatal(err)
	}
	if got.Digest != indexDigest || got.Type != "index" || got.VersionLabel != "10.3.20261224.0" {
		t.Fatalf("index resolution = %+v", got)
	}

	got, err = resolveImage(client, "quay.io", "test/repo", "10", ImageRule{Match: "quay.io/test/repo", Digest: "linux/amd64"})
	if err != nil {
		t.Fatal(err)
	}
	if got.Digest != amdDigest || got.Type != "linux/amd64" || got.VersionLabel != "10.3.20261224.0" {
		t.Fatalf("amd64 resolution = %+v", got)
	}
}

type quayFixture struct {
	genericConfig   string
	genericManifest string
	genericDigest   string
	v2Config        string
	v2Manifest      string
	v2Digest        string
	armDigest       string
	indexBody       string
	indexDigest     string
}

func newQuayFixture(label string) quayFixture {
	f := quayFixture{}
	f.genericConfig = fmt.Sprintf(`{"architecture":"amd64","os":"linux","config":{"Labels":{"org.opencontainers.image.version":"%s-generic"}}}`, label)
	gc := dg(f.genericConfig)
	f.genericManifest = `{"mediaType":"` + ociManifestMediaType + `","config":{"digest":"` + gc + `"}}`
	f.genericDigest = dg(f.genericManifest)
	f.v2Config = fmt.Sprintf(`{"architecture":"amd64","os":"linux","config":{"Labels":{"org.opencontainers.image.version":"%s-v2"}}}`, label)
	vc := dg(f.v2Config)
	f.v2Manifest = `{"mediaType":"` + ociManifestMediaType + `","config":{"digest":"` + vc + `"}}`
	f.v2Digest = dg(f.v2Manifest)
	f.armDigest = dg(label + "-arm")
	f.indexBody = `{"mediaType":"` + ociIndexMediaType + `","manifests":[` +
		`{"digest":"` + f.genericDigest + `","platform":{"os":"linux","architecture":"amd64"}},` +
		`{"digest":"` + f.v2Digest + `","platform":{"os":"linux","architecture":"amd64","variant":"v2"}},` +
		`{"digest":"` + f.armDigest + `","platform":{"os":"linux","architecture":"arm64"}}]}`
	f.indexDigest = dg(f.indexBody)
	return f
}

func newVariantServer(t *testing.T, f quayFixture) *httptest.Server {
	t.Helper()
	mux := http.NewServeMux()
	authHandler(mux)
	serveManifest(mux, "10", ociIndexMediaType, f.indexBody)
	serveManifest(mux, f.indexDigest, ociIndexMediaType, f.indexBody)
	serveManifest(mux, f.genericDigest, ociManifestMediaType, f.genericManifest)
	serveManifest(mux, f.v2Digest, ociManifestMediaType, f.v2Manifest)
	serveConfig(mux, f.genericConfig)
	serveConfig(mux, f.v2Config)
	return httptest.NewServer(mux)
}

func TestQuayVariantSelectionAndAmbiguity(t *testing.T) {
	f := newQuayFixture("10")
	reversed := f
	reversed.indexBody = `{"mediaType":"` + ociIndexMediaType + `","manifests":[` +
		`{"digest":"` + f.armDigest + `","platform":{"os":"linux","architecture":"arm64"}},` +
		`{"digest":"` + f.v2Digest + `","platform":{"os":"linux","architecture":"amd64","variant":"v2"}},` +
		`{"digest":"` + f.genericDigest + `","platform":{"os":"linux","architecture":"amd64"}}]}`
	reversed.indexDigest = dg(reversed.indexBody)

	for _, tc := range []struct {
		name  string
		body  string
		rules []ImageRule
		want  string
		label string
	}{
		{"generic order one", f.indexBody, []ImageRule{{Match: "quay.io/test/repo", Digest: "linux/amd64"}}, f.genericDigest, "10-generic"},
		{"generic order reversed", reversed.indexBody, []ImageRule{{Match: "quay.io/test/repo", Digest: "linux/amd64"}}, f.genericDigest, "10-generic"},
		{"v2 variant", f.indexBody, []ImageRule{{Match: "quay.io/test/repo", Digest: "linux/amd64", Variant: "v2"}}, f.v2Digest, "10-v2"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mux := http.NewServeMux()
			authHandler(mux)
			serveManifest(mux, "10", ociIndexMediaType, tc.body)
			serveManifest(mux, dg(tc.body), ociIndexMediaType, tc.body)
			serveManifest(mux, f.genericDigest, ociManifestMediaType, f.genericManifest)
			serveManifest(mux, f.v2Digest, ociManifestMediaType, f.v2Manifest)
			serveConfig(mux, f.genericConfig)
			serveConfig(mux, f.v2Config)
			srv := httptest.NewServer(mux)
			defer srv.Close()
			client := &http.Client{Transport: hostRewrite{to: srv.URL}}
			got, err := resolveImage(client, "quay.io", "test/repo", "10", tc.rules[0])
			if err != nil {
				t.Fatal(err)
			}
			if got.Digest != tc.want || got.VersionLabel != tc.label {
				t.Fatalf("resolution = %+v", got)
			}
		})
	}

	t.Run("index label uses generic descriptor in both orders", func(t *testing.T) {
		for _, body := range []string{f.indexBody, reversed.indexBody} {
			mux := http.NewServeMux()
			authHandler(mux)
			serveManifest(mux, "10", ociIndexMediaType, body)
			serveManifest(mux, dg(body), ociIndexMediaType, body)
			serveManifest(mux, f.genericDigest, ociManifestMediaType, f.genericManifest)
			serveManifest(mux, f.v2Digest, ociManifestMediaType, f.v2Manifest)
			serveConfig(mux, f.genericConfig)
			serveConfig(mux, f.v2Config)
			srv := httptest.NewServer(mux)
			client := &http.Client{Transport: hostRewrite{to: srv.URL}}
			got, err := resolveImage(client, "quay.io", "test/repo", "10", ImageRule{Match: "quay.io/test/repo", Digest: "index"})
			srv.Close()
			if err != nil {
				t.Fatal(err)
			}
			if got.Digest != dg(body) || got.VersionLabel != "10-generic" {
				t.Fatalf("index resolution = %+v", got)
			}
		}
	})

	t.Run("ambiguous unvaried descriptors", func(t *testing.T) {
		body := `{"mediaType":"` + ociIndexMediaType + `","manifests":[` +
			`{"digest":"` + f.genericDigest + `","platform":{"os":"linux","architecture":"amd64"}},` +
			`{"digest":"` + f.v2Digest + `","platform":{"os":"linux","architecture":"amd64"}}]}`
		mux := http.NewServeMux()
		authHandler(mux)
		serveManifest(mux, "10", ociIndexMediaType, body)
		srv := httptest.NewServer(mux)
		defer srv.Close()
		client := &http.Client{Transport: hostRewrite{to: srv.URL}}
		_, err := resolveImage(client, "quay.io", "test/repo", "10", ImageRule{Match: "quay.io/test/repo", Digest: "linux/amd64"})
		if err == nil || !strings.Contains(err.Error(), "ambiguous") {
			t.Fatalf("error = %v", err)
		}
	})

	t.Run("only variant has no unvaried descriptor", func(t *testing.T) {
		body := `{"mediaType":"` + ociIndexMediaType + `","manifests":[` +
			`{"digest":"` + f.v2Digest + `","platform":{"os":"linux","architecture":"amd64","variant":"v2"}}]}`
		mux := http.NewServeMux()
		authHandler(mux)
		serveManifest(mux, "10", ociIndexMediaType, body)
		srv := httptest.NewServer(mux)
		defer srv.Close()
		client := &http.Client{Transport: hostRewrite{to: srv.URL}}
		_, err := resolveImage(client, "quay.io", "test/repo", "10", ImageRule{Match: "quay.io/test/repo", Digest: "index"})
		if err == nil || !strings.Contains(err.Error(), "without a variant") {
			t.Fatalf("error = %v", err)
		}
	})
}

func TestQuayManifestAndConfigFailures(t *testing.T) {
	validConfig := `{"architecture":"amd64","os":"linux","config":{"Labels":{}}}`
	validConfigDigest := dg(validConfig)
	validManifest := `{"mediaType":"` + ociManifestMediaType + `","config":{"digest":"` + validConfigDigest + `"}}`
	validManifestDigest := dg(validManifest)
	validIndex := `{"mediaType":"` + ociIndexMediaType + `","manifests":[` +
		`{"digest":"` + dg(dg("unused")) + `","platform":{"os":"linux","architecture":"amd64"}}]}`

	cases := []struct {
		name string
		body func(t *testing.T)
	}{
		{"header mismatch", func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/v2/auth" {
					_, _ = w.Write([]byte(`{"token":"test-token"}`))
					return
				}
				w.Header().Set("Content-Type", ociIndexMediaType)
				w.Header().Set("Docker-Content-Digest", dg("wrong"))
				_, _ = w.Write([]byte(validIndex))
			}))
			defer srv.Close()
			_, err := resolveImage(&http.Client{Transport: hostRewrite{to: srv.URL}}, "quay.io", "test/repo", "10", ImageRule{Digest: "index"})
			if err == nil || !strings.Contains(err.Error(), "header digest") {
				t.Fatalf("error = %v", err)
			}
		}},
		{"unknown media type", func(t *testing.T) {
			body := `{"mediaType":"text/plain"}`
			mux := http.NewServeMux()
			authHandler(mux)
			serveManifest(mux, "10", "text/plain", body)
			srv := httptest.NewServer(mux)
			defer srv.Close()
			_, err := resolveImage(&http.Client{Transport: hostRewrite{to: srv.URL}}, "quay.io", "test/repo", "10", ImageRule{Digest: "index"})
			if err == nil || !strings.Contains(err.Error(), "unrecognized") {
				t.Fatalf("error = %v", err)
			}
		}},
		{"empty object", func(t *testing.T) {
			mux := http.NewServeMux()
			authHandler(mux)
			serveManifest(mux, "10", ociIndexMediaType, `{}`)
			srv := httptest.NewServer(mux)
			defer srv.Close()
			_, err := resolveImage(&http.Client{Transport: hostRewrite{to: srv.URL}}, "quay.io", "test/repo", "10", ImageRule{Digest: "index"})
			if err == nil {
				t.Fatal("empty JSON object passed the existence check")
			}
		}},
		{"empty index", func(t *testing.T) {
			body := `{"mediaType":"` + ociIndexMediaType + `","manifests":[]}`
			mux := http.NewServeMux()
			authHandler(mux)
			serveManifest(mux, "10", ociIndexMediaType, body)
			srv := httptest.NewServer(mux)
			defer srv.Close()
			_, err := resolveImage(&http.Client{Transport: hostRewrite{to: srv.URL}}, "quay.io", "test/repo", "10", ImageRule{Digest: "index"})
			if err == nil || !strings.Contains(err.Error(), "no manifests") {
				t.Fatalf("error = %v", err)
			}
		}},
		{"oversized body", func(t *testing.T) {
			body := strings.Repeat("a", maxManifestBytes+1)
			mux := http.NewServeMux()
			authHandler(mux)
			serveManifest(mux, "10", ociIndexMediaType, body)
			srv := httptest.NewServer(mux)
			defer srv.Close()
			_, err := resolveImage(&http.Client{Transport: hostRewrite{to: srv.URL}}, "quay.io", "test/repo", "10", ImageRule{Digest: "index"})
			if err == nil || !strings.Contains(err.Error(), "exceeds") {
				t.Fatalf("error = %v", err)
			}
		}},
		{"requested digest mismatch", func(t *testing.T) {
			body := `{"mediaType":"` + ociManifestMediaType + `","config":{"digest":"` + validConfigDigest + `"}}`
			mux := http.NewServeMux()
			authHandler(mux)
			wrong := dg("other")
			mux.HandleFunc("/v2/test/repo/manifests/"+wrong, func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", ociManifestMediaType)
				w.Header().Set("Docker-Content-Digest", dg(body))
				_, _ = w.Write([]byte(body))
			})
			srv := httptest.NewServer(mux)
			defer srv.Close()
			_, err := verifyQuayDigest(&http.Client{Transport: hostRewrite{to: srv.URL}}, "test/repo", wrong)
			if err == nil || !strings.Contains(err.Error(), "requested digest") {
				t.Fatalf("error = %v", err)
			}
		}},
		{"invalid descriptor digest", func(t *testing.T) {
			body := `{"mediaType":"` + ociIndexMediaType + `","manifests":[{"digest":"bad","platform":{"os":"linux","architecture":"amd64"}}]}`
			mux := http.NewServeMux()
			authHandler(mux)
			serveManifest(mux, "10", ociIndexMediaType, body)
			srv := httptest.NewServer(mux)
			defer srv.Close()
			_, err := resolveImage(&http.Client{Transport: hostRewrite{to: srv.URL}}, "quay.io", "test/repo", "10", ImageRule{Digest: "index"})
			if err == nil || !strings.Contains(err.Error(), "invalid manifest digest") {
				t.Fatalf("error = %v", err)
			}
		}},
		{"child mismatch", func(t *testing.T) {
			child := validManifest
			childDigest := dg(child)
			index := `{"mediaType":"` + ociIndexMediaType + `","manifests":[` +
				`{"digest":"` + childDigest + `","platform":{"os":"linux","architecture":"amd64"}}]}`
			mux := http.NewServeMux()
			authHandler(mux)
			serveManifest(mux, "10", ociIndexMediaType, index)
			serveManifest(mux, childDigest, ociManifestMediaType, validManifest+" ")
			srv := httptest.NewServer(mux)
			defer srv.Close()
			_, err := resolveImage(&http.Client{Transport: hostRewrite{to: srv.URL}}, "quay.io", "test/repo", "10", ImageRule{Digest: "index"})
			if err == nil || !strings.Contains(err.Error(), "requested digest") {
				t.Fatalf("error = %v", err)
			}
		}},
		{"config failure", func(t *testing.T) {
			index := `{"mediaType":"` + ociIndexMediaType + `","manifests":[` +
				`{"digest":"` + validManifestDigest + `","platform":{"os":"linux","architecture":"amd64"}}]}`
			mux := http.NewServeMux()
			authHandler(mux)
			serveManifest(mux, "10", ociIndexMediaType, index)
			serveManifest(mux, validManifestDigest, ociManifestMediaType, validManifest)
			srv := httptest.NewServer(mux)
			defer srv.Close()
			_, err := resolveImage(&http.Client{Transport: hostRewrite{to: srv.URL}}, "quay.io", "test/repo", "10", ImageRule{Digest: "index"})
			if err == nil || !strings.Contains(err.Error(), "blobs") {
				t.Fatalf("error = %v", err)
			}
		}},
	}
	for _, tc := range cases {
		t.Run(tc.name, tc.body)
	}
}

func TestQuayConfigPlatformAndOptionalLabel(t *testing.T) {
	for _, tc := range []struct {
		name    string
		config  string
		wantErr string
	}{
		{"missing label is allowed", `{"architecture":"amd64","os":"linux"}`, ""},
		{"wrong OS", `{"architecture":"amd64","os":"windows"}`, "not linux/amd64"},
		{"missing architecture", `{"os":"linux"}`, "not linux/amd64"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			configDigest := dg(tc.config)
			manifest := `{"mediaType":"` + ociManifestMediaType + `","config":{"digest":"` + configDigest + `"}}`
			manifestDigest := dg(manifest)
			mux := http.NewServeMux()
			authHandler(mux)
			serveManifest(mux, "10", ociManifestMediaType, manifest)
			serveManifest(mux, manifestDigest, ociManifestMediaType, manifest)
			serveConfig(mux, tc.config)
			srv := httptest.NewServer(mux)
			defer srv.Close()
			got, err := resolveImage(&http.Client{Transport: hostRewrite{to: srv.URL}}, "quay.io", "test/repo", "10", ImageRule{Digest: "linux/amd64"})
			if tc.wantErr != "" {
				if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
					t.Fatalf("error = %v", err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if got.Digest != manifestDigest || got.VersionLabel != "" {
				t.Fatalf("resolution = %+v", got)
			}
		})
	}
}

func TestResolveRHELCatalog(t *testing.T) {
	rhelAmd := dg("rhel-amd64")
	rhelIndex := dg("rhel-index")
	rhelArm := dg("rhel-arm64")
	catalogPath := "/api/containers/v1/repositories/registry/registry.access.redhat.com/repository/rhel10/rhel-bootc/images"
	exactRepo := func(arch, schema2, list string, tags ...string) catalogImage {
		var ts []catalogTag
		for _, tag := range tags {
			ts = append(ts, catalogTag{Name: tag})
		}
		return catalogImage{
			Architecture: arch,
			Repositories: []catalogRepo{{
				Registry:              catalogHost,
				Repository:            "rhel10/rhel-bootc",
				Published:             true,
				ManifestSchema2Digest: schema2,
				ManifestListDigest:    list,
				Tags:                  ts,
			}},
			ParsedData: catalogParsedData{Labels: []catalogLabel{{Name: "org.opencontainers.image.version", Value: "10.3"}}},
		}
	}
	mux := http.NewServeMux()
	mux.HandleFunc(catalogPath, func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		if q.Get("page") != "" && q.Get("page") != "0" {
			_, _ = w.Write([]byte(`{"data":[],"page":1,"page_size":100,"total":0}`))
			return
		}
		filter := q.Get("filter")
		var resp catalogResponse
		switch filter {
		case "repositories.tags.name==10.3":
			resp = catalogResponse{Data: []catalogImage{exactRepo("amd64", rhelAmd, rhelIndex, "10.3"), exactRepo("arm64", rhelArm, rhelIndex, "10.3")}, Page: 0, PageSize: 100, Total: 2}
		case "repositories.tags.name==10.4":
			img := exactRepo("amd64", "", rhelIndex, "10.4")
			resp = catalogResponse{Data: []catalogImage{img}, Page: 0, PageSize: 100, Total: 1}
		case "repositories.manifest_schema2_digest==" + rhelAmd, "repositories.manifest_list_digest==" + rhelIndex:
			img := exactRepo("amd64", rhelAmd, rhelIndex, "10.3")
			resp = catalogResponse{Data: []catalogImage{img}, Page: 0, PageSize: 100, Total: 1}
		default:
			resp = catalogResponse{Page: 0, PageSize: 100, Total: 0}
		}
		_ = json.NewEncoder(w).Encode(resp)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}

	got, err := resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", ImageRule{Digest: "linux/amd64"})
	if err != nil {
		t.Fatal(err)
	}
	if got.Digest != rhelAmd || got.Type != "linux/amd64" || got.VersionLabel != "10.3" {
		t.Fatalf("RHEL amd64 resolution = %+v", got)
	}
	got, err = resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", ImageRule{Digest: "index"})
	if err != nil {
		t.Fatal(err)
	}
	if got.Digest != rhelIndex || got.Type != "index" {
		t.Fatalf("RHEL index resolution = %+v", got)
	}
	_, err = resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.4", ImageRule{Digest: "linux/amd64"})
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

func catalogTestClient(t *testing.T, handler func(w http.ResponseWriter, r *http.Request)) (*http.Client, func()) {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(handler))
	return &http.Client{Transport: hostRewrite{to: srv.URL}}, srv.Close
}

func exactCatalogImage(arch, schema2, list string, published bool, registry, repo string, tags ...string) catalogImage {
	var ts []catalogTag
	for _, tag := range tags {
		ts = append(ts, catalogTag{Name: tag})
	}
	return catalogImage{
		Architecture: arch,
		Repositories: []catalogRepo{{
			Registry:              registry,
			Repository:            repo,
			Published:             published,
			ManifestSchema2Digest: schema2,
			ManifestListDigest:    list,
			Tags:                  ts,
		}},
		ParsedData: catalogParsedData{Labels: []catalogLabel{{Name: "org.opencontainers.image.version", Value: "10.3"}}},
	}
}

func catalogTagResponse(rows ...catalogImage) catalogResponse {
	return catalogResponse{Data: rows, Page: 0, PageSize: 100, Total: len(rows)}
}

func TestRHELCatalogRowsAndFailures(t *testing.T) {
	amdA := dg("rhel-a")
	amdB := dg("rhel-b")
	list := dg("rhel-list")

	runResolve := func(t *testing.T, rows ...catalogImage) (imageInfo, error) {
		t.Helper()
		client, closeFn := catalogTestClient(t, func(w http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(w).Encode(catalogTagResponse(rows...))
		})
		defer closeFn()
		return resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", ImageRule{Digest: "linux/amd64"})
	}

	t.Run("reversed rows agree", func(t *testing.T) {
		a := exactCatalogImage("amd64", amdA, list, true, catalogHost, "rhel10/rhel-bootc", "10.3")
		b := exactCatalogImage("arm64", dg("arm"), list, true, catalogHost, "rhel10/rhel-bootc", "10.3")
		first, err := runResolve(t, a, b)
		if err != nil {
			t.Fatal(err)
		}
		second, err := runResolve(t, b, a)
		if err != nil {
			t.Fatal(err)
		}
		if first.Digest != amdA || second.Digest != amdA || first.VersionLabel != second.VersionLabel {
			t.Fatalf("order changed result: %+v vs %+v", first, second)
		}
	})

	for _, tc := range []struct {
		name string
		row  catalogImage
		want string
	}{
		{"missing repository", exactCatalogImage("amd64", amdA, list, true, catalogHost, "", "10.3"), "no published linux/amd64"},
		{"missing registry", exactCatalogImage("amd64", amdA, list, true, "", "rhel10/rhel-bootc", "10.3"), "no published linux/amd64"},
		{"missing tag", exactCatalogImage("amd64", amdA, list, true, catalogHost, "rhel10/rhel-bootc"), "no published linux/amd64"},
		{"unpublished", exactCatalogImage("amd64", amdA, list, false, catalogHost, "rhel10/rhel-bootc", "10.3"), "no published linux/amd64"},
		{"cross repository", exactCatalogImage("amd64", amdA, list, true, catalogHost, "rhel9/rhel-bootc", "10.3"), "no published linux/amd64"},
		{"wrong registry", exactCatalogImage("amd64", amdA, list, true, "registry.redhat.io", "rhel10/rhel-bootc", "10.3"), "no published linux/amd64"},
		{"invalid digest", exactCatalogImage("amd64", "not-a-digest", list, true, catalogHost, "rhel10/rhel-bootc", "10.3"), "invalid linux/amd64 digest"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := runResolve(t, tc.row)
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("error = %v, want %q", err, tc.want)
			}
		})
	}

	t.Run("conflicting digests", func(t *testing.T) {
		a := exactCatalogImage("amd64", amdA, list, true, catalogHost, "rhel10/rhel-bootc", "10.3")
		b := exactCatalogImage("amd64", amdB, list, true, catalogHost, "rhel10/rhel-bootc", "10.3")
		_, err := runResolve(t, a, b)
		if err == nil || !strings.Contains(err.Error(), "conflicting") {
			t.Fatalf("error = %v", err)
		}
	})

	t.Run("incomplete pages", func(t *testing.T) {
		client, closeFn := catalogTestClient(t, func(w http.ResponseWriter, r *http.Request) {
			page := r.URL.Query().Get("page")
			if page == "0" {
				_ = json.NewEncoder(w).Encode(catalogResponse{
					Data:     []catalogImage{exactCatalogImage("amd64", amdA, list, true, catalogHost, "rhel10/rhel-bootc", "10.3")},
					Page:     0,
					PageSize: 100,
					Total:    2,
				})
				return
			}
			_ = json.NewEncoder(w).Encode(catalogResponse{Page: 1, PageSize: 100, Total: 2})
		})
		defer closeFn()
		_, err := resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", ImageRule{Digest: "linux/amd64"})
		if err == nil || !strings.Contains(err.Error(), "incomplete") {
			t.Fatalf("error = %v", err)
		}
	})

	t.Run("duplicate across pages deduplicates", func(t *testing.T) {
		row := exactCatalogImage("amd64", amdA, list, true, catalogHost, "rhel10/rhel-bootc", "10.3")
		client, closeFn := catalogTestClient(t, func(w http.ResponseWriter, r *http.Request) {
			page := r.URL.Query().Get("page")
			if page == "0" {
				_ = json.NewEncoder(w).Encode(catalogResponse{Data: []catalogImage{row}, Page: 0, PageSize: 1, Total: 2})
				return
			}
			_ = json.NewEncoder(w).Encode(catalogResponse{Data: []catalogImage{row}, Page: 1, PageSize: 1, Total: 2})
		})
		defer closeFn()
		got, err := resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", ImageRule{Digest: "linux/amd64"})
		if err != nil || got.Digest != amdA {
			t.Fatalf("resolution = %+v, %v", got, err)
		}
	})

	t.Run("conflicting digest across pages", func(t *testing.T) {
		a := exactCatalogImage("amd64", amdA, list, true, catalogHost, "rhel10/rhel-bootc", "10.3")
		b := exactCatalogImage("amd64", amdB, list, true, catalogHost, "rhel10/rhel-bootc", "10.3")
		client, closeFn := catalogTestClient(t, func(w http.ResponseWriter, r *http.Request) {
			page := r.URL.Query().Get("page")
			if page == "0" {
				_ = json.NewEncoder(w).Encode(catalogResponse{Data: []catalogImage{a}, Page: 0, PageSize: 1, Total: 2})
				return
			}
			_ = json.NewEncoder(w).Encode(catalogResponse{Data: []catalogImage{b}, Page: 1, PageSize: 1, Total: 2})
		})
		defer closeFn()
		_, err := resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", ImageRule{Digest: "linux/amd64"})
		if err == nil || !strings.Contains(err.Error(), "conflicting") {
			t.Fatalf("error = %v", err)
		}
	})

	t.Run("verification requires exact published repository", func(t *testing.T) {
		for _, tc := range []struct {
			name string
			row  catalogImage
		}{
			{"wrong repo", exactCatalogImage("amd64", amdA, list, true, catalogHost, "rhel9/rhel-bootc")},
			{"unpublished", exactCatalogImage("amd64", amdA, list, false, catalogHost, "rhel10/rhel-bootc")},
			{"wrong registry", exactCatalogImage("amd64", amdA, list, true, "registry.redhat.io", "rhel10/rhel-bootc")},
		} {
			t.Run(tc.name, func(t *testing.T) {
				client, closeFn := catalogTestClient(t, func(w http.ResponseWriter, r *http.Request) {
					_ = json.NewEncoder(w).Encode(catalogTagResponse(tc.row))
				})
				defer closeFn()
				ok, err := verifyRHELDigest(client, "rhel10/rhel-bootc", amdA)
				if err == nil || ok {
					t.Fatalf("verify = %v, %v", ok, err)
				}
			})
		}
	})
}

func TestRHELCatalogPaginationMetadata(t *testing.T) {
	amdA := dg("rhel-a")
	list := dg("rhel-list")
	row := exactCatalogImage("amd64", amdA, list, true, catalogHost, "rhel10/rhel-bootc", "10.3")

	t.Run("omitted total", func(t *testing.T) {
		client, closeFn := catalogTestClient(t, func(w http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(w).Encode(map[string]any{"data": []catalogImage{row}, "page": 0, "page_size": 100})
		})
		defer closeFn()
		_, err := resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", ImageRule{Digest: "linux/amd64"})
		if err == nil || !strings.Contains(err.Error(), "metadata") {
			t.Fatalf("error = %v", err)
		}
	})

	t.Run("shrinking total", func(t *testing.T) {
		client, closeFn := catalogTestClient(t, func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Query().Get("page") == "0" {
				_ = json.NewEncoder(w).Encode(catalogResponse{Data: []catalogImage{row}, Page: 0, PageSize: 1, Total: 2})
				return
			}
			_ = json.NewEncoder(w).Encode(catalogResponse{Page: 1, PageSize: 1, Total: 1})
		})
		defer closeFn()
		_, err := resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", ImageRule{Digest: "linux/amd64"})
		if err == nil || !strings.Contains(err.Error(), "total changed") {
			t.Fatalf("error = %v", err)
		}
	})

	t.Run("excess rows", func(t *testing.T) {
		client, closeFn := catalogTestClient(t, func(w http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(w).Encode(catalogResponse{Data: []catalogImage{row, row}, Page: 0, PageSize: 100, Total: 1})
		})
		defer closeFn()
		_, err := resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", ImageRule{Digest: "linux/amd64"})
		if err == nil || !strings.Contains(err.Error(), "more rows than total") {
			t.Fatalf("error = %v", err)
		}
	})

	t.Run("rows exceed page size", func(t *testing.T) {
		client, closeFn := catalogTestClient(t, func(w http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(w).Encode(catalogResponse{Data: []catalogImage{row, row}, Page: 0, PageSize: 1, Total: 2})
		})
		defer closeFn()
		_, err := resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", ImageRule{Digest: "linux/amd64"})
		if err == nil || !strings.Contains(err.Error(), "page_size") {
			t.Fatalf("error = %v", err)
		}
	})

	t.Run("short intermediate page", func(t *testing.T) {
		client, closeFn := catalogTestClient(t, func(w http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(w).Encode(catalogResponse{Data: []catalogImage{row}, Page: 0, PageSize: 2, Total: 2})
		})
		defer closeFn()
		_, err := resolveImage(client, "registry.redhat.io", "rhel10/rhel-bootc", "10.3", ImageRule{Digest: "linux/amd64"})
		if err == nil || !strings.Contains(err.Error(), "incomplete") {
			t.Fatalf("error = %v", err)
		}
	})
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
    variant: v2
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
	if rule, ok := imageRuleFor(cfg.Images, "registry.redhat.io/rhel10/rhel-bootc:10.3"); !ok || rule.Variant != "v2" {
		t.Fatalf("variant rule = %+v %v", rule, ok)
	}
	if _, ok := imageRuleFor(cfg.Images, "quay.io/other/repo:1"); ok {
		t.Fatal("an image rule matched another repository")
	}

	for _, tc := range []struct {
		name string
		yaml string
		want string
	}{
		{
			"unknown digest",
			`images:
  - match: quay.io/o/r
    digest: linux/arm64
`,
			"unknown digest",
		},
		{
			"invalid variant",
			`images:
  - match: quay.io/o/r
    digest: linux/amd64
    variant: "v 2"
`,
			"invalid variant",
		},
		{
			"conflicting normalized rules",
			`images:
  - match: quay.io/o/r/
    digest: index
  - match: quay.io/o/r
    digest: linux/amd64
`,
			"conflict",
		},
		{
			"conflicting variants",
			`images:
  - match: quay.io/o/r
    digest: linux/amd64
    variant: v2
  - match: quay.io/o/r/
    digest: linux/amd64
    variant: v3
`,
			"conflict",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := write(t, t.TempDir(), "bad.yaml", tc.yaml)
			if _, err := LoadConfig(p); err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("error = %v, want %q", err, tc.want)
			}
		})
	}
}

func TestCheckStopOnFailedPin(t *testing.T) {
	// A failed pin verification must not resolve the tag or become movable.
	configBody := `{"architecture":"amd64","os":"linux","config":{"Labels":{"version":"x"}}}`
	configDigest := dg(configBody)
	manifestBody := `{"mediaType":"` + ociManifestMediaType + `","config":{"digest":"` + configDigest + `"}}`
	amdDigest := dg(manifestBody)
	indexBody := `{"mediaType":"` + ociIndexMediaType + `","manifests":[` +
		`{"digest":"` + amdDigest + `","platform":{"os":"linux","architecture":"amd64"}}]}`
	indexDigest := dg(indexBody)
	mux := http.NewServeMux()
	authHandler(mux)
	serveManifest(mux, "10", ociIndexMediaType, indexBody)
	serveManifest(mux, indexDigest, ociIndexMediaType, indexBody)
	srv := httptest.NewServer(mux)
	defer srv.Close()
	client := &http.Client{Transport: hostRewrite{to: srv.URL}}
	path := platformFileWithDigest(t, dg("missing"))
	results, err := Check([]string{path}, Options{
		Client: client,
		Fresh:  true,
		Now:    time.Date(2026, 12, 27, 0, 0, 0, 0, time.UTC),
		Images: []ImageRule{{Match: "quay.io/test/repo", Digest: "index"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	if results[0].DigestOK || results[0].DigestErr == nil {
		t.Fatalf("missing pin result = %+v", results[0])
	}
	if results[0].LatestDigest != "" || results[0].Movable() {
		t.Fatalf("failed pin resolved a candidate: %+v", results[0])
	}
}

func platformFileWithDigest(t *testing.T, digest string) string {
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
