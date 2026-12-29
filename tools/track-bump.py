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
SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
GENERATED_COMMENT_ANY_RE = re.compile(
    r"^\s*# \S+ (?:index|linux/amd64), resolved \d{4}-\d{2}-\d{2}(?:, version .+)?\.$"
)
SCALAR_PREFIX_RE_CACHE: dict[str, re.Pattern[str]] = {}


def scalar_line_re(key: str) -> re.Pattern[str]:
    pattern = SCALAR_PREFIX_RE_CACHE.get(key)
    if pattern is None:
        pattern = re.compile(r"^([ \t]*" + re.escape(key) + r":[ \t]*)(.*)$", re.S)
        SCALAR_PREFIX_RE_CACHE[key] = pattern
    return pattern


class YamlMap(dict):
    """A parsed YAML mapping with the source line of each key."""

    def __init__(self) -> None:
        super().__init__()
        self.key_lines: dict[str, int] = {}


def strip_yaml_comment(text: str) -> str:
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                if quote == "'" and index + 1 < len(text) and text[index + 1] == "'":
                    index += 2
                    continue
                quote = ""
        elif char in ("'", '"'):
            quote = char
        elif char == "#" and (index == 0 or text[index - 1] in " \t"):
            return text[:index]
        index += 1
    return text


def parse_yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if value.startswith("'"):
        end = 1
        chars = []
        while end < len(value):
            if value[end] == "'":
                if end + 1 < len(value) and value[end + 1] == "'":
                    chars.append("'")
                    end += 2
                    continue
                return "".join(chars)
            chars.append(value[end])
            end += 1
        raise ValueError(f"unterminated single-quoted scalar {raw!r}")
    if value.startswith('"'):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return value.strip('"')
        if isinstance(parsed, str):
            return parsed
    return value


def split_yaml_key(content: str) -> tuple[str, str | None] | None:
    match = re.match(r"^([A-Za-z0-9_.-]+):(?:[ \t]+(.*))?$", content)
    if not match:
        return None
    rest = match.group(2)
    if rest is not None:
        rest = rest.strip()
    return match.group(1), rest


class YamlSubsetParser:
    """Parse the block mappings and sequences used by DeskOS resource files."""

    def __init__(self, tokens: list[tuple[int, str, int]]) -> None:
        self.tokens = tokens

    def parse_block(self, index: int, indent: int) -> tuple[object, int]:
        if index >= len(self.tokens):
            return None, index
        token_indent, content, _line = self.tokens[index]
        if token_indent < indent:
            return None, index
        if content == "-" or content.startswith("- "):
            return self.parse_sequence(index, token_indent)
        return self.parse_mapping(index, token_indent)

    def parse_mapping(self, index: int, indent: int) -> tuple[YamlMap, int]:
        result = YamlMap()
        while index < len(self.tokens):
            token_indent, content, line_no = self.tokens[index]
            if token_indent < indent:
                break
            if token_indent > indent:
                index += 1
                continue
            if content == "-" or content.startswith("- "):
                break
            pair = split_yaml_key(content)
            if pair is None:
                index += 1
                continue
            key, rest = pair
            result.key_lines[key] = line_no
            index += 1
            if rest is None or rest == "":
                if index < len(self.tokens) and self.tokens[index][0] > indent:
                    value, index = self.parse_block(index, self.tokens[index][0])
                else:
                    value = None
            elif rest.startswith(("|", ">")):
                while index < len(self.tokens) and self.tokens[index][0] > indent:
                    index += 1
                value = ""
            else:
                value = parse_yaml_scalar(rest)
                while index < len(self.tokens) and self.tokens[index][0] > indent:
                    index += 1
            result[key] = value
        return result, index

    def parse_sequence(self, index: int, indent: int) -> tuple[list[object], int]:
        result: list[object] = []
        while index < len(self.tokens):
            token_indent, content, line_no = self.tokens[index]
            if token_indent < indent:
                break
            if token_indent != indent:
                index += 1
                continue
            if not (content == "-" or content.startswith("- ")):
                break
            rest = content[2:].strip() if content.startswith("- ") else ""
            index += 1
            end = index
            while end < len(self.tokens) and self.tokens[end][0] > indent:
                end += 1
            if rest == "":
                if index < end:
                    value, _ = self.parse_block(index, self.tokens[index][0])
                else:
                    value = None
            elif split_yaml_key(rest) is not None:
                virtual = [(indent + 2, rest, line_no)] + self.tokens[index:end]
                value, _ = YamlSubsetParser(virtual).parse_block(0, indent + 2)
            else:
                value = parse_yaml_scalar(rest)
            index = end
            result.append(value)
        return result, index


