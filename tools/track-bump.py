#!/usr/bin/env python3
"""Prepare manifests, exception base digests and the PR body for a track bump."""
from __future__ import annotations

import argparse
import dataclasses
import io
import json
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile
import time

ENTITLED_PLATFORMS = {"rhel-10"}
PACKAGE_RAW_PATH = "/tmp/deskos-track-packages.raw"
GENERATED_COMMENT = re.compile(
    r"^#\s+\S+\s+(?:index|linux/amd64),\s+resolved\s+\d{4}-\d{2}-\d{2}(?:,\s+version\s+.+)?\.$"
)
MEASUREMENT_PATTERNS = (
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(r"\bsha256:[0-9a-f]{6,}"),
    re.compile(r"\bbuild\s+\d"),
    re.compile(r"\b[Mm]easured\b"),
)
BASE_OBJECT = re.compile(r'("base"\s*:\s*\{)([^{}]*)(\})', re.S)
BASE_DIGEST = re.compile(r'("digest"\s*:\s*")(sha256:[0-9a-f]{64})(")')
TRACK_TYPE_LINE = re.compile(
    r"(?:^|/)resources/platforms/([^/]+)\.yaml:\d+ .* upstream has (sha256:[0-9a-f]{64}) \((index|linux/amd64)(?:,|\))"
)


@dataclasses.dataclass
class PlatformData:
    name: str
    image: str
    digest: str
    manifest: str | None
    manifest_names: list[str]
    entitled: bool


@dataclasses.dataclass
class PlatformChange:
    pin: PlatformData
    old_digest: str
    old_manifest_names: list[str]
    digest_type: str
    from_ref: str = ""

    @property
    def needs_entitled(self) -> bool:
        return self.pin.entitled


@dataclasses.dataclass
class ManifestResult:
    path: pathlib.Path
    new_text: str
    added: list[str]
    removed: list[str]
    from_ref: str


@dataclasses.dataclass
class Instruction:
    start: int
    end: int
    keyword: str
    flags: list[str]
    command: str


def read_raw_text(path: pathlib.Path) -> str:
    return path.read_bytes().decode("utf-8")


def write_raw_text(path: pathlib.Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def run_command(command: list[str], cwd: pathlib.Path | None = None):
    return subprocess.run(command, cwd=cwd, text=True, capture_output=True)


def parse_manifest(text: str) -> list[str]:
    names = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        names.append(stripped)
    return sorted(set(names))


def parse_raw_packages(text: str) -> list[str]:
    names = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(character.isspace() for character in stripped):
            raise ValueError(f"invalid package name line {stripped!r}")
        names.append(stripped)
    if not names:
        raise ValueError("package inventory is empty")
    return sorted(set(names))


def manifest_diff(old_names: list[str], new_names: list[str]) -> tuple[list[str], list[str]]:
    old = set(old_names)
    new = set(new_names)
    return sorted(new - old), sorted(old - new)


def plan_platform(
    deskosctl: str,
    resources_root: pathlib.Path,
    platform_name: str,
    runner=run_command,
    cwd: pathlib.Path | None = None,
) -> PlatformData:
    workstation = f"deskos-core-{platform_name}"
    command = [
        deskosctl,
        "plan",
        "--no-core",
        str(resources_root),
        "--workstation",
        workstation,
        "--format",
        "json",
    ]
    result = runner(command, cwd=cwd)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or f"plan failed for {workstation}")
    try:
        plan = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"plan output for {workstation} is not JSON: {exc}") from exc
    if not isinstance(plan, dict):
        raise ValueError(f"plan output for {workstation} is not an object")
    platform = plan.get("platform") or {}
    if platform.get("name") != platform_name:
        raise ValueError(f"plan platform is {platform.get('name')!r}, expected {platform_name!r}")
    artifact = plan.get("artifact") or {}
    base = artifact.get("baseImage") or {}
    image = base.get("image")
    digest = base.get("digest")
    if not isinstance(image, str) or not image or not isinstance(digest, str) or not digest:
        raise ValueError(f"plan for {platform_name} lacks baseImage image or digest")
    manifest_names: list[str] = []
    manifest_rel = None
    if "packageManifest" in artifact:
        raw_names = artifact["packageManifest"]
        if not isinstance(raw_names, list) or not all(isinstance(name, str) and name for name in raw_names):
            raise ValueError(f"plan packageManifest for {platform_name} is not a list of names")
        manifest_names = sorted(set(raw_names))
        if manifest_names:
            manifest_rel = f"resources/platforms/manifests/{platform_name}.txt"
            manifest_path = resources_root / "platforms" / "manifests" / f"{platform_name}.txt"
            if not manifest_path.is_file():
                raise ValueError(f"plan declares packageManifest but {manifest_rel} is missing")
            file_names = parse_manifest(read_raw_text(manifest_path))
            if file_names != manifest_names:
                raise ValueError(
                    f"plan packageManifest does not match {manifest_rel}; the plan does not expose the declared path"
                )
    return PlatformData(
        name=platform_name,
        image=image,
        digest=digest,
        manifest=manifest_rel,
        manifest_names=manifest_names,
        entitled=platform_name in ENTITLED_PLATFORMS,
    )


