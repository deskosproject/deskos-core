// Package plan defines the typed DeskOS Plan, the intermediate
// representation between composition and artifact backends.
//
// The Plan knows nothing about YAML or Containerfile syntax and contains no
// shell. Backends consume only this structure.
package plan

import (
	"bytes"
	"encoding/json"
	"fmt"
	"slices"
	"sort"

	"github.com/deskosproject/deskos-core/internal/compose"
	"github.com/deskosproject/deskos-core/internal/model"
)

// Format identifies the plan encoding version.
const Format = "plan.deskos.org/v1alpha1"

// Plan is the complete effective intent of one workstation artifact, split by
// lifecycle phase: what the image contains, what is materialized when a
// machine is provisioned, and what is left to enrollment.
type Plan struct {
	Format       string       `json:"format"`
	Workstation  Workstation  `json:"workstation"`
	Platform     Platform     `json:"platform"`
	Profiles     []Profile    `json:"profiles"`
	Artifact     Artifact     `json:"artifact"`
	Provisioning Provisioning `json:"provisioning"`
	Enrollment   Enrollment   `json:"enrollment"`
	Warnings     []string     `json:"warnings,omitempty"`
}

type Workstation struct {
	Name        string `json:"name"`
	DisplayName string `json:"displayName,omitempty"`
	Source      string `json:"source"`
}

type Platform struct {
	Name                 string   `json:"name"`
	DisplayName          string   `json:"displayName"`
	Family               string   `json:"family"`
	Release              string   `json:"release"`
	Architectures        []string `json:"architectures"`
	PackageManager       string   `json:"packageManager"`
	Redistributable      bool     `json:"redistributable"`
	RequiresSubscription bool     `json:"requiresSubscription"`
	Source               string   `json:"source"`
}

type Profile struct {
	Name   string `json:"name"`
	Layer  string `json:"layer"`
	Source string `json:"source"`
}

// Artifact is image-owned content.
type Artifact struct {
	BaseImage       BaseImage             `json:"baseImage"`
	Labels          []Label               `json:"labels"`
	RpmRepositories []RpmRepository       `json:"rpmRepositories"`
	AptRepositories []AptRepository       `json:"aptRepositories"`
	PackageGroups   []PackageGroupInstall `json:"packageGroups"`
	Packages        []PackageInstall      `json:"packages"`
	// SystemGroups must exist with these numbers before any package installs.
	// A package that creates a group in its %post and chgrps a setgid binary to
	// it resolves the name through /etc/group, so the number it gets at build
	// time is the number the binary keeps; declaring the GID makes the build and
	// the runtime agree (issue #547).
	SystemGroups []SystemGroup `json:"systemGroups,omitempty"`
	// PackageManifest is the set the platform's groups must resolve to, sorted.
	// The build compares the installed set with it and fails on a difference, so
	// a comps change is reviewed (docs/adr/0028).
	PackageManifest []string `json:"packageManifest,omitempty"`
	// RepoConfigDirs are directories of .repo files the image also exposes in
	// /etc/yum.repos.d, for tools that still read the pre-Fedora-45 location.
	// Fedora 45 moved them to /usr/share/dnf5/repos.d
	// (Changes/RelocateRpmRepoConfigsToUsr), and bootc-image-builder's installer
	// build fails with "no enabled repositories" without this.
	RepoConfigDirs []string `json:"repoConfigDirs,omitempty"`
	// ImageOwnedDirs are absolute directories whose content ships with the image.
	// The build replaces a base image's symlink with a real directory before the
	// first package or artifact installs, or the content lands in /var and the
	// image does not carry it.
	ImageOwnedDirs []string `json:"imageOwnedDirs,omitempty"`
	// RemovePackages are negative package operations: the build removes them
	// after installing groups and packages, then proves they are absent
	// (docs/adr/0022).
	RemovePackages []PackageRemove          `json:"removePackages,omitempty"`
	RpmFiles       []RpmFileInstall         `json:"rpmFiles"`
	Binaries       []VerifiedBinaryInstall  `json:"binaries"`
	Files          []FileInstall            `json:"files"`
	GeneratedFiles []GeneratedFile          `json:"generatedFiles,omitempty"`
	TrustAnchors   []TrustAnchorInstall     `json:"trustAnchors"`
	TrustBlocklist []TrustBlockInstall      `json:"trustBlocklist"`
	TrustStore     *TrustStoreUpdate        `json:"trustStore,omitempty"`
	DesktopEntries []DesktopEntry           `json:"desktopEntries"`
	IconCaches     []IconCacheUpdate        `json:"iconCaches"`
	Dconf          *DconfDatabase           `json:"dconf,omitempty"`
	GSettings      []GSettingsVendorDefault `json:"gsettingsVendorDefaults"`
	// EnabledExtensions are the GNOME Shell extensions the composition decided to
	// turn on, beyond whatever the platform already enables. The list is what the
	// session check asks GNOME about: a decision that does not really load must be
	// visible, not silent (docs/adr/0017).
	EnabledExtensions []string `json:"enabledExtensions,omitempty"`
	// Extensions are the GNOME Shell extensions this image delivers itself, from a
	// pinned artifact, because the platform's repositories do not carry them
	// (docs/adr/0021). Extensions the platform packages arrive as Packages.
	Extensions       []ExtensionInstall     `json:"extensions,omitempty"`
	KernelArguments  []KernelArgument       `json:"kernelArguments"`
	Initramfs        *InitramfsRegeneration `json:"initramfs,omitempty"`
	PlymouthTheme    *PlymouthTheme         `json:"plymouthTheme,omitempty"`
	SystemdUnits     []SystemdEnable        `json:"systemdUnits"`
	SystemdMasks     []SystemdMask          `json:"systemdMasks"`
	ScheduledUpdates []ScheduledUpdate      `json:"scheduledUpdates"`
	DefaultTarget    *DefaultTarget         `json:"defaultTarget,omitempty"`
}

