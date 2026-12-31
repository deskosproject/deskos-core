# Roadmap

What each milestone has done and what it left. **No dates are implied.** Fleet
configuration management is outside every milestone.

| Today | State |
|---|---|
| Compiler | `v0.27.0` (2026-11-30): `PackageSet.systemGroups`, the group/GID ordering fix |
| Bases | CentOS Stream 10 `0df2ed8f`, AlmaLinux 10 `1006130a` (10.3.20261224.0), Fedora 45 `45.20261227.0` (`97713afc`), RHEL 10 `3cb313b8` (2026-12-24, kernel `6.12.0-264.29.1.el10_3`) |
| Open | Satellite content source (#466), GNOME coverage (#448, #446), and the registry prune tracked in the organization repository |

## Milestone 0: resource model (done)

Resources, schemas, layered composition, typed Plan, Containerfile backend, Core
on CentOS Stream 10 and RHEL 10, the example organization.

## Milestone 1: entitled RHEL build and boot (done, retired)

- The entitled build of `example-devops-rhel-10` (`0e65bf4b`) passed lint, the
  scans found no build-host identity, and both VM checks passed on its QCOW2 in
  the factory VM. That host was retired; RHEL now builds downstream, this
  repository builds and publishes the public platforms, and Ubuntu has its own
  repository ([ADR 0020](adr/0020-ubuntu-lives-in-its-own-repository.md)).
- RHEL's Flatpak 1.16 reads `/usr/share/flatpak/preinstall.d`, checked with a
  private workstation that declares Flathub apps.

## Milestone 1b: visual identity and boot

Design: [visual-identity-and-boot.md](design/visual-identity-and-boot.md).

1. First-boot wallpaper from the effective wallpaper. Seen in a CS10 VM.
2. `appearance.loginLogo` for GDM, with the DeskOS lockup. Dock semantics done;
   the reference workstations select `Profile/deskos-dock`. A session
   `desktopLogo` is not started.
3. Boot intent lives in `BootProfile` ([ADR 0006](adr/0006-bootprofile-tenth-kind.md)).
4. Quiet graphical boot with the stock Plymouth theme, seen on CS10 UEFI VMs and
   on RHEL 10.2 through the retired host.
5. DeskOS splash watermark (`BootProfile.watermark`), seen at boot and shutdown.

## Milestone 2: independent CentOS CI build

- **CI build:** `image-bootcheck.yml` builds both CentOS Stream 10 workstations into
  QCOW2 disks and runs the boot, session and first-boot checks, on pull requests,
  on `main` for image-changing paths, and on dispatch.
- **Publishing:** `image-publish.yml` runs weekly and publishes by itself
  ([Release model](architecture.md#release-model)).
- **Pinned base:** every shipped Platform pins a digest.
- **AlmaLinux 10 is shipped:** its image publishes from `image-publish.yml`
  and its status is in [platforms.md](platforms.md). Fedora 45 is shipped on the
  same path.
- **Decided (2026-10-24):** the three vendor-scriptlet lint warnings stand, and
  `bootc container lint` stays in report mode
  ([architecture.md](architecture.md#lint-warnings)).

## Milestone 3: VM boot and desktop tests

Harness: [`tests/vm/`](../tests/vm/README.md). Design:
[visual-identity-and-boot.md](design/visual-identity-and-boot.md) ("VM QA").

- **Tier A, unmodified artifact:** `bootcheck.py` boots the exact test disk
  through an overlay, classifies screendumps (splash, graphical) and checks ACPI
  shutdown, without matching against references.
- **Tier B, instrumented session:** `sessioncheck.py` adds a test user and GDM
  autologin through systemd credentials (SMBIOS type 11), writes the report to the
  serial port, and runs the probes in
  [checks.md](checks.md#workstation-behavior-matrix), including AT-SPI and opening
  an application since 2026-10-29.
- **First boot:** `firstbootcheck.py` adds no account and no session, and asks
  whether the wizard came up and whether an account could log in.
- **Tier C lifecycle:** `tests/lifecycle/driver.py` ran A → B → A on CS10,
  including power loss mid-upgrade and a candidate that cannot boot, recovered by
  its composefs verity. `lifecycle-test.yml` runs the full path weekly, not per
  pull request. Both interrupt windows are covered: the deployment write
  (2026-11-09, run `42588368979`) and the post-deployment window after the
  staged entry is active (2026-11-09, run `42710320711`).
- **Test ISO:** `tests/installer/` installs unattended in QEMU
  (`installer-test.yml`, dispatch only; last green 2026-10-26, run `40266578605`).
- **Published ISO:** installed from the published bytes on 2026-11-09, with the
  captures in [qa-published-iso.md](qa-published-iso.md). The first install found
  v0.25.1 unattended and destructive; v0.25.2 builds it with
  `installer/config.toml`, and the record shows the language, destination and
  encryption screens.
- **Installer payload pinning:** decided 2026-10-26
  ([installer-payload.md](design/installer-payload.md)); the installed system is
  the pinned digest.

**Remaining:** reboot and shutdown splash (recorded, not asserted: the guest
powers off in 0.4 s with one frame), reference matching (not planned), and
RHEL's checks downstream.

## Milestone 4: workstation E2E

Design: [session-e2e.md](design/session-e2e.md); prior art and what we take:
[session-e2e-prior-art.md](design/session-e2e-prior-art.md).

| Step | State |
|---|---|
| Session exposes its applications through AT-SPI | **done** 2026-10-29, run `40795106343` |
| Launch an application and see its window | **done** 2026-10-29, same run |
| Reach a Settings page | verified 2026-11-02 (run `41528142670`); the default panel label is asserted, the sidebar click is not |
| Lock and unlock | **done** 2026-11-03, run `41551588828` |
| Open and close a window through the tree | verified 2026-11-02 (run `41528142670`) |
| Promotion waits for E2E | yes: the publish job runs the checks and promotion follows it |

Keyboard injection for application interaction is deferred: Wayland needs the
remote-desktop portal, not a root helper. The lock screen is the exception, and
the harness types there through the hypervisor's VNC keyboard.

## Milestone 5: identity and provisioning

- **Domain join against a disposable FreeIPA.** `tests/identity/` holds the
  client profile, container fixture and join script; `identity-freeipa.yml` runs
  daily and on demand. The session asserts the join, SSSD and the directory user,
  then logs in at GDM with a home from `oddjob-mkhomedir` (2026-10-27).
- **AD membership.** `tests/identity/samba/` and `identity-ad.yml` join through
  the realm's own DNS and log in as `aduser@ad.example.com`. The join uses Samba's
  client: adcli's machine-password exchange is refused by Samba 4.23 and later.
- **Interactive GDM login.** The greeter asks for a name, the harness types the
  directory user and its generated password on the VNC keyboard, and the session
  starts as that user; FreeIPA run `41579749802` and AD run `41579749764`
  (2026-11-03) pass.
- **A realm with its own DNS.** FreeIPA runs integrated DNS and the client
  discovers it through SRV records; FreeIPA run `41631837345` (2026-11-03)
  passes.
- **AD trust.** `identity-ad-trust-container.yml` provisions the Samba DC and the
  FreeIPA server, proves DNS in both directions and the trust ports, establishes
  a one-way trust, and logs in at GDM as the AD user through it (2026-11-08).
  The cross-realm ticket check is the one from the RHEL 10 guide
  ([identity-validation.md](design/identity-validation.md)).
- **Corporate dconf lockdown.** `GnomeProfile.spec.locks` renders locks and the
  `lockdown` block models `org.gnome.desktop.lockdown.*`. The session check proves
  a locked key cannot change, `deskos report` lists the locks, and
  [locks.md](locks.md) says what they break; Core ships none.

## Milestone 6: compliance and supply chain

Plan: [ADR 0010](adr/0010-artifact-evidence-and-supply-chain.md); how-to:
[supply-chain.md](supply-chain.md).

- Declared SBOM (`deskosctl sbom`), installed SBOM with Syft, Grype scan, the
  comparison of the two and keyless signing with the installed SBOM attached:
  passed 2026-10-06 with 0 Critical.
- `TrustAnchor.blocklist` and `deskos-trust` keep a distrusted CA out of every
  extracted bundle; Core ships the October 2026 eMudhra roots (RHSB-2026-012).
- Promotion of one digest without a rebuild runs after the weekly build with an
  approval record ([promotion.md](design/promotion.md)).
- [ADR 0012](adr/0012-vulnerability-severity-and-vex-policy.md) blocks on
  Critical, tracks High, and wants every exception as OpenVEX or in
  `tests/supply-chain/exceptions.json`.
- Build-time OpenSCAP remediation is an organization's layer
  ([ADR 0032](adr/0032-build-time-scap-remediation-is-an-organization-layer.md),
  proposed). Later: `TrustPolicy`, `ComplianceProfile`.

## Milestone 7: release promotion and update UX

- `candidate → stable` promotes one digest; canary and pilot are not planned at
  this scale.
- `UpdatePolicy` ([ADR 0007](adr/0007-updatepolicy.md)): staged image updates on
  a DeskOS timer, daily and on AC in Core, the rebooting bootc timer masked, and a
  battery skip caught up when AC returns.
- `GnomeProfile` shell, clock and keyboard settings
  ([ADR 0008](adr/0008-gnome-shell-clock-keyboard.md)), `TrustAnchor`
  ([ADR 0009](adr/0009-trustanchor.md)), `/usr/share/deskos/image-info.json`,
  `Theme` ([ADR 0013](adr/0013-theme.md)), local signing keys.
- `deskos status`, `update`, `rollback`, `etc`: one machine's deployment, bootc's
  staging and rollback, and the visible, reversible `/etc` three-way merge. No
  controller, no reconciliation
  ([ADR 0001](adr/0001-artifact-factory-not-configuration-management.md)).
- Candidate kinds: `TimeSyncPolicy`, `PerformancePolicy`, `FirmwarePolicy`,
  `IdentityProvider`, `WebApplication`.

## Closeout of the P0/P1 items (2026-10-28)

Every item of the [2026-10-20 review](future-backlog.md), with what closes it.

| Item | Status | Records |
|---|---|---|
| P0-01 actionable check failures | closed | attempt-suffixed artifacts (14 days) beside the retry; `identity.json`; failed-boot journal kept |
| P0-02 upgrade, rollback, state | closed | `lifecycle-test.yml` A → B → A, deployment-write and post-deployment power loss, failed candidate; run `42710320711` (2026-11-09) |
| P0-03 consumer-side enforcement | closed by decision | keyless signature, manual verification; an organization enforcing keeps key-based signing |
| P0-04 bound build authority, rehearse incidents | closed | incident exercise ran 2026-10-28 ([threat-model.md](threat-model.md)) and produced `PUBLISH_FREEZE`; one-person residual recorded |
| P0-05 digest-indexed records | closed | `evidence.deskos.org`; `promotion.yml` refuses unverified records; SLSA v1 provenance |
| P0-06 promotion of one digest | closed | first automatic move 2026-10-28, `sha256:871e59cc…`, ISO `:stable` `sha256:9803337b…` |
| P0-07 released-image risk over time | closed | rescan procedure in [supply-chain.md](supply-chain.md) |
| P0-08 upstream inputs deliberate | closed | input inventory in [supply-chain.md](supply-chain.md#inputs-and-who-moves-them) |
| P1-01 compatibility contract | closed | [compatibility.md](compatibility.md) |
| P1-02 platform support and retirement | closed | [platforms.md](platforms.md), [example-platforms.md](example-platforms.md) |
| P1-03 one adoption journey | closed, one residual | `examples/layers/WALKTHROUGH.md`; no outside reader has followed it |
| P1-04 current guidance, recovery | closed | [recovery.md](recovery.md), [troubleshooting.md](troubleshooting.md) |
| P1-05 diagnostics for outside authors | closed | [diagnostics.md](diagnostics.md) |
| P1-06 behaviour a vendor update can break | closed | the organization's field validation, 2026-10-27, digest `sha256:5e80b551…` |
| P1-07 physical hardware matrix | not a Core item | the organization owns the machine and the record |
| P1-08 predictable update behaviour | closed | the situation table in [operations.md](operations.md) |

## Proposals

### Secure Boot (proposed 2026-10-26)

The vendor chain exists. Measured 2026-10-30 on CentOS Stream 10: `shim-x64`
16.1-1.el10 is signed by Microsoft's 2011 and 2023 UEFI CAs, and `grubx64.efi`
and `vmlinuz` are signed by CentOS's Secure Boot keys. On 2026-11-08 the
maintainer reported a DeskOS Fedora 45 workstation from the downstream organization booting with Secure
Boot enabled on a laptop, so the chain also works on real hardware for that
flavor.

Coverage now exists: the image check runs a second boot of the same disk with
Secure Boot enabled, on every image check and in the publish gate, for the three
shipped flavors; the RHEL leg runs downstream. The published installer was
installed under Secure Boot once (2026-11-09,
[qa-published-iso.md](qa-published-iso.md)), and the installed system booted and
logged in with it. An organization with its own key needs an owner, db or MOK
enrolment, signed GRUB and kernel, and Microsoft signing for the default trust.

The installer, out-of-tree modules and two QEMU tests (a signed image boots, an
unsigned kernel is refused) belong to the item. **Decision:** the vendor chain
is enough for the Fedora flavor; whether Core also ships a DeskOS key with an
owner and a rotation plan is still open.

### Test organization (proposed 2026-10-26)

QA stays next to what it tests: determinism in Core, the built image where it is
built, Ubuntu in its own repository. A `deskos-qa` repository starts when a suite
consumes published digests from more than two repositories: it consumes digests,
never builds, holds read-only credentials and no signing key, and writes to the
same digest-keyed bucket.

### Repository templates (proposed 2026-10-29)

Two small repositories show the model without the publication machinery: an
internal CentOS Stream 10 image and an office RHEL 10 workstation with no developer
role. No new kinds, no escape hatches, and they call the released `deskosctl`.
Acceptance: a newcomer follows one, boots a machine, and writes down where they
got stuck.

### GNOME system administration coverage (audited 2026-10-29)

[gnome-coverage.md](gnome-coverage.md) gives every page of the [GNOME System
Administration Guide](https://help.gnome.org/system-admin-guide/) a verdict:
modelled, partial, artifact, a missing field, a candidate kind, or refused with
the invariant that refuses it.

The vocabulary is **closed** (no raw dconf field), so the audit found fourteen
modelled exactly and four partially, and the fields shipped since are in the
table rather than in this paragraph, which is how a count stops being a claim. A
NetworkManager connection has an ADR (0027) and a kind; a polkit action file is
a security surface; autostart, custom sessions and single-application mode are
refused under invariant 5.

Next: one issue per field, one PR per group, each with its check.

The RHEL 10 guide, [Administering RHEL by using the GNOME desktop
environment](https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/10),
was audited the same way on 2026-11-06. It corrected one field and added three
groups: GNOME 40+ has no separate lock-screen image, so `appearance.lockShield`
wrote a key nothing read and left the model; the background gained its rendering
options and gradient colours; and the power key and lid switch moved to a
`logind` drop-in, where they apply with no session running (#445).

What the guide asks for and the image still cannot carry is tracked, not
modelled: typed settings for the classification banner and heads-up display
(#446, because the alternative is a raw dconf map, which is the escape hatch
the vocabulary refuses), and the NFS profile line, polkit repartitioning, extra
backgrounds, autologin and the default session, switchable GDM authentication
and kiosk mode (#448). [gnome-coverage.md](gnome-coverage.md), not this
paragraph, holds the verdict and the reason for each.

### GNOME settings for a fleet (Ansible collection, proposed 2026-11-01)

Core compiles GNOME settings into the image: `GnomeProfile` writes the distro
dconf database and the session check reads every key back. A separate Ansible
collection could apply the same vocabulary to a running fleet, system-wide and,
where a person opts in, to one user's session.

It would be a consumer of the model, never a compiler dependency, and it would
live outside Core: invariant 1 keeps the artifact free of a controller, and
invariant 5 keeps the compiler out of `$HOME`. The person using it decides
whether a machine or a user is managed.

What to analyze:

- which database a role writes (`local` or `site` for the machine, the user's
  own `dconf` for one account) and how that interacts with the image's `distro`
  database and with `GnomeProfile.locks` ([locks.md](locks.md));
- run as the user, not as root, for a user session: `gsettings` needs the
  session bus, and a root `dconf` write lands in the wrong profile;
- idempotence, offline behaviour, and what happens when the image later changes
  a key the collection also manages;
- the boundary: the collection may lock keys as a site policy, but Core never
  locks and the image stays the source of defaults;
- acceptance: one machine setting and one user setting applied and reverted, a
  lock a user cannot override, and no file outside the dconf database touched.

Decision: whether it is a separate repository and who owns it. The GNOME
administration audit ([gnome-coverage.md](gnome-coverage.md)) is the inventory
of what the vocabulary already covers.

### Authoring and review tooling (proposed 2026-11-06)

Three gaps sit between what the compiler guarantees and what a person can see
or start from. None changes the model, a kind or the Plan.

- **A semantic Plan diff** (`deskosctl diff a.plan.json b.plan.json`). Today a
  change is reviewed as a golden diff, line by line, and the reviewer has to
  reconstruct which setting moved and why. The command would print added,
  removed and changed settings with their provenance, exit non-zero on a
  difference, and give CI something narrower than "the golden changed". Cost:
  one command, its tests, one reference page.
- **An authoring kit** (`deskosctl init`). A person who wants a workstation
  starts by copying an example and deleting lines. The command would write a
  valid minimal workstation and its profile, and the schemas already in
  `schemas/` would be referenced so an editor validates while typing. Cost: one
  command, a snippet per kind, a check that what it writes compiles.
- **A pinned resource catalog.** Reusing another organization's resources today
  means copying YAML, and the copy drifts. A catalog would name resources by
  commit and checksum, resolved before compilation and held locally, so the
  compiler still runs offline and on identical bytes: a pin, the way a platform
  pins its base digest ([platforms.md](platforms.md)), not a branch. Cost: a
  loader path, a lockfile, a check that a resolved catalog reproduces.

Order: the diff first, because it makes every later change reviewable; the kit
second; the catalog when a second organization asks to reuse resources rather
than fork them. The first two need no ADR; the third does, because it adds an
input to the compiler.

## Open work

- **P1-00, installing image mode over the network** (deferred 2026-10-30). The
  recipe is written down (Satellite or Foreman with a trimmed kickstart, `bootc`
  or `ostreecontainer`, `inst.stage2`, registry credentials in `%pre`, image by
  digest), but there is no Satellite and no fleet to test it against, and a
  template nobody ran is a guess.
- **P2-03, adoption beyond one organization.** The item asks for two external
  environments; one organization (private, the same maintainer) is not it.
- **An outside reader on the walkthrough.** Unproven until one does it.
- **Renovate outside Core.** `deskos-infrastructure` has no pins that move yet.
- **The desktop as a package list** (spike, 2026-10-30): measured the EL10 group at
  845 packages and compared the three options in
  [design/gnome-desktop-package-set.md](design/gnome-desktop-package-set.md). The
  chosen option, a committed manifest the build verifies, is
  [ADR 0028](adr/0028-the-installed-package-set-is-a-manifest.md) and ships for
  CentOS Stream 10; RHEL 10's manifest comes from an entitled build.

### P2, where each item stands

The [review's](future-backlog.md) P2 items, with what exists and what is missing.

| Item | State |
|---|---|
| P2-01 participation entry points | documents exist: `CONTRIBUTING.md`, `SECURITY.md` with a private reporting route, `COMMUNITY.md`, `support.md`. An outside person reproducing the checks is unverified |
| P2-02 governance and continuity | [governance.md](governance.md) names the roles; the absence dry run has not been done, and today one person holds every role |
| P2-03 adoption beyond one organization | external: needs two environments that are not this maintainer's |
| P2-04 releases and findings followable | the release workflow writes five lines of notes from the commits, and [migrations.md](migrations.md) records the breaks; no outside reader has followed a release |
| P2-05 conference proposal | not drafted; the call closes 2026-12-04 for the 2027-01-28/29 event, so it is the one item with a date |
| P2-06 external enrolment and restricted networks | research, and it needs a pilot: the 802.1X profile is modelled, the enrolment lab is not |
| P2-07 compliance records | research: one real requirement mapped to OpenSCAP, CycloneDX, VEX and provenance |
| P2-08 portable factory outputs | research: the minimum contract an independent verifier can check |

### P3, what has a draft

- **P3-02 watch upstream bases and GNOME**: drafted as
  [design/upstream-watch.md](design/upstream-watch.md), with one row per source,
  the check that would catch a change, and the threshold that turns it into work.
- **P3-03 secure-installation responsibility**: drafted as
  [design/secure-installation.md](design/secure-installation.md), with the
  responsibility matrix, the combinations that are unsupported and the lab that
  would measure them. The lab is not run: it needs an entitled RHEL build, a
  software TPM and one physical machine.
- The other P3 items still need a sponsor, and most need a lab or a comparison
  this repository cannot run.
- **P3-04 aarch64**: assessed and declined for now, with conditions, in
  [design/aarch64.md](design/aarch64.md). The bases and the builder are already
  multi-arch; the blockers are a per-architecture runtime pin, which is a model
  decision, and an arm64 runner with aarch64 firmware, which is a test platform.
- **P3-05 reproducibility gaps**: measured in
  [design/reproducibility-gaps.md](design/reproducibility-gaps.md). Two builds of
  one context, 45 minutes apart: the plan, the 1473 RPMs and the pinned files are
  identical; the image digest is not, because layers carry mtimes. The gap that
  matters is the repository state, which nothing pins.

## Later

- **Retire the v1 repositories from the organization (proposed 2026-10-29).**
  `deskosproject` lists about 120 repositories. Eight are current: core,
  infrastructure, site, ubuntu, ubuntu-bootc, brand and the two templates. The rest
  is the 2016-2018 RPM packaging of the first attempt. They are noise in the
  organization list and in search, and none should be deleted: that history is the
  record of how the project got here.

  Done 2026-10-29: `deskosproject` lists the eight current repositories, and 107
  were transferred to `deskosproject-archive` and archived there, read-only, with a
  description that points at this project. Old URLs still resolve: the `a52dec-rpm`
  redirect answers 301. Nothing was deleted, so the tags, releases and history of
  the first attempt remain readable and clonable.

- Lockfiles for binary artifacts and base digests, once release experience shows
  which inputs need them.
- `deskosctl track` resolves pins, verifies the SHA-256 and with `--fresh` reports
  a newer release; `track.yml` opens a weekly bundle, one commit per resource, for
  a person to merge, and nothing is published ([tracking.md](design/tracking.md)).
- **Enterprise use cases.** EDR, antivirus, VPN and proxy settings are organization
  software, never Core (invariant 7). A check may claim that software installs and
  that the machine, session and updates keep working; never vendor support, a
  licence or the deployment method.
  [corporate-identity.md](use-cases/corporate-identity.md) is the first page of
  `docs/use-cases/`: what DeskOS does, what it does not and how it is validated,
  each claim pointing at a run.
- **Model a network proxy**: closed 2026-10-30. `network.proxy` in `GnomeProfile`
  covers mode, PAC file, ignore hosts and per-protocol servers, with no password
  field because a secret is not image content ([desktop.md](resources/desktop.md)).
- **Shipped platforms:** the weekly gate publishes the CentOS Stream 10,
  AlmaLinux 10 and Fedora 45 images; installers are Core's only for CentOS.
- The **splash race**: one disk booted to text for a whole boot and drew the
  splash on the next; the retry absorbs it but not always. Cause unexplained.
- RHEL's Red Hat logo in the Activities button: replacing `fedora-logo-icon`
  through an icon theme is untried.
- Applying the rest of a [Theme](adr/0013-theme.md) palette from a git URL:
  reading only `colors.toml` and `backgrounds/`, never running its code.
- **Skip the GNOME Initial Setup software page** and assert in the first-boot check
  that it is gone.
- **Website and documentation for two audiences:** a task-oriented manual with a
  screenshot per chapter, and bootc from zero for the developer ([style.md](style.md)).
- **Records on the site:** `deskos.org/evidence/` comes from the public index,
  follows `:stable` and describes today's download digest; a private
  organization's records never appear.

## Release contract

Core and the downstream organization already share the shape: build one digest,
scan it with a reviewed exception record, boot it, sign it, publish it under a
`:<commit>` tag, move `:candidate`, and promote `:stable` by digest with an
approval record. The installers follow the image digest.

- **Done 2026-11-05:** the installer repository ends in `-installer`, the same
  suffix the organization uses. The first push returned 401 because the Quay repository
  did not exist; it was created and the rename moved the workflow, the
  promotion and the verify page. The old `-iso` repository was deleted after
  `:stable` moved.
- **Planned:** a Core RHEL leg that builds and gates but never publishes, so the
  platform is exercised where its resources live.
- **Done 2026-11-05:** [`design/release-contract.md`](design/release-contract.md)
  and `tests/evidence/release.py`. Every promotion writes
  `releases/<repository>/stable/<stamp>-<digest>.json` beside the evidence, with
  the digest, channels, signature, installer digest, evidence index hash and the
  full approval record. The fields are shared with the organization; the workflows are not.
