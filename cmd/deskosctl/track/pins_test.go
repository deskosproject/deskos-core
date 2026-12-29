package track

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestPinRecordsDecodeQuotedKeysIndentationCommentsAndDocuments(t *testing.T) {
	oldDigest := dg("platform")
	extSHA := sha("ext")
	artSHA := sha("artifact")
	path := write(t, t.TempDir(), "multi.yaml", `kind: Platform
metadata:
  name: demo
spec:
  bootc:
    image: quay.io/test/repo:10
    # 10 index, resolved 2026-12-24.
    digest: `+oldDigest+`
  gnome:
    extensions:
      -   name: dash
          "uuid": "dash@test"
          source:
            version: "111" # trailing
            url: https://example.test/dash.zip # trailing
            sha256: `+extSHA+` # trailing
---
kind: BinaryArtifact
metadata:
  name: tool
spec:
  version: "1.0" # trailing
  source:
    url: https://example.test/tool # trailing
    sha256: `+artSHA+` # trailing
`)
	pins, err := Find([]string{path})
	if err != nil {
		t.Fatal(err)
	}
	if len(pins) != 3 {
		t.Fatalf("got %d pins, want 3: %+v", len(pins), pins)
	}
	records := PinRecords(pins, []ImageRule{{Match: "quay.io/test/repo", Digest: "index"}})
	byName := map[string]PinRecord{}
	for _, record := range records {
		byName[record.Kind+":"+record.Name] = record
	}
	platform := byName["platform:demo"]
	if platform.Document != 0 || platform.DocumentKind != "Platform" || platform.DocumentName != "demo" ||
		platform.Image != "quay.io/test/repo:10" || platform.Digest != oldDigest ||
		platform.DigestType != "index" || platform.Entitled || platform.Lines.Image != 6 || platform.Lines.Digest != 8 {
		t.Fatalf("platform record = %+v", platform)
	}
	ext := byName["artifact:dash@test"]
	if ext.Document != 0 || ext.DocumentKind != "Platform" || ext.DocumentName != "demo" ||
		ext.Version != "111" || ext.URL != "https://example.test/dash.zip" || ext.SHA256 != extSHA ||
		ext.Lines.Version != 14 || ext.Lines.URL != 15 || ext.Lines.SHA256 != 16 {
		t.Fatalf("extension record = %+v", ext)
	}
	artifact := byName["artifact:tool"]
	if artifact.Document != 1 || artifact.DocumentKind != "BinaryArtifact" || artifact.DocumentName != "tool" ||
		artifact.Version != "1.0" || artifact.URL != "https://example.test/tool" || artifact.SHA256 != artSHA ||
		artifact.Lines.Version != 22 || artifact.Lines.URL != 24 || artifact.Lines.SHA256 != 25 {
		t.Fatalf("artifact record = %+v", artifact)
	}
	out := filepath.Join(t.TempDir(), "pins.json")
	if err := WritePinList(out, pins, []ImageRule{{Match: "quay.io/test/repo", Digest: "index"}}); err != nil {
		t.Fatal(err)
	}
	first, err := os.ReadFile(out)
	if err != nil {
		t.Fatal(err)
	}
	var decoded []PinRecord
	if err := json.Unmarshal(first, &decoded); err != nil {
		t.Fatal(err)
	}
	if len(decoded) != 3 {
		t.Fatalf("decoded %d records", len(decoded))
	}
	if err := WritePinList(out, pins, []ImageRule{{Match: "quay.io/test/repo", Digest: "index"}}); err != nil {
		t.Fatal(err)
	}
	second, err := os.ReadFile(out)
	if err != nil {
		t.Fatal(err)
	}
	if string(first) != string(second) {
		t.Fatalf("pin list is not deterministic:\n%s\n%s", first, second)
	}
}