type BaseImage struct {
	Image  string `json:"image"`
	Digest string `json:"digest,omitempty"`
	// Ref is the reference used to build: image@digest when pinned.
	Ref string `json:"ref"`
}

type Label struct {
	Name  string `json:"name"`
	Value string `json:"value"`
}

type RpmRepository struct {
	ID          string             `json:"id"`
	DisplayName string             `json:"displayName"`
	BaseURL     string             `json:"baseURL"`
	Enabled     bool               `json:"enabled"`
	GPGCheck    bool               `json:"gpgCheck"`
	GPGKeys     []RepoKey          `json:"gpgKeys"`
	Provenance  []model.Provenance `json:"provenance"`
}

// AptRepository is one signed APT source: a suite, its components, the
// architectures it serves, and the keys its metadata must be signed by. Suite
// and components are one decision rather than two, because an exact path ends
// with a slash and takes no components, and a named suite takes at least one.
type AptRepository struct {
	ID          string   `json:"id"`
	DisplayName string   `json:"displayName"`
	BaseURL     string   `json:"baseURL"`
	Suite       string   `json:"suite"`
	Components  []string `json:"components"`
	// Architectures is what apt downloads indexes for; empty leaves apt's
	// own architecture list in charge.
	Architectures []string           `json:"architectures"`
	GPGKeys       []RepoKey          `json:"gpgKeys"`
	Provenance    []model.Provenance `json:"provenance"`
}

// RepoKey is one repository signing key: its bytes, the file name it is placed
// under in the image, and the sha256 of those bytes.
type RepoKey struct {
	Name    string `json:"name"`
	Content string `json:"content"`
	SHA256  string `json:"sha256"`
}

// PackageGroupInstall installs platform RPM groups; ExcludePackages are group members excluded from that install.
type PackageGroupInstall struct {
	Name            string             `json:"name"`
	Members         []string           `json:"members"`
	ExcludePackages []string           `json:"excludePackages,omitempty"`
	Provenance      []model.Provenance `json:"provenance"`
}

// SystemGroup is one group the image must carry with a fixed GID before the
// first package transaction. The renderer creates it with groupadd -g and
// writes the matching sysusers.d line, so a regenerated /etc/group recreates
// the same number at boot.
type SystemGroup struct {
	Name       string             `json:"name"`
	GID        int                `json:"gid"`
	Provenance []model.Provenance `json:"provenance"`
}

// PackageRemove is one package the platform must not carry. The removal runs
// after the install transactions and is proved by the build (docs/adr/0022).
type PackageRemove struct {
	Name       string             `json:"name"`
	Provenance []model.Provenance `json:"provenance"`
}

type PackageInstall struct {
	Name       string             `json:"name"`
	Provenance []model.Provenance `json:"provenance"`
}

// RpmFileInstall downloads one RPM without a repository, verifies its
// SHA-256 and its signature by GPGKey (an ASCII-armored public key), and
// installs it with the platform package manager.
type RpmFileInstall struct {
	URL          string             `json:"url"`
	SHA256       string             `json:"sha256"`
	GPGKey       string             `json:"gpgKey"`
	GPGKeySHA256 string             `json:"gpgKeySHA256"`
	Provenance   []model.Provenance `json:"provenance"`
}