def parse_yaml_documents(text: str) -> list[YamlMap]:
    documents: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    for line_no, raw in enumerate(text.splitlines(), 1):
        if re.match(r"^(?:---|\.\.\.)\s*(?:#.*)?$", raw):
            if current:
                documents.append(current)
                current = []
            continue
        current.append((line_no, raw))
    if current:
        documents.append(current)
    parsed: list[YamlMap] = []
    for lines in documents:
        tokens: list[tuple[int, str, int]] = []
        for line_no, raw in lines:
            stripped = raw.lstrip(" ")
            indent = len(raw) - len(stripped)
            if not stripped.strip() or stripped.startswith("#"):
                continue
            content = strip_yaml_comment(stripped).rstrip()
            if not content:
                continue
            tokens.append((indent, content, line_no))
        if not tokens:
            continue
        value, _ = YamlSubsetParser(tokens).parse_block(0, tokens[0][0])
        if isinstance(value, YamlMap):
            parsed.append(value)
    return parsed


def doc_metadata_name(doc: YamlMap) -> str:
    metadata = doc.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("name"), str):
        return metadata["name"]
    return ""


@dataclasses.dataclass
class SourcePin:
    doc_name: str
    name: str
    version: str
    url: str
    sha256: str
    version_line: int
    url_line: int
    sha256_line: int


def artifact_sources_in_mapping(node: YamlMap, parent: YamlMap | None, doc_name: str, out: list[SourcePin]) -> None:
    url = node.get("url")
    sha = node.get("sha256")
    version = node.get("version")
    if not isinstance(version, str) or not version:
        if isinstance(parent, dict) and isinstance(parent.get("version"), str):
            version = parent.get("version")
        else:
            version = ""
    if isinstance(url, str) and url and isinstance(sha, str) and sha and isinstance(version, str) and version:
        name = doc_name
        if isinstance(parent, dict):
            uuid = parent.get("uuid")
            parent_name = parent.get("name")
            if isinstance(uuid, str) and uuid:
                name = uuid
            elif isinstance(parent_name, str) and parent_name:
                name = parent_name
        version_line = node.key_lines.get("version") or (parent.key_lines.get("version") if isinstance(parent, dict) else 0)
        url_line = node.key_lines.get("url", 0)
        sha_line = node.key_lines.get("sha256", 0)
        if version_line and url_line and sha_line:
            out.append(SourcePin(doc_name, name, version, url, sha, version_line, url_line, sha_line))


def walk_artifact_sources(node: object, parent: YamlMap | None, doc_name: str, out: list[SourcePin]) -> None:
    if isinstance(node, YamlMap):
        artifact_sources_in_mapping(node, parent, doc_name, out)
        for child in node.values():
            walk_artifact_sources(child, node, doc_name, out)
    elif isinstance(node, list):
        for item in node:
            walk_artifact_sources(item, None, doc_name, out)


def artifact_sources(text: str) -> list[SourcePin]:
    out: list[SourcePin] = []
    for doc in parse_yaml_documents(text):
        walk_artifact_sources(doc, None, doc_metadata_name(doc), out)
    return out


@dataclasses.dataclass
class PlatformDocument:
    name: str
    image: str
    digest: str
    image_line: int
    digest_line: int


def platform_documents(text: str) -> list[PlatformDocument]:
    out: list[PlatformDocument] = []
    for doc in parse_yaml_documents(text):
        if doc.get("kind") != "Platform":
            continue
        spec = doc.get("spec")
        bootc = spec.get("bootc") if isinstance(spec, dict) else None
        if not isinstance(bootc, dict):
            continue
        image = bootc.get("image")
        digest = bootc.get("digest")
        name = doc_metadata_name(doc)
        image_line = bootc.key_lines.get("image", 0)
        digest_line = bootc.key_lines.get("digest", 0)
        if isinstance(name, str) and name and isinstance(image, str) and image and isinstance(digest, str) and digest and image_line and digest_line:
            out.append(PlatformDocument(name, image, digest, image_line, digest_line))
    return out


def image_repo(raw: str) -> str:
    if "@" in raw:
        raise ValueError(f"{raw} is a digest reference, not a tag")
    if "/" not in raw:
        raise ValueError(f"{raw} has no registry host")
    host, rest = raw.split("/", 1)
    slash = rest.rfind("/")
    colon = rest.rfind(":")
    if colon > slash:
        rest = rest[:colon]
    if not host or not rest:
        raise ValueError(f"{raw} has no repository")
    return host + "/" + rest


def image_tag(raw: str) -> str:
    if "@" in raw or "/" not in raw:
        raise ValueError(f"{raw} has no tag")
    host, rest = raw.split("/", 1)
    slash = rest.rfind("/")
    colon = rest.rfind(":")
    if colon > slash:
        return rest[colon + 1:]
    return "latest"