def archive_old_resources(root: pathlib.Path, base_ref: str, destination: pathlib.Path) -> pathlib.Path:
    result = subprocess.run(
        ["git", "-C", str(root), "archive", base_ref, "resources"],
        capture_output=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode("utf-8", "replace").strip() or "git archive failed")
    with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as archive:
        try:
            archive.extractall(path=destination, filter="data")
        except TypeError:
            archive.extractall(path=destination)
    return destination / "resources"


def detect_moved_platforms(
    root: pathlib.Path,
    base_ref: str,
    deskosctl: str,
    runner=run_command,
) -> list[PlatformChange]:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "diff",
            "--name-only",
            "--diff-filter=M",
            "-z",
            base_ref,
            "--",
            "resources/platforms",
        ],
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git diff failed")
    names = []
    for relpath in sorted(p for p in result.stdout.split("\0") if p):
        parts = pathlib.PurePosixPath(relpath).parts
        if len(parts) == 3 and parts[0] == "resources" and parts[1] == "platforms" and parts[2].endswith(".yaml"):
            names.append(parts[2][:-5])
    if not names:
        return []
    with tempfile.TemporaryDirectory() as tmp:
        old_resources = archive_old_resources(root, base_ref, pathlib.Path(tmp))
        changes = []
        for name in names:
            old_pin = plan_platform(deskosctl, old_resources, name, runner, root)
            new_pin = plan_platform(deskosctl, root / "resources", name, runner, root)
            if old_pin.digest != new_pin.digest:
                changes.append(
                    PlatformChange(
                        pin=new_pin,
                        old_digest=old_pin.digest,
                        old_manifest_names=old_pin.manifest_names,
                        digest_type="",
                    )
                )
        return changes


def digest_types_from_track(text: str) -> dict[str, str]:
    types: dict[str, str] = {}
    for line in text.splitlines():
        match = TRACK_TYPE_LINE.search(line)
        if not match:
            continue
        name, _, digest_type = match.groups()
        if name in types and types[name] != digest_type:
            raise ValueError(f"track output has conflicting digest types for {name}")
        types[name] = digest_type
    return types


