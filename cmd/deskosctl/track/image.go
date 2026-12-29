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
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"go.yaml.in/yaml/v4"
)

const (
	quayHost             = "quay.io"
	rhelHost             = "registry.redhat.io"
	catalogHost          = "registry.access.redhat.com"
	catalogBase          = "https://catalog.redhat.com/api/containers/v1"
	catalogPageSize      = 100
	maxManifestBytes     = 4 << 20
	maxConfigBytes       = 8 << 20
	ociIndexMediaType    = "application/vnd.oci.image.index.v1+json"
	dockerListMediaType  = "application/vnd.docker.distribution.manifest.list.v2+json"
	ociManifestMediaType = "application/vnd.oci.image.manifest.v1+json"
	dockerManifestType   = "application/vnd.docker.distribution.manifest.v2+json"
	manifestAccept       = ociIndexMediaType + ", " + ociManifestMediaType + ", " + dockerListMediaType + ", " + dockerManifestType
)

var canonicalDigestRE = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)

// imageInfo is the digest a rule resolves for a tag with its optional label.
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
	meta := mappingValue(root, "metadata")
	p := Pin{File: path, Kind: ImagePin, Name: mappingScalar(meta, "name"), DocumentName: mappingScalar(meta, "name"), DocumentKind: "Platform", Image: image.Value, Digest: digest.Value}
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

func mappingKeyValue(n *yaml.Node, key string) (*yaml.Node, *yaml.Node) {
	if n == nil || n.Kind != yaml.MappingNode {
		return nil, nil
	}
	for i := 0; i+1 < len(n.Content); i += 2 {
		if n.Content[i].Value == key {
			return n.Content[i], n.Content[i+1]
		}
	}
	return nil, nil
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
	if !canonicalDigestRE.MatchString(p.Digest) {
		return false, fmt.Errorf("pinned digest %q is not a canonical sha256 digest", p.Digest)
	}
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
	if !r.DigestOK || r.DigestErr != nil {
		return
	}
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
	info, err := resolveImage(client, host, repo, tag, rule)
	if err != nil {
		r.FreshErr = err
		return
	}
	r.LatestDigest = info.Digest
	r.LatestDigestType = info.Type
	r.LatestVersionLabel = info.VersionLabel
	r.ResolvedOn = nowDate(opts)
	if r.LatestDigest != r.Pin.Digest && host == rhelHost {
		r.NeedsEntitledConfirmation = true
	}
}