def load_image_rules(root: pathlib.Path) -> dict[str, str]:
    path = root / "track.yaml"
    if not path.is_file():
        raise ValueError("track.yaml not found")
    docs = parse_yaml_documents(read_raw_text(path))
    if not docs:
        raise ValueError("track.yaml has no documents")
    config = docs[0]
    images = config.get("images") or []
    if not isinstance(images, list):
        raise ValueError("track.yaml images is not a list")
    rules: dict[str, str] = {}
    for index, row in enumerate(images):
        if not isinstance(row, dict):
            raise ValueError(f"track.yaml image rule {index + 1} is not a mapping")
        match = row.get("match")
        digest = row.get("digest")
        if not isinstance(match, str) or not match:
            raise ValueError(f"track.yaml image rule {index + 1} has no match")
        if digest not in ("index", "linux/amd64"):
            raise ValueError(f"track.yaml image rule {index + 1} has invalid digest {digest!r}")
        repo = match.rstrip("/")
        if repo in rules and rules[repo] != digest:
            raise ValueError(f"track.yaml image rules for {repo} conflict")
        rules[repo] = digest
    return rules


@dataclasses.dataclass
class BoundPlatform:
    name: str
    image: str
    digest: str
    digest_type: str
    entitled: bool
    image_line: int
    digest_line: int


@dataclasses.dataclass
class BoundArtifact:
    name: str
    version: str
    url: str
    sha256: str
    version_line: int
    url_line: int
    sha256_line: int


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
    file: str = ""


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
class Move:
    kind: str
    file: str
    name: str
    image: str = ""
    url: str = ""
    old_value: str = ""
    new_value: str = ""
    old_url: str = ""
    new_url: str = ""
    old_sha256: str = ""
    new_sha256: str = ""
    digest_type: str = ""
    needs_entitled: bool = False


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


def normalize_repo_path(root: pathlib.Path, raw: str) -> str:
    if not raw:
        raise ValueError("move file is empty")
    candidate = pathlib.Path(raw)
    if candidate.is_absolute():
        try:
            candidate = candidate.resolve().relative_to(root.resolve())
        except ValueError as exc:
            raise ValueError(f"move file {raw} is outside {root}") from exc
    text = candidate.as_posix()
    if "\\" in raw or text.startswith("/") or text == ".." or text.startswith("../") or "/../" in text:
        raise ValueError(f"unsafe move file path {raw!r}")
    if any(part in ("", ".", "..") for part in pathlib.PurePosixPath(text).parts):
        raise ValueError(f"unsafe move file path {raw!r}")
    return text


def load_moves(root: pathlib.Path, path: pathlib.Path) -> list[Move]:
    root = pathlib.Path(root).resolve()
    path = pathlib.Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"moves JSON {path} not found or not a regular file")
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        raise ValueError(f"moves JSON {path} is empty")
    try:
        rows = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"moves JSON {path} is not JSON: {exc}") from exc
    if not isinstance(rows, list):
        raise ValueError("moves JSON is not a list")
    moves: list[Move] = []
    seen: set[tuple] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"move {index} is not an object")
        kind = row.get("kind")
        if kind not in ("platform", "artifact"):
            raise ValueError(f"move {index} has invalid kind {kind!r}")
        file_value = row.get("file")
        name = row.get("name")
        if not isinstance(file_value, str) or not isinstance(name, str) or not name:
            raise ValueError(f"move {index} needs file and name")
        file_rel = normalize_repo_path(root, file_value)
        if not file_rel.endswith((".yaml", ".yml")):
            raise ValueError(f"move {index} file {file_rel} is not a resource YAML")
        text_fields = {}
        for field in (
            "image", "url", "old_value", "new_value", "old_url", "new_url",
            "old_sha256", "new_sha256", "digest_type",
        ):
            value = row.get(field, "")
            if not isinstance(value, str):
                raise ValueError(f"move {index} field {field} must be a string")
            text_fields[field] = value
        needs = row.get("needs_entitled_confirmation", False)
        if not isinstance(needs, bool):
            raise ValueError(f"move {index} needs_entitled_confirmation must be a boolean")
        move = Move(
            kind=kind,
            file=file_rel,
            name=name,
            image=text_fields["image"],
            url=text_fields["url"],
            old_value=text_fields["old_value"],
            new_value=text_fields["new_value"],
            old_url=text_fields["old_url"],
            new_url=text_fields["new_url"],
            old_sha256=text_fields["old_sha256"],
            new_sha256=text_fields["new_sha256"],
            digest_type=text_fields["digest_type"],
            needs_entitled=needs,
        )
        if not move.old_value or not move.new_value:
            raise ValueError(f"move {index} lacks old or new value")
        if kind == "platform":
            if not move.image:
                raise ValueError(f"platform move {name} lacks image")
            if not SHA256_RE.fullmatch(move.old_value) or not SHA256_RE.fullmatch(move.new_value):
                raise ValueError(f"platform move {name} digests are not canonical sha256")
            if move.digest_type not in ("index", "linux/amd64"):
                raise ValueError(f"platform move {name} has invalid digest_type {move.digest_type!r}")
        else:
            if not move.old_url or not move.new_url:
                raise ValueError(f"artifact move {name} lacks url values")
            if move.url != move.old_url:
                raise ValueError(f"artifact move {name} url does not match old_url")
            if not HEX64_RE.fullmatch(move.old_sha256) or not HEX64_RE.fullmatch(move.new_sha256):
                raise ValueError(f"artifact move {name} sha256 values are not 64 hex digits")
            if move.needs_entitled:
                raise ValueError(f"artifact move {name} must not need entitled confirmation")
        key = (
            move.kind, move.file, move.name, move.image, move.old_value, move.new_value,
            move.old_url, move.new_url, move.old_sha256, move.new_sha256, move.digest_type,
        )
        if key in seen:
            raise ValueError(f"duplicate move {index} for {move.file} {move.name}")
        seen.add(key)
        moves.append(move)
    moves.sort(key=lambda item: (item.file, item.kind, item.name, item.old_value, item.new_value, item.old_url))
    return moves


