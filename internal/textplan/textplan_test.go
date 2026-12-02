package textplan

import (
	"bytes"
	"strings"
	"testing"

	"github.com/deskosproject/deskos-core/internal/model"
	"github.com/deskosproject/deskos-core/internal/plan"
)

// render writes one plan and returns the text a reader would see. Write's
// tabwriter pads cells with spaces, so a test asserts within one line rather
// than across a whole row.
func render(t *testing.T, p *plan.Plan) string {
	t.Helper()
	var b bytes.Buffer
	if err := Write(&b, p); err != nil {
		t.Fatalf("Write: %v", err)
	}
	return b.String()
}

// lineWith returns the one output line containing want, and fails when no line
// does. Cell padding makes an exact row assertion depend on the widest row in
// the table, so the row is found by a token and its remaining facts asserted
// against that line.
func lineWith(t *testing.T, out, want string) string {
	t.Helper()
	for _, line := range strings.Split(out, "\n") {
		if strings.Contains(line, want) {
			return line
		}
	}
	t.Fatalf("no line contains %q:\n%s", want, out)
	return ""
}

func provenance(layer, resource string) []model.Provenance {
	return []model.Provenance{{Layer: layer, Resource: resource, Source: "resources/test.yaml"}}
}

func testPlan() *plan.Plan {
	return &plan.Plan{
		Workstation: plan.Workstation{Name: "deskos-core-centos-stream-10", DisplayName: "DeskOS Core"},
		Platform: plan.Platform{
			Name:            "centos-stream-10",
			DisplayName:     "CentOS Stream 10",
			Redistributable: true,
		},
		Profiles: []plan.Profile{{Name: "deskos-core", Layer: "foundation"}},
		Artifact: plan.Artifact{
			BaseImage: plan.BaseImage{Image: "quay.io/centos-bootc/centos-bootc", Digest: "sha256:0123456789ab"},
		},
	}
}

func TestWriteWorkstationAndPlatform(t *testing.T) {
	out := render(t, testPlan())
	for _, want := range []string{
		"WORKSTATION\n  deskos-core-centos-stream-10 (DeskOS Core)\n",
		"PLATFORM\n  CentOS Stream 10 (centos-stream-10)\n",
		"base image: quay.io/centos-bootc/centos-bootc (pinned sha256:0123456789ab)",
		"publication: redistributable",
		"foundation:",
	} {
		if !strings.Contains(out, want) {
			t.Errorf("output lacks %q:\n%s", want, out)
		}
	}
	// A redistributable platform does not warn about redistribution, and it
	// needs no subscription.
	if strings.Contains(out, "must not be publicly redistributed") {
		t.Errorf("redistributable platform was called private:\n%s", out)
	}
	if strings.Contains(out, "requires a subscription") {
		t.Errorf("platform without a subscription requirement printed one:\n%s", out)
	}
}

// The other identity: no display name, no digest, private and subscription
// built. Each of these is a branch that the reference workstations never take.
func TestWriteAnUnpinnedPrivatePlatform(t *testing.T) {
	p := testPlan()
	p.Workstation.DisplayName = ""
	p.Platform.Redistributable = false
	p.Platform.RequiresSubscription = true
	p.Artifact.BaseImage.Digest = ""

	out := render(t, p)
	for _, want := range []string{
		"WORKSTATION\n  deskos-core-centos-stream-10\n",
		"not pinned by digest",
		"publication: private, must not be publicly redistributed",
		"build host: requires a subscription (factory credential, not part of resources)",
	} {
		if !strings.Contains(out, want) {
			t.Errorf("output lacks %q:\n%s", want, out)
		}
	}
	if strings.Contains(out, "pinned sha256") {
		t.Errorf("an unpinned base image printed a digest:\n%s", out)
	}
}

// An artifact row carries state the plan decided, and the text form is where a
// reader checks it: a disabled repository and a disabled GPG check are not
// visible anywhere else before the build.
func TestWriteRepositoryAndPackageGroupRows(t *testing.T) {
	p := testPlan()
	p.Artifact.RpmRepositories = []plan.RpmRepository{
		{ID: "baseos", BaseURL: "https://example.invalid/baseos", Enabled: true, GPGCheck: true, Provenance: provenance("foundation", "RpmRepository/baseos")},
		{ID: "extras", BaseURL: "https://example.invalid/extras", Enabled: false, GPGCheck: false, Provenance: provenance("role", "RpmRepository/extras")},
	}
	p.Artifact.PackageGroups = []plan.PackageGroupInstall{{
		Name:            "core",
		Members:         []string{"a", "b"},
		ExcludePackages: []string{"b"},
		Provenance:      provenance("foundation", "PackageSet/core"),
	}}

	out := render(t, p)
	if line := lineWith(t, out, "extras"); !strings.Contains(line, "(disabled after build) (GPG check disabled)") {
		t.Errorf("disabled repository row lacks its states: %q", line)
	}
	if line := lineWith(t, out, "baseos"); strings.Contains(line, "disabled") {
		t.Errorf("enabled repository row was called disabled: %q", line)
	}
	if line := lineWith(t, out, "-> a, b (without b)"); !strings.Contains(line, "[foundation PackageSet/core]") {
		t.Errorf("package group row lacks its provenance: %q", line)
	}
}

