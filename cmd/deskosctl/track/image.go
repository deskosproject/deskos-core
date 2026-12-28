package track

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"sort"
	"strings"
	"time"

	"go.yaml.in/yaml/v4"
)

const (
	quayHost     = "quay.io"
	rhelHost     = "registry.redhat.io"
	catalogHost  = "registry.access.redhat.com"
	catalogBase  = "https://catalog.redhat.com/api/containers/v1"
	manifestType = "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"
)

// imageInfo is the digest a rule resolves for a tag, with the label the source
// exposes and the type the rule asked for.
type imageInfo struct {
	Digest       string
	Type         string
	VersionLabel string
}

// splitImageRef splits host/repository:tag without a registry client.
func splitImageRef(raw string) (host, repo, tag string, err error) {
	if strings.Contains(raw, "@") {
		return "", "", "", fmt.Errorf("%s is a digest reference, not a tag", raw)
	}
	i := strings.Index(raw, "/")
	if i <= 0 || i == len(raw)-1 {
		return "", "", "", fmt.Errorf("%s has no registry host", raw)
	}
	host = raw[:i]
	rest := raw[i+1:]
	tag = "latest"
	if j := strings.LastIndex(rest, ":"); j > strings.LastIndex(rest, "/") {
		tag = rest[j+1:]
		rest = rest[:j]
	}
	if rest == "" || tag == "" {
		return "", "", "", fmt.Errorf("%s has no repository or tag", raw)
	}
	return host, rest, tag, nil
}

// findPlatformPin reads spec.bootc.image and spec.bootc.digest from a Platform.
func findPlatformPin(doc *yaml.Node, path string) (Pin, bool) {
	if doc.Kind != yaml.DocumentNode || len(doc.Content) == 0 {
		return Pin{}, false
	}
	root := doc.Content[0]
	if root.Kind != yaml.MappingNode || mappingScalar(root, "kind") != "Platform" {
		return Pin{}, false
	}
	bootc := mappingValue(mappingValue(root, "spec"), "bootc")
	image := mappingValue(bootc, "image")
	digest := mappingValue(bootc, "digest")
	if image == nil || digest == nil || image.Kind != yaml.ScalarNode || digest.Kind != yaml.ScalarNode {
		return Pin{}, false
	}
	if image.Value == "" || digest.Value == "" {
		return Pin{}, false
	}
	p := Pin{
		File:   path,
		Kind:   ImagePin,
		Image:  image.Value,
		Digest: digest.Value,
	}
	p.imageScalar = scalar{line: image.Line, style: image.Style}
	p.digest = scalar{line: digest.Line, style: digest.Style}
	if _, _, tag, err := splitImageRef(p.Image); err == nil {
		p.Tag = tag
	}
	return p, true
}

func mappingValue(n *yaml.Node, key string) *yaml.Node {
	if n == nil || n.Kind != yaml.MappingNode {
		return nil
	}
	for i := 0; i+1 < len(n.Content); i += 2 {
		if n.Content[i].Value == key {
			return n.Content[i+1]
		}
	}
	return nil
}

func mappingScalar(n *yaml.Node, key string) string {
	v := mappingValue(n, key)
	if v == nil || v.Kind != yaml.ScalarNode {
		return ""
	}
	return v.Value
}

func nowDate(opts Options) string {
	t := opts.Now
	if t.IsZero() {
		t = time.Now()
	}
	return t.UTC().Format("2006-01-02")
}

// verifyImage checks that the pinned digest still exists upstream.
func verifyImage(client *http.Client, p Pin) (bool, error) {
	host, repo, _, err := splitImageRef(p.Image)
	if err != nil {
		return false, err
	}
	switch host {
	case quayHost:
		return verifyQuayDigest(client, repo, p.Digest)
	case rhelHost:
		return verifyRHELDigest(client, repo, p.Digest)
	default:
		return false, fmt.Errorf("registry %s is not supported", host)
	}
}

func checkFreshImage(client *http.Client, opts Options, r *Result) {
	host, repo, tag, err := splitImageRef(r.Pin.Image)
	if err != nil {
		r.FreshErr = err
		return
	}
	rule, ok := imageRuleFor(opts.Images, r.Pin.Image)
	if !ok {
		r.Note = "no image rule for this image; the pin is not moved"
		return
	}
	info, err := resolveImage(client, host, repo, tag, rule.Digest)
	if err != nil {
		r.FreshErr = err
		return
	}
	r.LatestDigest = info.Digest
	r.LatestDigestType = info.Type
	r.LatestVersionLabel = info.VersionLabel
	r.ResolvedOn = nowDate(opts)
}

