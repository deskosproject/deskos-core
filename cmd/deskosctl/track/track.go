// Package track finds the checksum-pinned resources in a tree and checks them
// against upstream. It lives beside the command, not under internal/: the
// compiler and its packages must not be able to reach the network, and this is
// a maintenance tool. The compiler never calls it, and nothing it does may
// change a Plan by itself — a person reviews what it reports and moves the pins.
package track

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"go.yaml.in/yaml/v4"
)

// scalar is where a pinned value lives and how it was written.
type scalar struct {
	line  int
	style yaml.Style
}

type fileLine struct {
	body string
	eol  string
}

// PinKind tells a checksum-pinned artifact from a Platform image pin.
type PinKind int

const (
	// ArtifactPin is a BinaryArtifact or GNOME extension source.
	ArtifactPin PinKind = iota
	// ImagePin is a Platform spec.bootc image and digest.
	ImagePin
)

// Pin is one checksum-pinned upstream artifact or Platform image pin.
type Pin struct {
	File         string
	Kind         PinKind
	Name         string
	Document     int
	DocumentKind string
	DocumentName string
	Version      string
	URL          string
	SHA256       string
	Image        string
	Tag          string
	Digest       string

	version, source, digest, imageScalar scalar
}

// PinLines records the source line of each decoded scalar of a pin.
type PinLines struct {
	Image   int `json:"image,omitempty"`
	Digest  int `json:"digest,omitempty"`
	Version int `json:"version,omitempty"`
	URL     int `json:"url,omitempty"`
	SHA256  int `json:"sha256,omitempty"`
}

// PinRecord is the machine-readable view of one pin returned by Find.
type PinRecord struct {
	File         string   `json:"file"`
	Kind         string   `json:"kind"`
	Name         string   `json:"name"`
	Document     int      `json:"document"`
	DocumentKind string   `json:"document_kind"`
	DocumentName string   `json:"document_name"`
	Image        string   `json:"image,omitempty"`
	URL          string   `json:"url,omitempty"`
	Digest       string   `json:"digest,omitempty"`
	Version      string   `json:"version,omitempty"`
	SHA256       string   `json:"sha256,omitempty"`
	DigestType   string   `json:"digest_type,omitempty"`
	Entitled     bool     `json:"entitled"`
	Lines        PinLines `json:"lines"`
}

// PinRecords returns the deterministic machine-readable records for pins.
func PinRecords(pins []Pin, images []ImageRule) []PinRecord {
	records := make([]PinRecord, 0, len(pins))
	for _, p := range pins {
		record := PinRecord{
			File:         p.File,
			Name:         p.Name,
			Document:     p.Document,
			DocumentKind: p.DocumentKind,
			DocumentName: p.DocumentName,
		}
		if p.Kind == ImagePin {
			record.Kind = "platform"
			record.Image = p.Image
			record.Digest = p.Digest
			record.Lines.Image = p.imageScalar.line
			record.Lines.Digest = p.digest.line
			if rule, ok := imageRuleFor(images, p.Image); ok {
				record.DigestType = rule.Digest
			}
			if host, _, _, err := splitImageRef(p.Image); err == nil && host == rhelHost {
				record.Entitled = true
			}
		} else {
			record.Kind = "artifact"
			record.Version = p.Version
			record.URL = p.URL
			record.SHA256 = p.SHA256
			record.Lines.Version = p.version.line
			record.Lines.URL = p.source.line
			record.Lines.SHA256 = p.digest.line
		}
		records = append(records, record)
	}
	sort.SliceStable(records, func(i, j int) bool {
		a, b := records[i], records[j]
		if a.File != b.File {
			return a.File < b.File
		}
		if a.Document != b.Document {
			return a.Document < b.Document
		}
		if a.Kind != b.Kind {
			return a.Kind < b.Kind
		}
		if a.Name != b.Name {
			return a.Name < b.Name
		}
		if a.Image != b.Image {
			return a.Image < b.Image
		}
		return a.URL < b.URL
	})
	return records
}

