package track

import (
	"fmt"
	"os"
	"strings"

	"go.yaml.in/yaml/v4"
)

// Rule says how to read a version out of an upstream release tag for one
// repository. The tag does not always carry the version unchanged:
// `extensions.gnome.org-v110` publishes version `110`, and `v0.17.2` publishes
// `0.17.2`. Nothing derives one from the other reliably, so the list is curated
// rather than guessed.
type Rule struct {
	// Match is the repository prefix of the release URL, for example
	// `github.com/deskosproject/deskos-core`.
	Match string `yaml:"match"`
	// VersionFromTag is removed from the front of the tag to obtain the version.
	VersionFromTag string `yaml:"version_from_tag"`
}

// ImageRule says which digest a Platform image rule pins for a tag: the
// multi-arch index or the linux/amd64 manifest.
type ImageRule struct {
	// Match is the image repository without its tag, for example
	// `quay.io/centos-bootc/centos-bootc`.
	Match string `yaml:"match"`
	// Digest is `index` or `linux/amd64`.
	Digest string `yaml:"digest"`
}

// Config is the curated rule file: release tag rules and Platform image rules.
type Config struct {
	Rules  []Rule      `yaml:"rules"`
	Images []ImageRule `yaml:"images"`
}

type ruleFile struct {
	Rules  []Rule      `yaml:"rules"`
	Images []ImageRule `yaml:"images"`
}

// LoadRules reads the curated release list. A file without rules is an error:
// an empty list would silently stop every pin from moving.
func LoadRules(path string) ([]Rule, error) {
	cfg, err := readConfig(path)
	if err != nil {
		return nil, err
	}
	if len(cfg.Rules) == 0 {
		return nil, fmt.Errorf("%s: no rules", path)
	}
	return cfg.Rules, nil
}

// LoadConfig reads the curated release and image rules.
func LoadConfig(path string) (Config, error) {
	cfg, err := readConfig(path)
	if err != nil {
		return Config{}, err
	}
	if len(cfg.Rules) == 0 && len(cfg.Images) == 0 {
		return Config{}, fmt.Errorf("%s: no rules", path)
	}
	return cfg, nil
}

func readConfig(path string) (Config, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Config{}, err
	}
	var f ruleFile
	if err := yaml.Unmarshal(data, &f); err != nil {
		return Config{}, fmt.Errorf("%s: %w", path, err)
	}
	for i, r := range f.Rules {
		if r.Match == "" {
			return Config{}, fmt.Errorf("%s: rule %d has no match", path, i+1)
		}
	}
	for i, r := range f.Images {
		if r.Match == "" {
			return Config{}, fmt.Errorf("%s: image rule %d has no match", path, i+1)
		}
		switch r.Digest {
		case "index", "linux/amd64":
		default:
			return Config{}, fmt.Errorf("%s: image rule %d has unknown digest %q", path, i+1, r.Digest)
		}
	}
	return Config{Rules: f.Rules, Images: f.Images}, nil
}

// ruleFor finds the rule that owns a release URL.
func ruleFor(rules []Rule, raw string) (Rule, bool) {
	u, ok := releaseParts(raw)
	if !ok {
		return Rule{}, false
	}
	repo := "github.com/" + u.owner + "/" + u.repo
	for _, r := range rules {
		if strings.TrimSuffix(r.Match, "/") == repo {
			return r, true
		}
	}
	return Rule{}, false
}

// imageRuleFor finds the image rule that owns an image reference.
func imageRuleFor(rules []ImageRule, raw string) (ImageRule, bool) {
	host, repo, _, err := splitImageRef(raw)
	if err != nil {
		return ImageRule{}, false
	}
	name := host + "/" + repo
	for _, r := range rules {
		if strings.TrimSuffix(r.Match, "/") == name {
			return r, true
		}
	}
	return ImageRule{}, false
}

// versionOf applies a rule to a tag.
func (r Rule) versionOf(tag string) string {
	return strings.TrimPrefix(tag, r.VersionFromTag)
}
