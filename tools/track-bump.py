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

IMAGE_LINE = re.compile(r"^    image:\s*(\S+)\s*$")
DIGEST_LINE = re.compile(r"^    digest:\s*(sha256:[0-9a-f]{64})\s*$")
MANIFEST_LINE = re.compile(r"^  packageManifest:\s*(\S+)\s*$")
GENERATED_LINE = re.compile(
    r"^    #\s+\S+\s+(index|linux/amd64),\s+resolved\s+\d{4}-\d{2}-\d{2}(?:,\s+version\s+.+)?\.$"
)
GENERATED_COMMENT = re.compile(
    r"^#\s+\S+\s+(?:index|linux/amd64),\s+resolved\s+\d{4}-\d{2}-\d{2}(?:,\s+version\s+.+)?\.$"
)
BASE_OBJECT = re.compile(r'("base"\s*:\s*\{)([^{}]*)(\})', re.S)
BASE_DIGEST = re.compile(r'("digest"\s*:\s*")(sha256:[0-9a-f]{64})(")')

MEASUREMENT_PATTERNS = (
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(r"\bsha256:[0-9a-f]{6,}"),
    re.compile(r"\bbuild\s+\d"),
    re.compile(r"\b[Mm]easured\b"),
)


@dataclasses.dataclass
class PlatformPin:
    name: str
    path: str
    image: str
    digest: str
    digest_type: str | None
    manifest: str | None
    text: str


@dataclasses.dataclass
class PlatformChange:
    pin: PlatformPin
    old_digest: str
    old_text: str

    @property
    def needs_entitled(self) -> bool:
        return self.pin.image.startswith("registry.redhat.io/")


@dataclasses.dataclass
class ContainerPlan:
    from_ref: str
    image_dirs_command: str | None
    group_command: str
    group_flags: list[str]


def parse_platform(text: str, relpath: str, root: pathlib.Path) -> PlatformPin:
    image = None
    digest = None
    digest_line = None
    manifest = None
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = IMAGE_LINE.match(line)
        if match and image is None:
            image = match.group(1)
        match = DIGEST_LINE.match(line)
        if match and digest is None:
            digest = match.group(1)
            digest_line = index
        match = MANIFEST_LINE.match(line)
        if match and manifest is None:
            manifest = match.group(1)
    if not image or not digest:
        raise ValueError(f"{relpath}: bootc image or digest not found")
    digest_type = None
    if digest_line is not None and digest_line > 0:
        match = GENERATED_LINE.match(lines[digest_line - 1])
        if match:
            digest_type = match.group(1)
    manifest_path = None
    if manifest:
        manifest_path = (pathlib.PurePosixPath(relpath).parent / manifest).as_posix()
    return PlatformPin(
        name=pathlib.PurePosixPath(relpath).stem,
        path=relpath,
        image=image,
        digest=digest,
        digest_type=digest_type,
        manifest=manifest_path,
        text=text,
    )


def run_command(command: list[str], cwd: pathlib.Path | None = None):
    return subprocess.run(command, cwd=cwd, text=True, capture_output=True)


def detect_moved_platforms(root: pathlib.Path, base_ref: str = "HEAD") -> list[PlatformChange]:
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
    changes = []
    for relpath in sorted(p for p in result.stdout.split("\0") if p):
        if not relpath.endswith(".yaml"):
            continue
        shown = subprocess.run(
            ["git", "-C", str(root), "show", f"{base_ref}:{relpath}"],
            text=True,
            capture_output=True,
        )
        if shown.returncode != 0:
            raise RuntimeError(shown.stderr.strip() or f"cannot read {relpath} at {base_ref}")
        new_text = (root / relpath).read_text(encoding="utf-8")
        old_pin = parse_platform(shown.stdout, relpath, root)
        new_pin = parse_platform(new_text, relpath, root)
        if old_pin.digest != new_pin.digest:
            changes.append(PlatformChange(pin=new_pin, old_digest=old_pin.digest, old_text=shown.stdout))
    return changes