// WritePinList writes the deterministic JSON list of pins to w.
func WritePinList(w io.Writer, pins []Pin, images []ImageRule) error {
	data, err := json.MarshalIndent(PinRecords(pins, images), "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')
	_, err = w.Write(data)
	return err
}

// Result is what a check found for one pin.
type Result struct {
	Pin Pin
	// HashOK is true when the pinned URL still serves the pinned sha256.
	HashOK  bool
	HashErr error
	// Latest* describe the upstream release the pin could move to.
	LatestTag     string
	LatestVersion string
	LatestURL     string
	LatestSHA256  string
	// DigestOK and DigestErr are the image pin equivalent of HashOK and HashErr.
	DigestOK  bool
	DigestErr error
	// LatestDigest and friends describe the image digest a rule resolves.
	LatestDigest              string
	LatestDigestType          string
	LatestVersionLabel        string
	ResolvedOn                string
	NeedsEntitledConfirmation bool
	// Note says why a newer release did not produce a candidate.
	Note     string
	FreshErr error
}

// VersionLine is where the pin is written, for a report a person can open.
func (p Pin) VersionLine() int {
	if p.Kind == ImagePin {
		return p.imageScalar.line
	}
	return p.version.line
}

// Newer reports whether the upstream has a release the pin does not name.
func (r Result) Newer() bool {
	if r.Pin.Kind == ImagePin {
		return r.LatestDigest != "" && r.LatestDigest != r.Pin.Digest
	}
	return r.LatestTag != ""
}

// Movable reports whether a candidate pin was resolved.
func (r Result) Movable() bool {
	if r.Pin.Kind == ImagePin {
		return r.DigestOK && r.DigestErr == nil && r.FreshErr == nil && r.LatestDigest != "" && r.LatestDigest != r.Pin.Digest && r.LatestDigestType != ""
	}
	return r.LatestURL != "" && r.LatestSHA256 != ""
}

// Options controls what a check does.
type Options struct {
	// Client is the HTTP client to use. Nil means http.DefaultClient.
	Client *http.Client
	// Token authenticates against the GitHub API, if set.
	Token string
	// Fresh asks the upstream for the newest release, not only the hash.
	Fresh bool
	// Rules read a version out of a release tag. Without one, a newer release is
	// reported but never turned into a candidate.
	Rules []Rule
	// Images say which digest a Platform image tag resolves to.
	Images []ImageRule
	// Now fixes the clock for tests; zero means the current time.
	Now time.Time
}

// Check walks the roots, finds every pin and verifies it.
func Check(roots []string, opts Options) ([]Result, error) {
	pins, err := Find(roots)
	if err != nil {
		return nil, err
	}
	client := opts.Client
	if client == nil {
		client = http.DefaultClient
	}
	var out []Result
	for _, p := range pins {
		r := Result{Pin: p}
		if p.Kind == ImagePin {
			r.DigestOK, r.DigestErr = verifyImage(client, p)
			if opts.Fresh && r.DigestOK && r.DigestErr == nil {
				checkFreshImage(client, opts, &r)
			}
		} else {
			r.HashOK, r.HashErr = verify(client, p.URL, p.SHA256)
			if opts.Fresh {
				checkFresh(client, opts, &r)
			}
		}
		out = append(out, r)
	}
	return out, nil
}

func checkFresh(client *http.Client, opts Options, r *Result) {
	tag, err := latestTag(client, opts.Token, r.Pin.URL)
	if err != nil {
		r.FreshErr = err
		return
	}
	if tag == "" {
		return
	}
	r.LatestTag = tag
	rule, ok := ruleFor(opts.Rules, r.Pin.URL)
	if !ok {
		r.Note = "no curated rule for this repository; the pin is not moved"
		return
	}
	version := rule.versionOf(tag)
	if version == r.Pin.Version {
		r.Note = "the newest release names the same version"
		return
	}
	target, err := retarget(r.Pin.URL, tag, r.Pin.Version, version)
	if err != nil {
		r.FreshErr = err
		return
	}
	okHash, err := verify(client, target, "")
	if err != nil {
		r.FreshErr = err
		return
	}
	if !okHash {
		r.FreshErr = errors.New("the candidate released without a checksum to compare")
		return
	}
	r.LatestVersion = version
	r.LatestURL = target
	r.LatestSHA256 = hashOf(client, target)
}

// hashOf downloads a URL and returns its sha256, or "" when it cannot.
func hashOf(client *http.Client, raw string) string {
	resp, err := client.Get(raw)
	if err != nil {
		return ""
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return ""
	}
	h := sha256.New()
	if _, err := io.Copy(h, resp.Body); err != nil {
		return ""
	}
	return hex.EncodeToString(h.Sum(nil))
}

// Move is one pin that Apply wrote, in a stable machine-readable shape.
type Move struct {
	Kind                      string `json:"kind"`
	File                      string `json:"file"`
	Name                      string `json:"name"`
	Image                     string `json:"image,omitempty"`
	URL                       string `json:"url,omitempty"`
	OldValue                  string `json:"old_value"`
	NewValue                  string `json:"new_value"`
	OldURL                    string `json:"old_url,omitempty"`
	NewURL                    string `json:"new_url,omitempty"`
	OldSHA256                 string `json:"old_sha256,omitempty"`
	NewSHA256                 string `json:"new_sha256,omitempty"`
	DigestType                string `json:"digest_type,omitempty"`
	NeedsEntitledConfirmation bool   `json:"needs_entitled_confirmation"`
}

// Apply writes the resolved candidates back, preserving everything around them.
func Apply(results []Result) (int, error) {
	moved, _, err := ApplyWithMoves(results)
	return moved, err
}

// ApplyWithMoves writes the resolved candidates and reports each pin it moved.
func ApplyWithMoves(results []Result) (int, []Move, error) {
	byFile := map[string][]Result{}
	for _, r := range results {
		if r.Movable() {
			byFile[r.Pin.File] = append(byFile[r.Pin.File], r)
		}
	}
	files := make([]string, 0, len(byFile))
	for f := range byFile {
		files = append(files, f)
	}
	sort.Strings(files)

	type pending struct {
		path string
		data []byte
	}
	var writes []pending
	var moves []Move
	moved := 0
	for _, f := range files {
		data, err := os.ReadFile(f)
		if err != nil {
			return moved, nil, err
		}
		lines := splitFileLines(string(data))
		var images []Result
		for _, r := range byFile[f] {
			if r.Pin.Kind == ImagePin {
				images = append(images, r)
				continue
			}
			lines, err = setScalar(lines, r.Pin.version, "version", r.LatestVersion)
			if err != nil {
				return moved, nil, fmt.Errorf("%s: %w", f, err)
			}
			lines, err = setScalar(lines, r.Pin.source, "url", r.LatestURL)
			if err != nil {
				return moved, nil, fmt.Errorf("%s: %w", f, err)
			}
			lines, err = setScalar(lines, r.Pin.digest, "sha256", r.LatestSHA256)
			if err != nil {
				return moved, nil, fmt.Errorf("%s: %w", f, err)
			}
			moved++
			moves = append(moves, Move{
				Kind:      "artifact",
				File:      f,
				Name:      r.Pin.Name,
				URL:       r.Pin.URL,
				OldValue:  r.Pin.Version,
				NewValue:  r.LatestVersion,
				OldURL:    r.Pin.URL,
				NewURL:    r.LatestURL,
				OldSHA256: r.Pin.SHA256,
				NewSHA256: r.LatestSHA256,
			})
		}
		sortImageResults(images)
		for _, r := range images {
			lines, err = applyImage(lines, r)
			if err != nil {
				return moved, nil, fmt.Errorf("%s: %w", f, err)
			}
			moved++
			moves = append(moves, Move{
				Kind:                      "platform",
				File:                      f,
				Name:                      r.Pin.Name,
				Image:                     r.Pin.Image,
				OldValue:                  r.Pin.Digest,
				NewValue:                  r.LatestDigest,
				DigestType:                r.LatestDigestType,
				NeedsEntitledConfirmation: r.NeedsEntitledConfirmation,
			})
		}
		out := joinFileLines(lines)
		if err := reparseYAML(out); err != nil {
			return moved, nil, fmt.Errorf("%s: rewritten file does not parse: %w", f, err)
		}
		writes = append(writes, pending{path: f, data: []byte(out)})
	}
	for _, w := range writes {
		if err := os.WriteFile(w.path, w.data, 0o644); err != nil {
			return moved, nil, err
		}
	}
	sort.SliceStable(moves, func(i, j int) bool {
		a, b := moves[i], moves[j]
		if a.File != b.File {
			return a.File < b.File
		}
		if a.Kind != b.Kind {
			return a.Kind < b.Kind
		}
		if a.Name != b.Name {
			return a.Name < b.Name
		}
		if a.Image != b.Image {
			return a.Image < b.Image
		}
		if a.OldValue != b.OldValue {
			return a.OldValue < b.OldValue
		}
		return a.NewValue < b.NewValue
	})
	return moved, moves, nil
}

// WriteMoves writes the moved pins as sorted, deterministic JSON.
func WriteMoves(path string, moves []Move) error {
	var buffer strings.Builder
	if err := WriteMovesTo(&buffer, moves); err != nil {
		return err
	}
	return os.WriteFile(path, []byte(buffer.String()), 0o644)
}

// WriteMovesTo writes the sorted, deterministic JSON to w.
func WriteMovesTo(w io.Writer, moves []Move) error {
	if moves == nil {
		moves = []Move{}
	}
	data, err := json.MarshalIndent(moves, "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')
	_, err = w.Write(data)
	return err
}

func splitFileLines(text string) []fileLine {
	var out []fileLine
	for len(text) > 0 {
		i := strings.IndexByte(text, '\n')
		if i < 0 {
			out = append(out, fileLine{body: text})
			break
		}
		body := text[:i]
		eol := "\n"
		if strings.HasSuffix(body, "\r") {
			body = body[:len(body)-1]
			eol = "\r\n"
		}
		out = append(out, fileLine{body: body, eol: eol})
		text = text[i+1:]
	}
	return out
}

func joinFileLines(lines []fileLine) string {
	var b strings.Builder
	for _, l := range lines {
		b.WriteString(l.body)
		b.WriteString(l.eol)
	}
	return b.String()
}

func reparseYAML(text string) error {
	dec := yaml.NewDecoder(strings.NewReader(text))
	for {
		var doc yaml.Node
		if err := dec.Decode(&doc); err != nil {
			if errors.Is(err, io.EOF) {
				return nil
			}
			return err
		}
	}
}

func setScalar(lines []fileLine, s scalar, key, value string) ([]fileLine, error) {
	if s.line <= 0 || s.line > len(lines) {
		return nil, fmt.Errorf("line %d for %s is out of range", s.line, key)
	}
	body := lines[s.line-1].body
	idx := strings.Index(body, key+":")
	if idx < 0 {
		return nil, fmt.Errorf("line %d does not declare %s", s.line, key)
	}
	rest := body[idx+len(key)+1:]
	lead := len(rest) - len(strings.TrimLeft(rest, " \t"))
	start := idx + len(key) + 1 + lead
	end := len(body)
	switch s.style {
	case yaml.DoubleQuotedStyle, yaml.SingleQuotedStyle:
		if start < len(body) && (body[start] == '"' || body[start] == '\'') {
			quote := body[start]
			end = start + 1
			for end < len(body) {
				if body[end] == quote && body[end-1] != '\\' {
					end++
					break
				}
				end++
			}
		}
	default:
		for i := start; i < len(body); i++ {
			if body[i] == ' ' || body[i] == '\t' {
				end = i
				break
			}
		}
	}
	if start >= len(body) || end <= start {
		return nil, fmt.Errorf("line %d has no %s scalar", s.line, key)
	}
	lines[s.line-1].body = body[:start] + quote(value, s.style) + body[end:]
	return lines, nil
}

func quote(v string, style yaml.Style) string {
	switch style {
	case yaml.DoubleQuotedStyle:
		return `"` + v + `"`
	case yaml.SingleQuotedStyle:
		return "'" + v + "'"
	default:
		return v
	}
}

// InputFiles returns every file that Find reads for the roots.
func InputFiles(roots []string) ([]string, error) {
	if len(roots) == 0 {
		return nil, errors.New("no resource roots given")
	}
	var files []string
	for _, root := range roots {
		abs, err := filepath.Abs(root)
		if err != nil {
			return nil, err
		}
		info, err := os.Stat(abs)
		if err != nil {
			return nil, fmt.Errorf("resource root %s: %w", root, err)
		}
		if !info.IsDir() {
			files = append(files, abs)
			continue
		}
		err = filepath.WalkDir(abs, func(p string, d os.DirEntry, err error) error {
			if err != nil {
				return err
			}
			if d.IsDir() && strings.HasPrefix(d.Name(), ".") && p != abs {
				return filepath.SkipDir
			}
			if d.IsDir() {
				return nil
			}
			switch strings.ToLower(filepath.Ext(p)) {
			case ".yaml", ".yml":
				files = append(files, p)
			}
			return nil
		})
		if err != nil {
			return nil, err
		}
	}
	sort.Strings(files)
	return files, nil
}

// Find returns every pin under the roots, in a deterministic order.
func Find(roots []string) ([]Pin, error) {
	files, err := InputFiles(roots)
	if err != nil {
		return nil, err
	}
	var pins []Pin
	for _, f := range files {
		found, err := findInFile(f)
		if err != nil {
			return nil, err
		}
		pins = append(pins, found...)
	}
	return pins, nil
}

// findInFile parses every document in the file and collects the mappings that
// look like a pin. A YAML node keeps the line of each scalar, which is what the
// writer needs to move the pin without touching a comment.
func findInFile(path string) ([]Pin, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	dec := yaml.NewDecoder(strings.NewReader(string(data)))
	var out []Pin
	docIndex := 0
	for {
		var doc yaml.Node
		if err := dec.Decode(&doc); err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			return nil, fmt.Errorf("%s: %w", path, err)
		}
		if p, ok := findPlatformPin(&doc, path); ok {
			p.Document = docIndex
			out = append(out, p)
		}
		docName := ""
		docKind := ""
		if doc.Kind == yaml.DocumentNode && len(doc.Content) > 0 {
			root := doc.Content[0]
			docName = mappingScalar(mappingValue(root, "metadata"), "name")
			docKind = mappingScalar(root, "kind")
		}
		walk(&doc, nil, func(n, parent *yaml.Node) {
			if p, ok := pinOf(n, parent, path, docName); ok {
				p.Document = docIndex
				p.DocumentName = docName
				p.DocumentKind = docKind
				out = append(out, p)
			}
		})
		docIndex++
	}
	return out, nil
}

func walk(n, parent *yaml.Node, fn func(n, parent *yaml.Node)) {
	if n == nil {
		return
	}
	fn(n, parent)
	for _, c := range n.Content {
		walk(c, n, fn)
	}
}

// pinOf reports a mapping that pins an artifact. A BinaryArtifact keeps the
// version beside the source (`spec.version`, `spec.source.url`), an extension
// source keeps all three together, so the version is looked for in the mapping
// and then in its parent.
func pinOf(n, parent *yaml.Node, path, docName string) (Pin, bool) {
	if n.Kind != yaml.MappingNode {
		return Pin{}, false
	}
	var p Pin
	p.File = path
	var version string
	var versionNode *yaml.Node
	for i := 0; i+1 < len(n.Content); i += 2 {
		key, val := n.Content[i], n.Content[i+1]
		if val.Kind != yaml.ScalarNode {
			continue
		}
		switch key.Value {
		case "version":
			version, versionNode = val.Value, val
		case "url":
			p.URL = val.Value
			p.source = scalar{line: val.Line, style: val.Style}
		case "sha256":
			p.SHA256 = val.Value
			p.digest = scalar{line: val.Line, style: val.Style}
		}
	}
	if versionNode == nil && parent != nil && parent.Kind == yaml.MappingNode {
		for i := 0; i+1 < len(parent.Content); i += 2 {
			if parent.Content[i].Value == "version" && parent.Content[i+1].Kind == yaml.ScalarNode {
				version, versionNode = parent.Content[i+1].Value, parent.Content[i+1]
			}
		}
	}
	if version == "" || p.URL == "" || p.SHA256 == "" {
		return Pin{}, false
	}
	p.Version = version
	p.version = scalar{line: versionNode.Line, style: versionNode.Style}
	p.Name = docName
	if parent != nil {
		if uuid := mappingScalar(parent, "uuid"); uuid != "" {
			p.Name = uuid
		} else if name := mappingScalar(parent, "name"); name != "" {
			p.Name = name
		}
	}
	return p, true
}

func verify(client *http.Client, raw, want string) (bool, error) {
	resp, err := client.Get(raw)
	if err != nil {
		return false, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return false, fmt.Errorf("GET %s: %s", raw, resp.Status)
	}
	h := sha256.New()
	if _, err := io.Copy(h, resp.Body); err != nil {
		return false, err
	}
	got := hex.EncodeToString(h.Sum(nil))
	if want == "" {
		return true, nil
	}
	if !strings.EqualFold(got, want) {
		return false, fmt.Errorf("sha256 is %s, the resource pins %s", got, want)
	}
	return true, nil
}

// release is the shape of a GitHub release URL.
type release struct {
	owner, repo, tag, asset string
}

// releaseParts reads a GitHub release URL, or reports that it is not one.
func releaseParts(raw string) (release, bool) {
	u, err := url.Parse(raw)
	if err != nil || u.Host != "github.com" {
		return release{}, false
	}
	parts := strings.Split(strings.Trim(u.Path, "/"), "/")
	if len(parts) < 6 || parts[2] != "releases" || parts[3] != "download" {
		return release{}, false
	}
	return release{owner: parts[0], repo: parts[1], tag: parts[4], asset: parts[5]}, true
}

// retarget builds the same asset at another release: the tag segment changes and
// the version inside the asset name follows it.
func retarget(raw, newTag, oldVersion, newVersion string) (string, error) {
	rel, ok := releaseParts(raw)
	if !ok {
		return "", fmt.Errorf("%s is not a GitHub release URL", raw)
	}
	moved := strings.Replace(raw, "/download/"+rel.tag+"/", "/download/"+newTag+"/", 1)
	idx := strings.LastIndex(moved, "/")
	asset := moved[idx+1:]
	// The tag may contain the version (`v0.17.2` and `0.17.2`): only the asset
	// name is rewritten.
	if oldVersion != "" && newVersion != "" && oldVersion != newVersion {
		asset = strings.ReplaceAll(asset, oldVersion, newVersion)
	}
	return moved[:idx+1] + asset, nil
}

// latestTag asks GitHub for the newest release of the repository a release URL
// points at. A URL that is not a GitHub release has no answer, which is not an
// error: the hash check is all that applies to it.
func latestTag(client *http.Client, token, raw string) (string, error) {
	rel, ok := releaseParts(raw)
	if !ok {
		return "", nil
	}
	api := fmt.Sprintf("https://api.github.com/repos/%s/%s/releases/latest", rel.owner, rel.repo)
	req, err := http.NewRequest(http.MethodGet, api, nil)
	if err != nil {
		return "", err
	}
	req.Header.Set("Accept", "application/vnd.github+json")
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("GET %s: %s", api, resp.Status)
	}
	var body struct {
		TagName string `json:"tag_name"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil {
		return "", err
	}
	if body.TagName == "" || body.TagName == rel.tag {
		return "", nil
	}
	return body.TagName, nil
}
