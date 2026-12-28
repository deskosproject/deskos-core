#!/usr/bin/env python3
"""Prepare manifests, exception base digests and the PR body for a track bump."""
from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time

ENTITLED_PLATFORMS = {"rhel-10"}
PACKAGE_RAW_PATH = "/tmp/deskos-track-packages.raw"
GROUP_FLAGS = [
    "--mount=type=tmpfs,target=/var/lib/rhsm",
    "--mount=type=tmpfs,target=/var/log/rhsm",
]
GROUP_RUN_RE = re.compile(
    r"^if \[ -e /etc/yum\.repos\.d/redhat\.repo \]; then echo 'refusing to run dnf: /etc/yum\.repos\.d/redhat\.repo already exists' >&2; exit 1; fi"
    r"\s+&&\s+dnf -y group install(?:\s+'[^']+')+\s+&&\s+dnf clean all\s+&&\s+rm -f /etc/yum\.repos\.d/redhat\.repo$"
)
IMAGE_DIRS_RE = re.compile(
    r"^set -eu;\s+for d in(?P<dirs>(?:\s+'[^']+')+);\s+do\s+if \[ -L \"\$d\" \]; then rm \"\$d\"; fi;\s+"
    r"if \[ -e \"\$d\" \] && \[ ! -d \"\$d\" \]; then echo \"\$d is not a directory\" >&2; exit 1; fi;\s+mkdir -p \"\$d\";\s+done$"
)
SYSTEM_GROUP_ITEM = re.compile(
    r"if getent group (?P<name>\S+) >/dev/null 2>&1; then\s+"
    r"\[ \"\$\(getent group (?P=name) \| cut -d: -f3\)\" = (?P<gid>\d+) \] \|\| \{ echo 'group (?P=name) exists with another gid' >&2; exit 1; \};\s+"
    r"else groupadd -g (?P=gid) (?P=name); fi;"
)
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
TRACK_VERIFY_RE = re.compile(
    r"^(?P<path>\S*resources/platforms/(?P<name>[^/\s]+)\.yaml):\d+ (?P<image>\S+) (?P<digest>sha256:[0-9a-f]{64}) ok$"
)
TRACK_UPSTREAM_RE = re.compile(
    r"^(?P<path>\S*resources/platforms/(?P<name>[^/\s]+)\.yaml):\d+ (?P<image>\S+) upstream has (?P<digest>sha256:[0-9a-f]{64}) \((?P<type>index|linux/amd64)(?:, version [^)]*)?\)(?: needs-entitled-confirmation)?$"
)


@dataclasses.dataclass
class PlatformData:
    name: str
    image: str
    digest: str
    manifest: str | None
    manifest_names: list[str]
    entitled: bool
    image_owned_dirs: list[str] = dataclasses.field(default_factory=list)
    system_groups: list[tuple[str, int]] = dataclasses.field(default_factory=list)
    has_repos: bool = False


@dataclasses.dataclass
class PlatformChange:
    pin: PlatformData
    old_digest: str
    digest_type: str
    from_ref: str = ""

    @property
    def needs_entitled(self) -> bool:
        return self.pin.entitled


@dataclasses.dataclass
class TrackMove:
    name: str
    old_digest: str
    new_digest: str
    digest_type: str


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
    raw_dirs = artifact.get("imageOwnedDirs") or []
    if not isinstance(raw_dirs, list) or not all(isinstance(item, str) and item for item in raw_dirs):
        raise ValueError(f"plan imageOwnedDirs for {platform_name} is not a list of paths")
    raw_groups = artifact.get("systemGroups") or []
    if not isinstance(raw_groups, list):
        raise ValueError(f"plan systemGroups for {platform_name} is not a list")
    system_groups: list[tuple[str, int]] = []
    for item in raw_groups:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("gid"), int):
            raise ValueError(f"plan systemGroups for {platform_name} is malformed")
        system_groups.append((item["name"], item["gid"]))
    has_repos = bool(artifact.get("rpmRepositories") or artifact.get("aptRepositories"))
    return PlatformData(
        name=platform_name,
        image=image,
        digest=digest,
        manifest=manifest_rel,
        manifest_names=manifest_names,
        entitled=platform_name in ENTITLED_PLATFORMS,
        image_owned_dirs=list(raw_dirs),
        system_groups=system_groups,
        has_repos=has_repos,
    )