def split_line_eol(line: str) -> tuple[str, str]:
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    return line, ""


def parse_scalar_line(line: str, key: str) -> tuple[str, str, str, str, str] | None:
    if not line:
        return None
    body, eol = split_line_eol(line)
    match = scalar_line_re(key).match(body)
    if not match:
        return None
    prefix = match.group(1)
    rest = match.group(2)
    if not rest:
        return None
    if rest[0] in ("'", '"'):
        quote = rest[0]
        end = 1
        while end < len(rest):
            if rest[end] == quote and rest[end - 1] != "\\":
                end += 1
                break
            end += 1
        if end > len(rest) or rest[end - 1] != quote:
            return None
        value = rest[1:end - 1]
        suffix = rest[end:]
        return value, prefix, suffix, eol, quote
    end = len(rest)
    for i, ch in enumerate(rest):
        if ch in " \t":
            end = i
            break
    value = rest[:end]
    return value, prefix, rest[end:], eol, ""


def replace_scalar_line(line: str, key: str, old_value: str, new_value: str) -> str:
    parsed = parse_scalar_line(line, key)
    if parsed is None:
        raise ValueError(f"line does not declare a {key} scalar")
    value, prefix, suffix, eol, quote = parsed
    if value != old_value:
        raise ValueError(f"{key} is {value!r}, expected {old_value!r}")
    if quote:
        new_value = quote + new_value + quote
    return prefix + new_value + suffix + eol


@dataclasses.dataclass
class CommentExpectation:
    move: Move
    indent: str
    eol: str


def validate_generated_comment_line(line: str, expectation: CommentExpectation) -> None:
    body, eol = split_line_eol(line)
    move = expectation.move
    try:
        tag = image_tag(move.image)
    except ValueError as exc:
        raise ValueError(f"platform move {move.name} image has no tag") from exc
    if not tag or "/" in tag or "@" in tag:
        raise ValueError(f"platform move {move.name} image has no tag")
    pattern = re.compile(
        r"^" + re.escape(expectation.indent) + r"# " + re.escape(tag) + " "
        + re.escape(move.digest_type) + r", resolved \d{4}-\d{2}-\d{2}"
        + r"(?:, version [^\r\n]+)?\.$"
    )
    if not pattern.fullmatch(body):
        raise ValueError(
            f"{move.file}: generated comment does not match {tag} {move.digest_type}: {body.strip()!r}"
        )
    if eol != expectation.eol:
        raise ValueError(f"{move.file}: generated comment line ending changed")


def move_key(move: Move) -> tuple:
    return (
        move.kind, move.file, move.name, move.image, move.old_value, move.new_value,
        move.old_url, move.new_url, move.old_sha256, move.new_sha256, move.digest_type,
        move.needs_entitled,
    )


def bind_platform_move(
    file_rel: str,
    move: Move,
    documents: list[PlatformDocument],
    rules: dict[str, str],
) -> BoundPlatform:
    candidates = [
        doc for doc in documents
        if doc.name == move.name and doc.image == move.image and doc.digest == move.old_value
    ]
    if len(candidates) != 1:
        raise ValueError(
            f"{file_rel}: platform move {move.name!r} does not match exactly one original Platform document"
        )
    doc = candidates[0]
    try:
        repo = image_repo(doc.image)
    except ValueError as exc:
        raise ValueError(f"{file_rel}: platform image {doc.image!r}: {exc}") from exc
    if repo not in rules:
        raise ValueError(f"{file_rel}: platform image {doc.image!r} has no image rule in track.yaml")
    digest_type = rules[repo]
    if move.digest_type != digest_type:
        raise ValueError(
            f"{file_rel}: platform {doc.name} digest type {move.digest_type!r} does not match track.yaml {digest_type!r}"
        )
    entitled = repo.split("/", 1)[0] == "registry.redhat.io"
    if move.needs_entitled != entitled:
        raise ValueError(
            f"{file_rel}: platform {doc.name} needs_entitled_confirmation {move.needs_entitled} does not match identity {entitled}"
        )
    return BoundPlatform(
        name=doc.name,
        image=doc.image,
        digest=doc.digest,
        digest_type=digest_type,
        entitled=entitled,
        image_line=doc.image_line,
        digest_line=doc.digest_line,
    )


