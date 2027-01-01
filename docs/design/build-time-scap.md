# Build-time SCAP remediation: the measured case

CIS Workstation Level 1, applied with `oscap-im` to the CentOS Stream 10 image,
passes the boot and session checks. It needs a tailoring that aligns two screen
lock values with the plan. Decision:
[ADR 0032](../adr/0032-build-time-scap-remediation-is-an-organization-layer.md).

## What was measured

Measured on 2026-12-31, on `deskos-core-centos-stream-10` built from Core
`f4ceadd`, with `scap-security-guide` 0.1.83 and `openscap` 1.4.6:

- **Profile:** `xccdf_org.ssgproject.content_profile_cis_workstation_l1`.
- **Data stream:** `/usr/share/xml/scap/ssg/content/ssg-cs10-ds.xml`.
- **Disks:** built with the `bootc-image-builder` digest and `tests/vm/config.toml`
  that `identity-freeipa.yml` uses.

| Image | pass | fail | not applicable |
|---|---:|---:|---:|
| built from the rendered context | 161 | 131 | 25 |
| remediated | 271 | 21 | 25 |
| remediated, with the tailoring below | 271 | 21 | 25 |

The scans ran inside a container of each image. The 21 failures:

- **15 `sysctl_*` and 3 `service_*`:** their checks read the running kernel and
  systemd. On the booted tailored disk, all 15 values matched and `crond`,
  `firewalld` and `systemd-journald` were active. The profile was not run on
  the booted machine.
- **`ensure_root_password_configured`:** root is locked with `*`.
- **`ensure_redhat_gpgkey_installed`:** the platform carries CentOS keys.
- **`sshd_limit_user_access`:** no `AllowUsers`, `AllowGroups`, `DenyUsers` or
  `DenyGroups`.

The 19 `mount_option_*`, 2 `partition_for_*` and `grub2_password` rules are not
applicable in a container. Their result on a machine is not measured.

## What changed in the image

- **Packages:** 33 added and `telnet` removed across both build steps.
- **Settings:** PAM and authselect (`custom/hardening`), SSH, crypto policy,
  sudo, sysctl, modprobe, AIDE, the login banner and dconf.
- **Core's files:** the 23 rendered rootfs paths are unchanged. The compiled
  dconf databases `distro` and `local` change.

## The dconf conflict

The benchmark writes `idle-delay=900` and `lock-delay=5` into
`/etc/dconf/db/local.d` and locks them. Core declares `600` and `0` in
`distro`, and `/etc/dconf/profile/user` reads `local` first. Without tailoring,
the session check fails exactly those two plan defaults.

Both rules compare with "less than or equal", so `600` and `0` satisfy the
benchmark's `900` and `5`. With the tailoring, boot, session and offline
session checks pass, and the 21 scan results do not change.

## Repeating it

1. Build the image from the rendered context, as in [tests/vm/README.md](../../tests/vm/README.md),
   tagged `localhost/deskos-scap:base`.
2. Write the tailoring into the build context, from a CentOS Stream 10
   container with `openscap-utils` and `scap-security-guide` installed:

   ```bash
   autotailor \
     -v xccdf_org.ssgproject.content_value_inactivity_timeout_value=600 \
     -v xccdf_org.ssgproject.content_value_var_screensaver_lock_delay=0 \
     /usr/share/xml/scap/ssg/content/ssg-cs10-ds.xml \
     xccdf_org.ssgproject.content_profile_cis_workstation_l1 > cis-l1-deskos.xml
   ```

3. Build the remediated stage:

   ```dockerfile
   FROM localhost/deskos-scap:base
   RUN dnf -y install openscap-utils scap-security-guide && dnf clean all
   RUN mkdir -p /usr/share/deskos-scap
   COPY cis-l1-deskos.xml /usr/share/deskos-scap/cis-l1-deskos.xml
   RUN oscap-im \
       --tailoring-file /usr/share/deskos-scap/cis-l1-deskos.xml \
       --profile xccdf_org.ssgproject.content_profile_cis_workstation_l1_customized \
       --results-arf /usr/share/deskos-scap/remediate-arf.xml \
       --report /usr/share/deskos-scap/remediate.html \
       /usr/share/xml/scap/ssg/content/ssg-cs10-ds.xml
   ```

4. Build a disk as in [tests/vm/README.md](../../tests/vm/README.md) and run
   the boot check:

   ```bash
   python3 tests/vm/bootcheck.py --disk output/qcow2/disk.qcow2 --out boot --expect-splash
   ```

5. Run the session check, online and offline, against the plan:

   ```bash
   python3 tests/vm/sessioncheck.py --disk output/qcow2/disk.qcow2 --plan ctx/plan.json --out session
   ```

   ```bash
   python3 tests/vm/sessioncheck.py --disk output/qcow2/disk.qcow2 --plan ctx/plan.json --out session-offline --offline
   ```

For the scan table, run `oscap xccdf eval` inside a container of each image,
with `OSCAP_PREFERRED_ENGINE=SCE`. The image built from the rendered context has
no scanner: mount one read-only into its container. The tailored scan also
takes the tailoring file and the customized profile.

## What is unverified

- The profile evaluated on a booted machine, and the machine result of the
  mount, partition and bootloader rules.
- A RHEL image. The profile selects the same 317 rules in `ssg-rhel10-ds.xml`,
  but the content file and the platform differ.
- Whether two builds remediate the same way. The build log records 19 rules
  whose remediation returned `error` while the build succeeded.
- The identity, SSH, umask, greeter and AIDE items in ADR 0032's consequences.