def track_moves_from_output(text: str) -> list[TrackMove]:
    pinned: dict[str, str] = {}
    moved: dict[str, tuple[str, str]] = {}
    for line in text.splitlines():
        match = TRACK_VERIFY_RE.match(line)
        if match:
            name, digest = match.group("name"), match.group("digest")
            if name in pinned and pinned[name] != digest:
                raise ValueError(f"track output has conflicting pinned digests for {name}")
            pinned[name] = digest
            continue
        match = TRACK_UPSTREAM_RE.match(line)
        if match:
            name = match.group("name")
            value = (match.group("digest"), match.group("type"))
            if name in moved and moved[name] != value:
                raise ValueError(f"track output has conflicting upstream digests for {name}")
            moved[name] = value
    moves = []
    for name in sorted(moved):
        if name not in pinned:
            raise ValueError(f"track output lacks the pinned digest for {name}")
        new_digest, digest_type = moved[name]
        moves.append(TrackMove(name=name, old_digest=pinned[name], new_digest=new_digest, digest_type=digest_type))
    return moves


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
    updated_base = json.loads(updated).get("base") or {}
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


def parse_image_dirs_command(command: str) -> list[str] | None:
    match = IMAGE_DIRS_RE.fullmatch(command)
    if not match:
        return None
    return re.findall(r"'([^']+)'", match.group("dirs"))


def parse_system_groups_command(command: str) -> list[tuple[str, int]] | None:
    if not command.startswith("set -eu;"):
        return None
    rest = command[len("set -eu;"):].strip()
    if not rest.endswith("true"):
        return None
    rest = rest[:-4].strip()
    groups = []
    position = 0
    while position < len(rest):
        match = SYSTEM_GROUP_ITEM.match(rest, position)
        if not match:
            return None
        groups.append((match.group("name"), int(match.group("gid"))))
        position = match.end()
        while position < len(rest) and rest[position].isspace():
            position += 1
    return groups or None


def manifest_containerfile(text: str, plan: PlatformData | None = None) -> tuple[str, str]:
    instructions = parse_instructions(text)
    if not instructions or instructions[0].keyword != "FROM":
        raise ValueError("rendered Containerfile must begin with FROM")
    from_ref = instructions[0].command.split()[0]
    candidates = [index for index, item in enumerate(instructions) if item.keyword == "RUN" and "group install" in item.command]
    if not candidates:
        raise ValueError("package group transaction not found in rendered Containerfile")
    if len(candidates) > 1:
        raise ValueError("multiple package group RUN instructions in rendered Containerfile")
    group_index = candidates[0]
    group = instructions[group_index]
    if group.flags != GROUP_FLAGS or not GROUP_RUN_RE.fullmatch(group.command):
        raise ValueError("unrecognized dnf package group RUN in rendered Containerfile")
    state = "after_from"
    image_dirs = None
    system_groups = None
    repos_copy = False
    for instruction in instructions[1:group_index]:
        dirs = None
        groups = None
        if instruction.keyword == "RUN" and instruction.flags == []:
            dirs = parse_image_dirs_command(instruction.command)
            groups = parse_system_groups_command(instruction.command)
        if dirs is not None:
            if state != "after_from":
                raise ValueError(f"image directory setup is out of order at line {instruction.start + 1}")
            state = "image_dirs"
            image_dirs = dirs
            continue
        if instruction.keyword == "COPY" and instruction.flags == [] and instruction.command == "repos/ /":
            if state not in ("after_from", "image_dirs"):
                raise ValueError(f"repository COPY is out of order at line {instruction.start + 1}")
            state = "repos"
            repos_copy = True
            continue
        if groups is not None:
            if state not in ("after_from", "image_dirs", "repos"):
                raise ValueError(f"system group setup is out of order at line {instruction.start + 1}")
            state = "system_groups"
            system_groups = groups
            continue
        raise ValueError(f"unrecognized prerequisite instruction before package groups: {instruction.keyword} at line {instruction.start + 1}")
    if plan is not None:
        if (image_dirs is not None) != bool(plan.image_owned_dirs) or (image_dirs or []) != plan.image_owned_dirs:
            raise ValueError("rendered image directory setup does not match the plan")
        if (system_groups is not None) != bool(plan.system_groups) or (system_groups or []) != plan.system_groups:
            raise ValueError("rendered system groups do not match the plan")
        if repos_copy != plan.has_repos:
            raise ValueError("rendered repository COPY does not match the plan")
    lines = text.splitlines(keepends=True)
    prefix = "".join(lines[: group.end + 1])
    if not prefix.endswith("\n"):
        prefix += "\n"
    inventory = f"RUN set -eu; rpm -qa --qf '%{{NAME}}\\n' > {PACKAGE_RAW_PATH}\n"
    return from_ref, prefix + "\n" + inventory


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