def bind_artifact_move(file_rel: str, move: Move, sources: list[SourcePin]) -> BoundArtifact:
    if move.url != move.old_url:
        raise ValueError(f"{file_rel}: artifact move {move.name} url does not match old_url")
    candidates = [
        source for source in sources
        if source.name == move.name
        and source.version == move.old_value
        and source.url == move.old_url
        and source.sha256 == move.old_sha256
    ]
    if len(candidates) != 1:
        raise ValueError(
            f"{file_rel}: artifact move {move.name!r} does not match exactly one original source"
        )
    source = candidates[0]
    return BoundArtifact(
        name=source.name,
        version=source.version,
        url=source.url,
        sha256=source.sha256,
        version_line=source.version_line,
        url_line=source.url_line,
        sha256_line=source.sha256_line,
    )


def validate_move_files(
    root: pathlib.Path,
    moves: list[Move],
    changes: dict[str, tuple[str, str]],
) -> dict[tuple, BoundPlatform | BoundArtifact]:
    move_files = sorted({move.file for move in moves})
    changed_yaml = sorted(path for path in changes if path.endswith((".yaml", ".yml")))
    if changed_yaml != move_files:
        extra = sorted(set(changed_yaml) - set(move_files))
        missing = sorted(set(move_files) - set(changed_yaml))
        raise ValueError(f"moves JSON and YAML diff differ: missing={missing} extra={extra}")
    rules = load_image_rules(root)
    by_file: dict[str, list[Move]] = {}
    for move in moves:
        by_file.setdefault(move.file, []).append(move)
    bound: dict[tuple, BoundPlatform | BoundArtifact] = {}
    for file_rel in move_files:
        old_text, new_text = changes[file_rel]
        file_moves = by_file[file_rel]
        platform_moves = [move for move in file_moves if move.kind == "platform"]
        artifact_moves = [move for move in file_moves if move.kind == "artifact"]
        old_lines = old_text.splitlines(keepends=True)
        documents = platform_documents(old_text)
        sources = artifact_sources(old_text)
        edits: dict[int, str | CommentExpectation] = {}
        inserts: dict[int, CommentExpectation] = {}

        def add_edit(index: int, value: str | CommentExpectation, what: str) -> None:
            if index in edits:
                raise ValueError(f"{file_rel}: two moves change line {index + 1} ({what})")
            edits[index] = value

        for move in platform_moves:
            identity = bind_platform_move(file_rel, move, documents, rules)
            bound[move_key(move)] = identity
            digest_index = identity.digest_line - 1
            if digest_index < 0 or digest_index >= len(old_lines):
                raise ValueError(f"{file_rel}: Platform digest line is out of range")
            digest_line = old_lines[digest_index]
            parsed = parse_scalar_line(digest_line, "digest")
            if parsed is None or parsed[0] != move.old_value:
                raise ValueError(f"{file_rel}: Platform digest line does not match moves JSON")
            new_digest_line = replace_scalar_line(digest_line, "digest", move.old_value, move.new_value)
            digest_body, digest_eol = split_line_eol(digest_line)
            indent = digest_body[: len(digest_body) - len(digest_body.lstrip(" \t"))]
            old_comment_index = digest_index - 1
            old_comment = None
            if old_comment_index >= 0:
                comment_body, _ = split_line_eol(old_lines[old_comment_index])
                if GENERATED_COMMENT_ANY_RE.match(comment_body):
                    old_comment = old_lines[old_comment_index]
            if old_comment is not None:
                _, comment_eol = split_line_eol(old_comment)
                add_edit(old_comment_index, CommentExpectation(move, indent, comment_eol), "generated comment")
                add_edit(digest_index, new_digest_line, "digest")
            else:
                if digest_index in inserts:
                    raise ValueError(f"{file_rel}: duplicate generated comment insertion at line {digest_index + 1}")
                inserts[digest_index] = CommentExpectation(move, indent, digest_eol)
                add_edit(digest_index, new_digest_line, "digest")

        for move in artifact_moves:
            identity = bind_artifact_move(file_rel, move, sources)
            bound[move_key(move)] = identity
            changed = False
            for key, old_val, new_val, line_no in (
                ("version", move.old_value, move.new_value, identity.version_line),
                ("url", move.old_url, move.new_url, identity.url_line),
                ("sha256", move.old_sha256, move.new_sha256, identity.sha256_line),
            ):
                index = line_no - 1
                if index < 0 or index >= len(old_lines):
                    raise ValueError(f"{file_rel}: artifact {move.name} {key} line is out of range")
                line = old_lines[index]
                parsed = parse_scalar_line(line, key)
                if parsed is None or parsed[0] != old_val:
                    raise ValueError(f"{file_rel}: artifact {move.name} {key} line does not match moves JSON")
                add_edit(index, replace_scalar_line(line, key, old_val, new_val), f"{key} of {move.name}")
                if old_val != new_val:
                    changed = True
            if not changed:
                raise ValueError(f"{file_rel}: artifact move {move.name} changes no scalar")

        expected: list[str | CommentExpectation] = []
        for index, line in enumerate(old_lines):
            if index in inserts:
                expected.append(inserts[index])
            expected.append(edits.get(index, line))
        actual_lines = new_text.splitlines(keepends=True)
        if len(actual_lines) != len(expected):
            raise ValueError(
                f"{file_rel}: YAML changes lines outside the scalar and generated comment lines"
            )
        for number, (want, got) in enumerate(zip(expected, actual_lines), 1):
            if isinstance(want, CommentExpectation):
                try:
                    validate_generated_comment_line(got, want)
                except ValueError as exc:
                    raise ValueError(f"{file_rel}:{number}: {exc}") from exc
            elif got != want:
                raise ValueError(
                    f"{file_rel}:{number}: change outside moves JSON scalar lines or inconsistent with moves"
                )
    return bound


