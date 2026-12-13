# Checks and what a red run means

Required status checks are a GitHub setting outside the repository.

## What runs

| Workflow | Trigger | Proves | Keeps |
|---|---|---|---|
| `checks.yml` | pull request, `main`, called by release | resources validate and render deterministically | job log |
| `docs-deploy.yml` | docs/website changes; `workflow_run` of a main push; dispatch | the docs site builds, the sidebar has no dead entries, and the QA gallery refreshes from a main `image-bootcheck` push | Pages artifact, run log |
| `identity-ad-trust-container.yml` | daily 05:43 UTC; dispatch; identity fixture changes | a Samba AD trust with FreeIPA resolves in both directions and an AD user logs in at GDM | summary, frames |
| `artifacts.yml` | pull request, `main`, dispatch | declared URLs resolve and bytes match their checksums; repositories look like repositories | job log and summary |
| `image-bootcheck.yml` | pull request/`main` when resources, examples, code, schemas or the harness change; dispatch | the CentOS Stream 10 and Fedora 45 workstations build into QCOW2 and pass boot, session and first-boot checks | `bootcheck`, `session`, `firstboot`, failed-boot journal, frames, serial |
| `image-publish.yml` | Mondays 06:17 UTC; dispatch with `platform=all` or one platform | a platform builds, scans, compares declared and installed SBOMs, boots, and on the schedule (or a `publish=true` dispatch from `main`) pushes, signs and attests one digest | SBOMs, Grype report, digest, cosign verification, provenance, Plan, records directory |
| `installer-build.yml` | called by the weekly build; dispatch | the installer for a published digest is built, signed and tagged `sha256-<image digest>`; nothing is built from `main` | artifact digest, `iso.sha256`, cosign verification |
| `promotion.yml` | the weekly build's success (`workflow_run`); dispatch | `:stable` moves only to a digest whose signature and every stored record verify, with an approval record written before the move; `promote` holds the Quay token in `registry-write`, the records are written in `evidence-write` | approval record, release record, job log |
| `release-watchdog.yml` | daily 09:17 UTC; dispatch | `:stable` is not older than eight days, and the weekly build is dispatched when it is | job log |
| `lifecycle-test.yml` | Mondays 04:17 UTC; dispatch | install, stage B, boot B, roll back to A, interrupt the deployment write and the post-deployment window, fail a candidate and recover the previous entry | `lifecycle.json`, summary, serial logs, one journal per boot |
| `installer-test.yml` | dispatch | the test-only ISO installs unattended and writes its completion marker | serial log, frames, summary |
| `release.yml` | tag `v*` | CI, release binaries, checksums and the `deskosctl` tool image | GitHub Release, signatures |
| `tool-image.yml` | `Containerfile` or compiler paths; dispatch | the `deskosctl` container builds and runs | job log |
| `mirror-fedora.yml` | dispatch | a Fedora base is mirrored to DeskOS Quay | job log |
| `samba-canary.yml` | Wednesdays 13:17 UTC; dispatch | the Samba the Fedora repository serves completes the cross-realm TGS, or the pin in the DC fixture still earns its place | job log, one issue when it passes |
| `renovate.yml` | daily; dispatch | opens pin-update pull requests; it never merges | pull requests |
| `identity-freeipa.yml` | daily 04:23 UTC; dispatch; pull request when the identity fixture or the session harness changes | a client image joins a disposable FreeIPA realm and the session proves the login | summary, frames |
| `identity-ad.yml` | daily 04:47 UTC; dispatch; pull request when the identity fixture or the session harness changes | the same, against a disposable Samba AD domain controller | summary, frames |
| `track.yml` | Mondays 05:17 UTC; dispatch | every checksum-pinned resource still resolves, and moves the ones the curated list covers, as a pull request | pull request |
| `evidence-maintenance.yml` | dispatch | repairs or prunes the digest-keyed record store; a prefix with an index is refused without `force` | job log |

A scheduled run has no dispatch inputs. `image-publish.yml` falls back to
`fail-on: critical`, so the weekly run has a severity threshold, and since
2026-10-28 it publishes: signature, records, promotion. A dispatch with
`publish=false` is the dry run.

## Reading a failure

- **Infrastructure or harness.** The job log shows a registry 503/EOF, a full
  runner disk, a missing firmware path, a permission error or no runner; the image
  may be untouched. Fix the runner or retry, name the attempt, do not "fix" the
  image.
- **Image defect.** The build finished, then a boot, session or first-boot check
  failed. Read the serial log, the failed-boot journal, the frames and the
  summary before rerunning; a retry does not make an image boot.
- **Installer defect.** `installer-test` builds but never finds `Install
  finished`, or never reaches GNOME Initial Setup: the ISO, not the image build.
- **Unverified probe.** A size above the resolver's bound is **not verified**, a
  repository body may be inconclusive, and `deskos check` reports items as **not
  measurable here**. None is a pass; an unobserved target stays red.

The VM harness keeps `bootcheck-attempt1` beside the retried `bootcheck` when the
splash retry runs, and artifacts carry the run attempt in their name
(`…-attempt-2`), so a re-run keeps the first attempt's records.

## Tested and published identity

The publish path builds **one** image, boots it, and pushes it by digest.
`image.txt` holds the local image ID, `digest.txt` the pushed digest, `cosign-
verify.txt` the verification, `identity.json` the base and image digests with
the Plan and context.