// ExtensionInstall downloads a GNOME Shell extension release, verifies its
// SHA-256 and installs it under /usr/share/gnome-shell/extensions/<uuid>
// (docs/adr/0021).
type ExtensionInstall struct {
	UUID       string             `json:"uuid"`
	Version    string             `json:"version"`
	URL        string             `json:"url"`
	SHA256     string             `json:"sha256"`
	Provenance []model.Provenance `json:"provenance"`
}

// VerifiedBinaryInstall downloads an artifact, verifies its SHA-256,
// optionally extracts one member and installs it with a fixed mode. The
// destination decides what the file is: an executable under /usr/local/bin, or a
// font under /usr/local/share/fonts, which carries no execute bit (ADR 0018, as
// amended 2026-10-29).
type VerifiedBinaryInstall struct {
	Artifact    string             `json:"artifact"`
	Version     string             `json:"version"`
	URL         string             `json:"url"`
	SHA256      string             `json:"sha256"`
	Archive     string             `json:"archive"`
	Member      string             `json:"member,omitempty"`
	Destination string             `json:"destination"`
	Mode        string             `json:"mode"`
	Provenance  []model.Provenance `json:"provenance"`
}

// FileInstall places a repository asset in the image. Files derived from
// other typed IR (repository files, dconf keyfiles) are generated by backends.
type FileInstall struct {
	Path       string             `json:"path"`
	Mode       string             `json:"mode"`
	SHA256     string             `json:"sha256"`
	Asset      string             `json:"asset,omitempty"`
	Provenance []model.Provenance `json:"provenance"`

	// AssetFile is the absolute host path of Asset; never serialized.
	AssetFile string `json:"-"`
}

// GeneratedFile is a file the compiler synthesizes rather than copies from
// an asset: for example a CSS override derived from a Theme palette.
type GeneratedFile struct {
	Path       string             `json:"path"`
	Mode       string             `json:"mode"`
	Content    string             `json:"content"`
	Provenance []model.Provenance `json:"provenance"`
}

// ImageInfoPath is the image-owned summary of the artifact identity. It is
// not os-release: the platform's distribution identity stays the vendor's.
const ImageInfoPath = "/usr/share/deskos/image-info.json"

// TrustAnchorInstall is one CA certificate the image places in the platform
// trust store's anchors directory. The trust store is regenerated by
// TrustStoreUpdate after the anchors are copied.
type TrustAnchorInstall struct {
	Name       string             `json:"name"`
	Path       string             `json:"path"`
	SHA256     string             `json:"sha256"`
	Asset      string             `json:"asset"`
	Provenance []model.Provenance `json:"provenance"`

	// AssetFile is the absolute host path of Asset; never serialized.
	AssetFile string `json:"-"`
}

// TrustBlockInstall is one CA certificate the image adds to the platform trust
// store's blocklist instead of its anchors directory: p11-kit marks it
// distrusted, so update-ca-trust leaves it out of every extracted bundle and a
// chain that ends at it is rejected. The path is the platform's blocklist
// directory, not a resource-chosen location.
type TrustBlockInstall struct {
	Name       string             `json:"name"`
	Path       string             `json:"path"`
	SHA256     string             `json:"sha256"`
	Asset      string             `json:"asset"`
	Provenance []model.Provenance `json:"provenance"`

	// AssetFile is the absolute host path of Asset; never serialized.
	AssetFile string `json:"-"`
}

// TrustStoreUpdate regenerates the platform trust store after the image
// copies the trust anchors. Command is a platform fact, a bare command name
// with no arguments.
type TrustStoreUpdate struct {
	Command    string             `json:"command"`
	Provenance []model.Provenance `json:"provenance"`
}

// DesktopEntry is an application launcher generated at Path. Exec is a
// Binaries destination; IconPath is a Files entry found by the name Icon.
type DesktopEntry struct {
	ID             string             `json:"id"`
	Path           string             `json:"path"`
	Name           string             `json:"name"`
	Comment        string             `json:"comment,omitempty"`
	Exec           string             `json:"exec"`
	Icon           string             `json:"icon"`
	IconPath       string             `json:"iconPath"`
	Categories     []string           `json:"categories"`
	StartupWMClass string             `json:"startupWMClass,omitempty"`
	Provenance     []model.Provenance `json:"provenance"`
}

// IconCacheUpdate regenerates the GTK icon cache of an icon theme directory
// after image files are copied, since package triggers do not run for them. The
// command is the platform's: Core does not know which tool refreshes a cache nor
// how that tool is invoked.
type IconCacheUpdate struct {
	Dir        string             `json:"dir"`
	Command    string             `json:"command"`
	Provenance []model.Provenance `json:"provenance"`
}