def git_changes(root: pathlib.Path) -> dict[str, tuple[str, str]]:
    root = pathlib.Path(root).resolve()
    result = subprocess.run(
        ["git", "-C", str(root), "diff", "--name-only", "-z", "HEAD"],
        capture_output=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode("utf-8", "replace").strip() or "git diff failed")
    changes: dict[str, tuple[str, str]] = {}
    for raw_path in result.stdout.split(b"\0"):
        if not raw_path:
            continue
        path = raw_path.decode("utf-8")
        if path.startswith("/") or path == ".." or path.startswith("../") or "/../" in path:
            raise ValueError(f"unsafe changed path {path!r}")
        old = subprocess.run(
            ["git", "-C", str(root), "show", f"HEAD:{path}"],
            capture_output=True,
        )
        if old.returncode != 0:
            raise ValueError(f"changed path {path} is not in HEAD")
        new_path = root / path
        if new_path.is_symlink() or not new_path.is_file():
            raise ValueError(f"changed path {path} is not a regular file")
        changes[path] = (
            old.stdout.decode("utf-8"),
            new_path.read_bytes().decode("utf-8"),
        )
    return changes


def load_patch_changes(root: pathlib.Path, patch: pathlib.Path) -> dict[str, tuple[str, str]]:
    root = pathlib.Path(root).resolve()
    patch = pathlib.Path(patch)
    if patch.is_symlink() or not patch.is_file():
        raise ValueError(f"patch {patch} not found or not a regular file")
    if patch.stat().st_size == 0:
        raise ValueError(f"patch {patch} is empty")
    status = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=all"],
        capture_output=True,
        text=True,
    )
    if status.returncode != 0:
        raise RuntimeError(status.stderr.strip() or "git status failed")
    if status.stdout.strip():
        raise ValueError("validator requires a clean checkout of main")
    with tempfile.TemporaryDirectory() as tmp:
        worktree = pathlib.Path(tmp) / "wt"
        added = subprocess.run(
            ["git", "-C", str(root), "worktree", "add", "--detach", "--quiet", str(worktree), "HEAD"],
            capture_output=True,
            text=True,
        )
        if added.returncode != 0:
            raise RuntimeError(added.stderr.strip() or "cannot create validation worktree")
        try:
            applied = subprocess.run(
                ["git", "-C", str(worktree), "apply", "--binary", "--index", str(patch.resolve())],
                capture_output=True,
                text=True,
            )
            if applied.returncode != 0:
                raise ValueError(f"patch does not apply: {(applied.stderr or applied.stdout).strip()}")
            untracked = subprocess.run(
                ["git", "-C", str(worktree), "ls-files", "--others", "--exclude-standard", "-z"],
                capture_output=True,
            )
            if untracked.returncode != 0:
                raise RuntimeError("cannot list untracked files in validation worktree")
            if untracked.stdout:
                raise ValueError("patch leaves untracked files")
            raw = subprocess.run(
                ["git", "-C", str(worktree), "diff", "--cached", "--raw", "-z", "HEAD"],
                capture_output=True,
            )
            if raw.returncode != 0:
                raise RuntimeError(raw.stderr.decode("utf-8", "replace").strip() or "git diff failed")
            tokens = raw.stdout.split(b"\0")
            index = 0
            changes: dict[str, tuple[str, str]] = {}
            while index < len(tokens):
                meta = tokens[index]
                index += 1
                if not meta:
                    continue
                if not meta.startswith(b":"):
                    raise ValueError("malformed raw diff record")
                fields = meta[1:].split()
                if len(fields) < 5:
                    raise ValueError("malformed raw diff record")
                old_mode, new_mode, _old_sha, _new_sha, raw_status = fields[:5]
                if raw_status != b"M":
                    raise ValueError(f"unsupported git status {raw_status.decode()} in patch")
                if old_mode != b"100644" or new_mode != b"100644":
                    raise ValueError(f"non-regular mode in patch: {old_mode.decode()} -> {new_mode.decode()}")
                if index >= len(tokens):
                    raise ValueError("raw diff record has no path")
                path = tokens[index].decode("utf-8")
                index += 1
                if path.startswith("/") or path == ".." or path.startswith("../") or "/../" in path:
                    raise ValueError(f"unsafe patch path {path!r}")
                old = subprocess.run(
                    ["git", "-C", str(worktree), "show", f"HEAD:{path}"],
                    capture_output=True,
                )
                if old.returncode != 0:
                    raise ValueError(f"patch path {path} does not exist in HEAD")
                new_path = worktree / path
                if new_path.is_symlink() or not new_path.is_file():
                    raise ValueError(f"patch path {path} is not a regular file")
                changes[path] = (
                    old.stdout.decode("utf-8"),
                    new_path.read_bytes().decode("utf-8"),
                )
            if not changes:
                raise ValueError("patch has no changes")
            return changes
        finally:
            subprocess.run(
                ["git", "-C", str(root), "worktree", "remove", "--force", str(worktree)],
                capture_output=True,
            )
            subprocess.run(["git", "-C", str(root), "worktree", "prune"], capture_output=True)