func TestWriteScheduledUpdates(t *testing.T) {
	p := testPlan()
	p.Artifact.ScheduledUpdates = []plan.ScheduledUpdate{
		{
			Kind: plan.UpdateImage, Service: "deskos-update.service", Timer: "deskos-update.timer",
			Schedule: "daily", RandomizedDelay: "1h", RequireACPower: true,
			Provenance: provenance("foundation", "UpdatePolicy/core"),
		},
		{
			Kind: plan.UpdateImageApply, Service: "deskos-update-apply.service", Timer: "deskos-update-apply.timer",
			Days: []string{"mon", "wed"}, At: "03:00", Timezone: "UTC", RequireACPower: true,
			Provenance: provenance("foundation", "UpdatePolicy/core"),
		},
	}

	out := render(t, p)
	image := lineWith(t, out, "random delay")
	for _, want := range []string{"daily", "1h", "on AC power only", "deskos-update.timer"} {
		if !strings.Contains(image, want) {
			t.Errorf("stage update row lacks %q: %q", want, image)
		}
	}
	if line := lineWith(t, out, "reboots"); !strings.Contains(line, "mon,wed at 03:00 UTC, on AC power only; reboots") ||
		!strings.Contains(line, "deskos-update-apply.timer") {
		t.Errorf("apply row lacks its window facts: %q", line)
	}
}

// A window replaces the single time, and a plan without a timezone prints
// none rather than an empty suffix.
func TestWriteApplyWindowWithoutTimezone(t *testing.T) {
	p := testPlan()
	p.Artifact.ScheduledUpdates = []plan.ScheduledUpdate{{
		Kind: plan.UpdateImageApply, Timer: "deskos-update-apply.timer", Days: []string{"sat"},
		Window: &plan.UpdateWindow{Start: "02:00", Duration: "2h"},
	}}

	line := lineWith(t, render(t, p), "reboots")
	if !strings.Contains(line, "window 02:00 for 2h") {
		t.Errorf("apply row lacks its window: %q", line)
	}
	if strings.Contains(line, " at ") {
		t.Errorf("a windowed apply printed a single time as well: %q", line)
	}
}

// The blocks that are printed only when the plan carries them, and the empty
// sections that say none, are both part of the contract: an empty list that
// prints nothing at all hides a section that exists.
func TestWriteOptionalBlocksAndEmptySections(t *testing.T) {
	p := testPlan()
	p.Artifact.Dconf = &plan.DconfDatabase{
		Name: "distro",
		Defaults: []plan.DconfDefault{{
			Setting: "org.gnome.desktop.interface", Key: "color-scheme", Value: "'prefer-dark'",
			Provenance: provenance("foundation", "GnomeProfile/core"),
		}},
		Locks: []plan.DconfLock{{
			Setting: "org.gnome.desktop.lockdown", Key: "disable-user-switching",
			Provenance: provenance("foundation", "GnomeProfile/core"),
		}},
	}
	p.Artifact.Initramfs = &plan.InitramfsRegeneration{DracutModules: []string{"plymouth", "resume"}}
	p.Artifact.PlymouthTheme = &plan.PlymouthTheme{
		Name: "deskos", Dir: "/usr/share/plymouth/themes/deskos",
		FramesFrom: "/usr/share/plymouth/themes/spinner", Watermark: "/usr/share/plymouth/themes/deskos/watermark.png",
	}
	p.Artifact.DefaultTarget = &plan.DefaultTarget{Target: "graphical.target"}

	out := render(t, p)
	for _, want := range []string{
		"GNOME defaults (dconf system database distro)",
		"color-scheme = 'prefer-dark'",
		"GNOME locks",
		"rebuilt with dracut modules: plymouth, resume",
		"Boot splash theme (default)",
		"Default target\n    graphical.target",
	} {
		if !strings.Contains(out, want) {
			t.Errorf("output lacks %q:\n%s", want, out)
		}
	}

	// Without a dconf database the section still names itself and says none.
	out = render(t, testPlan())
	for _, want := range []string{
		"  GNOME defaults\n    none\n",
		"  Packages\n    none\n",
		"  Scheduled updates\n    none\n",
		"  Binary artifacts\n    none\n",
	} {
		if !strings.Contains(out, want) {
			t.Errorf("empty artifact output lacks %q:\n%s", want, out)
		}
	}
	if strings.Contains(out, "Initramfs") || strings.Contains(out, "Boot splash theme") || strings.Contains(out, "Default target") {
		t.Errorf("an artifact without optional blocks printed one:\n%s", out)
	}
}