// DconfDatabase is a system dconf database carrying defaults and locks.
type DconfDatabase struct {
	Name string `json:"name"`
	// LoginScreen is the database the greeter reads. Login-screen keys go there,
	// because GDM does not read the session's database.
	LoginScreen string         `json:"loginScreen,omitempty"`
	Defaults    []DconfDefault `json:"defaults"`
	Locks       []DconfLock    `json:"locks"`
}

// DconfDefault is one key default. Value is GVariant text format.
type DconfDefault struct {
	Key        string             `json:"key"`
	Type       string             `json:"type"`
	Value      string             `json:"value"`
	Setting    string             `json:"setting"`
	Provenance []model.Provenance `json:"provenance"`
}

// GSettingsVendorDefault changes a schema default through a GLib vendor
// override. It reaches sessions whose dconf profile does not read the
// DeskOS dconf database, such as GNOME Initial Setup. Value is GVariant text.
type GSettingsVendorDefault struct {
	Schema     string             `json:"schema"`
	Key        string             `json:"key"`
	Type       string             `json:"type"`
	Value      string             `json:"value"`
	Setting    string             `json:"setting"`
	Provenance []model.Provenance `json:"provenance"`
}

// KernelArgument is a default kernel argument carried by the image
// (bootc kargs.d); bootc applies it at install and on updates.
type KernelArgument struct {
	Arg        string             `json:"arg"`
	Setting    string             `json:"setting"`
	Provenance []model.Provenance `json:"provenance"`
}

// InitramfsRegeneration rebuilds the initramfs of every kernel in the image
// with the given dracut modules added.
type InitramfsRegeneration struct {
	DracutModules []string           `json:"dracutModules"`
	Provenance    []model.Provenance `json:"provenance"`
}

// PlymouthTheme is an image-owned two-step Plymouth theme made the default
// theme. Its directory holds the theme file, the watermark (a Files entry)
// and a copy of the frames of FramesFrom, a package-owned image directory.
type PlymouthTheme struct {
	Name       string             `json:"name"`
	Dir        string             `json:"dir"`
	FramesFrom string             `json:"framesFrom"`
	Watermark  string             `json:"watermark"`
	Setting    string             `json:"setting"`
	Provenance []model.Provenance `json:"provenance"`
}

type DconfLock struct {
	Key        string             `json:"key"`
	Setting    string             `json:"setting"`
	Provenance []model.Provenance `json:"provenance"`
}

type SystemdEnable struct {
	Unit       string             `json:"unit"`
	Provenance []model.Provenance `json:"provenance"`
}

// SystemdMask masks a platform unit so it never starts.
type SystemdMask struct {
	Unit       string             `json:"unit"`
	Provenance []model.Provenance `json:"provenance"`
}

// Update kinds; the backend maps each to one fixed command.
const (
	UpdateImage      = "image"
	UpdateFlatpak    = "flatpak"
	UpdateImageApply = "image-apply"
)

// ScheduledUpdate is an unattended update run by a generated service from a
// generated, enabled timer. A stage update never restarts or reboots the
// machine; UpdateImageApply is the explicit opt-in that does.
type ScheduledUpdate struct {
	Kind            string `json:"kind"`
	Service         string `json:"service"`
	Timer           string `json:"timer"`
	Schedule        string `json:"schedule,omitempty"`
	RandomizedDelay string `json:"randomizedDelay,omitempty"`
	RequireACPower  bool   `json:"requireACPower,omitempty"`
	// Apply fields are set only by UpdateImageApply. Days and At/Window are
	// semantic: the backend owns the systemd calendar syntax.
	Days       []string           `json:"days,omitempty"`
	At         string             `json:"at,omitempty"`
	Window     *UpdateWindow      `json:"window,omitempty"`
	Timezone   string             `json:"timezone,omitempty"`
	Provenance []model.Provenance `json:"provenance"`
}

// UpdateWindow is the time during which a scheduled apply may start.
type UpdateWindow struct {
	Start    string `json:"start"`
	Duration string `json:"duration"`
}

type DefaultTarget struct {
	Target     string             `json:"target"`
	Provenance []model.Provenance `json:"provenance"`
}

// Flatpak remote transports. The plan carries the transport because the
// backend renders a different remote file for each one.
const (
	FlatpakTransportOSTree = "ostree"
	FlatpakTransportOCI    = "oci"
)

