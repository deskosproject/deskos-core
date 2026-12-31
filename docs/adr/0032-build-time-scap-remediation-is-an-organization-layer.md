# ADR 0032: build-time SCAP remediation is an organization's layer

**Status:** proposed (2026-12-31)

## Context

An organization that runs a RHEL workstation is asked to show it meets a
configuration benchmark, and wants the image hardened when it is built rather
than on each machine. Image mode ships the tool for that: `oscap-im` (OpenSCAP
1.4.1 and later) runs inside a bootable container build, first applies the
benchmark's `bootc` fix (package installs and removals), then
`oscap xccdf eval --remediate` with every shell remediation the profile selects.

[ADR 0010](0010-artifact-evidence-and-supply-chain.md) keeps OpenSCAP execution
out of the compiler and leaves `ComplianceProfile` for later. This ADR decides
where build-time remediation lives and what Core owes it, from one measured case.

Measured on 2026-12-31 with CIS Red Hat Enterprise Linux 10 Benchmark for Level 1
Workstation (`xccdf_org.ssgproject.content_profile_cis_workstation_l1`),
`scap-security-guide` 0.1.83 and `openscap` 1.4.6 from CentOS Stream 10, on
`deskos-core-centos-stream-10` built from `f4ceadd`:

- The profile selects the same 317 rules in `ssg-cs10-ds.xml` and
  `ssg-rhel10-ds.xml`, so CentOS Stream 10 can stand in for RHEL 10 when
  measuring Core.
- A scan inside the container gives 161 pass and 131 fail before remediation,
  and 271 pass and 21 fail after it, with 25 not applicable both times.
- 18 of the 21 are `sysctl_*` and `service_*` rules whose checks read the
  running kernel and systemd. On the booted disk, all 15 sysctl values and the
  three services had the expected state. The other three are real:
  `ensure_root_password_configured` (Core ships no root password),
  `ensure_redhat_gpgkey_installed` (CentOS Stream carries CentOS keys) and
  `sshd_limit_user_access` (no `AllowUsers` or `AllowGroups`).
- Partitions, mount options and `grub2_password` are not applicable to a
  container; a machine evaluation would report them.
- Remediation changed none of the files Core writes. It added 33 packages,
  removed `telnet`, and wrote PAM, authselect, SSH, crypto policy, sudo, sysctl,
  modprobe, AIDE and dconf settings.
- The one conflict that reached the session was dconf. The benchmark writes
  `idle-delay=900` and `lock-delay=5` into the `local` database and locks them.
  Core declares `600` and `0` in `distro`, and the user profile reads `local`
  first, so the session check failed exactly those two plan defaults. Core's
  values are stricter than the benchmark's thresholds. A tailoring file that
  sets the two XCCDF values to `600` and `0` made the boot, session and offline
  checks pass, with the same 21 scan results.

## Decision

**Core does not run OpenSCAP and adds no kind for it. Build-time remediation is
a separate build stage an organization owns, on top of the compiled image.**

1. **Where.** A second Containerfile stage, `FROM` the image `deskosctl render`
   produced, installs `openscap-utils` and `scap-security-guide` from the
   platform's repositories and runs `oscap-im` with the organization's profile
   and tailoring file. It belongs to stage 1 of
   [ADR 0031](0031-build-and-release-contract.md): the boot, session and
   first-boot checks run on the remediated image, not the compiled one.
2. **Tailoring.** The organization keeps a tailoring file beside its resources.
   Where a benchmark value and a plan default name the same setting, the
   tailoring sets the benchmark to the plan's value; the session check's plan
   defaults are the guard. Locks the benchmark adds are the organization's
   locks: Core still never locks.
3. **Records.** The remediation ARF and HTML stay in the image under
   `/usr/share/`, and the pipeline attaches a scan ARF to the digest beside the
   SBOM. A container scan is labelled as such; rules that read the running
   system are evaluated on a booted machine before anyone claims them.
4. **What an image cannot fix.** Partitioning and mount options belong to the
   installer. A bootloader password and a root password are credentials and
   never enter an artifact. SSH allow lists are the organization's decision.
   Each stays a documented failure or a tailoring entry, never a silent pass.
5. **Core's obligation.** Core defaults stay within the CIS Workstation Level 1
   thresholds, and a change that breaks the measured case is a regression.
   `ComplianceProfile` stays deferred until a second organization needs the
   same abstraction.

## Consequences

- The compiler stays deterministic and offline; the remediation step, which
  depends on the content version, lives in the pipeline where its output is
  recorded.
- An organization adopting this must measure what the case above did not:
  joining an identity domain after authselect moves to `custom/hardening`;
  SSH single sign-on, which the benchmark turns off with
  `GSSAPIAuthentication no`; `umask 027` and the shell timeout on shared
  directories and terminals; the hidden user list at the greeter; AIDE, whose
  database lives in `/var`, which bootc seeds only at install; and whether two
  builds remediate the same way.
- No Core job checks the thresholds yet; until one does, the measured case is
  the reference.
- Core does not publish hardened images: that would be an edition.