func TestWriteProvisioning(t *testing.T) {
	if out := render(t, testPlan()); !strings.Contains(out, "PROVISIONING\n  none\n") {
		t.Errorf("provisioning section without content is not none:\n%s", out)
	}

	p := testPlan()
	p.Provisioning.FlatpakRemotes = []plan.FlatpakRemote{
		{Name: "deskos", Transport: plan.FlatpakTransportOCI, URL: "https://example.invalid/flatpak", Provenance: provenance("foundation", "FlatpakRemote/deskos")},
		{Name: "fedora", Transport: plan.FlatpakTransportOSTree, URL: "https://example.invalid/ostree", Provenance: provenance("foundation", "FlatpakRemote/fedora")},
	}
	p.Provisioning.FlatpakApplications = []plan.FlatpakPreinstall{
		{ID: "org.example.App", Branch: "stable", Remote: "deskos", Provenance: provenance("foundation", "FlatpakSet/core")},
	}
	p.Provisioning.FlatpakRemovedRemotes = []plan.FlatpakRemoval{
		{Name: "retired", Reason: "upstream stopped publishing", Provenance: provenance("foundation", "Platform/centos-stream-10")},
	}

	out := render(t, p)
	// The OCI transport is printed the way flatpak spells it; the ostree
	// transport is the URL itself.
	if line := lineWith(t, out, "https://example.invalid/flatpak"); !strings.Contains(line, "oci+https://example.invalid/flatpak") {
		t.Errorf("OCI remote row lacks its scheme: %q", line)
	}
	if line := lineWith(t, out, "https://example.invalid/ostree"); strings.Contains(line, "oci+") {
		t.Errorf("ostree remote row was given the OCI scheme: %q", line)
	}
	if !strings.Contains(out, "org.example.App//stable") {
		t.Errorf("application row lacks its branch:\n%s", out)
	}
	if line := lineWith(t, out, "upstream stopped publishing"); !strings.Contains(line, "retired") {
		t.Errorf("retired remote row lacks its name: %q", line)
	}
}

// A workstation that only retires a remote still has a provisioning section,
// and it is not "none".
func TestWriteProvisioningWithOnlyRetiredRemotes(t *testing.T) {
	p := testPlan()
	p.Provisioning.FlatpakRemovedRemotes = []plan.FlatpakRemoval{
		{Name: "retired", Reason: "unmaintained", Provenance: provenance("foundation", "Platform/centos-stream-10")},
	}

	out := render(t, p)
	if strings.Contains(out, "PROVISIONING\n  none\n") {
		t.Errorf("a retired remote was reported as nothing to provision:\n%s", out)
	}
	if !strings.Contains(out, "Flatpak remotes retired (image only; applications already installed stay)") {
		t.Errorf("output lacks the retired remote section:\n%s", out)
	}
	if line := lineWith(t, out, "unmaintained"); !strings.Contains(line, "retired") {
		t.Errorf("retired remote row lacks its name: %q", line)
	}
}

func TestWriteWarnings(t *testing.T) {
	if out := render(t, testPlan()); strings.Contains(out, "WARNINGS") {
		t.Errorf("a plan without warnings printed the section:\n%s", out)
	}

	p := testPlan()
	p.Warnings = []string{"PackageSet/core names a package the platform does not carry"}
	out := render(t, p)
	if !strings.Contains(out, "WARNINGS\n  PackageSet/core names a package the platform does not carry\n") {
		t.Errorf("the warnings section lacks its warning:\n%s", out)
	}
}

// The sections are read top down, so their order is part of what the output
// means. Warnings come last, after everything they qualify.
func TestWriteSectionOrder(t *testing.T) {
	p := testPlan()
	p.Warnings = []string{"w"}
	out := render(t, p)
	last := -1
	for _, want := range []string{"WORKSTATION", "PLATFORM", "PROFILES", "ARTIFACT", "PROVISIONING", "ENROLLMENT", "WARNINGS"} {
		i := strings.Index(out, want)
		if i < 0 {
			t.Fatalf("output lacks section %q:\n%s", want, out)
		}
		if i <= last {
			t.Errorf("section %q is out of order:\n%s", want, out)
		}
		last = i
	}
}

// origins is on every row, so its summary is the only place a reader learns
// which layer or resource contributed a value.
func TestOrigins(t *testing.T) {
	for name, tc := range map[string]struct {
		in   []model.Provenance
		want string
	}{
		"none": {want: "[]"},
		"deduplicated": {
			in: []model.Provenance{
				{Layer: "foundation", Resource: "Profile/core"},
				{Layer: "foundation", Resource: "Profile/core"},
			},
			want: "[foundation Profile/core]",
		},
		"no layer": {
			in:   []model.Provenance{{Resource: "Profile/core"}},
			want: "[Profile/core]",
		},
		"several, in order": {
			in: []model.Provenance{
				{Layer: "foundation", Resource: "Profile/core"},
				{Layer: "organization", Resource: "Profile/org"},
				{Layer: "foundation", Resource: "Profile/core"},
			},
			want: "[foundation Profile/core, organization Profile/org]",
		},
	} {
		t.Run(name, func(t *testing.T) {
			if got := origins(tc.in); got != tc.want {
				t.Errorf("origins = %q, want %q", got, tc.want)
			}
		})
	}
}