def render_from_ref(root: pathlib.Path, pin: PlatformData, deskosctl: str, runner) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        _, text = render_context(root, pin.name, deskosctl, runner, pathlib.Path(tmp))
        from_ref, _ = manifest_containerfile(text, pin)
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
        from_ref, truncated = manifest_containerfile(containerfile, pin)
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


def replay_manifest(
    root: pathlib.Path,
    deskosctl: str,
    platform: str,
    runner=run_command,
    sleep_fn=time.sleep,
) -> ManifestResult:
    root = pathlib.Path(root).resolve()
    matrix = load_matrix(root)
    if platform in ENTITLED_PLATFORMS:
        raise ValueError(f"{platform} needs entitled credentials and cannot be rebuilt in Core")
    if platform not in matrix:
        raise ValueError(f"unknown published platform {platform}")
    pin = plan_platform(deskosctl, root / "resources", platform, runner, root)
    if not pin.manifest:
        raise ValueError(f"{platform} has no packageManifest")
    change = PlatformChange(pin=pin, old_digest=pin.digest, digest_type="")
    result = build_manifest(root, change, deskosctl, runner, sleep_fn)
    current = read_raw_text(result.path)
    if current != result.new_text:
        added, removed = manifest_diff(parse_manifest(current), parse_manifest(result.new_text))
        raise ValueError(f"manifest {pin.manifest} differs from rebuild: added={added} removed={removed}")
    return result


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
    body_out: pathlib.Path | None = None,
    runner=run_command,
    track_output: str = "",
    sleep_fn=time.sleep,
) -> tuple[list[PlatformChange], dict[str, tuple[list[str], list[str]]], str]:
    root = pathlib.Path(root).resolve()
    matrix = load_matrix(root)
    moves = track_moves_from_output(track_output)
    changes = []
    for move in moves:
        if move.name in ENTITLED_PLATFORMS:
            pin = PlatformData(
                name=move.name,
                image="",
                digest=move.new_digest,
                manifest=None,
                manifest_names=[],
                entitled=True,
            )
        else:
            if move.name not in matrix:
                raise ValueError(f"image publish matrix has no exception record for published platform {move.name}")
            pin = plan_platform(deskosctl, root / "resources", move.name, runner, root)
            if pin.entitled:
                raise ValueError(f"{move.name} must not be planned as a public platform")
            if pin.digest != move.new_digest:
                raise ValueError(f"plan digest {pin.digest} does not match track output {move.new_digest}")
        changes.append(
            PlatformChange(pin=pin, old_digest=move.old_digest, digest_type=move.digest_type)
        )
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
            change.from_ref = render_from_ref(root, change.pin, deskosctl, runner)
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
    prep.add_argument("--body-out")
    prep.add_argument("--track-output", default="")
    replay = sub.add_parser("replay")
    replay.add_argument("--root", default=".")
    replay.add_argument("--deskosctl", default="bin/deskosctl")
    replay.add_argument("--platform", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            track_output = read_raw_text(pathlib.Path(args.track_output)) if args.track_output else ""
            changes, _, _ = prepare(
                pathlib.Path(args.root),
                args.deskosctl,
                pathlib.Path(args.body_out) if args.body_out else None,
                track_output=track_output,
            )
            if not changes:
                print("no platform digest moved")
            for change in changes:
                print(f"{change.pin.name}: {change.old_digest} -> {change.pin.digest} ({change.digest_type})")
        else:
            result = replay_manifest(pathlib.Path(args.root), args.deskosctl, args.platform)
            print(f"{args.platform}: manifest matches {result.from_ref}")
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