def exception_records(root: pathlib.Path) -> dict[str, pathlib.Path]:
    matrix = root / ".github/matrices/image-publish.json"
    if not matrix.exists():
        return {}
    rows = json.loads(matrix.read_text(encoding="utf-8"))
    records = {}
    for row in rows:
        token = row.get("token")
        path = row.get("exceptions")
        if token and path:
            records[token] = root / path
    return records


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


def update_exception_file(path: pathlib.Path, pin: PlatformPin, old_digest: str) -> None:
    if not path.exists():
        raise ValueError(f"exception record {path} not found")
    text = path.read_text(encoding="utf-8")
    record = json.loads(text)
    if record.get("base", {}).get("image") != pin.image:
        raise ValueError(f"{path}: base.image is {record.get('base', {}).get('image')}, platform pins {pin.image}")
    path.write_text(update_base_digest_text(text, old_digest, pin.digest), encoding="utf-8")


def logical_instructions(text: str) -> list[str]:
    lines = text.splitlines()
    instructions = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            index += 1
            continue
        buffer = line.rstrip()
        while buffer.endswith("\\"):
            buffer = buffer[:-1]
            index += 1
            if index >= len(lines):
                raise ValueError("unterminated Dockerfile continuation")
            buffer += lines[index]
        instructions.append(buffer)
        index += 1
    return instructions


def parse_containerfile(text: str) -> ContainerPlan:
    from_ref = None
    image_dirs_command = None
    groups = []
    for instruction in logical_instructions(text):
        fields = instruction.strip().split(None, 1)
        keyword = fields[0].upper()
        rest = fields[1] if len(fields) > 1 else ""
        if keyword == "FROM":
            if from_ref is not None:
                raise ValueError("multiple FROM instructions in rendered Containerfile")
            from_ref = rest.split()[0]
        elif keyword == "RUN":
            flags = []
            rest = rest.lstrip()
            while rest.startswith("--"):
                match = re.match(r"(--\S+)\s*", rest)
                if not match:
                    raise ValueError("malformed RUN flag")
                flag = match.group(1)
                if not flag.startswith("--mount="):
                    raise ValueError(f"unsupported RUN flag {flag}")
                flags.append(flag)
                rest = rest[match.end():]
            command = rest.strip()
            if re.search(r"\bgroup install\b", command):
                if groups:
                    raise ValueError("multiple package group transactions in rendered Containerfile")
                groups.append((command, flags))
            elif re.search(r"\bfor d in\b", command) and "mkdir -p" in command:
                if image_dirs_command is not None:
                    raise ValueError("multiple image directory commands in rendered Containerfile")
                image_dirs_command = command
    if not from_ref:
        raise ValueError("rendered Containerfile has no FROM")
    if not groups:
        raise ValueError("rendered Containerfile has no package group transaction")
    return ContainerPlan(from_ref, image_dirs_command, groups[0][0], groups[0][1])


def manifest_podman_argv(plan: ContainerPlan, out_dir: pathlib.Path) -> list[str]:
    commands = ["set -eu"]
    if plan.image_dirs_command:
        commands.append(plan.image_dirs_command)
    commands.append(plan.group_command)
    commands.append(r"rpm -qa --qf '%{NAME}\n' | sort -u > /out/packages.txt")
    script = "\n".join(commands) + "\n"
    return [
        "podman",
        "run",
        "--rm",
        *plan.group_flags,
        "-v",
        f"{out_dir}:/out:z",
        plan.from_ref,
        "/bin/sh",
        "-eu",
        "-c",
        script,
    ]


def parse_manifest(text: str) -> list[str]:
    names = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        names.append(stripped)
    return sorted(set(names))


def manifest_diff(old_text: str, new_text: str) -> tuple[list[str], list[str]]:
    old = set(parse_manifest(old_text))
    new = set(parse_manifest(new_text))
    return sorted(new - old), sorted(old - new)


