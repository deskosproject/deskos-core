# ADR 0032: build-time SCAP remediation is an organization's layer

**Status:** proposed (2026-12-31)

## Context

An organization asked to meet a configuration benchmark wants the image hardened
at build time. Image mode ships `oscap-im` for that.

ADR 0010 keeps OpenSCAP out of the compiler and defers `ComplianceProfile`. One
case was measured: CIS Workstation Level 1 on the CentOS Stream 10 image
([build-time-scap.md](../design/build-time-scap.md)).

## Decision

**Core does not run OpenSCAP and adds no kind for it. Remediation is a second
build stage the organization owns, on top of the image built from the rendered
context.**

1. **Where.** A Containerfile stage, `FROM` that image, installs
   `openscap-utils` and `scap-security-guide` and runs `oscap-im` with the
   organization's profile and tailoring file.
2. **When.** The stage runs inside stage 1 of
   [ADR 0031](0031-build-and-release-contract.md). The installed SBOM, the
   comparison and the boot, session and first-boot checks describe the
   remediated image. Stage 2 scans the published digest as before.
3. **Tailoring.** Where a benchmark value and a plan default set the same key,
   check the rule's operator and limit first. If the plan's value satisfies it,
   the tailoring sets the benchmark to the plan's value.
4. **No relaxing.** If the plan's value does not satisfy the limit, the rule
   stays failing or becomes a documented exception. A tailoring never relaxes a
   limit to match a default.
5. **Locks.** Locks the benchmark adds are the organization's. Core still never
   locks.
6. **Records.** The remediation ARF and HTML stay in the image under
   `/usr/share/`. The pipeline attaches a scan ARF to the digest beside the
   SBOM. A scan run inside a container is labelled as one. A rule that reads
   the running system is claimed only from a booted machine.
7. **What an image cannot fix.** Partitioning and mount options belong to the
   installer. Bootloader and root passwords are credentials and never enter an
   artifact. SSH allow and deny lists are the organization's decision. Each
   stays a documented failure or a tailoring entry.
8. **Core's part.** `idle-delay` and `lock-delay`, the two defaults the measured
   case compared, stay within the CIS Workstation Level 1 limits.
   `ComplianceProfile` stays deferred until a second organization needs the
   same abstraction.

## Consequences

- The compiler stays deterministic and offline. The step that depends on the
  benchmark content version lives in the pipeline, where its output is
  recorded.
- No Core job checks the two limits yet.
- Results hold for CentOS Stream 10. A RHEL image needs its own measurement:
  the rule selection matches, the content files and the platform do not.
- An organization measures, before it adopts the layer:
  - joining an identity domain after authselect moves to `custom/hardening`;
  - SSH single sign-on, since the benchmark sets `GSSAPIAuthentication no`;
  - `umask 027` on shared directories, and the shell timeout;
  - typing a user name at a greeter with the user list hidden;
  - AIDE, whose database lives in `/var`, which bootc seeds only at install;
  - whether two builds remediate the same way, and the full profile evaluated
    on a booted machine.
- Core does not publish hardened images: that would be an edition.
