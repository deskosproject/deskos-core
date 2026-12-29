package track

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestApplyWithMovesRecordsEveryWrittenPinSortedAndDeterministic(t *testing.T) {
	oldDigest := dg("old-platform")
	newDigest := dg("new-platform")
	oldExtSHA := sha("old-ext")
	newExtSHA := sha("new-ext")
	oldArtSHA := sha("old-art")
	newArtSHA := sha("new-art")
	dir := t.TempDir()
	platformPath := write(t, dir, "platform.yaml", `kind: Platform
metadata:
  name: fedora-45
spec:
  bootc:
    image: quay.io/deskos/fedora-silverblue:45
    # 45 index, resolved 2026-12-27, version 1.
    digest: `+oldDigest+`
  gnome:
    extensions:
      - name: dash-to-dock
        uuid: dash-to-dock@micxgx.gmail.com
        source:
          version: "111"
          url: https://example.test/dash-to-dock-111.zip
          sha256: `+oldExtSHA+`
`)
	artifactPath := write(t, dir, "artifact.yaml", `kind: BinaryArtifact
metadata:
  name: deskos
spec:
  version: 0.27.0
  source:
    url: https://example.test/deskos-0.27.0
    sha256: `+oldArtSHA+`
`)
	pins, err := Find([]string{dir})
	if err != nil {
		t.Fatal(err)
	}
	if len(pins) != 3 {
		t.Fatalf("got %d pins, want 3: %+v", len(pins), pins)
	}
	var results []Result
	for _, p := range pins {
		switch p.Kind {
		case ImagePin:
			results = append(results, Result{
				Pin:                p,
				DigestOK:           true,
				LatestDigest:       newDigest,
				LatestDigestType:   "index",
				LatestVersionLabel: "45 (stable)",
				ResolvedOn:         "2026-12-28",
			})
		case ArtifactPin:
			if p.Name == "deskos" {
				results = append(results, Result{
					Pin:           p,
					LatestVersion: "0.28.0",
					LatestURL:     "https://example.test/deskos-0.28.0",
					LatestSHA256:  newArtSHA,
				})
			} else {
				results = append(results, Result{
					Pin:           p,
					LatestVersion: "112",
					LatestURL:     "https://example.test/dash-to-dock-112.zip",
					LatestSHA256:  newExtSHA,
				})
			}
		}
	}
	moved, moves, err := ApplyWithMoves(results)
	if err != nil {
		t.Fatal(err)
	}
	if moved != 3 || len(moves) != 3 {
		t.Fatalf("moved=%d moves=%+v", moved, moves)
	}
	wantKinds := []string{"artifact", "artifact", "platform"}
	for i, move := range moves {
		if move.Kind != wantKinds[i] {
			t.Fatalf("move %d = %+v, want kind %s", i, move, wantKinds[i])
		}
	}
	if moves[0].Name != "deskos" || moves[0].OldValue != "0.27.0" || moves[0].NewValue != "0.28.0" ||
		moves[0].OldURL != "https://example.test/deskos-0.27.0" || moves[0].NewURL != "https://example.test/deskos-0.28.0" ||
		moves[0].OldSHA256 != oldArtSHA || moves[0].NewSHA256 != newArtSHA {
		t.Fatalf("artifact move = %+v", moves[0])
	}
	if moves[1].Name != "dash-to-dock@micxgx.gmail.com" || moves[1].OldValue != "111" || moves[1].NewValue != "112" {
		t.Fatalf("extension move = %+v", moves[1])
	}
	if moves[2].Name != "fedora-45" || moves[2].Image != "quay.io/deskos/fedora-silverblue:45" ||
		moves[2].OldValue != oldDigest || moves[2].NewValue != newDigest || moves[2].DigestType != "index" ||
		moves[2].NeedsEntitledConfirmation {
		t.Fatalf("platform move = %+v", moves[2])
	}
	after := readFile(t, platformPath)
	if !strings.Contains(after, "# 45 index, resolved 2026-12-28, version 45 (stable).") {
		t.Fatalf("generated comment lacks the full version label:\n%s", after)
	}
	if !strings.Contains(readFile(t, artifactPath), newArtSHA) {
		t.Fatal("artifact sha256 was not written")
	}

	out := filepath.Join(t.TempDir(), "dir with space", "moves.json")
	if err := os.MkdirAll(filepath.Dir(out), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := WriteMoves(out, moves); err != nil {
		t.Fatal(err)
	}
	first, err := os.ReadFile(out)
	if err != nil {
		t.Fatal(err)
	}
	if err := WriteMoves(out, moves); err != nil {
		t.Fatal(err)
	}
	second, err := os.ReadFile(out)
	if err != nil {
		t.Fatal(err)
	}
	if string(first) != string(second) {
		t.Fatalf("moves JSON is not deterministic:\n%s\n%s", first, second)
	}
	if !strings.Contains(string(first), `"kind": "artifact"`) || !strings.Contains(string(first), `"needs_entitled_confirmation": false`) {
		t.Fatalf("unexpected moves JSON:\n%s", first)
	}
}

func TestApplyWithMovesRecordsEntitledPlatform(t *testing.T) {
	oldDigest := dg("rhel-old")
	newDigest := dg("rhel-new")
	path := write(t, t.TempDir(), "rhel.yaml", `kind: Platform
metadata:
  name: rhel-10
spec:
  bootc:
    image: registry.redhat.io/rhel10/rhel-bootc:10.3
    # 10.3 linux/amd64, resolved 2026-12-24, version 10.3.
    digest: `+oldDigest+`
`)
	pins, err := Find([]string{path})
	if err != nil || len(pins) != 1 {
		t.Fatalf("pins: %+v %v", pins, err)
	}
	r := Result{
		Pin:                       pins[0],
		DigestOK:                  true,
		LatestDigest:              newDigest,
		LatestDigestType:          "linux/amd64",
		LatestVersionLabel:        "10.3",
		ResolvedOn:                "2026-12-28",
		NeedsEntitledConfirmation: true,
	}
	_, moves, err := ApplyWithMoves([]Result{r})
	if err != nil {
		t.Fatal(err)
	}
	if len(moves) != 1 || moves[0].Kind != "platform" || moves[0].Name != "rhel-10" ||
		moves[0].Image != "registry.redhat.io/rhel10/rhel-bootc:10.3" ||
		moves[0].OldValue != oldDigest || moves[0].NewValue != newDigest ||
		moves[0].DigestType != "linux/amd64" || !moves[0].NeedsEntitledConfirmation {
		t.Fatalf("moves = %+v", moves)
	}
	if got := readFile(t, path); !strings.Contains(got, "version 10.3.") {
		t.Fatalf("unexpected file:\n%s", got)
	}
}