// Provisioning is intent materialized when a machine is provisioned. The
// descriptors are image-owned; the content they describe is not.
type Provisioning struct {
	FlatpakRemotes      []FlatpakRemote     `json:"flatpakRemotes"`
	FlatpakApplications []FlatpakPreinstall `json:"flatpakApplications"`
	// FlatpakRemovedRemotes are remotes the base carries and the workstation
	// retires. The removal is image-level: it is not `flatpak uninstall`, so
	// applications already installed from that remote stay on an updated machine
	// (docs/adr/0017).
	FlatpakRemovedRemotes []FlatpakRemoval `json:"flatpakRemovedRemotes,omitempty"`
	// FlatpakPreinstallUnit is the systemd unit that runs the upstream
	// `flatpak preinstall` at startup; empty when nothing is preinstalled.
	FlatpakPreinstallUnit string `json:"flatpakPreinstallUnit,omitempty"`
	// FlatpakAuthenticatorUnit is the systemd unit that points OCI remotes at
	// their authenticator at startup; empty when no remote declares one.
	FlatpakAuthenticatorUnit string `json:"flatpakAuthenticatorUnit,omitempty"`
}

// FlatpakRemoval is one retired remote with the reason the workstation gave.
type FlatpakRemoval struct {
	Name       string             `json:"name"`
	Reason     string             `json:"reason"`
	Provenance []model.Provenance `json:"provenance"`
}

type FlatpakRemote struct {
	Name          string             `json:"name"`
	Title         string             `json:"title"`
	Transport     string             `json:"transport"`
	URL           string             `json:"url"`
	Homepage      string             `json:"homepage,omitempty"`
	Comment       string             `json:"comment,omitempty"`
	Description   string             `json:"description,omitempty"`
	CollectionID  string             `json:"collectionID,omitempty"`
	Authenticator string             `json:"authenticator,omitempty"`
	GPGKey        string             `json:"gpgKey,omitempty"`
	GPGKeySHA256  string             `json:"gpgKeySHA256,omitempty"`
	Provenance    []model.Provenance `json:"provenance"`
}

// RemoteURL is the URL as flatpak spells it: the OCI transport carries an oci+
// scheme prefix, every other transport is the URL itself.
func (r FlatpakRemote) RemoteURL() string {
	if r.Transport == FlatpakTransportOCI {
		return "oci+" + r.URL
	}
	return r.URL
}

type FlatpakPreinstall struct {
	ID           string             `json:"id"`
	Branch       string             `json:"branch"`
	Remote       string             `json:"remote"`
	CollectionID string             `json:"collectionID,omitempty"`
	Provenance   []model.Provenance `json:"provenance"`
}

// Enrollment is reserved for organizational enrollment (identity join,
// device certificates). Nothing is emitted in v1alpha1.
type Enrollment struct{}

// Lowerer translates composed semantic intent of one domain into Plan IR,
// using only facts from the platform.
type Lowerer interface {
	Name() string
	Lower(c *compose.Composition, p *Plan) error
}

// AddPackage adds an RPM package, merging provenance with existing entries.
func (p *Plan) AddPackage(name string, prov ...model.Provenance) {
	p.Artifact.Packages = append(p.Artifact.Packages, PackageInstall{Name: name, Provenance: prov})
}

// MaskUnit adds a systemd unit to mask.
func (p *Plan) MaskUnit(unit string, prov ...model.Provenance) {
	p.Artifact.SystemdMasks = append(p.Artifact.SystemdMasks, SystemdMask{Unit: unit, Provenance: prov})
}

// EnableUnit adds a systemd unit to enable.
func (p *Plan) EnableUnit(unit string, prov ...model.Provenance) {
	p.Artifact.SystemdUnits = append(p.Artifact.SystemdUnits, SystemdEnable{Unit: unit, Provenance: prov})
}