def load_matrix(root: pathlib.Path) -> dict[str, pathlib.Path]:
    path = root / ".github/matrices/image-publish.json"
    if not path.is_file():
        raise ValueError("image publish matrix not found")
    try:
        rows = json.loads(read_raw_text(path))
    except json.JSONDecodeError as exc:
        raise ValueError(f"image publish matrix is not JSON: {exc}") from exc
    if not isinstance(rows, list):
        raise ValueError("image publish matrix is not a list")
    mapping: dict[str, pathlib.Path] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("image publish matrix row is not an object")
        token = row.get("token")
        record = row.get("exceptions")
        if not isinstance(token, str) or not token:
            raise ValueError("image publish matrix row has no token")
        if not isinstance(record, str) or not record:
            raise ValueError(f"image publish matrix row {token} has no exception record")
        if token in mapping:
            raise ValueError(f"image publish matrix has duplicate token {token}")
        if token in ENTITLED_PLATFORMS:
            raise ValueError(f"image publish matrix must not map entitled platform {token}")
        record_path = root / record
        if not record_path.is_file():
            raise ValueError(f"image publish matrix record {record} for {token} not found")
        mapping[token] = record_path
    return mapping


def update_base_digest_text(text: str, old_digest: str, new_digest: str) -> str:
    bases = list(BASE_OBJECT.finditer(text))
    if len(bases) != 1:
        raise ValueError("expected exactly one base object in the exception record")
    base = bases[0]
    digests = list(BASE_DIGEST.finditer(base.group(2)))
    if len(digests) != 1:
        raise ValueError("expected exactly one digest in base")
    if digests[0].group(2) != old_digest:
        raise ValueError(f"base.digest is {digests[0].group(2)}, movement started from {old_digest}")
    start = base.start(2) + digests[0].start(2)
    end = base.start(2) + digests[0].end(2)
    updated = text[:start] + new_digest + text[end:]
    json.loads(updated)
    return updated


def update_exception_text(text: str, pin: PlatformData, old_digest: str, from_ref: str) -> str:
    record = json.loads(text)
    base = record.get("base") or {}
    if base.get("image") != pin.image:
        raise ValueError(f"exception base.image is {base.get('image')!r}, platform pins {pin.image!r}")
    updated = update_base_digest_text(text, old_digest, pin.digest)
    updated_base = (json.loads(updated).get("base") or {})
    if f"{updated_base.get('image')}@{updated_base.get('digest')}" != from_ref:
        raise ValueError(f"updated exception record does not match rendered FROM {from_ref}")
    return updated


def parse_instructions(text: str) -> list[Instruction]:
    lines = text.splitlines()
    instructions = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            index += 1
            continue
        start = index
        buffer = line.rstrip()
        while buffer.endswith("\\"):
            buffer = buffer[:-1]
            index += 1
            if index >= len(lines):
                raise ValueError("unterminated Dockerfile continuation")
            buffer += lines[index]
        end = index
        fields = buffer.strip().split(None, 1)
        keyword = fields[0].upper()
        rest = fields[1] if len(fields) > 1 else ""
        flags: list[str] = []
        if keyword == "RUN":
            rest = rest.lstrip()
            while rest.startswith("--"):
                match = re.match(r"(--\S+)\s*", rest)
                if not match:
                    raise ValueError("malformed RUN flag")
                flags.append(match.group(1))
                rest = rest[match.end():]
            rest = rest.strip()
        instructions.append(Instruction(start=start, end=end, keyword=keyword, flags=flags, command=rest))
        index = end + 1
    return instructions


def is_group_command(command: str) -> bool:
    return re.search(r"\bgroup install\b", command) is not None


def is_image_dir_command(command: str) -> bool:
    return command.lstrip().startswith("set -eu;") and "for d in" in command and "mkdir -p" in command and "[ -L" in command


def is_system_group_command(command: str) -> bool:
    return "getent group" in command and "groupadd -g" in command


def is_repos_copy(command: str) -> bool:
    return re.fullmatch(r"\S+/ /", command) is not None