def regenerate_manifest(
    root: pathlib.Path,
    change: PlatformChange,
    deskosctl: str,
    runner=run_command,
) -> tuple[list[str], list[str]]:
    pin = change.pin
    if not pin.manifest:
        raise ValueError(f"{pin.name} has no packageManifest")
    if change.needs_entitled:
        raise ValueError(f"{pin.name} needs entitled credentials to regenerate its manifest")
    manifest_path = root / pin.manifest
    if not manifest_path.exists():
        raise ValueError(f"manifest {pin.manifest} not found")
    old_text = manifest_path.read_text(encoding="utf-8")
    workstation = f"deskos-core-{pin.name}"
    if not (root / "resources/workstations" / f"{workstation}.yaml").exists():
        raise ValueError(f"workstation {workstation} not found")
    with tempfile.TemporaryDirectory() as tmp:
        ctx = pathlib.Path(tmp) / "ctx"
        out = pathlib.Path(tmp) / "out"
        out.mkdir()
        render = [deskosctl, "render", "--no-core", str(root / "resources"),
                  "--workstation", workstation, "--backend", "containerfile", "--output", str(ctx)]
        result = runner(render, cwd=root)
        if result.returncode != 0:
            raise RuntimeError(f"render failed for {workstation}: {result.stderr.strip() or result.stdout.strip()}")
        containerfile = (ctx / "Containerfile").read_text(encoding="utf-8")
        plan = parse_containerfile(containerfile)
        expected = f"{pin.image}@{pin.digest}"
        if plan.from_ref != expected:
            raise RuntimeError(f"rendered FROM {plan.from_ref} does not match {expected}")
        result = runner(manifest_podman_argv(plan, out), cwd=root)
        if result.returncode != 0:
            raise RuntimeError(f"manifest transaction failed for {pin.name}: {result.stderr.strip() or result.stdout.strip()}")
        packages = out / "packages.txt"
        if not packages.exists():
            raise RuntimeError(f"manifest transaction produced no packages.txt for {pin.name}")
        names = parse_manifest(packages.read_text(encoding="utf-8"))
        if not names:
            raise RuntimeError(f"manifest transaction produced an empty package set for {pin.name}")
        new_text = "\n".join(names) + "\n"
        added, removed = manifest_diff(old_text, new_text)
        manifest_path.write_text(new_text, encoding="utf-8")
        return added, removed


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
            digest_type = change.pin.digest_type or "unknown"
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
                lines.append(f"{change.pin.path}:{number}: {comment}")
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
) -> tuple[list[PlatformChange], dict[str, tuple[list[str], list[str]]], str]:
    root = pathlib.Path(root).resolve()
    changes = detect_moved_platforms(root, base_ref)
    manifest_diffs = {}
    for change in changes:
        if change.pin.manifest:
            manifest_diffs[change.pin.name] = regenerate_manifest(root, change, deskosctl, runner)
    records = exception_records(root)
    for change in changes:
        record = records.get(change.pin.name)
        if record:
            update_exception_file(record, change.pin, change.old_digest)
    prose = {change.pin.name: prose_to_recheck(change.pin.text) for change in changes}
    body = build_pr_body(changes, manifest_diffs, prose)
    if body_out:
        pathlib.Path(body_out).write_text(body, encoding="utf-8")
    else:
        sys.stdout.write(body)
    return changes, manifest_diffs, body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("--root", default=".")
    prep.add_argument("--deskosctl", default="bin/deskosctl")
    prep.add_argument("--base-ref", default="HEAD")
    prep.add_argument("--body-out")
    args = parser.parse_args(argv)
    try:
        changes, _, _ = prepare(
            pathlib.Path(args.root),
            args.deskosctl,
            args.base_ref,
            pathlib.Path(args.body_out) if args.body_out else None,
        )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not changes:
        print("no platform digest moved")
    for change in changes:
        print(f"{change.pin.name}: {change.old_digest} -> {change.pin.digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