// Normalize sorts every collection, merges duplicate set entries and
// rejects conflicting file destinations. It makes the Plan canonical.
func (p *Plan) Normalize() error {
	a := &p.Artifact
	sort.Slice(a.Labels, func(i, j int) bool { return a.Labels[i].Name < a.Labels[j].Name })
	sort.Slice(a.RpmRepositories, func(i, j int) bool { return a.RpmRepositories[i].ID < a.RpmRepositories[j].ID })
	sort.Slice(a.PackageGroups, func(i, j int) bool { return a.PackageGroups[i].Name < a.PackageGroups[j].Name })
	for i := range a.PackageGroups {
		a.PackageGroups[i].ExcludePackages = sortedUnique(a.PackageGroups[i].ExcludePackages)
	}
	a.RemovePackages = mergeByName(a.RemovePackages, func(x PackageRemove) string { return x.Name },
		func(x *PackageRemove) *[]model.Provenance { return &x.Provenance })
	a.Packages = mergeByName(a.Packages, func(x PackageInstall) string { return x.Name },
		func(x *PackageInstall) *[]model.Provenance { return &x.Provenance })
	a.SystemdUnits = mergeByName(a.SystemdUnits, func(x SystemdEnable) string { return x.Unit },
		func(x *SystemdEnable) *[]model.Provenance { return &x.Provenance })
	a.SystemdMasks = mergeByName(a.SystemdMasks, func(x SystemdMask) string { return x.Unit },
		func(x *SystemdMask) *[]model.Provenance { return &x.Provenance })
	for _, m := range a.SystemdMasks {
		for _, u := range a.SystemdUnits {
			if u.Unit == m.Unit {
				return fmt.Errorf("systemd unit %s is both enabled and masked", m.Unit)
			}
		}
	}
	sort.Slice(a.ScheduledUpdates, func(i, j int) bool { return a.ScheduledUpdates[i].Kind < a.ScheduledUpdates[j].Kind })
	for i, u := range a.ScheduledUpdates {
		if i > 0 && u.Kind == a.ScheduledUpdates[i-1].Kind {
			return fmt.Errorf("scheduled %s update is defined twice", u.Kind)
		}
		a.ScheduledUpdates[i].Provenance = uniq(a.ScheduledUpdates[i].Provenance)
	}
	sort.Slice(a.Extensions, func(i, j int) bool { return a.Extensions[i].UUID < a.Extensions[j].UUID })
	for i := 1; i < len(a.Extensions); i++ {
		x, y := a.Extensions[i-1], a.Extensions[i]
		if x.UUID == y.UUID && (x.URL != y.URL || x.SHA256 != y.SHA256) {
			return fmt.Errorf("extension %s is delivered twice with different sources", x.UUID)
		}
	}
	for i := range a.Extensions {
		a.Extensions[i].Provenance = uniq(a.Extensions[i].Provenance)
	}
	sort.Slice(a.RpmFiles, func(i, j int) bool { return a.RpmFiles[i].URL < a.RpmFiles[j].URL })
	sort.Slice(a.Binaries, func(i, j int) bool { return a.Binaries[i].Destination < a.Binaries[j].Destination })
	sort.Slice(a.Files, func(i, j int) bool { return a.Files[i].Path < a.Files[j].Path })
	for i := 1; i < len(a.Files); i++ {
		x, y := a.Files[i-1], a.Files[i]
		if x.Path == y.Path {
			if x.SHA256 != y.SHA256 {
				return fmt.Errorf("conflicting content for image file %s\n  from %s\n  and  %s", x.Path, x.Asset, y.Asset)
			}
			a.Files[i].Provenance = append(a.Files[i].Provenance, x.Provenance...)
			a.Files = append(a.Files[:i-1], a.Files[i:]...)
			i--
		}
	}
	for i := range a.Files {
		a.Files[i].Provenance = uniq(a.Files[i].Provenance)
	}
	sort.Slice(a.TrustAnchors, func(i, j int) bool { return a.TrustAnchors[i].Name < a.TrustAnchors[j].Name })
	for i := 1; i < len(a.TrustAnchors); i++ {
		if a.TrustAnchors[i].Name == a.TrustAnchors[i-1].Name {
			return fmt.Errorf("trust anchor %s is defined twice", a.TrustAnchors[i].Name)
		}
	}
	for i := range a.TrustAnchors {
		a.TrustAnchors[i].Provenance = uniq(a.TrustAnchors[i].Provenance)
	}
	for _, t := range a.TrustAnchors {
		if hasFile(a.Files, t.Path) {
			return fmt.Errorf("trust anchor %s and an image file share the destination %s", t.Name, t.Path)
		}
	}
	if a.TrustStore != nil {
		a.TrustStore.Provenance = uniq(a.TrustStore.Provenance)
	}
	sort.Slice(a.TrustBlocklist, func(i, j int) bool { return a.TrustBlocklist[i].Name < a.TrustBlocklist[j].Name })
	for i := 1; i < len(a.TrustBlocklist); i++ {
		if a.TrustBlocklist[i].Name == a.TrustBlocklist[i-1].Name {
			return fmt.Errorf("distrusted certificate %s is defined twice", a.TrustBlocklist[i].Name)
		}
	}
	for i := range a.TrustBlocklist {
		a.TrustBlocklist[i].Provenance = uniq(a.TrustBlocklist[i].Provenance)
	}
	for _, b := range a.TrustBlocklist {
		for _, t := range a.TrustAnchors {
			if b.Name == t.Name {
				return fmt.Errorf("%s is both a trust anchor and a distrusted certificate", b.Name)
			}
		}
		if hasFile(a.Files, b.Path) {
			return fmt.Errorf("distrusted certificate %s and an image file share the destination %s", b.Name, b.Path)
		}
	}
	if (len(a.TrustAnchors) > 0 || len(a.TrustBlocklist) > 0) && a.TrustStore == nil {
		return fmt.Errorf("trust anchors and distrusted certificates need a trust store update")
	}
	if a.TrustStore != nil && len(a.TrustAnchors) == 0 && len(a.TrustBlocklist) == 0 {
		return fmt.Errorf("a trust store update needs at least one trust anchor or distrusted certificate")
	}
	sort.Slice(a.DesktopEntries, func(i, j int) bool { return a.DesktopEntries[i].ID < a.DesktopEntries[j].ID })
	for i, e := range a.DesktopEntries {
		if i > 0 && e.ID == a.DesktopEntries[i-1].ID {
			return fmt.Errorf("desktop entry %s is defined twice", e.ID)
		}
		if !hasBinary(a.Binaries, e.Exec) {
			return fmt.Errorf("desktop entry %s: %s is not a binary destination of the plan", e.ID, e.Exec)
		}
		if !hasFile(a.Files, e.IconPath) {
			return fmt.Errorf("desktop entry %s: icon %s is not an image file of the plan", e.ID, e.IconPath)
		}
		a.DesktopEntries[i].Provenance = uniq(a.DesktopEntries[i].Provenance)
	}
	a.IconCaches = mergeByName(a.IconCaches, func(x IconCacheUpdate) string { return x.Dir },
		func(x *IconCacheUpdate) *[]model.Provenance { return &x.Provenance })
	sort.Slice(a.GSettings, func(i, j int) bool {
		x, y := a.GSettings[i], a.GSettings[j]
		if x.Schema != y.Schema {
			return x.Schema < y.Schema
		}
		return x.Key < y.Key
	})
	for i := 1; i < len(a.GSettings); i++ {
		x, y := a.GSettings[i-1], a.GSettings[i]
		if x.Schema == y.Schema && x.Key == y.Key {
			if x.Type != y.Type || x.Value != y.Value {
				return fmt.Errorf("conflicting GSettings vendor defaults for %s %s: %s (%s) and %s (%s)", x.Schema, x.Key, x.Value, x.Setting, y.Value, y.Setting)
			}
			a.GSettings[i].Provenance = append(a.GSettings[i].Provenance, x.Provenance...)
			a.GSettings = append(a.GSettings[:i-1], a.GSettings[i:]...)
			i--
		}
	}
	for i := range a.GSettings {
		a.GSettings[i].Provenance = uniq(a.GSettings[i].Provenance)
	}
	sort.Slice(a.KernelArguments, func(i, j int) bool { return a.KernelArguments[i].Arg < a.KernelArguments[j].Arg })
	for i := 1; i < len(a.KernelArguments); i++ {
		if a.KernelArguments[i].Arg == a.KernelArguments[i-1].Arg {
			a.KernelArguments[i].Provenance = append(a.KernelArguments[i].Provenance, a.KernelArguments[i-1].Provenance...)
			a.KernelArguments = append(a.KernelArguments[:i-1], a.KernelArguments[i:]...)
			i--
		}
	}
	for i := range a.KernelArguments {
		a.KernelArguments[i].Provenance = uniq(a.KernelArguments[i].Provenance)
	}
	if a.Initramfs != nil {
		sort.Strings(a.Initramfs.DracutModules)
		a.Initramfs.Provenance = uniq(a.Initramfs.Provenance)
	}
	if t := a.PlymouthTheme; t != nil {
		t.Provenance = uniq(t.Provenance)
		if a.Initramfs == nil {
			return fmt.Errorf("boot splash theme %s needs an initramfs regeneration", t.Name)
		}
		if !hasFile(a.Files, t.Watermark) {
			return fmt.Errorf("boot splash theme %s: watermark %s is not an image file of the plan", t.Name, t.Watermark)
		}
	}
	if a.Dconf != nil {
		sort.Slice(a.Dconf.Defaults, func(i, j int) bool { return a.Dconf.Defaults[i].Key < a.Dconf.Defaults[j].Key })
		sort.Slice(a.Dconf.Locks, func(i, j int) bool { return a.Dconf.Locks[i].Key < a.Dconf.Locks[j].Key })
	}
	sort.Strings(a.EnabledExtensions)
	pr := &p.Provisioning
	sort.Slice(pr.FlatpakRemotes, func(i, j int) bool { return pr.FlatpakRemotes[i].Name < pr.FlatpakRemotes[j].Name })
	sort.Slice(pr.FlatpakApplications, func(i, j int) bool { return pr.FlatpakApplications[i].ID < pr.FlatpakApplications[j].ID })
	sort.Slice(pr.FlatpakRemovedRemotes, func(i, j int) bool { return pr.FlatpakRemovedRemotes[i].Name < pr.FlatpakRemovedRemotes[j].Name })
	sort.Strings(p.Warnings)
	nonNil(p)
	return nil
}