func resolveImage(client *http.Client, host, repo, tag, digestType string) (imageInfo, error) {
	switch host {
	case quayHost:
		return resolveQuay(client, repo, tag, digestType)
	case rhelHost:
		return resolveRHEL(client, repo, tag, digestType)
	default:
		return imageInfo{}, fmt.Errorf("registry %s is not supported", host)
	}
}

func quayToken(client *http.Client, repo string) (string, error) {
	q := url.Values{}
	q.Set("service", quayHost)
	q.Set("scope", "repository:"+repo+":pull")
	raw := "https://" + quayHost + "/v2/auth?" + q.Encode()
	resp, err := client.Get(raw)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("GET %s: %s", raw, resp.Status)
	}
	var body struct {
		Token       string `json:"token"`
		AccessToken string `json:"access_token"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil {
		return "", err
	}
	token := body.Token
	if token == "" {
		token = body.AccessToken
	}
	if token == "" {
		return "", fmt.Errorf("GET %s: no token", raw)
	}
	return token, nil
}

type quayManifest struct {
	digest    string
	mediaType string
	manifests []quayManifestRef
	config    quayDescriptor
}

type quayManifestRef struct {
	Digest   string `json:"digest"`
	Platform struct {
		OS           string `json:"os"`
		Architecture string `json:"architecture"`
	} `json:"platform"`
}

type quayDescriptor struct {
	Digest string `json:"digest"`
}

func fetchQuayManifest(client *http.Client, repo, ref, token string) (quayManifest, error) {
	raw := "https://" + quayHost + "/v2/" + repo + "/manifests/" + ref
	req, err := http.NewRequest(http.MethodGet, raw, nil)
	if err != nil {
		return quayManifest{}, err
	}
	req.Header.Set("Accept", manifestType)
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := client.Do(req)
	if err != nil {
		return quayManifest{}, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return quayManifest{}, fmt.Errorf("GET %s: %s", raw, resp.Status)
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, 8<<20))
	if err != nil {
		return quayManifest{}, err
	}
	var parsed struct {
		MediaType string            `json:"mediaType"`
		Manifests []quayManifestRef `json:"manifests"`
		Config    quayDescriptor    `json:"config"`
	}
	if err := json.Unmarshal(data, &parsed); err != nil {
		return quayManifest{}, fmt.Errorf("GET %s: %w", raw, err)
	}
	digest := resp.Header.Get("Docker-Content-Digest")
	if digest == "" {
		sum := sha256.Sum256(data)
		digest = "sha256:" + hex.EncodeToString(sum[:])
	}
	mediaType := parsed.MediaType
	if mediaType == "" {
		mediaType = resp.Header.Get("Content-Type")
	}
	return quayManifest{
		digest:    digest,
		mediaType: mediaType,
		manifests: parsed.Manifests,
		config:    parsed.Config,
	}, nil
}

func isIndexManifest(mediaType string, manifests []quayManifestRef) bool {
	if len(manifests) > 0 {
		return true
	}
	return strings.Contains(mediaType, "index") || strings.Contains(mediaType, "manifest.list")
}

func verifyQuayDigest(client *http.Client, repo, digest string) (bool, error) {
	token, err := quayToken(client, repo)
	if err != nil {
		return false, err
	}
	_, err = fetchQuayManifest(client, repo, digest, token)
	if err != nil {
		return false, err
	}
	return true, nil
}

func resolveQuay(client *http.Client, repo, tag, digestType string) (imageInfo, error) {
	token, err := quayToken(client, repo)
	if err != nil {
		return imageInfo{}, err
	}
	top, err := fetchQuayManifest(client, repo, tag, token)
	if err != nil {
		return imageInfo{}, err
	}
	index := isIndexManifest(top.mediaType, top.manifests)
	switch digestType {
	case "index":
		if !index {
			return imageInfo{}, fmt.Errorf("tag %s is not a multi-arch index", tag)
		}
		label := ""
		if amd, ok := amd64Manifest(top.manifests); ok {
			if child, err := fetchQuayManifest(client, repo, amd, token); err == nil {
				label = quayVersionLabel(client, repo, token, child.config.Digest)
			}
		}
		return imageInfo{Digest: top.digest, Type: "index", VersionLabel: label}, nil
	case "linux/amd64":
		if index {
			amd, ok := amd64Manifest(top.manifests)
			if !ok {
				return imageInfo{}, fmt.Errorf("tag %s has no linux/amd64 manifest", tag)
			}
			child, err := fetchQuayManifest(client, repo, amd, token)
			if err != nil {
				return imageInfo{}, err
			}
			label := quayVersionLabel(client, repo, token, child.config.Digest)
			return imageInfo{Digest: amd, Type: "linux/amd64", VersionLabel: label}, nil
		}
		cfg, ok := quayConfig(client, repo, token, top.config.Digest)
		if ok && cfg.Architecture != "" && (cfg.Architecture != "amd64" || cfg.OS != "linux") {
			return imageInfo{}, fmt.Errorf("tag %s is %s/%s, not linux/amd64", tag, cfg.OS, cfg.Architecture)
		}
		return imageInfo{Digest: top.digest, Type: "linux/amd64", VersionLabel: cfg.label()}, nil
	default:
		return imageInfo{}, fmt.Errorf("unknown digest type %q", digestType)
	}
}

func amd64Manifest(manifests []quayManifestRef) (string, bool) {
	for _, m := range manifests {
		if m.Platform.OS == "linux" && m.Platform.Architecture == "amd64" && m.Digest != "" {
			return m.Digest, true
		}
	}
	return "", false
}

type quayConfigData struct {
	Architecture string `json:"architecture"`
	OS           string `json:"os"`
	Config       struct {
		Labels map[string]string `json:"Labels"`
	} `json:"config"`
}

func (c quayConfigData) label() string {
	return cleanLabel(c.Config.Labels["org.opencontainers.image.version"])
}

func quayConfig(client *http.Client, repo, token, digest string) (quayConfigData, bool) {
	if digest == "" {
		return quayConfigData{}, false
	}
	raw := "https://" + quayHost + "/v2/" + repo + "/blobs/" + digest
	req, err := http.NewRequest(http.MethodGet, raw, nil)
	if err != nil {
		return quayConfigData{}, false
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := client.Do(req)
	if err != nil {
		return quayConfigData{}, false
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return quayConfigData{}, false
	}
	var cfg quayConfigData
	if err := json.NewDecoder(io.LimitReader(resp.Body, 8<<20)).Decode(&cfg); err != nil {
		return quayConfigData{}, false
	}
	return cfg, true
}

func quayVersionLabel(client *http.Client, repo, token, digest string) string {
	cfg, ok := quayConfig(client, repo, token, digest)
	if !ok {
		return ""
	}
	return cfg.label()
}

func cleanLabel(value string) string {
	value = strings.TrimSpace(value)
	if value == "" {
		return ""
	}
	return strings.Join(strings.Fields(value), " ")
}

type catalogResponse struct {
	Data []catalogImage `json:"data"`
}

type catalogImage struct {
	Architecture string            `json:"architecture"`
	ImageID      string            `json:"image_id"`
	Repositories []catalogRepo     `json:"repositories"`
	ParsedData   catalogParsedData `json:"parsed_data"`
}

type catalogRepo struct {
	Repository            string       `json:"repository"`
	ManifestListDigest    string       `json:"manifest_list_digest"`
	ManifestSchema2Digest string       `json:"manifest_schema2_digest"`
	Tags                  []catalogTag `json:"tags"`
}

type catalogTag struct {
	Name string `json:"name"`
}

type catalogParsedData struct {
	Labels []catalogLabel `json:"labels"`
}

type catalogLabel struct {
	Name  string `json:"name"`
	Value string `json:"value"`
}

func catalogImagesURL(repo string) string {
	return catalogBase + "/repositories/registry/" + catalogHost + "/repository/" + repo + "/images"
}

func fetchCatalog(client *http.Client, repo, filter string) (catalogResponse, error) {
	q := url.Values{}
	q.Set("page_size", "50")
	q.Set("filter", filter)
	raw := catalogImagesURL(repo) + "?" + q.Encode()
	resp, err := client.Get(raw)
	if err != nil {
		return catalogResponse{}, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return catalogResponse{}, fmt.Errorf("GET %s: %s", raw, resp.Status)
	}
	var body catalogResponse
	if err := json.NewDecoder(io.LimitReader(resp.Body, 8<<20)).Decode(&body); err != nil {
		return catalogResponse{}, fmt.Errorf("GET %s: %w", raw, err)
	}
	return body, nil
}

func verifyRHELDigest(client *http.Client, repo, digest string) (bool, error) {
	for _, field := range []string{"manifest_schema2_digest", "manifest_list_digest"} {
		body, err := fetchCatalog(client, repo, "repositories."+field+"=="+digest)
		if err != nil {
			return false, err
		}
		if len(body.Data) > 0 {
			return true, nil
		}
	}
	return false, fmt.Errorf("digest %s is not in the Red Hat catalog for %s", digest, repo)
}

func resolveRHEL(client *http.Client, repo, tag, digestType string) (imageInfo, error) {
	body, err := fetchCatalog(client, repo, "repositories.tags.name=="+tag)
	if err != nil {
		return imageInfo{}, err
	}
	if len(body.Data) == 0 {
		return imageInfo{}, fmt.Errorf("tag %s is not in the Red Hat catalog for %s", tag, repo)
	}
	for _, image := range body.Data {
		if digestType == "linux/amd64" && image.Architecture != "amd64" {
			continue
		}
		if digestType == "index" && image.Architecture == "" {
			continue
		}
		for _, r := range image.Repositories {
			if r.Repository != "" && r.Repository != repo {
				continue
			}
			if len(r.Tags) > 0 && !hasCatalogTag(r.Tags, tag) {
				continue
			}
			digest := ""
			switch digestType {
			case "index":
				digest = r.ManifestListDigest
			case "linux/amd64":
				digest = r.ManifestSchema2Digest
			default:
				return imageInfo{}, fmt.Errorf("unknown digest type %q", digestType)
			}
			if digest == "" {
				return imageInfo{}, fmt.Errorf("Red Hat catalog has no %s digest for %s:%s", digestType, repo, tag)
			}
			return imageInfo{
				Digest:       digest,
				Type:         digestType,
				VersionLabel: catalogVersionLabel(image.ParsedData),
			}, nil
		}
	}
	return imageInfo{}, fmt.Errorf("Red Hat catalog has no %s image for %s:%s", digestType, repo, tag)
}

func hasCatalogTag(tags []catalogTag, want string) bool {
	for _, t := range tags {
		if t.Name == want {
			return true
		}
	}
	return false
}

func catalogVersionLabel(data catalogParsedData) string {
	for _, label := range data.Labels {
		if label.Name == "org.opencontainers.image.version" {
			return cleanLabel(label.Value)
		}
	}
	return ""
}

var generatedCommentRE = regexp.MustCompile(`^# \S+ (index|linux/amd64), resolved \d{4}-\d{2}-\d{2}(, version .+)?\.$`)

func imageComment(tag, digestType, date, versionLabel string) string {
	comment := fmt.Sprintf("# %s %s, resolved %s", tag, digestType, date)
	if versionLabel != "" {
		comment += ", version " + versionLabel
	}
	return comment + "."
}

// applyImage rewrites the digest scalar and the generated comment above it.
func applyImage(lines []string, r Result) ([]string, error) {
	if r.LatestDigestType == "" {
		return nil, fmt.Errorf("digest type is missing")
	}
	if r.Pin.Tag == "" {
		return nil, fmt.Errorf("image tag is missing on line %d", r.Pin.digest.line)
	}
	var err error
	lines, err = setScalar(lines, r.Pin.digest, "digest", r.LatestDigest)
	if err != nil {
		return nil, err
	}
	lineNo := r.Pin.digest.line
	if lineNo < 1 || lineNo > len(lines) {
		return nil, fmt.Errorf("line %d for digest is out of range", lineNo)
	}
	line := lines[lineNo-1]
	idx := strings.Index(line, "digest:")
	if idx < 0 {
		return nil, fmt.Errorf("line %d does not declare digest", lineNo)
	}
	indent := line[:idx]
	date := r.ResolvedOn
	if date == "" {
		date = time.Now().UTC().Format("2006-01-02")
	}
	comment := indent + imageComment(r.Pin.Tag, r.LatestDigestType, date, r.LatestVersionLabel)
	if lineNo >= 2 && generatedCommentRE.MatchString(strings.TrimSpace(lines[lineNo-2])) {
		lines[lineNo-2] = comment
		return lines, nil
	}
	out := make([]string, 0, len(lines)+1)
	out = append(out, lines[:lineNo-1]...)
	out = append(out, comment)
	out = append(out, lines[lineNo-1:]...)
	return out, nil
}

func sortImageResults(results []Result) {
	sort.SliceStable(results, func(i, j int) bool {
		return results[i].Pin.digest.line > results[j].Pin.digest.line
	})
}