def manifest_containerfile(text: str) -> tuple[str, str]:
    lines = text.splitlines()
    instructions = parse_instructions(text)
    if not instructions:
        raise ValueError("rendered Containerfile is empty")
    from_ref = None
    state = "from"
    group = None
    for instruction in instructions:
        if from_ref is None:
            if instruction.keyword != "FROM":
                raise ValueError("rendered Containerfile must begin with FROM")
            from_ref = instruction.command.split()[0]
            state = "after_from"
            continue
        if instruction.keyword == "RUN" and is_group_command(instruction.command):
            group = instruction
            break
        if instruction.keyword == "RUN" and is_image_dir_command(instruction.command):
            if state != "after_from":
                raise ValueError(f"image directory setup is out of order at line {instruction.start + 1}")
            state = "image_dirs"
            continue
        if instruction.keyword == "COPY" and is_repos_copy(instruction.command):
            if state not in ("after_from", "image_dirs"):
                raise ValueError(f"repository COPY is out of order at line {instruction.start + 1}")
            state = "repos"
            continue
        if instruction.keyword == "RUN" and is_system_group_command(instruction.command):
            if state not in ("after_from", "image_dirs", "repos"):
                raise ValueError(f"system group setup is out of order at line {instruction.start + 1}")
            state = "system_groups"
            continue
        raise ValueError(f"unrecognized instruction before package groups: {instruction.keyword} at line {instruction.start + 1}")
    if group is None:
        raise ValueError("package group transaction not found in rendered Containerfile")
    prefix = "\n".join(lines[: group.end + 1])
    inventory = f"RUN set -eu; rpm -qa --qf '%{{NAME}}\\n' > {PACKAGE_RAW_PATH}"
    return from_ref, prefix + "\n\n" + inventory + "\n"


def render_context(
    root: pathlib.Path,
    platform_name: str,
    deskosctl: str,
    runner,
    tmp: pathlib.Path,
) -> tuple[pathlib.Path, str]:
    ctx = tmp / "ctx"
    workstation = f"deskos-core-{platform_name}"
    command = [
        deskosctl,
        "render",
        "--no-core",
        str(root / "resources"),
        "--workstation",
        workstation,
        "--backend",
        "containerfile",
        "--output",
        str(ctx),
    ]
    result = runner(command, cwd=root)
    if result.returncode != 0:
        raise RuntimeError(f"render failed for {workstation}: {result.stderr.strip() or result.stdout.strip()}")
    return ctx, read_raw_text(ctx / "Containerfile")


def render_from_ref(
    root: pathlib.Path,
    platform_name: str,
    deskosctl: str,
    runner,
) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        _, text = render_context(root, platform_name, deskosctl, runner, pathlib.Path(tmp))
        from_ref, _ = manifest_containerfile(text)
        return from_ref


def pull_with_retries(runner, ref: str, cwd: pathlib.Path, sleep_fn) -> None:
    last = None
    for attempt in range(1, 6):
        result = runner(["sudo", "podman", "pull", ref], cwd=cwd)
        if result.returncode == 0:
            return
        last = result
        if attempt < 5:
            sleep_fn(20)
    detail = ""
    if last is not None:
        detail = (last.stderr or last.stdout).strip()
    raise RuntimeError(f"could not pull {ref} after 5 attempts: {detail}")


