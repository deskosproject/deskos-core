# Tracking the checksum-pinned resources

**Status:** implemented (2026-10-27; Platform image digests 2026-12-27). A pin
can be found, checked and moved when a curated rule says how to read its
version or resolve its digest. The weekly workflow opens the bundle; a person
merges it.

A `BinaryArtifact` and a GNOME extension source name an upstream file, a version
and a sha256. A `Platform` names a bootc base image tag and a digest. Renovate
keeps Dockerfile bases current but resolves neither the URL version nor a
platform digest rule; Actions move by hand. `deskosctl track` answers two
questions without deciding anything:

- **Is the pin honest?** The URL is downloaded and hashed, or the image digest
  is checked in its registry; a mismatch or a missing digest is a failure, not a
  silent update.
- **Is there something newer?** For a GitHub release URL, or a Platform image
  tag, `--fresh` asks upstream for the latest release or digest. An artifact URL
  that is not a GitHub release has no answer, which is not an error.

```
deskosctl track [--fresh] [--write] [--rules FILE] ROOT...
```

It prints one line per pin and exits non-zero when a hash or digest does not
match or `--fresh` finds a newer release or digest to move. The GitHub token
comes from `$GITHUB_TOKEN`; it is not a flag, so it does not appear in a process
list.

## Why it lives beside the command

`internal/` may not import `net/http`, `net` or `os/exec`: the compiler must stay
offline and deterministic (`internal/compiler/architecture_test.go`). The package
is `cmd/deskosctl/track`, which the compiler never calls, and a run never changes
a Plan, a resource or a golden.

## What a pin looks like

Any mapping with `version`, `url` and `sha256`, with the version beside the source
(`BinaryArtifact`) or in the same mapping (an extension source):

```yaml
spec:
  version: v0.17.2
  source:
    url: https://github.com/…/deskos_0.17.2_linux_amd64.tar.gz
    sha256: 3e60…
```

A `Platform` pins `spec.bootc.image` and `spec.bootc.digest`:

```yaml
spec:
  bootc:
    image: quay.io/centos-bootc/centos-bootc:stream10
    # stream10 index, resolved 2026-12-27, version 10.
    digest: sha256:0df2ed8fd881b36b34f559c59eb5c4a51992f69b1ce05203307ce29ed1a76f87
```

## Platform image pins

Without `--fresh`, `track` asks the registry whether the pinned digest still
exists. With `--fresh`, it resolves the current digest of the tag: `quay.io`
through the Registry API v2 anonymous token flow, and `registry.redhat.io`
through the public Red Hat catalog.

The `images` list in `track.yaml` names the digest each image pins: `index` for
the multi-arch index, or `linux/amd64` for the amd64 manifest. A rule may name
`variant: v2`; without a variant exactly one unvaried `linux/amd64` descriptor
is required. Without a rule the pin is reported and not moved.

For RHEL, the public catalog under `registry.access.redhat.com` is evidence for
`registry.redhat.io`, not source truth. The lookup requires the exact published
repository and tag, reads every page, and rejects conflicting digests. A changed
digest is marked `needs-entitled-confirmation` until a downstream
organization's entitled build confirms it against the entitled source.

`--write` rewrites the `digest:` scalar and one generated line immediately
above it:

```
# <tag> <index|linux/amd64>, resolved YYYY-MM-DD.
```

It adds `, version <label>` before the period when the registry exposes
`org.opencontainers.image.version`, and never treats a missing label as missing
platform evidence. `--write` only accepts a block mapping with plain `image`
and `digest` lines, rewrites the scalar span and the generated line, preserves
spaces and line endings including CRLF, and reparses before saving. Duplicate
or displaced generated lines fail without writing.

## Moving a pin

The release tag does not always carry the version (`extensions.gnome.org-v110`
for version `110`), so `track.yaml` holds the curated rule per repository: the
repository to match and the prefix to strip from the tag. `--write` only touches
a pin named there, and it rewrites the three scalars on their own lines, keeping
indentation, quoting and any trailing comment.

Everything else stays byte for byte.

## The weekly workflow

`track.yml` runs weekly, or on dispatch. Its `prepare` job uses a read-only
checkout: it builds the tool, runs `track --fresh --write --rules track.yaml
resources`, regenerates moved package manifests by building a truncated rendered
Containerfile in podman, updates only `base.digest` in each exception record,
regenerates the goldens and uploads a patch and PR body. Its `publish` job runs
only on `main` when there are changes and without `dry_run`: it applies the
patch, rejects paths outside the track allowlist, commits only the bot identity
and updates the fixed `track/pins` branch with a lease and one pull request. The
body lists moved pins, manifest name diffs and `Prose to recheck`; a RHEL change
adds `needs-entitled-confirmation`. Nothing is published and nothing is merged.

A `dry_run` dispatch skips artifact upload, push and pull request work, and its
`replay_platform` input rebuilds one manifest at the current pin and fails when
it differs from the versioned file. The `publish` job alone carries
`RENOVATE_TOKEN`; it authenticates git with `gh auth setup-git` and the token
cannot write `.github/workflows`. Core merges with merge commits; if someone
squash-merges or rebases a track pull request, delete `track/pins` before the
next run so the branch is recreated.

Two things a reviewer should know:

- the publish job refuses to touch `track/pins` unless the latest activity on
  that ref is from the token identity and matches the remote tip;
- if a candidate asset is missing or has no hash or digest, the pin is reported
  and left alone rather than moved on an assumption.