func mergeByName[T any](in []T, name func(T) string, prov func(*T) *[]model.Provenance) []T {
	byName := map[string]int{}
	var out []T
	for _, x := range in {
		if i, ok := byName[name(x)]; ok {
			*prov(&out[i]) = append(*prov(&out[i]), *prov(&x)...)
			continue
		}
		byName[name(x)] = len(out)
		out = append(out, x)
	}
	sort.Slice(out, func(i, j int) bool { return name(out[i]) < name(out[j]) })
	for i := range out {
		*prov(&out[i]) = uniq(*prov(&out[i]))
	}
	return out
}

func uniq(ps []model.Provenance) []model.Provenance {
	sort.Slice(ps, func(i, j int) bool { return ps[i].Less(ps[j]) })
	out := ps[:0]
	for i, x := range ps {
		if i > 0 && x == ps[i-1] {
			continue
		}
		out = append(out, x)
	}
	return out
}

// nonNil replaces nil slices with empty ones so JSON shows [] consistently.
func nonNil(p *Plan) {
	a := &p.Artifact
	if a.Labels == nil {
		a.Labels = []Label{}
	}
	if a.RpmRepositories == nil {
		a.RpmRepositories = []RpmRepository{}
	}
	if a.AptRepositories == nil {
		a.AptRepositories = []AptRepository{}
	}
	if a.PackageGroups == nil {
		a.PackageGroups = []PackageGroupInstall{}
	}
	if a.Packages == nil {
		a.Packages = []PackageInstall{}
	}
	if a.RpmFiles == nil {
		a.RpmFiles = []RpmFileInstall{}
	}
	if a.Binaries == nil {
		a.Binaries = []VerifiedBinaryInstall{}
	}
	if a.Files == nil {
		a.Files = []FileInstall{}
	}
	if a.TrustAnchors == nil {
		a.TrustAnchors = []TrustAnchorInstall{}
	}
	if a.TrustBlocklist == nil {
		a.TrustBlocklist = []TrustBlockInstall{}
	}
	if a.DesktopEntries == nil {
		a.DesktopEntries = []DesktopEntry{}
	}
	if a.IconCaches == nil {
		a.IconCaches = []IconCacheUpdate{}
	}
	if a.KernelArguments == nil {
		a.KernelArguments = []KernelArgument{}
	}
	if a.GSettings == nil {
		a.GSettings = []GSettingsVendorDefault{}
	}
	if a.SystemdUnits == nil {
		a.SystemdUnits = []SystemdEnable{}
	}
	if a.SystemdMasks == nil {
		a.SystemdMasks = []SystemdMask{}
	}
	if a.ScheduledUpdates == nil {
		a.ScheduledUpdates = []ScheduledUpdate{}
	}
	if p.Profiles == nil {
		p.Profiles = []Profile{}
	}
	if p.Provisioning.FlatpakRemotes == nil {
		p.Provisioning.FlatpakRemotes = []FlatpakRemote{}
	}
	if p.Provisioning.FlatpakApplications == nil {
		p.Provisioning.FlatpakApplications = []FlatpakPreinstall{}
	}
}

// JSON returns the canonical encoding of the plan.
func (p *Plan) JSON() ([]byte, error) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	enc.SetIndent("", "  ")
	if err := enc.Encode(p); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

func hasFile(files []FileInstall, p string) bool {
	for _, f := range files {
		if f.Path == p {
			return true
		}
	}
	return false
}

func hasBinary(bins []VerifiedBinaryInstall, dest string) bool {
	for _, b := range bins {
		if b.Destination == dest {
			return true
		}
	}
	return false
}

func sortedUnique(in []string) []string {
	if len(in) == 0 {
		return nil
	}
	out := append([]string(nil), in...)
	sort.Strings(out)
	return slices.Compact(out)
}