def build_manifest(
    root: pathlib.Path,
    change: PlatformChange,
    deskosctl: str,
    runner=run_command,
    sleep_fn=time.sleep,
) -> ManifestResult:
    pin = change.pin
    if not pin.manifest:
        raise ValueError(f"{pin.name} has no packageManifest")
    if change.needs_entitled:
        raise ValueError(f"{pin.name} needs entitled credentials to regenerate its manifest")
    manifest_path = root / pin.manifest
    if not manifest_path.is_file():
        raise ValueError(f"manifest {pin.manifest} not found")
    old_names = parse_manifest(read_raw_text(manifest_path))
    if old_names != pin.manifest_names:
        raise ValueError(f"manifest {pin.manifest} does not match the plan")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = pathlib.Path(tmp)
        ctx, containerfile = render_context(root, pin.name, deskosctl, runner, tmp_root)
        from_ref, truncated = manifest_containerfile(containerfile)
        expected = f"{pin.image}@{pin.digest}"
        if from_ref != expected:
            raise RuntimeError(f"rendered FROM {from_ref} does not match {expected}")
        write_raw_text(ctx / "Containerfile", truncated)
        pull_with_retries(runner, from_ref, root, sleep_fn)
        tag = f"localhost/deskos-track-{pin.name}:manifest"
        result = runner(["sudo", "podman", "build", "--pull=never", "-t", tag, str(ctx)], cwd=root)
        if result.returncode != 0:
            raise RuntimeError(f"manifest build failed for {pin.name}: {result.stderr.strip() or result.stdout.strip()}")
        result = runner(["sudo", "podman", "create", tag], cwd=root)
        if result.returncode != 0:
            raise RuntimeError(f"podman create failed for {pin.name}: {result.stderr.strip() or result.stdout.strip()}")
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            raise RuntimeError(f"podman create returned no container id for {pin.name}")
        container = lines[-1]
        host_raw = tmp_root / "packages.raw"
        try:
            result = runner(
                ["sudo", "podman", "cp", f"{container}:{PACKAGE_RAW_PATH}", str(host_raw)],
                cwd=root,
            )
            if result.returncode != 0:
                raise RuntimeError(f"podman cp failed for {pin.name}: {result.stderr.strip() or result.stdout.strip()}")
        finally:
            runner(["sudo", "podman", "rm", "-f", container], cwd=root)
        if not host_raw.is_file():
            raise RuntimeError(f"podman cp produced no package file for {pin.name}")
        names = parse_raw_packages(read_raw_text(host_raw))
        added, removed = manifest_diff(old_names, names)
        return ManifestResult(
            path=manifest_path,
            new_text="\n".join(names) + "\n",
            added=added,
            removed=removed,
            from_ref=from_ref,
        )


def prose_to_recheck(text: str) -> list[tuple[int, str]]:
    lines = []
    for number, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped.startswith("#"):
            continue
        if GENERATED_COMMENT.match(stripped):
            continue
        body = stripped.lstrip("#").strip()
        if any(pattern.search(body) for pattern in MEASUREMENT_PATTERNS):
            lines.append((number, stripped))
    return lines


def build_pr_body(
    changes: list[PlatformChange],
    manifest_diffs: dict[str, tuple[list[str], list[str]]],
    prose: dict[str, list[tuple[int, str]]],
) -> str:
    lines = [
        "Resolved every checksum-pinned resource against upstream and moved the",
        "ones `track.yaml` covers. One commit per resource, manifests, exception",
        "records and goldens follow.",
        "",
        "What a reviewer checks:",
        "",
        "- every moved pin names a newer release than the one it replaced;",
        "- the sha256 is the bytes of the new asset, not a copy of the old one;",
        "- the scheme changes nothing else: no kind, field or Plan shape.",
    ]
    if changes:
        lines += ["", "## Moved platform pins", ""]
        for change in changes:
            marker = " `needs-entitled-confirmation`" if change.needs_entitled else ""
            digest_type = change.digest_type or "unknown"
            lines.append(
                f"- `{change.pin.name}`: `{change.old_digest}` -> `{change.pin.digest}` (`{digest_type}`){marker}"
            )
        lines += ["", "## Manifest changes", ""]
        for change in changes:
            lines += [f"### {change.pin.name}", ""]
            diff = manifest_diffs.get(change.pin.name)
            if diff is None:
                lines.append("No package manifest in Core.")
            else:
                added, removed = diff
                lines.append("Added: " + (", ".join(f"`{name}`" for name in added) if added else "none"))
                lines.append("Removed: " + (", ".join(f"`{name}`" for name in removed) if removed else "none"))
            lines.append("")
        lines += ["## Prose to recheck", ""]
        for change in changes:
            lines += [f"### {change.pin.name}", ""]
            entries = prose.get(change.pin.name, [])
            if not entries:
                lines += ["No measurement comments found.", ""]
                continue
            lines.append("```")
            for number, comment in entries:
                lines.append(f"resources/platforms/{change.pin.name}.yaml:{number}: {comment}")
            lines.append("```")
            lines.append("")
        if any(change.needs_entitled for change in changes):
            lines += [
                "## Entitled confirmation",
                "",
                "The RHEL base digest moved and is marked `needs-entitled-confirmation`.",
                "A downstream organization's entitled build must confirm it before merge.",
                "",
            ]
    while lines and lines[-1] == "":
        lines.pop()
    lines += ["", "Opened by `track.yml`. It never publishes and never merges.", ""]
    return "\n".join(lines)