def load_matrix_rel(root: pathlib.Path) -> dict[str, str]:
    path = root / ".github/matrices/image-publish.json"
    mapping = load_matrix(root)
    rows = json.loads(read_raw_text(path))
    out: dict[str, str] = {}
    for row in rows:
        token = row["token"]
        record = row["exceptions"]
        if not isinstance(record, str) or not record:
            raise ValueError(f"image publish matrix row {token} has no exception record")
        candidate = pathlib.PurePosixPath(record)
        if candidate.is_absolute() or ".." in candidate.parts or len(candidate.parts) != 3 or candidate.parts[1] != "supply-chain":
            raise ValueError(f"image publish matrix record {record} is not first-level supply-chain")
        out[token] = candidate.as_posix()
    return out


def validate_full_changes(root: pathlib.Path, moves: list[Move], changes: dict[str, tuple[str, str]]) -> None:
    root = pathlib.Path(root).resolve()
    yaml_changes = {path: value for path, value in changes.items() if path.endswith((".yaml", ".yml"))}
    move_files = {move.file for move in moves}
    for path in changes:
        if path.endswith((".yaml", ".yml")) and path not in move_files:
            raise ValueError(f"change outside the track allowlist: {path}")
    bound = validate_move_files(root, moves, yaml_changes)
    matrix = load_matrix_rel(root)
    platform_moves = [move for move in moves if move.kind == "platform"]
    public_moves: dict[str, tuple[Move, BoundPlatform]] = {}
    for move in platform_moves:
        identity = bound[move_key(move)]
        if not isinstance(identity, BoundPlatform):
            raise ValueError(f"platform move {move.name} did not bind to a Platform document")
        if not identity.entitled:
            if identity.name in public_moves:
                raise ValueError(f"multiple moves for platform {identity.name}")
            public_moves[identity.name] = (move, identity)
    expected_exceptions: dict[str, tuple[Move, BoundPlatform]] = {}
    for name, pair in public_moves.items():
        if name not in matrix:
            raise ValueError(f"moved public platform {name} has no exception record in the matrix")
        record_rel = matrix[name]
        if record_rel in expected_exceptions:
            raise ValueError(f"two moved platforms share exception record {record_rel}")
        expected_exceptions[record_rel] = pair
    for record_rel, (move, identity) in expected_exceptions.items():
        if record_rel not in changes:
            raise ValueError(f"exception record {record_rel} was not updated for moved platform {identity.name}")
        old_text, new_text = changes[record_rel]
        record = json.loads(old_text)
        base = record.get("base") or {}
        if base.get("image") != identity.image:
            raise ValueError(f"{record_rel}: exception base.image does not match {identity.image}")
        expected = update_base_digest_text(old_text, identity.digest, move.new_value)
        if new_text != expected:
            raise ValueError(f"{record_rel}: exception change is not only base.digest from old to new")
    public_names = set(public_moves)
    for path in changes:
        if path in move_files or path in expected_exceptions:
            continue
        if path.startswith("resources/platforms/manifests/"):
            name = path[len("resources/platforms/manifests/"):]
            if "/" in name or not name.endswith(".txt"):
                raise ValueError(f"manifest path is not first-level: {path}")
            token = name[:-4]
            if token not in public_names:
                raise ValueError(f"manifest changed for platform that did not move publicly: {path}")
            continue
        if path.startswith("internal/compiler/testdata/golden/"):
            if path.endswith("/") or "/../" in f"/{path}":
                raise ValueError(f"unsafe golden path {path}")
            continue
        raise ValueError(f"change outside the track allowlist: {path}")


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
    artifacts: list[Move] | None = None,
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
    if artifacts:
        lines += ["", "## Moved artifact pins", ""]
        for move in artifacts:
            detail = f"- `{move.name}` (`{move.file}`): `{move.old_value}` -> `{move.new_value}`"
            if move.old_url != move.new_url:
                detail += f"; URL `{move.old_url}` -> `{move.new_url}`"
            detail += f"; sha256 `{move.old_sha256}` -> `{move.new_sha256}`"
            lines.append(detail)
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
            path = change.pin.file or f"resources/platforms/{change.pin.name}.yaml"
            lines.append("```")
            for number, comment in entries:
                lines.append(f"{path}:{number}: {comment}")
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
    moves_path: pathlib.Path,
    body_out: pathlib.Path | None = None,
    runner=run_command,
    sleep_fn=time.sleep,
) -> tuple[list[PlatformChange], dict[str, tuple[list[str], list[str]]], str]:
    root = pathlib.Path(root).resolve()
    matrix = load_matrix(root)
    moves = load_moves(root, moves_path)
    changes_on_disk = git_changes(root)
    move_files = {move.file for move in moves}
    if set(changes_on_disk) != move_files:
        extra = sorted(set(changes_on_disk) - move_files)
        missing = sorted(move_files - set(changes_on_disk))
        raise ValueError(f"moves JSON and git diff differ: missing={missing} extra={extra}")
    bound = validate_move_files(root, moves, changes_on_disk)
    platform_moves = [move for move in moves if move.kind == "platform"]
    artifact_moves = [move for move in moves if move.kind == "artifact"]
    changes = []
    for move in platform_moves:
        identity = bound[move_key(move)]
        if not isinstance(identity, BoundPlatform):
            raise ValueError(f"platform move {move.name} did not bind to a Platform document")
        if identity.entitled:
            pin = PlatformData(
                name=identity.name,
                image=identity.image,
                digest=move.new_value,
                manifest=None,
                manifest_names=[],
                entitled=True,
                file=move.file,
            )
        else:
            if identity.name not in matrix:
                raise ValueError(f"image publish matrix has no exception record for published platform {identity.name}")
            pin = plan_platform(deskosctl, root / "resources", identity.name, runner, root)
            if pin.entitled:
                raise ValueError(f"{identity.name} must not be planned as a public platform")
            if pin.image != identity.image:
                raise ValueError(f"plan image {pin.image} does not match Platform document {identity.image}")
            if pin.digest != move.new_value:
                raise ValueError(f"plan digest {pin.digest} does not match moves JSON {move.new_value}")
            pin.file = move.file
        changes.append(
            PlatformChange(pin=pin, old_digest=identity.digest, digest_type=identity.digest_type)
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
        platform_path = root / change.pin.file
        if not platform_path.is_file():
            raise ValueError(f"platform resource {platform_path} not found")
        prose[change.pin.name] = prose_to_recheck(read_raw_text(platform_path))
    body = build_pr_body(changes, manifest_diffs, prose, artifact_moves)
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
    prep.add_argument("--moves", required=True)
    prep.add_argument("--body-out")
    validate = sub.add_parser("validate")
    validate.add_argument("--root", default=".")
    validate.add_argument("--moves", required=True)
    validate.add_argument("--patch", required=True)
    replay = sub.add_parser("replay")
    replay.add_argument("--root", default=".")
    replay.add_argument("--deskosctl", default="bin/deskosctl")
    replay.add_argument("--platform", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            changes, _, _ = prepare(
                pathlib.Path(args.root),
                args.deskosctl,
                pathlib.Path(args.moves),
                pathlib.Path(args.body_out) if args.body_out else None,
            )
            if not changes:
                print("no platform digest moved")
            for change in changes:
                print(f"{change.pin.name}: {change.old_digest} -> {change.pin.digest} ({change.digest_type})")
        elif args.command == "validate":
            root = pathlib.Path(args.root)
            moves = load_moves(root, pathlib.Path(args.moves))
            changes = load_patch_changes(root, pathlib.Path(args.patch))
            validate_full_changes(root, moves, changes)
            print(f"patch validated: {len(changes)} file(s), {len(moves)} move(s)")
        else:
            result = replay_manifest(pathlib.Path(args.root), args.deskosctl, args.platform)
            print(f"{args.platform}: manifest matches {result.from_ref}")
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