A machine reports its boot with `bootc status` and `deskos report`. `:latest`
moves after the checks; `:<commit>` is a naming convention, not registry-
enforced immutability.

## Workstation behavior matrix

Ties a promoted image's claims to its probe. **Instrumented** adds a test user,
autologin or a session script; **unmodified** boots the disk as shipped.

| Claim | Probe | Positive | Negative | Kind |
|---|---|---|---|---|
| Quiet graphical boot and splash | `bootcheck.py --expect-splash` | stable graphical frames and splash detected | text-only, blank or no stable frame | unmodified |
| GNOME Initial Setup on first boot | `firstbootcheck.py` | the wizard and its session are present | no wizard, or a different session | unmodified |
| Declared dconf defaults and vendor overrides | `sessioncheck.py` | each plan key reads back as declared; login-screen keys are read through the greeter's own profile | a value differs or cannot be read | instrumented |
| Declared extensions load | `sessioncheck.py`, `gnome-extensions info` | state `ACTIVE`/`ENABLED` | missing or `ERROR` | instrumented |
| Tray extension serves the session bus | `sessioncheck.py` | `StatusNotifierWatcher` present and accepts a registration | service absent or registration rejected | instrumented |
| Favorites list matches the plan | `sessioncheck.py` | `favorite-apps` equals the declared list, in order | differs | instrumented |
| Each favorite resolves to a desktop entry | `sessioncheck.py` | every id exists in a system or Flatpak application directory | an id has no `.desktop` entry | instrumented |
| Each favorite resolves to a command | `sessioncheck.py` | the entry's `Exec` names a binary the image ships | the command is missing, or a Flatpak app, which the Flatpak check owns | instrumented |
| Session exposes its applications through AT-SPI | `sessioncheck.py`, `e2e-apps.py` | the accessibility registry lists at least one application, and the report names them | the binding or the registry is missing, or no application is listed | instrumented |
| An application opens from its desktop entry | `sessioncheck.py`, `e2e-apps.py` | a new application with at least one toplevel appears in the accessibility tree after its entry is launched | the entry is missing, nothing new appears, or the new application has no window | instrumented |
| Browser fetches harness content | `sessioncheck.py` | the guest fetches the harness page, the marker is in it, the fixture saw a Firefox request and a screenshot exists | fetch fails, marker missing, no browser request or no screenshot | instrumented |
| Login logo file exists | `sessioncheck.py` | the dconf logo names a file the image carries | the key is set and the file is missing | instrumented |
| Offline login | `sessioncheck.py --offline` (Core) | autologin reaches a session with no NIC and no default route | no session, or the boot kept a route | instrumented |
| Runtime tool reads the plan | `sessioncheck.py` | `deskos report` names the tested workstation | no report, or another workstation | instrumented |
| Runtime checker runs | `sessioncheck.py` | `deskos check` exits 0 (clean) or 1 (it found a difference) | it exits 2 or cannot run | instrumented |
| Screen locks on request | `sessioncheck.py` | `org.gnome.ScreenSaver.GetActive` is true after `Lock` | false or no answer | instrumented |
| Firefox runs | `sessioncheck.py` headless probe | the guest reports Firefox installed, headless exit 0 and a non-empty screenshot | non-zero or no screenshot; an image without Firefox says so | instrumented |
| System Flatpaks materialize | `sessioncheck.py` and `flatpak list --system --app` | every declared application id is installed | a declared id is missing | instrumented |
| Lifecycle A → B → A | `lifecycle-test.yml` | stage, boot B, roll back, local state, failed candidate and host-side recovery | wrong deployment, lost `/var`, failed retry, recovered wrong digest | unmodified, weekly |
| Test ISO installs unattended | `installer-test.yml` | serial marker and GNOME Initial Setup | timeout or marker missing | unmodified, dispatch |
| Published ISO carries the signed digest | `installer-build.yml` (called by the weekly build, dispatchable) | the digest's keyless signature verifies, the ISO is built from it, pushed signed, and tagged `sha256-<image digest>` | signature does not verify, build fails, or the annotation does not name the digest | from the published digest, not `main` |

A missing result, an unreadable value or a `not measurable` count is a failure
or an unverified item, not a pass. The session row is an **instrumented
autologin session**, not proof of an interactive GDM login, so the Wayland
session type through GDM is unproved too, as are launching every declared
favorite, Flatpak install after reconnection, and suspend, battery, display and
other hardware behavior (P1-07).

## What is not covered

- Shutdown splash: captured, not asserted, since the guest powers off in 0.4 s
  with one frame. A reboot splash needs a boot that reboots.
- The image check boots the disk a second time with Secure Boot enabled and
  requires the graphical screen, so the vendor chain is tested. The published
  installer was also installed under Secure Boot once, recorded in
  [qa-published-iso.md](qa-published-iso.md). Bare metal, BIOS boot and
  non-x86_64 have no check, and the image build is not yet bit-for-bit
  reproducible. The organization reported a Fedora 45 workstation booting on a
  laptop with Secure Boot enabled (2026-11-08); that is a field report.
- One dated install of the **published** ISO is recorded in
  [qa-published-iso.md](qa-published-iso.md); it is a record, not a check. The
  test-only ISO has the `installer-test` job.
- The lifecycle check recovers a failed candidate through the previous GRUB entry
  from the host, not by a person; rollback after userspace is still manual.
- RHEL composition and rendering are tested here; the entitled build and boot
  happen in the downstream organization.