def prepare(
    root: pathlib.Path,
    deskosctl: str,
    base_ref: str = "HEAD",
    body_out: pathlib.Path | None = None,
    runner=run_command,
    track_output: str = "",
    sleep_fn=time.sleep,
) -> tuple[list[PlatformChange], dict[str, tuple[list[str], list[str]]], str]:
    root = pathlib.Path(root).resolve()
    matrix = load_matrix(root)
    changes = detect_moved_platforms(root, base_ref, deskosctl, runner)
    if changes:
        types = digest_types_from_track(track_output)
        for change in changes:
            if change.pin.name not in types:
                raise ValueError(f"track output has no digest type for {change.pin.name}")
            change.digest_type = types[change.pin.name]
    manifest_results: dict[str, ManifestResult] = {}
    manifest_diffs: dict[str, tuple[list[str], list[str]]] = {}
    for change in changes:
        if change.needs_entitled:
            continue
        if change.pin.manifest:
            result = build_manifest(root, change, deskosctl, runner, sleep_fn)
            manifest_results[change.pin.name] = result
            manifest_diffs[change.pin.name] = (result.added, result.removed)
            change.from_ref = result.from_ref
        else:
            change.from_ref = render_from_ref(root, change.pin.name, deskosctl, runner)
    staged_exceptions: list[tuple[pathlib.Path, str]] = []
    for change in changes:
        if change.needs_entitled:
            if change.pin.name in matrix:
                raise ValueError(f"image publish matrix must not map entitled platform {change.pin.name}")
            continue
        record_path = matrix.get(change.pin.name)
        if record_path is None:
            raise ValueError(f"image publish matrix has no exception record for published platform {change.pin.name}")
        raw = read_raw_text(record_path)
        updated = update_exception_text(raw, change.pin, change.old_digest, change.from_ref)
        staged_exceptions.append((record_path, updated))
    prose = {}
    for change in changes:
        platform_path = root / "resources" / "platforms" / f"{change.pin.name}.yaml"
        if not platform_path.is_file():
            raise ValueError(f"platform resource {platform_path} not found")
        prose[change.pin.name] = prose_to_recheck(read_raw_text(platform_path))
    body = build_pr_body(changes, manifest_diffs, prose)
    if body_out:
        pathlib.Path(body_out).write_text(body, encoding="utf-8")
    else:
        sys.stdout.write(body)
    for result in manifest_results.values():
        write_raw_text(result.path, result.new_text)
    for path, updated in staged_exceptions:
        write_raw_text(path, updated)
    return changes, manifest_diffs, body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("--root", default=".")
    prep.add_argument("--deskosctl", default="bin/deskosctl")
    prep.add_argument("--base-ref", default="HEAD")
    prep.add_argument("--body-out")
    prep.add_argument("--track-output", default="")
    args = parser.parse_args(argv)
    track_output = ""
    if args.track_output:
        track_output = read_raw_text(pathlib.Path(args.track_output))
    try:
        changes, _, _ = prepare(
            pathlib.Path(args.root),
            args.deskosctl,
            args.base_ref,
            pathlib.Path(args.body_out) if args.body_out else None,
            track_output=track_output,
        )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not changes:
        print("no platform digest moved")
    for change in changes:
        print(f"{change.pin.name}: {change.old_digest} -> {change.pin.digest} ({change.digest_type})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