func resolveImage(client *http.Client, host, repo, tag string, rule ImageRule) (imageInfo, error) {
	switch host {
	case quayHost:
		return resolveQuay(client, repo, tag, rule)
	case rhelHost:
		return resolveRHEL(client, repo, tag, rule.Digest)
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
	data, err := readLimited(resp.Body, 1<<20)
	if err != nil {
		return "", err
	}
	var body struct {
		Token       string `json:"token"`
		AccessToken string `json:"access_token"`
	}
	if err := json.Unmarshal(data, &body); err != nil {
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

func readLimited(r io.Reader, max int64) ([]byte, error) {
	data, err := io.ReadAll(io.LimitReader(r, max+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > max {
		return nil, fmt.Errorf("response exceeds %d bytes", max)
	}
	return data, nil
}

func rawDigest(data []byte) string {
	sum := sha256.Sum256(data)
	return "sha256:" + hex.EncodeToString(sum[:])
}

type quayManifest struct {
	digest    string
	mediaType string
	isIndex   bool
	manifests []quayManifestRef
	config    quayDescriptor
}

type quayManifestRef struct {
	Digest   string `json:"digest"`
	Platform struct {
		OS           string `json:"os"`
		Architecture string `json:"architecture"`
		Variant      string `json:"variant"`
	} `json:"platform"`
}

type quayDescriptor struct {
	Digest string `json:"digest"`
}

func recognizedManifestType(mediaType string) (bool, bool) {
	switch mediaType {
	case ociIndexMediaType, dockerListMediaType:
		return true, true
	case ociManifestMediaType, dockerManifestType:
		return true, false
	default:
		return false, false
	}
}

func fetchQuayManifest(client *http.Client, repo, ref, token string) (quayManifest, error) {
	if strings.HasPrefix(ref, "sha256:") && !canonicalDigestRE.MatchString(ref) {
		return quayManifest{}, fmt.Errorf("invalid manifest digest %q", ref)
	}
	raw := "https://" + quayHost + "/v2/" + repo + "/manifests/" + ref
	req, err := http.NewRequest(http.MethodGet, raw, nil)
	if err != nil {
		return quayManifest{}, err
	}
	req.Header.Set("Accept", manifestAccept)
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
	data, err := readLimited(resp.Body, maxManifestBytes)
	if err != nil {
		return quayManifest{}, fmt.Errorf("GET %s: %w", raw, err)
	}
	computed := rawDigest(data)
	headerDigest := strings.TrimSpace(resp.Header.Get("Docker-Content-Digest"))
	if headerDigest != "" {
		if !canonicalDigestRE.MatchString(headerDigest) {
			return quayManifest{}, fmt.Errorf("GET %s: invalid Docker-Content-Digest %q", raw, headerDigest)
		}
		if headerDigest != computed {
			return quayManifest{}, fmt.Errorf("GET %s: header digest %s does not match body %s", raw, headerDigest, computed)
		}
	}
	if strings.HasPrefix(ref, "sha256:") && ref != computed {
		return quayManifest{}, fmt.Errorf("GET %s: requested digest %s does not match body %s", raw, ref, computed)
	}
	var parsed struct {
		MediaType string            `json:"mediaType"`
		Manifests []quayManifestRef `json:"manifests"`
		Config    quayDescriptor    `json:"config"`
	}
	if err := json.Unmarshal(data, &parsed); err != nil {
		return quayManifest{}, fmt.Errorf("GET %s: %w", raw, err)
	}
	bodyMedia := strings.TrimSpace(parsed.MediaType)
	headerMedia := strings.TrimSpace(strings.Split(resp.Header.Get("Content-Type"), ";")[0])
	if bodyMedia != "" && headerMedia != "" && bodyMedia != headerMedia {
		return quayManifest{}, fmt.Errorf("GET %s: body media type %s differs from header %s", raw, bodyMedia, headerMedia)
	}
	mediaType := bodyMedia
	if mediaType == "" {
		mediaType = headerMedia
	}
	recognized, isIndex := recognizedManifestType(mediaType)
	if !recognized {
		return quayManifest{}, fmt.Errorf("GET %s: unrecognized manifest media type %q", raw, mediaType)
	}
	if isIndex {
		if len(parsed.Manifests) == 0 {
			return quayManifest{}, fmt.Errorf("GET %s: index has no manifests", raw)
		}
		for _, m := range parsed.Manifests {
			if !canonicalDigestRE.MatchString(m.Digest) {
				return quayManifest{}, fmt.Errorf("GET %s: invalid manifest digest %q", raw, m.Digest)
			}
		}
	} else {
		if !canonicalDigestRE.MatchString(parsed.Config.Digest) {
			return quayManifest{}, fmt.Errorf("GET %s: invalid config digest %q", raw, parsed.Config.Digest)
		}
	}
	return quayManifest{
		digest:    computed,
		mediaType: mediaType,
		isIndex:   isIndex,
		manifests: parsed.Manifests,
		config:    parsed.Config,
	}, nil
}

func verifyQuayDigest(client *http.Client, repo, digest string) (bool, error) {
	token, err := quayToken(client, repo)
	if err != nil {
		return false, err
	}
	if _, err := fetchQuayManifest(client, repo, digest, token); err != nil {
		return false, err
	}
	return true, nil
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

func fetchQuayConfig(client *http.Client, repo, token, digest string) (quayConfigData, error) {
	if !canonicalDigestRE.MatchString(digest) {
		return quayConfigData{}, fmt.Errorf("invalid config digest %q", digest)
	}
	raw := "https://" + quayHost + "/v2/" + repo + "/blobs/" + digest
	req, err := http.NewRequest(http.MethodGet, raw, nil)
	if err != nil {
		return quayConfigData{}, err
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := client.Do(req)
	if err != nil {
		return quayConfigData{}, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return quayConfigData{}, fmt.Errorf("GET %s: %s", raw, resp.Status)
	}
	data, err := readLimited(resp.Body, maxConfigBytes)
	if err != nil {
		return quayConfigData{}, fmt.Errorf("GET %s: %w", raw, err)
	}
	if got := rawDigest(data); got != digest {
		return quayConfigData{}, fmt.Errorf("GET %s: body digest %s does not match %s", raw, got, digest)
	}
	var cfg quayConfigData
	if err := json.Unmarshal(data, &cfg); err != nil {
		return quayConfigData{}, fmt.Errorf("GET %s: %w", raw, err)
	}
	return cfg, nil
}

func cleanLabel(value string) string {
	value = strings.TrimSpace(value)
	if value == "" {
		return ""
	}
	return strings.Join(strings.Fields(value), " ")
}

func selectAMD64Descriptor(manifests []quayManifestRef, variant string) (quayManifestRef, error) {
	var matches []quayManifestRef
	for _, m := range manifests {
		if m.Platform.OS != "linux" || m.Platform.Architecture != "amd64" {
			continue
		}
		if variant == "" {
			if m.Platform.Variant != "" {
				continue
			}
		} else if m.Platform.Variant != variant {
			continue
		}
		matches = append(matches, m)
	}
	if len(matches) == 0 {
		if variant == "" {
			return quayManifestRef{}, errors.New("no linux/amd64 descriptor without a variant")
		}
		return quayManifestRef{}, fmt.Errorf("no linux/amd64 descriptor with variant %q", variant)
	}
	if len(matches) > 1 {
		return quayManifestRef{}, fmt.Errorf("ambiguous linux/amd64 descriptors (%d matches)", len(matches))
	}
	return matches[0], nil
}

func resolveQuay(client *http.Client, repo, tag string, rule ImageRule) (imageInfo, error) {
	token, err := quayToken(client, repo)
	if err != nil {
		return imageInfo{}, err
	}
	top, err := fetchQuayManifest(client, repo, tag, token)
	if err != nil {
		return imageInfo{}, err
	}
	loadPlatform := func(digest string) (quayConfigData, error) {
		cfg, err := fetchQuayConfig(client, repo, token, digest)
		if err != nil {
			return quayConfigData{}, err
		}
		if cfg.OS != "linux" || cfg.Architecture != "amd64" {
			return quayConfigData{}, fmt.Errorf("config is %q/%q, not linux/amd64", cfg.OS, cfg.Architecture)
		}
		return cfg, nil
	}
	loadChild := func(ref quayManifestRef) (string, error) {
		child, err := fetchQuayManifest(client, repo, ref.Digest, token)
		if err != nil {
			return "", err
		}
		if child.isIndex {
			return "", fmt.Errorf("descriptor %s is not an image manifest", ref.Digest)
		}
		cfg, err := loadPlatform(child.config.Digest)
		if err != nil {
			return "", err
		}
		return cfg.label(), nil
	}
	switch rule.Digest {
	case "index":
		if !top.isIndex {
			return imageInfo{}, fmt.Errorf("tag %s is not a multi-arch index", tag)
		}
		ref, err := selectAMD64Descriptor(top.manifests, rule.Variant)
		if err != nil {
			return imageInfo{}, fmt.Errorf("tag %s: %w", tag, err)
		}
		label, err := loadChild(ref)
		if err != nil {
			return imageInfo{}, err
		}
		return imageInfo{Digest: top.digest, Type: "index", VersionLabel: label}, nil
	case "linux/amd64":
		if top.isIndex {
			ref, err := selectAMD64Descriptor(top.manifests, rule.Variant)
			if err != nil {
				return imageInfo{}, fmt.Errorf("tag %s: %w", tag, err)
			}
			label, err := loadChild(ref)
			if err != nil {
				return imageInfo{}, err
			}
			return imageInfo{Digest: ref.Digest, Type: "linux/amd64", VersionLabel: label}, nil
		}
		cfg, err := loadPlatform(top.config.Digest)
		if err != nil {
			return imageInfo{}, err
		}
		return imageInfo{Digest: top.digest, Type: "linux/amd64", VersionLabel: cfg.label()}, nil
	default:
		return imageInfo{}, fmt.Errorf("unknown digest type %q", rule.Digest)
	}
}

type catalogResponse struct {
	Data     []catalogImage `json:"data"`
	Page     int            `json:"page"`
	PageSize int            `json:"page_size"`
	Total    int            `json:"total"`
}

type catalogEnvelope struct {
	Data     []catalogImage `json:"data"`
	Page     *int           `json:"page"`
	PageSize *int           `json:"page_size"`
	Total    *int           `json:"total"`
}

type catalogImage struct {
	Architecture string            `json:"architecture"`
	ImageID      string            `json:"image_id"`
	Repositories []catalogRepo     `json:"repositories"`
	ParsedData   catalogParsedData `json:"parsed_data"`
}

type catalogRepo struct {
	Registry              string       `json:"registry"`
	Repository            string       `json:"repository"`
	Published             bool         `json:"published"`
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

func fetchCatalogPages(client *http.Client, repo, filter string) ([]catalogImage, error) {
	var all []catalogImage
	initialTotal := 0
	pageSize := 0
	for page := 0; page < 1000; page++ {
		q := url.Values{}
		q.Set("page_size", strconv.Itoa(catalogPageSize))
		q.Set("page", strconv.Itoa(page))
		if filter != "" {
			q.Set("filter", filter)
		}
		raw := catalogImagesURL(repo) + "?" + q.Encode()
		resp, err := client.Get(raw)
		if err != nil {
			return nil, err
		}
		if resp.StatusCode != http.StatusOK {
			resp.Body.Close()
			return nil, fmt.Errorf("GET %s: %s", raw, resp.Status)
		}
		data, err := readLimited(resp.Body, 8<<20)
		resp.Body.Close()
		if err != nil {
			return nil, fmt.Errorf("GET %s: %w", raw, err)
		}
		var body catalogEnvelope
		if err := json.Unmarshal(data, &body); err != nil {
			return nil, fmt.Errorf("GET %s: %w", raw, err)
		}
		if body.Page == nil || body.PageSize == nil || body.Total == nil {
			return nil, fmt.Errorf("GET %s: catalog pagination metadata is missing", raw)
		}
		if *body.Page != page {
			return nil, fmt.Errorf("GET %s: got page %d, want %d", raw, *body.Page, page)
		}
		if *body.PageSize <= 0 {
			return nil, fmt.Errorf("GET %s: invalid page_size %d", raw, *body.PageSize)
		}
		if *body.Total < 0 {
			return nil, fmt.Errorf("GET %s: invalid total %d", raw, *body.Total)
		}
		if page == 0 {
			initialTotal = *body.Total
			pageSize = *body.PageSize
		} else {
			if *body.Total != initialTotal {
				return nil, fmt.Errorf("GET %s: catalog total changed from %d to %d", raw, initialTotal, *body.Total)
			}
			if *body.PageSize != pageSize {
				return nil, fmt.Errorf("GET %s: catalog page_size changed from %d to %d", raw, pageSize, *body.PageSize)
			}
		}
		if len(body.Data) > pageSize {
			return nil, fmt.Errorf("GET %s: page has %d rows, page_size is %d", raw, len(body.Data), pageSize)
		}
		if len(all)+len(body.Data) > initialTotal {
			return nil, fmt.Errorf("GET %s: page returns more rows than total %d", raw, initialTotal)
		}
		all = append(all, body.Data...)
		if initialTotal == 0 {
			return []catalogImage{}, nil
		}
		if len(all) == initialTotal {
			expectedPages := (initialTotal + pageSize - 1) / pageSize
			if page != expectedPages-1 {
				return nil, fmt.Errorf("GET %s: catalog ended on page %d, expected %d pages", raw, page, expectedPages)
			}
			return all, nil
		}
		if len(body.Data) == 0 {
			return nil, fmt.Errorf("GET %s: incomplete catalog pages before total %d", raw, initialTotal)
		}
		if len(body.Data) < pageSize {
			return nil, fmt.Errorf("GET %s: incomplete catalog page %d has %d rows, page_size is %d", raw, page, len(body.Data), pageSize)
		}
	}
	return nil, fmt.Errorf("catalog pagination exceeded limit for %s", repo)
}
func validDigest(digest string) bool {
	return canonicalDigestRE.MatchString(digest)
}

func catalogRepoMatches(r catalogRepo, repo string) bool {
	return r.Registry == catalogHost && r.Repository == repo && r.Published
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

func verifyRHELDigest(client *http.Client, repo, digest string) (bool, error) {
	if !validDigest(digest) {
		return false, fmt.Errorf("digest %q is not a canonical sha256 digest", digest)
	}
	for _, field := range []string{"manifest_schema2_digest", "manifest_list_digest"} {
		images, err := fetchCatalogPages(client, repo, "repositories."+field+"=="+digest)
		if err != nil {
			return false, err
		}
		for _, image := range images {
			for _, r := range image.Repositories {
				if !catalogRepoMatches(r, repo) {
					continue
				}
				got := r.ManifestSchema2Digest
				if field == "manifest_list_digest" {
					got = r.ManifestListDigest
				}
				if got == digest {
					return true, nil
				}
			}
		}
	}
	return false, fmt.Errorf("digest %s is not published for %s in the Red Hat catalog", digest, repo)
}

func resolveRHEL(client *http.Client, repo, tag, digestType string) (imageInfo, error) {
	images, err := fetchCatalogPages(client, repo, "repositories.tags.name=="+tag)
	if err != nil {
		return imageInfo{}, err
	}
	digests := map[string]bool{}
	labels := map[string]bool{}
	for _, image := range images {
		if image.Architecture == "" {
			continue
		}
		if digestType == "linux/amd64" && image.Architecture != "amd64" {
			continue
		}
		for _, r := range image.Repositories {
			if !catalogRepoMatches(r, repo) || !hasCatalogTag(r.Tags, tag) {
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
			if !validDigest(digest) {
				return imageInfo{}, fmt.Errorf("Red Hat catalog has invalid %s digest %q for %s:%s", digestType, digest, repo, tag)
			}
			digests[digest] = true
			if label := catalogVersionLabel(image.ParsedData); label != "" {
				labels[label] = true
			}
		}
	}
	if len(digests) == 0 {
		return imageInfo{}, fmt.Errorf("Red Hat catalog has no published %s image for %s:%s", digestType, repo, tag)
	}
	if len(digests) > 1 {
		return imageInfo{}, fmt.Errorf("Red Hat catalog has conflicting %s digests for %s:%s", digestType, repo, tag)
	}
	if len(labels) > 1 {
		return imageInfo{}, fmt.Errorf("Red Hat catalog has conflicting labels for %s:%s", repo, tag)
	}
	label := ""
	for l := range labels {
		label = l
	}
	digest := ""
	for d := range digests {
		digest = d
	}
	return imageInfo{Digest: digest, Type: digestType, VersionLabel: label}, nil
}

var (
	generatedCommentRE = regexp.MustCompile(`^# \S+ (index|linux/amd64), resolved \d{4}-\d{2}-\d{2}(, version .+)?\.$`)
	digestLineRE       = regexp.MustCompile(`^([ \t]*)(digest:[ \t]+)(sha256:[0-9a-f]{64})([ \t]*(?:#.*)?[ \t]*)$`)
	imageLineRE        = regexp.MustCompile(`^([ \t]*)image:[ \t]+\S.*$`)
	dateRE             = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}$`)
)

func imageComment(tag, digestType, date, versionLabel string) string {
	comment := fmt.Sprintf("# %s %s, resolved %s", tag, digestType, date)
	if versionLabel != "" {
		comment += ", version " + versionLabel
	}
	return comment + "."
}

func platformRoot(content string) (*yaml.Node, error) {
	dec := yaml.NewDecoder(strings.NewReader(content))
	for {
		var doc yaml.Node
		err := dec.Decode(&doc)
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return nil, err
		}
		if doc.Kind == yaml.DocumentNode && len(doc.Content) > 0 {
			root := doc.Content[0]
			if root.Kind == yaml.MappingNode && mappingScalar(root, "kind") == "Platform" {
				return root, nil
			}
		}
	}
	return nil, errors.New("no Platform document")
}

func leadingWhitespace(s string) string {
	i := 0
	for i < len(s) && (s[i] == ' ' || s[i] == '\t') {
		i++
	}
	return s[:i]
}

func validatePlatformWrite(root *yaml.Node, lines []fileLine, r Result) (int, error) {
	if root.Style&yaml.FlowStyle != 0 {
		return 0, errors.New("Platform root mapping must be a block mapping")
	}
	specKey, specVal := mappingKeyValue(root, "spec")
	if specKey == nil || specVal == nil || specVal.Kind != yaml.MappingNode {
		return 0, errors.New("Platform spec must be a block mapping")
	}
	if specVal.Style&yaml.FlowStyle != 0 {
		return 0, errors.New("Platform spec must be a block mapping")
	}
	bootcKey, bootcVal := mappingKeyValue(specVal, "bootc")
	if bootcKey == nil || bootcVal == nil || bootcVal.Kind != yaml.MappingNode {
		return 0, errors.New("Platform bootc must be a block mapping")
	}
	if bootcVal.Style&yaml.FlowStyle != 0 {
		return 0, errors.New("Platform bootc must be a block mapping")
	}
	counts := map[string]int{}
	var imageNode, digestNode *yaml.Node
	for i := 0; i+1 < len(bootcVal.Content); i += 2 {
		key, val := bootcVal.Content[i], bootcVal.Content[i+1]
		switch key.Value {
		case "image":
			counts["image"]++
			imageNode = val
		case "digest":
			counts["digest"]++
			digestNode = val
		}
	}
	if counts["image"] != 1 || counts["digest"] != 1 {
		return 0, fmt.Errorf("Platform bootc must have exactly one image and one digest (image=%d digest=%d)", counts["image"], counts["digest"])
	}
	if imageNode.Kind != yaml.ScalarNode || imageNode.Style != 0 || digestNode.Kind != yaml.ScalarNode || digestNode.Style != 0 {
		return 0, errors.New("Platform image and digest must be plain scalars on their own lines")
	}
	if imageNode.Value != r.Pin.Image {
		return 0, errors.New("Platform image changed since it was verified")
	}
	if digestNode.Value != r.Pin.Digest {
		return 0, errors.New("Platform digest changed since it was verified")
	}
	if imageNode.Line != r.Pin.imageScalar.line || digestNode.Line != r.Pin.digest.line {
		return 0, errors.New("Platform image or digest moved since it was read")
	}
	if imageNode.Line < 1 || imageNode.Line > len(lines) || digestNode.Line < 1 || digestNode.Line > len(lines) {
		return 0, errors.New("Platform image or digest line is out of range")
	}
	imgMatch := imageLineRE.FindStringSubmatch(lines[imageNode.Line-1].body)
	if imgMatch == nil {
		return 0, errors.New("Platform image must be a plain scalar on its own line")
	}
	digMatch := digestLineRE.FindStringSubmatch(lines[digestNode.Line-1].body)
	if digMatch == nil {
		return 0, errors.New("Platform digest must be a plain scalar sha256:<64 hex> on its own line")
	}
	if imgMatch[1] != digMatch[1] {
		return 0, errors.New("Platform image and digest indentation differs")
	}
	if digestNode.Value != digMatch[3] {
		return 0, errors.New("Platform digest does not match its source line")
	}
	if bootcKey.Line < 1 || bootcKey.Line > len(lines) {
		return 0, errors.New("Platform bootc line is out of range")
	}
	bootcIndent := leadingWhitespace(lines[bootcKey.Line-1].body)
	if !strings.HasPrefix(strings.TrimLeft(lines[bootcKey.Line-1].body, " \t"), "bootc:") {
		return 0, errors.New("Platform bootc must be a block mapping")
	}
	markers := []int{}
	for i := bootcKey.Line; i < len(lines); i++ {
		body := lines[i].body
		trimmed := strings.TrimSpace(body)
		if trimmed == "" {
			continue
		}
		if strings.HasPrefix(trimmed, "#") {
			if generatedCommentRE.MatchString(trimmed) {
				markers = append(markers, i+1)
			}
			continue
		}
		indent := leadingWhitespace(body)
		if len(indent) <= len(bootcIndent) {
			break
		}
	}
	if len(markers) > 1 {
		return 0, errors.New("duplicate generated comment lines in Platform bootc")
	}
	if len(markers) == 1 && markers[0] != digestNode.Line-1 {
		return 0, errors.New("generated comment line is not immediately above digest")
	}
	return digestNode.Line, nil
}

// applyImage rewrites the digest scalar and the generated comment above it.
func applyImage(lines []fileLine, r Result) ([]fileLine, error) {
	if r.LatestDigestType == "" {
		return nil, errors.New("digest type is missing")
	}
	if r.Pin.Tag == "" {
		return nil, fmt.Errorf("image tag is missing on line %d", r.Pin.digest.line)
	}
	if !validDigest(r.LatestDigest) {
		return nil, fmt.Errorf("digest %q is not a canonical sha256 digest", r.LatestDigest)
	}
	date := r.ResolvedOn
	if date == "" {
		date = time.Now().UTC().Format("2006-01-02")
	}
	if !dateRE.MatchString(date) {
		return nil, fmt.Errorf("resolved date %q is not YYYY-MM-DD", date)
	}
	if strings.ContainsAny(r.LatestVersionLabel, "\r\n") {
		return nil, errors.New("version label contains a line break")
	}
	content := joinFileLines(lines)
	root, err := platformRoot(content)
	if err != nil {
		return nil, err
	}
	digestLine, err := validatePlatformWrite(root, lines, r)
	if err != nil {
		return nil, err
	}
	line := lines[digestLine-1]
	dm := digestLineRE.FindStringSubmatch(line.body)
	if dm == nil {
		return nil, errors.New("Platform digest must be a plain scalar on its own line")
	}
	commentBody := dm[1] + imageComment(r.Pin.Tag, r.LatestDigestType, date, r.LatestVersionLabel)
	if generatedCommentRE.MatchString(strings.TrimSpace(lines[digestLine-2].body)) {
		lines[digestLine-2].body = commentBody
	} else {
		eol := line.eol
		if eol == "" {
			eol = "\n"
			for _, l := range lines {
				if l.eol != "" {
					eol = l.eol
					break
				}
			}
		}
		out := make([]fileLine, 0, len(lines)+1)
		out = append(out, lines[:digestLine-1]...)
		out = append(out, fileLine{body: commentBody, eol: eol})
		out = append(out, lines[digestLine-1:]...)
		lines = out
		digestLine++
	}
	lines[digestLine-1].body = dm[1] + dm[2] + r.LatestDigest + dm[4]
	newContent := joinFileLines(lines)
	root, err = platformRoot(newContent)
	if err != nil {
		return nil, fmt.Errorf("rewritten Platform does not parse: %w", err)
	}
	bootc := mappingValue(mappingValue(root, "spec"), "bootc")
	if got := mappingScalar(bootc, "digest"); got != r.LatestDigest {
		return nil, fmt.Errorf("rewritten Platform pins %q, want %s", got, r.LatestDigest)
	}
	return lines, nil
}

func sortImageResults(results []Result) {
	sort.SliceStable(results, func(i, j int) bool {
		return results[i].Pin.digest.line > results[j].Pin.digest.line
	})
}
