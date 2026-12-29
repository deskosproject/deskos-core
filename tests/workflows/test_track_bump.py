"""The track bump helper updates manifests, exception digests and the PR body."""
from __future__ import annotations

import atexit
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "track-bump.py"
WORKFLOW = ROOT / ".github/workflows/track.yml"
OLDD = "sha256:" + "a" * 64
NEWD = "sha256:" + "b" * 64
TRACK_YAML = """images:
  - match: quay.io/test/foo
    digest: index
  - match: quay.io/centos-bootc/centos-bootc
    digest: index
  - match: quay.io/deskos/fedora-silverblue
    digest: index
  - match: registry.redhat.io/rhel10/rhel-bootc
    digest: linux/amd64
"""


def load():
    spec = importlib.util.spec_from_file_location("track_bump", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = load()


_DESKOSCTL_BIN: str | None = None


def deskosctl_bin() -> str:
    global _DESKOSCTL_BIN
    if _DESKOSCTL_BIN and pathlib.Path(_DESKOSCTL_BIN).is_file():
        return _DESKOSCTL_BIN
    go = shutil.which("go")
    if not go:
        raise unittest.SkipTest("go is required to build deskosctl for track tests")
    temp = tempfile.mkdtemp(prefix="deskosctl-track-test-")
    binary = pathlib.Path(temp) / "deskosctl"
    result = subprocess.run(
        [go, "build", "-o", str(binary), "./cmd/deskosctl"],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        shutil.rmtree(temp, ignore_errors=True)
        raise RuntimeError(result.stderr.strip() or "go build deskosctl failed")
    atexit.register(shutil.rmtree, temp, True)
    _DESKOSCTL_BIN = str(binary)
    return _DESKOSCTL_BIN


def repo_pins():
    return tool.list_pins(deskosctl_bin(), ROOT)


def completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def plan_json(
    name: str,
    image: str,
    digest: str,
    manifest_names=None,
    image_owned_dirs=None,
    system_groups=None,
    has_repos: bool = False,
) -> str:
    artifact = {"baseImage": {"image": image, "digest": digest}}
    if manifest_names is not None:
        artifact["packageManifest"] = list(manifest_names)
    if image_owned_dirs is not None:
        artifact["imageOwnedDirs"] = list(image_owned_dirs)
    if system_groups is not None:
        artifact["systemGroups"] = [{"name": name, "gid": gid} for name, gid in system_groups]
    if has_repos:
        artifact["rpmRepositories"] = [{"id": "test"}]
    return json.dumps({"platform": {"name": name}, "artifact": artifact})


def platform_move(
    name: str = "foo",
    image: str = "quay.io/test/foo:1",
    old: str = OLDD,
    new: str = NEWD,
    digest_type: str = "index",
    needs_entitled: bool = False,
    file: str | None = None,
) -> dict:
    return {
        "kind": "platform",
        "file": file or f"resources/platforms/{name}.yaml",
        "name": name,
        "image": image,
        "old_value": old,
        "new_value": new,
        "digest_type": digest_type,
        "needs_entitled_confirmation": needs_entitled,
    }


def artifact_move(
    name: str = "deskos",
    file: str = "resources/software/deskos.yaml",
    old_version: str = "0.27.0",
    new_version: str = "0.28.0",
    old_url: str = "https://example.test/deskos-0.27.0",
    new_url: str = "https://example.test/deskos-0.28.0",
    old_sha: str = "a" * 64,
    new_sha: str = "b" * 64,
) -> dict:
    return {
        "kind": "artifact",
        "file": file,
        "name": name,
        "url": old_url,
        "old_value": old_version,
        "new_value": new_version,
        "old_url": old_url,
        "new_url": new_url,
        "old_sha256": old_sha,
        "new_sha256": new_sha,
        "needs_entitled_confirmation": False,
    }


def write_moves(path: pathlib.Path, moves: list[dict]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(moves, indent=2) + "\n", encoding="utf-8")
    return path


def init_git_repo(root: pathlib.Path) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Human"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "human@example.test"], check=True)


def commit_all(root: pathlib.Path, message: str = "base") -> None:
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", message], check=True)


def scalar_platform(
    digest: str = OLDD,
    comment: str | None = None,
    image: str = "quay.io/test/foo:1",
    name: str = "foo",
) -> str:
    if comment is None:
        tag = image.rsplit(":", 1)[1]
        comment = f"# {tag} index, resolved 2026-12-27, version 1."
    return (
        "kind: Platform\n"
        "metadata:\n"
        f"  name: {name}\n"
        "spec:\n"
        "  bootc:\n"
        f"    image: {image}\n"
        f"    {comment}\n"
        f"    digest: {digest}\n"
        "  distribution:\n"
        "    redistributable: true\n"
    )


def scalar_artifact(
    version: str = "0.27.0",
    url: str = "https://example.test/deskos-0.27.0",
    sha: str = "a" * 64,
) -> str:
    return (
        "kind: BinaryArtifact\n"
        "metadata:\n"
        "  name: deskos\n"
        "spec:\n"
        f"  version: {version}\n"
        "  source:\n"
        f"    url: {url}\n"
        f"    sha256: {sha}\n"
    )


def exception_record(image: str = "quay.io/test/foo:1", digest: str = OLDD) -> str:
    return (
        "{\n"
        '  "owner": "owner",\n'
        '  "base": {\n'
        f'    "image": "{image}",\n'
        f'    "digest": "{digest}"\n'
        "  },\n"
        '  "exceptions": [{"reason": "keeps the base"}]\n'
        "}\n"
    )


def platform_prose() -> str:
    return (
        "# Manual platform resource for prose extraction.\n"
        "# Measured 2026-10-20 on build 1.2.3.\n"
        "# 1 index, resolved 2026-12-27, version 1.2.3.\n"
        "# Manual note without evidence.\n"
    )


CONTAINERFILE = """\
# Generated by deskosctl from plan.json. Do not edit.
FROM quay.io/test/foo:1@NEWDIGEST

# Directories whose content is image content, not /var state
RUN set -eu; \\
    for d in '/opt' '/usr/local'; do \\
        if [ -L "$d" ]; then rm "$d"; fi; \\
        if [ -e "$d" ] && [ ! -d "$d" ]; then echo "$d is not a directory" >&2; exit 1; fi; \\
        mkdir -p "$d"; \\
    done

# Package groups
RUN --mount=type=tmpfs,target=/var/lib/rhsm \\
    --mount=type=tmpfs,target=/var/log/rhsm \\
    if [ -e /etc/yum.repos.d/redhat.repo ]; then echo 'refusing to run dnf: /etc/yum.repos.d/redhat.repo already exists' >&2; exit 1; fi \\
    && dnf -y group install \\
        'workstation-product-environment' \\
    && dnf clean all \\
    && rm -f /etc/yum.repos.d/redhat.repo

# Packages
RUN --mount=type=tmpfs,target=/var/lib/rhsm \\
    && dnf -y install 'bash'
"""

SHELL_FIXTURE = """\
FROM quay.io/test/foo:1@NEWDIGEST

# Package groups
RUN --mount=type=tmpfs,target=/var/lib/rhsm \\
    --mount=type=tmpfs,target=/var/log/rhsm \\
    if [ -e /etc/yum.repos.d/redhat.repo ]; then echo 'refusing to run dnf: /etc/yum.repos.d/redhat.repo already exists' >&2; exit 1; fi \\
    && dnf -y group install \\
        'workstation-product-environment' \\
    && dnf clean all \\
    && rm -f /etc/yum.repos.d/redhat.repo
"""


def workflow_step_script(name: str) -> str:
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    start = None
    for index, line in enumerate(lines):
        if f"name: {name}" in line:
            start = index
            break
    if start is None:
        raise AssertionError(f"workflow step not found: {name}")
    cursor = start
    while not lines[cursor].strip().startswith("run: |"):
        cursor += 1
    base_indent = len(lines[cursor]) - len(lines[cursor].lstrip())
    content_indent = base_indent + 2
    out = []
    cursor += 1
    while cursor < len(lines):
        line = lines[cursor]
        if line.strip() and len(line) - len(line.lstrip()) <= base_indent:
            break
        out.append(line[content_indent:] if len(line) >= content_indent else "")
        cursor += 1
    return "\n".join(out) + "\n"


def publish_script() -> str:
    return workflow_step_script("Apply the patch and update the bot branch and pull request")


class ContainerfileParsing(unittest.TestCase):
    def test_truncates_after_groups_and_preserves_exact_prefix(self) -> None:
        fixture = CONTAINERFILE.replace("NEWDIGEST", NEWD)
        from_ref, truncated = tool.manifest_containerfile(fixture)
        marker = "    && rm -f /etc/yum.repos.d/redhat.repo\n"
        prefix = fixture[: fixture.index(marker) + len(marker)]
        self.assertEqual(from_ref, "quay.io/test/foo:1@" + NEWD)
        self.assertTrue(truncated.startswith(prefix + "\nRUN set -eu; rpm -qa"))
        instructions = tool.parse_instructions(truncated)
        runs = [item for item in instructions if item.keyword == "RUN"]
        self.assertEqual(len(runs), 3)
        self.assertIn("for d in '/opt' '/usr/local'", runs[0].command)
        self.assertIn("dnf -y group install", runs[1].command)
        self.assertTrue(runs[2].command.startswith("set -eu; rpm -qa"))
        self.assertIn(tool.PACKAGE_RAW_PATH, runs[2].command)
        self.assertNotIn("dnf -y install", truncated)

    def test_repository_goldens_truncate_with_byte_exact_prefix(self) -> None:
        golden = ROOT / "internal/compiler/testdata/golden"
        for filename in (
            "deskos-core-fedora-45.Containerfile",
            "deskos-core-centos-stream-10.Containerfile",
            "deskos-core-almalinux-10.Containerfile",
        ):
            with self.subTest(filename=filename):
                text = (golden / filename).read_text()
                from_ref, truncated = tool.manifest_containerfile(text)
                self.assertTrue(from_ref.startswith(("quay.io/deskos/", "quay.io/centos-bootc/", "quay.io/almalinuxorg/")))
                instructions = tool.parse_instructions(text)
                group = next(
                    item for item in instructions if item.keyword == "RUN" and "dnf -y group install" in item.command
                )
                prefix = "".join(text.splitlines(keepends=True)[: group.end + 1])
                self.assertTrue(truncated.startswith(prefix))
                self.assertIn("dnf -y group install", truncated)
                self.assertTrue(truncated.rstrip().endswith(f"> {tool.PACKAGE_RAW_PATH}"))
                self.assertNotIn("dnf -y install", truncated)
        fedora_prefix = tool.manifest_containerfile((golden / "deskos-core-fedora-45.Containerfile").read_text())[1]
        self.assertIn("for d in '/opt' '/usr/local'", fedora_prefix)

    def test_rejects_unknown_ambiguous_or_reordered_prefix(self) -> None:
        base = CONTAINERFILE.replace("NEWDIGEST", NEWD)
        cases = [
            "FROM example.test/base:1\nRUN true\n",
            "FROM example.test/base:1\nENV FOO bar\n" + base[base.index("# Package groups"):],
            base.replace("FROM quay.io/test/foo:1@" + NEWD, "FROM quay.io/test/foo:1@" + NEWD + "\nCOPY other/ /"),
            base.replace("FROM quay.io/test/foo:1@" + NEWD, "FROM quay.io/test/foo:1@" + NEWD + "\nRUN echo 'group install'"),
            base + "\nRUN --mount=type=tmpfs,target=/var/lib/rhsm\nRUN dnf -y group install 'x'\n",
            base.replace("--mount=type=tmpfs,target=/var/log/rhsm", "--mount=type=tmpfs,target=/tmp/other"),
        ]
        for fixture in cases:
            with self.subTest(fixture=fixture[:80]):
                with self.assertRaises(ValueError):
                    tool.manifest_containerfile(fixture)

    def test_rejects_reordered_system_groups_before_image_dirs(self) -> None:
        command = (
            "set -eu; if getent group desk >/dev/null 2>&1; then "
            "[ \"$(getent group desk | cut -d: -f3)\" = 1234 ] || { echo 'group desk exists with another gid' >&2; exit 1; }; "
            "else groupadd -g 1234 desk; fi; true"
        )
        fixture = (
            "FROM quay.io/test/foo:1@" + NEWD + "\n"
            "RUN " + command + "\n"
            "RUN set -eu; for d in '/opt'; do if [ -L \"$d\" ]; then rm \"$d\"; fi; "
            "if [ -e \"$d\" ] && [ ! -d \"$d\" ]; then echo \"$d is not a directory\" >&2; exit 1; fi; "
            "mkdir -p \"$d\"; done\n"
            + CONTAINERFILE[CONTAINERFILE.index("# Package groups"):].replace("NEWDIGEST", NEWD)
        )
        with self.assertRaises(ValueError):
            tool.manifest_containerfile(fixture)

    def test_plan_prerequisites_must_match(self) -> None:
        fixture = CONTAINERFILE.replace("NEWDIGEST", NEWD)
        matching = tool.PlatformData("foo", "quay.io/test/foo:1", NEWD, None, [], False, image_owned_dirs=["/opt", "/usr/local"])
        from_ref, _ = tool.manifest_containerfile(fixture, matching)
        self.assertEqual(from_ref, "quay.io/test/foo:1@" + NEWD)
        mismatch = tool.PlatformData("foo", "quay.io/test/foo:1", NEWD, None, [], False, image_owned_dirs=["/var"])
        with self.assertRaises(ValueError):
            tool.manifest_containerfile(fixture, mismatch)


class TypedPlatformData(unittest.TestCase):
    def test_plan_supplies_typed_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            manifest = root / "resources/platforms/manifests/foo.txt"
            manifest.parent.mkdir(parents=True)
            manifest.write_text("alpha\nbeta\n", encoding="utf-8")

            def runner(command, cwd=None):
                return completed(stdout=plan_json(
                    "foo", "quay.io/test/foo:1", OLDD, ["beta", "alpha"],
                    image_owned_dirs=["/opt"], system_groups=[("desk", 1234)], has_repos=True,
                ))

            pin = tool.plan_platform("deskosctl", root / "resources", "foo", runner, root)
        self.assertEqual(pin.image, "quay.io/test/foo:1")
        self.assertEqual(pin.digest, OLDD)
        self.assertEqual(pin.manifest, "resources/platforms/manifests/foo.txt")
        self.assertEqual(pin.manifest_names, ["alpha", "beta"])
        self.assertEqual(pin.image_owned_dirs, ["/opt"])
        self.assertEqual(pin.system_groups, [("desk", 1234)])
        self.assertTrue(pin.has_repos)

    def test_missing_plan_fields_or_manifest_path_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            resources = root / "resources"
            manifest = resources / "platforms/manifests/foo.txt"
            manifest.parent.mkdir(parents=True)
            manifest.write_text("alpha\n", encoding="utf-8")

            def run_json(body: str):
                return tool.plan_platform(
                    "deskosctl", resources, "foo", lambda command, cwd=None: completed(stdout=body), root
                )

            with self.assertRaises(ValueError):
                run_json(json.dumps({"platform": {"name": "foo"}, "artifact": {"baseImage": {"image": "x"}}}))
            with self.assertRaises(ValueError):
                run_json(plan_json("foo", "quay.io/test/foo:1", OLDD, ["other"]))
            manifest.unlink()
            with self.assertRaises(ValueError):
                run_json(plan_json("foo", "quay.io/test/foo:1", OLDD, ["alpha"]))

    def test_moves_json_is_required_and_validated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            with self.assertRaises(ValueError):
                tool.load_moves(root, root / "missing.json")
            empty = root / "empty.json"
            empty.write_text("", encoding="utf-8")
            with self.assertRaises(ValueError):
                tool.load_moves(root, empty)
            bad = root / "bad.json"
            bad.write_text(json.dumps([{"kind": "platform", "file": "../x.yaml", "name": "x"}]))
            with self.assertRaises(ValueError):
                tool.load_moves(root, bad)
            duplicate = root / "moves.json"
            write_moves(duplicate, [platform_move(), platform_move()])
            with self.assertRaises(ValueError):
                tool.load_moves(root, duplicate)
            ok = root / "good.json"
            write_moves(ok, [platform_move(file=str(root / "resources/platforms/foo.yaml"))])
            loaded = tool.load_moves(root, ok)
            self.assertEqual(loaded[0].file, "resources/platforms/foo.yaml")


class Exceptions(unittest.TestCase):
    def record(self, newline: str = "\n") -> str:
        lines = [
            "{",
            '  "owner": "owner",',
            '  "base": {',
            '    "image": "quay.io/test/foo:1",',
            f'    "digest": "{OLDD}"',
            "  },",
            '  "exceptions": [',
            '    {"reason": "measured on ' + OLDD + ' and kept"}',
            "  ]",
            "}",
            "",
        ]
        return newline.join(lines)

    def test_only_base_digest_changes_and_crlf_is_preserved(self) -> None:
        before = self.record("\r\n")
        after = tool.update_base_digest_text(before, OLDD, NEWD)
        self.assertIn("\r\n", before)
        self.assertEqual(after, before.replace(f'"digest": "{OLDD}"', f'"digest": "{NEWD}"', 1))
        self.assertEqual(after.count("\r\n"), before.count("\r\n"))

    def test_wrong_previous_digest_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            tool.update_base_digest_text(self.record(), NEWD, OLDD)

    def test_updated_record_is_validated_against_rendered_from(self) -> None:
        pin = tool.PlatformData("foo", "quay.io/test/foo:1", NEWD, None, [], False)
        updated = tool.update_exception_text(self.record("\r\n"), pin, OLDD, f"quay.io/test/foo:1@{NEWD}")
        self.assertIn(f'"digest": "{NEWD}"', updated)
        with self.assertRaises(ValueError):
            tool.update_exception_text(self.record(), pin, OLDD, "quay.io/test/foo:1@" + OLDD)

    def test_update_file_preserves_bytes_and_crlf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "exceptions.json")
            before = self.record("\r\n")
            path.write_bytes(before.encode("utf-8"))
            raw = tool.read_raw_text(path)
            updated = tool.update_base_digest_text(raw, OLDD, NEWD)
            tool.write_raw_text(path, updated)
            after = path.read_bytes().decode("utf-8")
        self.assertEqual(after, before.replace(f'"digest": "{OLDD}"', f'"digest": "{NEWD}"', 1))

    def test_matrix_requires_one_public_mapping_per_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            matrix_dir = root / ".github/matrices"
            matrix_dir.mkdir(parents=True)
            record = root / "tests/supply-chain/exceptions-foo.json"
            record.parent.mkdir(parents=True)
            record.write_text(self.record(), encoding="utf-8")
            matrix = matrix_dir / "image-publish.json"
            matrix.write_text(json.dumps([{"token": "foo", "exceptions": "tests/supply-chain/exceptions-foo.json"}]))
            mapping = tool.load_matrix(root)
            self.assertEqual(mapping, {"foo": record})

            matrix.write_text(json.dumps([
                {"token": "foo", "exceptions": "tests/supply-chain/exceptions-foo.json"},
                {"token": "foo", "exceptions": "tests/supply-chain/exceptions-foo.json"},
            ]))
            with self.assertRaises(ValueError):
                tool.load_matrix(root)
            matrix.write_text(json.dumps([{"token": "rhel-10", "exceptions": "tests/supply-chain/exceptions-foo.json"}]))
            with self.assertRaises(ValueError):
                tool.load_matrix(root)
            matrix.write_text(json.dumps([{"token": "foo", "exceptions": "tests/supply-chain/missing.json"}]))
            with self.assertRaises(ValueError):
                tool.load_matrix(root)
            matrix.unlink()
            with self.assertRaises(ValueError):
                tool.load_matrix(root)


class ManifestBuildAndShell(unittest.TestCase):
    def test_build_manifest_retries_pull_and_reads_raw_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            manifest = root / "resources/platforms/manifests/foo.txt"
            manifest.parent.mkdir(parents=True)
            manifest.write_text("alpha\nbeta\n", encoding="utf-8")
            pin = tool.PlatformData(
                "foo", "quay.io/test/foo:1", NEWD, "resources/platforms/manifests/foo.txt",
                ["alpha", "beta"], False, image_owned_dirs=["/opt", "/usr/local"],
            )
            change = tool.PlatformChange(pin=pin, old_digest=OLDD, digest_type="index")
            pulls = []
            sleeps = []

            def runner(command, cwd=None):
                if command[1] == "render":
                    out = pathlib.Path(command[command.index("--output") + 1])
                    out.mkdir(parents=True)
                    (out / "Containerfile").write_text(CONTAINERFILE.replace("NEWDIGEST", NEWD), encoding="utf-8")
                    return completed()
                if command[:3] == ["sudo", "podman", "pull"]:
                    pulls.append(command[3])
                    return completed(1, stderr="transient") if len(pulls) == 1 else completed()
                if command[:3] == ["sudo", "podman", "build"]:
                    self.assertIn("--pull=never", command)
                    return completed()
                if command[:3] == ["sudo", "podman", "create"]:
                    return completed(stdout="cid123\n")
                if command[:3] == ["sudo", "podman", "cp"]:
                    pathlib.Path(command[4]).write_text("charlie\nbeta\nalpha\nalpha\n", encoding="utf-8")
                    return completed()
                if command[:3] == ["sudo", "podman", "rm"]:
                    return completed()
                raise AssertionError(command)

            result = tool.build_manifest(root, change, "bin/deskosctl", runner, sleeps.append)
        self.assertEqual(pulls, ["quay.io/test/foo:1@" + NEWD] * 2)
        self.assertEqual(sleeps, [20])
        self.assertEqual(result.new_text, "alpha\nbeta\ncharlie\n")
        self.assertEqual(result.added, ["charlie"])
        self.assertEqual(result.removed, [])
        self.assertEqual(result.from_ref, "quay.io/test/foo:1@" + NEWD)

    def test_failed_build_does_not_replace_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            manifest = root / "resources/platforms/manifests/foo.txt"
            manifest.parent.mkdir(parents=True)
            manifest.write_text("alpha\n", encoding="utf-8")
            pin = tool.PlatformData(
                "foo", "quay.io/test/foo:1", NEWD, "resources/platforms/manifests/foo.txt",
                ["alpha"], False, image_owned_dirs=["/opt", "/usr/local"],
            )
            change = tool.PlatformChange(pin=pin, old_digest=OLDD, digest_type="index")
            calls = []

            def runner(command, cwd=None):
                calls.append(command)
                if command[1] == "render":
                    out = pathlib.Path(command[command.index("--output") + 1])
                    out.mkdir(parents=True)
                    (out / "Containerfile").write_text(CONTAINERFILE.replace("NEWDIGEST", NEWD), encoding="utf-8")
                    return completed()
                if command[:3] == ["sudo", "podman", "pull"]:
                    return completed()
                if command[:3] == ["sudo", "podman", "build"]:
                    return completed(1, stderr="dnf failed")
                raise AssertionError(command)

            with self.assertRaises(RuntimeError):
                tool.build_manifest(root, change, "bin/deskosctl", runner, lambda _: None)
            after = manifest.read_text(encoding="utf-8")
        self.assertEqual(after, "alpha\n")
        self.assertFalse(any(command[:3] == ["sudo", "podman", "create"] for command in calls))

    def run_truncated_runs(self, fixture: str, fakebin: pathlib.Path, raw_path: pathlib.Path):
        old_raw = tool.PACKAGE_RAW_PATH
        tool.PACKAGE_RAW_PATH = str(raw_path)
        try:
            _, truncated = tool.manifest_containerfile(fixture)
            instructions = tool.parse_instructions(truncated)
        finally:
            tool.PACKAGE_RAW_PATH = old_raw
        env = dict(os.environ)
        env["PATH"] = str(fakebin) + os.pathsep + env.get("PATH", "")
        result = None
        for instruction in instructions:
            if instruction.keyword != "RUN":
                continue
            result = subprocess.run(["/bin/sh", "-c", instruction.command], text=True, capture_output=True, env=env)
            if result.returncode != 0:
                return result
        return result

    def test_generated_truncated_containerfile_fails_on_group_with_partial_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fakebin = root / "bin"
            fakebin.mkdir()
            dnf = fakebin / "dnf"
            dnf.write_text("#!/bin/sh\ncase \"$*\" in *'group install'*) echo partial; exit 1;; *) exit 0;; esac\n")
            dnf.chmod(0o755)
            rpm = fakebin / "rpm"
            rpm.write_text("#!/bin/sh\necho partial\n")
            rpm.chmod(0o755)
            raw = root / "raw.txt"
            result = self.run_truncated_runs(SHELL_FIXTURE.replace("NEWDIGEST", NEWD), fakebin, raw)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("partial", result.stdout)
            self.assertFalse(raw.exists())
            manifest = root / "manifest.txt"
            manifest.write_text("alpha\n", encoding="utf-8")
            self.assertEqual(manifest.read_text(encoding="utf-8"), "alpha\n")

    def test_generated_truncated_containerfile_fails_on_partial_rpm_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fakebin = root / "bin"
            fakebin.mkdir()
            dnf = fakebin / "dnf"
            dnf.write_text("#!/bin/sh\nexit 0\n")
            dnf.chmod(0o755)
            rpm = fakebin / "rpm"
            rpm.write_text("#!/bin/sh\necho partial-package\nexit 1\n")
            rpm.chmod(0o755)
            raw = root / "raw.txt"
            result = self.run_truncated_runs(SHELL_FIXTURE.replace("NEWDIGEST", NEWD), fakebin, raw)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(raw.exists())
            self.assertEqual(raw.read_text(encoding="utf-8"), "partial-package\n")
            manifest = root / "manifest.txt"
            manifest.write_text("alpha\n", encoding="utf-8")
            self.assertEqual(manifest.read_text(encoding="utf-8"), "alpha\n")


class Replay(unittest.TestCase):
    def runner(self, root: pathlib.Path, packages: str):
        def run(command, cwd=None):
            if command[1] == "plan":
                return completed(stdout=plan_json(
                    "foo", "quay.io/test/foo:1", NEWD, ["alpha"],
                    image_owned_dirs=["/opt", "/usr/local"],
                ))
            if command[1] == "render":
                out = pathlib.Path(command[command.index("--output") + 1])
                out.mkdir(parents=True)
                (out / "Containerfile").write_text(CONTAINERFILE.replace("NEWDIGEST", NEWD), encoding="utf-8")
                return completed()
            if command[:3] == ["sudo", "podman", "pull"]:
                return completed()
            if command[:3] == ["sudo", "podman", "build"]:
                return completed()
            if command[:3] == ["sudo", "podman", "create"]:
                return completed(stdout="cid\n")
            if command[:3] == ["sudo", "podman", "cp"]:
                pathlib.Path(command[4]).write_text(packages, encoding="utf-8")
                return completed()
            if command[:3] == ["sudo", "podman", "rm"]:
                return completed()
            raise AssertionError(command)
        return run

    def root(self, manifest_text: str) -> pathlib.Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        (root / "resources/platforms/manifests").mkdir(parents=True)
        (root / "resources/platforms/manifests/foo.txt").write_text(manifest_text, encoding="utf-8")
        (root / ".github/matrices").mkdir(parents=True)
        record = root / "tests/supply-chain/exceptions-foo.json"
        record.parent.mkdir(parents=True)
        record.write_text("{}", encoding="utf-8")
        (root / ".github/matrices/image-publish.json").write_text(json.dumps([
            {"token": "foo", "exceptions": "tests/supply-chain/exceptions-foo.json"}
        ]), encoding="utf-8")
        return root

    def test_replay_matches_current_manifest(self) -> None:
        root = self.root("alpha\n")
        result = tool.replay_manifest(root, "bin/deskosctl", "foo", self.runner(root, "alpha\n"), lambda _: None)
        self.assertEqual(result.new_text, "alpha\n")

    def test_replay_mismatch_fails(self) -> None:
        root = self.root("alpha\n")
        with self.assertRaises(ValueError):
            tool.replay_manifest(root, "bin/deskosctl", "foo", self.runner(root, "alpha\ncharlie\n"), lambda _: None)

    def test_replay_rejects_entitled_and_unknown_platforms(self) -> None:
        root = self.root("alpha\n")
        with self.assertRaises(ValueError):
            tool.replay_manifest(root, "bin/deskosctl", "rhel-10", self.runner(root, "alpha\n"), lambda _: None)
        with self.assertRaises(ValueError):
            tool.replay_manifest(root, "bin/deskosctl", "unknown", self.runner(root, "alpha\n"), lambda _: None)


class Body(unittest.TestCase):
    def change(self, name: str, image: str, digest_type: str, new_digest: str = NEWD) -> tool.PlatformChange:
        pin = tool.PlatformData(name, image, new_digest, None, [], name in tool.ENTITLED_PLATFORMS)
        return tool.PlatformChange(pin=pin, old_digest=OLDD, digest_type=digest_type)

    def test_body_lists_pins_manifests_prose_and_entitled_marker(self) -> None:
        changes = [
            self.change("centos-stream-10", "quay.io/centos-bootc/centos-bootc:stream10", "index"),
            self.change("rhel-10", "registry.redhat.io/rhel10/rhel-bootc:10.3", "linux/amd64"),
        ]
        body = tool.build_pr_body(
            changes,
            {"centos-stream-10": (["newpkg"], ["oldpkg"])},
            {"centos-stream-10": [(9, "# Measured 2026-10-20 on build 1.2.3.")], "rhel-10": []},
        )
        self.assertIn(f"`{OLDD}` -> `{NEWD}` (`index`)", body)
        self.assertIn("`linux/amd64`", body)
        self.assertIn("needs-entitled-confirmation", body)
        self.assertIn("`newpkg`", body)
        self.assertIn("`oldpkg`", body)
        self.assertIn("## Prose to recheck", body)
        self.assertIn("resources/platforms/centos-stream-10.yaml:9: # Measured 2026-10-20 on build 1.2.3.", body)
        self.assertIn("A downstream organization's entitled build must confirm it before merge.", body)
        self.assertNotIn("\u2014", body)

    def test_body_omits_entitled_marker_for_public_platforms(self) -> None:
        change = self.change("centos-stream-10", "quay.io/centos-bootc/centos-bootc:stream10", "index")
        body = tool.build_pr_body([change], {}, {})
        self.assertNotIn("needs-entitled-confirmation", body)
        self.assertIn("No package manifest in Core.", body)

    def test_prose_extraction_skips_generated_line(self) -> None:
        lines = tool.prose_to_recheck(platform_prose())
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0][0], 2)
        self.assertIn("Measured 2026-10-20", lines[0][1])


def write_repo_file(root: pathlib.Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def setup_public_repo(root: pathlib.Path, platform: str = "foo") -> pathlib.Path:
    write_repo_file(root, "track.yaml", TRACK_YAML)
    write_repo_file(root, f"resources/platforms/{platform}.yaml", scalar_platform())
    write_repo_file(root, f"resources/platforms/manifests/{platform}.txt", "alpha\n")
    write_repo_file(root, f"tests/supply-chain/exceptions-{platform}.json", exception_record())
    write_repo_file(
        root,
        ".github/matrices/image-publish.json",
        json.dumps([{"token": platform, "exceptions": f"tests/supply-chain/exceptions-{platform}.json"}]),
    )
    return root


class Prepare(unittest.TestCase):
    def test_rhel_only_bump_skips_plan_and_marks_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            init_git_repo(root)
            image = "registry.redhat.io/rhel10/rhel-bootc:10.3"
            write_repo_file(root, "track.yaml", TRACK_YAML)
            write_repo_file(
                root,
                "resources/platforms/rhel-10.yaml",
                scalar_platform(comment="# 10.3 linux/amd64, resolved 2026-12-24, version 10.3.", image=image, name="rhel-10"),
            )
            write_repo_file(root, ".github/matrices/image-publish.json", "[]")
            commit_all(root)
            write_repo_file(
                root,
                "resources/platforms/rhel-10.yaml",
                scalar_platform(NEWD, "# 10.3 linux/amd64, resolved 2026-12-28, version 10.3.", image=image, name="rhel-10"),
            )
            moves = write_moves(
                pathlib.Path(tmp) / "moves.json",
                [platform_move("rhel-10", image, OLDD, NEWD, "linux/amd64", True, "resources/platforms/rhel-10.yaml")],
            )

            def runner(command, cwd=None):
                raise AssertionError(f"RHEL must not be planned or rendered: {command}")

            output = pathlib.Path(tmp) / "body.md"
            changes, diffs, body = tool.prepare(root, deskosctl_bin(), moves, output, runner)
            body_text = output.read_text(encoding="utf-8")
        self.assertEqual(len(changes), 1)
        self.assertTrue(changes[0].needs_entitled)
        self.assertEqual(changes[0].pin.image, image)
        self.assertEqual(diffs, {})
        self.assertIn(f"`{OLDD}` -> `{NEWD}` (`linux/amd64`) `needs-entitled-confirmation`", body_text)
        self.assertIn("No package manifest in Core.", body_text)

    def test_mixed_public_and_rhel_plans_only_the_public_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            init_git_repo(root)
            image = "quay.io/centos-bootc/centos-bootc:stream10"
            rhel_image = "registry.redhat.io/rhel10/rhel-bootc:10.3"
            write_repo_file(
                root, "resources/platforms/centos-stream-10.yaml",
                scalar_platform(comment="# stream10 index, resolved 2026-12-27, version 10.", image=image, name="centos-stream-10"),
            )
            write_repo_file(root, "track.yaml", TRACK_YAML)
            write_repo_file(root, "resources/platforms/manifests/centos-stream-10.txt", "alpha\n")
            write_repo_file(root, "tests/supply-chain/exceptions-foo.json", exception_record(image))
            write_repo_file(
                root, "resources/platforms/rhel-10.yaml",
                scalar_platform(comment="# 10.3 linux/amd64, resolved 2026-12-24, version 10.3.", image=rhel_image, name="rhel-10"),
            )
            write_repo_file(
                root,
                ".github/matrices/image-publish.json",
                json.dumps([{"token": "centos-stream-10", "exceptions": "tests/supply-chain/exceptions-foo.json"}]),
            )
            commit_all(root)
            write_repo_file(
                root,
                "resources/platforms/centos-stream-10.yaml",
                scalar_platform(
                    NEWD, "# stream10 index, resolved 2026-12-28, version 10.1.", image=image, name="centos-stream-10"
                ),
            )
            write_repo_file(
                root,
                "resources/platforms/rhel-10.yaml",
                scalar_platform(NEWD, "# 10.3 linux/amd64, resolved 2026-12-28, version 10.3.", image=rhel_image, name="rhel-10"),
            )
            moves = write_moves(
                pathlib.Path(tmp) / "moves.json",
                [
                    platform_move("centos-stream-10", image, OLDD, NEWD, file="resources/platforms/centos-stream-10.yaml"),
                    platform_move(
                        "rhel-10", rhel_image, OLDD, NEWD, "linux/amd64", True,
                        "resources/platforms/rhel-10.yaml",
                    ),
                ],
            )
            plan_calls = []
            container = CONTAINERFILE.replace("quay.io/test/foo:1", image).replace("NEWDIGEST", NEWD)

            def runner(command, cwd=None):
                if command[1] == "plan":
                    plan_calls.append(command)
                    self.assertEqual(command[5], "deskos-core-centos-stream-10")
                    return completed(stdout=plan_json(
                        "centos-stream-10", image, NEWD, ["alpha"], image_owned_dirs=["/opt", "/usr/local"]
                    ))
                if command[1] == "render":
                    self.assertEqual(command[5], "deskos-core-centos-stream-10")
                    out = pathlib.Path(command[command.index("--output") + 1])
                    out.mkdir(parents=True)
                    (out / "Containerfile").write_text(container, encoding="utf-8")
                    return completed()
                if command[:3] == ["sudo", "podman", "pull"]:
                    return completed()
                if command[:3] == ["sudo", "podman", "build"]:
                    return completed()
                if command[:3] == ["sudo", "podman", "create"]:
                    return completed(stdout="cid\n")
                if command[:3] == ["sudo", "podman", "cp"]:
                    pathlib.Path(command[4]).write_text("alpha\ncharlie\n", encoding="utf-8")
                    return completed()
                if command[:3] == ["sudo", "podman", "rm"]:
                    return completed()
                raise AssertionError(command)

            output = pathlib.Path(tmp) / "body.md"
            changes, diffs, _ = tool.prepare(root, deskosctl_bin(), moves, output, runner)
            body_text = output.read_text(encoding="utf-8")
            manifest_after = (root / "resources/platforms/manifests/centos-stream-10.txt").read_text(encoding="utf-8")
            record_after = (root / "tests/supply-chain/exceptions-foo.json").read_text(encoding="utf-8")

        self.assertEqual(len(plan_calls), 1)
        self.assertEqual([change.pin.name for change in changes], ["centos-stream-10", "rhel-10"])
        self.assertEqual(diffs["centos-stream-10"], (["charlie"], []))
        self.assertEqual(manifest_after, "alpha\ncharlie\n")
        self.assertIn(f'"digest": "{NEWD}"', record_after)
        self.assertIn("needs-entitled-confirmation", body_text)
        self.assertIn("centos-stream-10", body_text)
        self.assertIn("rhel-10", body_text)

    def test_public_plan_digest_mismatch_fails_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            init_git_repo(root)
            setup_public_repo(root)
            commit_all(root)
            write_repo_file(root, "resources/platforms/foo.yaml", scalar_platform(NEWD))
            moves = write_moves(pathlib.Path(tmp) / "moves.json", [platform_move()])

            def runner(command, cwd=None):
                if command[1] == "plan":
                    return completed(stdout=plan_json("foo", "quay.io/test/foo:1", OLDD, ["alpha"]))
                raise AssertionError(command)

            with self.assertRaises(ValueError):
                tool.prepare(root, deskosctl_bin(), moves, runner=runner)
            manifest_after = (root / "resources/platforms/manifests/foo.txt").read_text(encoding="utf-8")
        self.assertEqual(manifest_after, "alpha\n")

    def test_exception_failure_after_manifest_build_keeps_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            init_git_repo(root)
            setup_public_repo(root)
            write_repo_file(root, "tests/supply-chain/exceptions-foo.json", exception_record(digest="sha256:" + "c" * 64))
            commit_all(root)
            write_repo_file(root, "resources/platforms/foo.yaml", scalar_platform(NEWD))
            moves = write_moves(pathlib.Path(tmp) / "moves.json", [platform_move()])
            container = CONTAINERFILE.replace("quay.io/test/foo:1", "quay.io/test/foo:1").replace("NEWDIGEST", NEWD)

            def runner(command, cwd=None):
                if command[1] == "plan":
                    return completed(stdout=plan_json(
                        "foo", "quay.io/test/foo:1", NEWD, ["alpha"], image_owned_dirs=["/opt", "/usr/local"]
                    ))
                if command[1] == "render":
                    out = pathlib.Path(command[command.index("--output") + 1])
                    out.mkdir(parents=True)
                    (out / "Containerfile").write_text(container, encoding="utf-8")
                    return completed()
                if command[:3] == ["sudo", "podman", "pull"]:
                    return completed()
                if command[:3] == ["sudo", "podman", "build"]:
                    return completed()
                if command[:3] == ["sudo", "podman", "create"]:
                    return completed(stdout="cid\n")
                if command[:3] == ["sudo", "podman", "cp"]:
                    pathlib.Path(command[4]).write_text("alpha\ncharlie\n", encoding="utf-8")
                    return completed()
                if command[:3] == ["sudo", "podman", "rm"]:
                    return completed()
                raise AssertionError(command)

            with self.assertRaises(ValueError):
                tool.prepare(root, deskosctl_bin(), moves, runner=runner)
            manifest_after = (root / "resources/platforms/manifests/foo.txt").read_text(encoding="utf-8")
        self.assertEqual(manifest_after, "alpha\n")

    def test_version_with_parentheses_and_checkout_path_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            root = pathlib.Path(base) / "checkout with spaces"
            root.mkdir()
            init_git_repo(root)
            image = "quay.io/test/foo:45"
            setup_public_repo(root)
            write_repo_file(root, "resources/platforms/foo.yaml", scalar_platform(image=image))
            write_repo_file(root, "tests/supply-chain/exceptions-foo.json", exception_record(image))
            commit_all(root)
            write_repo_file(
                root,
                "resources/platforms/foo.yaml",
                scalar_platform(NEWD, "# 45 index, resolved 2026-12-28, version 45 (stable).", image=image),
            )
            moves = write_moves(
                pathlib.Path(base) / "moves with spaces.json",
                [platform_move("foo", image, OLDD, NEWD, file="resources/platforms/foo.yaml")],
            )
            container = CONTAINERFILE.replace("quay.io/test/foo:1", image).replace("NEWDIGEST", NEWD)

            def runner(command, cwd=None):
                if command[1] == "plan":
                    return completed(stdout=plan_json(
                        "foo", image, NEWD, ["alpha"], image_owned_dirs=["/opt", "/usr/local"]
                    ))
                if command[1] == "render":
                    out = pathlib.Path(command[command.index("--output") + 1])
                    out.mkdir(parents=True)
                    (out / "Containerfile").write_text(container, encoding="utf-8")
                    return completed()
                if command[:3] == ["sudo", "podman", "pull"]:
                    return completed()
                if command[:3] == ["sudo", "podman", "build"]:
                    return completed()
                if command[:3] == ["sudo", "podman", "create"]:
                    return completed(stdout="cid\n")
                if command[:3] == ["sudo", "podman", "cp"]:
                    pathlib.Path(command[4]).write_text("alpha\n", encoding="utf-8")
                    return completed()
                if command[:3] == ["sudo", "podman", "rm"]:
                    return completed()
                raise AssertionError(command)

            output = pathlib.Path(base) / "body with spaces.md"
            changes, diffs, body = tool.prepare(root, deskosctl_bin(), moves, output, runner)
            record_after = (root / "tests/supply-chain/exceptions-foo.json").read_text(encoding="utf-8")
            platform_after = (root / "resources/platforms/foo.yaml").read_text(encoding="utf-8")
        self.assertEqual(len(changes), 1)
        self.assertIn(f'"digest": "{NEWD}"', record_after)
        self.assertEqual(diffs["foo"], ([], []))
        self.assertIn("# 45 index, resolved 2026-12-28, version 45 (stable).", platform_after)

    def test_extension_only_edits_are_accepted_without_plan_or_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            init_git_repo(root)
            old = (
                "kind: Platform\n"
                "metadata:\n"
                "  name: foo\n"
                "spec:\n"
                "  bootc:\n"
                "    image: quay.io/test/foo:1\n"
                "    # 1 index, resolved 2026-12-27, version 1.\n"
                f"    digest: {OLDD}\n"
                "  gnome:\n"
                "    extensions:\n"
                "      - name: dash-to-dock\n"
                "        uuid: dash-to-dock@test\n"
                "        source:\n"
                '          version: "111"\n'
                "          url: https://example.test/dash-111.zip\n"
                f"          sha256: {'1' * 64}\n"
            )
            new = (
                old.replace('version: "111"', 'version: "112"')
                .replace("dash-111.zip", "dash-112.zip")
                .replace("1" * 64, "2" * 64)
            )
            write_repo_file(root, "track.yaml", TRACK_YAML)
            write_repo_file(root, "resources/platforms/foo.yaml", old)
            write_repo_file(root, "resources/platforms/manifests/foo.txt", "alpha\n")
            write_repo_file(root, "tests/supply-chain/exceptions-foo.json", exception_record())
            write_repo_file(
                root,
                ".github/matrices/image-publish.json",
                json.dumps([{"token": "foo", "exceptions": "tests/supply-chain/exceptions-foo.json"}]),
            )
            commit_all(root)
            write_repo_file(root, "resources/platforms/foo.yaml", new)
            moves = write_moves(
                pathlib.Path(tmp) / "moves.json",
                [artifact_move(
                    "dash-to-dock@test",
                    "resources/platforms/foo.yaml",
                    "111",
                    "112",
                    "https://example.test/dash-111.zip",
                    "https://example.test/dash-112.zip",
                    "1" * 64,
                    "2" * 64,
                )],
            )

            def runner(command, cwd=None):
                raise AssertionError(f"extension-only bump must not plan or build: {command}")

            output = pathlib.Path(tmp) / "body.md"
            changes, diffs, body = tool.prepare(root, deskosctl_bin(), moves, output, runner)
            body_text = output.read_text(encoding="utf-8")
            manifest_after = (root / "resources/platforms/manifests/foo.txt").read_text(encoding="utf-8")
            record_after = (root / "tests/supply-chain/exceptions-foo.json").read_text(encoding="utf-8")
        self.assertEqual(changes, [])
        self.assertEqual(diffs, {})
        self.assertEqual(manifest_after, "alpha\n")
        self.assertEqual(record_after, exception_record())
        self.assertIn("## Moved artifact pins", body_text)
        self.assertIn("dash-to-dock@test", body_text)
        self.assertIn("`111` -> `112`", body_text)

    def test_missing_or_inconsistent_moves_fail_before_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            init_git_repo(root)
            setup_public_repo(root)
            commit_all(root)
            write_repo_file(root, "resources/platforms/foo.yaml", scalar_platform(NEWD))
            with self.assertRaises(ValueError):
                tool.prepare(root, deskosctl_bin(), pathlib.Path(tmp) / "absent.json")
            for bad_move in (
                platform_move(new="sha256:" + "d" * 64),
                platform_move(image="quay.io/other/foo:1"),
            ):
                moves = write_moves(pathlib.Path(tmp) / "moves.json", [bad_move])
                with self.assertRaises(ValueError):
                    tool.prepare(root, deskosctl_bin(), moves, runner=lambda command, cwd=None: (_ for _ in ()).throw(AssertionError(command)))
            empty = write_moves(pathlib.Path(tmp) / "empty-moves.json", [])
            with self.assertRaises(ValueError):
                tool.prepare(root, deskosctl_bin(), empty)


def repo_with_changes(root: pathlib.Path) -> pathlib.Path:
    init_git_repo(root)
    write_repo_file(root, "track.yaml", TRACK_YAML)
    write_repo_file(root, "resources/platforms/foo.yaml", scalar_platform())
    write_repo_file(root, "resources/software/deskos.yaml", scalar_artifact())
    write_repo_file(root, "resources/platforms/manifests/foo.txt", "alpha\n")
    write_repo_file(root, "tests/supply-chain/exceptions-foo.json", exception_record())
    write_repo_file(root, "internal/compiler/testdata/golden/foo.txt", "golden\n")
    write_repo_file(root, "resources/workstations/deskos-core-foo.yaml", "workstation\n")
    write_repo_file(root, "resources/workstations/deskos-core-fedora-45.yaml", "workstation\n")
    write_repo_file(root, "README.md", "readme\n")
    write_repo_file(
        root,
        ".github/matrices/image-publish.json",
        json.dumps([{"token": "foo", "exceptions": "tests/supply-chain/exceptions-foo.json"}]),
    )
    commit_all(root)
    return root


class Validation(unittest.TestCase):
    def validate(self, root: pathlib.Path, moves: list[dict], changes: dict[str, tuple[str, str]]) -> None:
        moves_path = write_moves(root.parent / "moves.json", moves)
        tool.validate_full_changes(
            root, tool.load_moves(root, moves_path), changes, deskosctl=deskosctl_bin()
        )

    def base_changes(self, moves: list[dict], **extra: tuple[str, str]) -> dict[str, tuple[str, str]]:
        changes: dict[str, tuple[str, str]] = {}
        for move in moves:
            if move["kind"] == "platform":
                changes[move["file"]] = (
                    scalar_platform(move["old_value"]).replace("quay.io/test/foo:1", move["image"]),
                    scalar_platform(move["new_value"]).replace("quay.io/test/foo:1", move["image"]),
                )
            else:
                changes[move["file"]] = (
                    scalar_artifact(move["old_value"], move["old_url"], move["old_sha256"]),
                    scalar_artifact(move["new_value"], move["new_url"], move["new_sha256"]),
                )
        changes.update(extra)
        return changes

    def test_platform_artifact_manifest_exception_and_golden_changes_validate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = repo_with_changes(pathlib.Path(tmp) / "repo")
            moves = [platform_move(), artifact_move()]
            changes = self.base_changes(
                moves,
                **{
                    "resources/platforms/manifests/foo.txt": ("alpha\n", "alpha\nbeta\n"),
                    "tests/supply-chain/exceptions-foo.json": (
                        exception_record(),
                        exception_record(digest=NEWD),
                    ),
                    "internal/compiler/testdata/golden/foo.txt": ("golden\n", "golden new\n"),
                },
            )
            self.validate(root, moves, changes)

    def test_version_with_parentheses_in_generated_comment_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = repo_with_changes(pathlib.Path(tmp) / "repo")
            image = "quay.io/test/foo:45"
            moves = [platform_move("foo", image)]
            changes = self.base_changes(moves)
            write_repo_file(root, "resources/platforms/foo.yaml", scalar_platform(image=image))
            changes["resources/platforms/foo.yaml"] = (
                scalar_platform(image=image),
                scalar_platform(NEWD, "# 45 index, resolved 2026-12-28, version 45 (stable).", image=image),
            )
            changes["tests/supply-chain/exceptions-foo.json"] = (
                exception_record(image),
                exception_record(image, NEWD),
            )
            self.validate(root, moves, changes)

    def test_extra_scalar_change_or_missing_extra_move_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = repo_with_changes(pathlib.Path(tmp) / "repo")
            moves = [platform_move()]
            good = self.base_changes(moves)
            bad_platform = good["resources/platforms/foo.yaml"][1].replace(
                "    redistributable: true\n", "    redistributable: false\n"
            )
            with self.assertRaises(ValueError):
                self.validate(root, moves, {**good, "resources/platforms/foo.yaml": (good["resources/platforms/foo.yaml"][0], bad_platform)})
            with self.assertRaises(ValueError):
                self.validate(root, moves, {})
            with self.assertRaises(ValueError):
                self.validate(root, [], good)
            wrong_comment = good["resources/platforms/foo.yaml"][1].replace("index", "linux/amd64")
            with self.assertRaises(ValueError):
                self.validate(root, moves, {**good, "resources/platforms/foo.yaml": (good["resources/platforms/foo.yaml"][0], wrong_comment)})
            wrong_image = good["resources/platforms/foo.yaml"][1].replace("quay.io/test/foo:1", "quay.io/test/foo:2")
            two_moves = [platform_move(image="quay.io/test/foo:1")]
            with self.assertRaises(ValueError):
                self.validate(root, two_moves, {**good, "resources/platforms/foo.yaml": (good["resources/platforms/foo.yaml"][0], wrong_image)})

    def test_manifest_and_exception_scope_is_restricted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = repo_with_changes(pathlib.Path(tmp) / "repo")
            moves = [platform_move()]
            good = self.base_changes(moves)
            with self.assertRaises(ValueError):
                self.validate(root, moves, {**good, "resources/platforms/manifests/other.txt": ("a\n", "b\n")})
            with self.assertRaises(ValueError):
                self.validate(root, moves, {path: value for path, value in good.items() if path != "tests/supply-chain/exceptions-foo.json"})
            reason_changed = exception_record(digest=NEWD).replace("keeps the base", "new reason")
            with self.assertRaises(ValueError):
                self.validate(root, moves, {**good, "tests/supply-chain/exceptions-foo.json": (exception_record(), reason_changed)})
            with self.assertRaises(ValueError):
                self.validate(root, moves, {**good, "tests/supply-chain/exceptions-other.json": (exception_record(), exception_record(digest=NEWD))})

    def test_extension_only_change_validates_without_platform_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = repo_with_changes(pathlib.Path(tmp) / "repo")
            old = (
                "kind: Platform\n"
                "metadata:\n"
                "  name: foo\n"
                "spec:\n"
                "  bootc:\n"
                "    image: quay.io/test/foo:1\n"
                "    # 1 index, resolved 2026-12-27, version 1.\n"
                f"    digest: {OLDD}\n"
                "  gnome:\n"
                "    extensions:\n"
                "      - name: dash-to-dock\n"
                "        uuid: dash-to-dock@test\n"
                "        source:\n"
                '          version: "111"\n'
                "          url: https://example.test/dash-111.zip\n"
                f"          sha256: {'1' * 64}\n"
            )
            new = old.replace('version: "111"', 'version: "112"').replace("dash-111.zip", "dash-112.zip").replace("1" * 64, "2" * 64)
            move = artifact_move(
                "dash-to-dock@test", "resources/platforms/foo.yaml", "111", "112",
                "https://example.test/dash-111.zip", "https://example.test/dash-112.zip",
                "1" * 64, "2" * 64,
            )
            write_repo_file(root, "resources/platforms/foo.yaml", old)
            self.validate(root, [move], {"resources/platforms/foo.yaml": (old, new)})

    def test_trailing_comment_new_url_is_rejected_by_decoded_value(self) -> None:
        old = scalar_artifact("0.27.0", "https://example.test/tool", "1" * 64)
        move = artifact_move(
            "deskos", "resources/software/deskos.yaml", "0.27.0", "0.28.0",
            "https://example.test/tool", "https://example.test/tool-new # note",
            "1" * 64, "2" * 64,
        )
        new = scalar_artifact("0.28.0", "https://example.test/tool-new # note", "2" * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            write_repo_file(root, "track.yaml", TRACK_YAML)
            write_repo_file(root, ".github/matrices/image-publish.json", "[]")
            write_repo_file(root, "resources/software/deskos.yaml", old)
            with self.assertRaises(ValueError) as caught:
                self.validate(root, [move], {"resources/software/deskos.yaml": (old, new)})
            self.assertIn("candidate artifact", str(caught.exception))

    def test_url_scalar_line_must_preserve_text_outside_value(self) -> None:
        cases = [
            (
                "add comment",
                scalar_artifact("0.27.0", "https://example.test/tool", "1" * 64),
                scalar_artifact("0.28.0", "https://example.test/tool-new # added", "2" * 64),
            ),
            (
                "remove comment",
                scalar_artifact("0.27.0", "https://example.test/tool", "1" * 64).replace(
                    "url: https://example.test/tool", "url: https://example.test/tool  # keep"
                ),
                scalar_artifact("0.28.0", "https://example.test/tool-new", "2" * 64),
            ),
        ]
        move = artifact_move(
            "deskos", "resources/software/deskos.yaml", "0.27.0", "0.28.0",
            "https://example.test/tool", "https://example.test/tool-new",
            "1" * 64, "2" * 64,
        )
        for name, old, new in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp) / "repo"
                root.mkdir()
                write_repo_file(root, "track.yaml", TRACK_YAML)
                write_repo_file(root, ".github/matrices/image-publish.json", "[]")
                write_repo_file(root, "resources/software/deskos.yaml", old)
                with self.assertRaises(ValueError) as caught:
                    self.validate(root, [move], {"resources/software/deskos.yaml": (old, new)})
                self.assertIn("changed text outside its scalar value", str(caught.exception))

    def test_quoted_uuid_and_alternate_content_bind_through_go(self) -> None:
        fedora_old = (ROOT / "resources/platforms/fedora-45.yaml").read_text(encoding="utf-8")
        pins = repo_pins()
        app = next(
            pin for pin in pins
            if pin.file == "resources/platforms/fedora-45.yaml"
            and pin.kind == "artifact"
            and pin.name == "appindicatorsupport@rgcjonas.gmail.com"
        )
        quoted_old = fedora_old.replace(
            "        uuid: appindicatorsupport@rgcjonas.gmail.com",
            '        "uuid": "appindicatorsupport@rgcjonas.gmail.com"',
        )
        self.assertNotEqual(quoted_old, fedora_old)
        new_url = app.url.replace("v66", "v67")
        new_sha = "d" * 64
        new_text = quoted_old.replace(app.url, new_url).replace(app.sha256, new_sha).replace(
            '          version: "66"', '          version: "67"'
        )
        move = artifact_move(app.name, "resources/platforms/fedora-45.yaml", app.version, "67", app.url, new_url, app.sha256, new_sha)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            write_repo_file(root, "track.yaml", (ROOT / "track.yaml").read_text(encoding="utf-8"))
            write_repo_file(root, ".github/matrices/image-publish.json", "[]")
            write_repo_file(root, "resources/platforms/fedora-45.yaml", quoted_old)
            self.validate(root, [move], {"resources/platforms/fedora-45.yaml": (quoted_old, new_text)})
            fallback = artifact_move(
                "appindicator", "resources/platforms/fedora-45.yaml", app.version, "67",
                app.url, new_url, app.sha256, new_sha,
            )
            with self.assertRaises(ValueError) as caught:
                self.validate(root, [fallback], {"resources/platforms/fedora-45.yaml": (quoted_old, new_text)})
            self.assertIn("original source", str(caught.exception))

    def test_patch_validation_rejects_additions_modes_and_unrelated_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = repo_with_changes(pathlib.Path(tmp) / "repo")
            patch = pathlib.Path(tmp) / "patch.diff"
            moves = [platform_move()]

            def produce(mutate) -> None:
                mutate()
                subprocess.run(["git", "-C", str(root), "add", "-N", "."], check=True)
                patch.write_bytes(subprocess.check_output(["git", "-C", str(root), "diff", "--binary", "HEAD"]))
                subprocess.run(["git", "-C", str(root), "reset", "-q", "HEAD"], check=True)
                subprocess.run(["git", "-C", str(root), "checkout", "--", "."], check=True)
                subprocess.run(["git", "-C", str(root), "clean", "-fdxq"], check=True)

            def apply_platform():
                write_repo_file(root, "resources/platforms/foo.yaml", scalar_platform(NEWD))
                write_repo_file(root, "resources/platforms/manifests/foo.txt", "alpha\nbeta\n")
                write_repo_file(root, "tests/supply-chain/exceptions-foo.json", exception_record(digest=NEWD))

            produce(apply_platform)
            changes = tool.load_patch_changes(root, patch)
            moves_path = write_moves(pathlib.Path(tmp) / "moves.json", moves)
            tool.validate_full_changes(root, tool.load_moves(root, moves_path), changes, deskosctl=deskosctl_bin())

            produce(lambda: write_repo_file(root, "resources/platforms/manifests/new.txt", "x\n"))
            with self.assertRaises(ValueError):
                tool.load_patch_changes(root, patch)

            def add_golden():
                write_repo_file(root, "internal/compiler/testdata/golden/new.txt", "new\n")

            produce(add_golden)
            with self.assertRaises(ValueError):
                tool.load_patch_changes(root, patch)

            def chmod_manifest():
                (root / "resources/platforms/manifests/foo.txt").chmod(0o755)

            produce(chmod_manifest)
            with self.assertRaises(ValueError):
                tool.load_patch_changes(root, patch)

            produce(lambda: write_repo_file(root, "README.md", "changed\n"))
            changes = tool.load_patch_changes(root, patch)
            with self.assertRaises(ValueError):
                tool.validate_full_changes(root, tool.load_moves(root, moves_path), changes, deskosctl=deskosctl_bin())

            produce(lambda: write_repo_file(root, "resources/workstations/deskos-core-foo.yaml", "changed\n"))
            changes = tool.load_patch_changes(root, patch)
            with self.assertRaises(ValueError):
                tool.validate_full_changes(root, tool.load_moves(root, moves_path), changes, deskosctl=deskosctl_bin())

            produce(apply_platform)
            (root / "untracked.txt").write_text("x\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                tool.load_patch_changes(root, patch)
            (root / "untracked.txt").unlink()


    def test_platform_identity_binds_original_document_and_track_rule(self) -> None:
        fedora_old = (ROOT / "resources/platforms/fedora-45.yaml").read_text(encoding="utf-8")
        doc = next(
            pin for pin in repo_pins()
            if pin.file == "resources/platforms/fedora-45.yaml" and pin.kind == "platform"
        )
        fedora_new = fedora_old.replace(doc.digest, NEWD, 1).replace(
            "# 45 index, resolved 2026-12-27, version 45.20261227.0.",
            "# 45 index, resolved 2026-12-28, version 45.20261228.0.",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            write_repo_file(root, "track.yaml", (ROOT / "track.yaml").read_text(encoding="utf-8"))
            write_repo_file(root, "resources/platforms/fedora-45.yaml", fedora_old)
            write_repo_file(root, "tests/supply-chain/exceptions-fedora-45.json", exception_record(doc.image, doc.digest))
            write_repo_file(
                root,
                ".github/matrices/image-publish.json",
                json.dumps([{"token": "fedora-45", "exceptions": "tests/supply-chain/exceptions-fedora-45.json"}]),
            )
            changes = {
                "resources/platforms/fedora-45.yaml": (fedora_old, fedora_new),
                "tests/supply-chain/exceptions-fedora-45.json": (
                    exception_record(doc.image, doc.digest), exception_record(doc.image, NEWD)
                ),
            }
            good = platform_move("fedora-45", doc.image, doc.digest, NEWD, "index", False, "resources/platforms/fedora-45.yaml")
            self.validate(root, [good], changes)
            disguised = platform_move("rhel-10", doc.image, doc.digest, NEWD, "index", True, "resources/platforms/fedora-45.yaml")
            with self.assertRaises(ValueError) as caught:
                self.validate(root, [disguised], { "resources/platforms/fedora-45.yaml": (fedora_old, fedora_new) })
            self.assertIn("original Platform pin", str(caught.exception))
            wrong_type = platform_move("fedora-45", doc.image, doc.digest, NEWD, "linux/amd64", False, "resources/platforms/fedora-45.yaml")
            with self.assertRaises(ValueError) as caught:
                self.validate(root, [wrong_type], changes)
            self.assertIn("track.yaml", str(caught.exception))
            wrong_entitled = platform_move("fedora-45", doc.image, doc.digest, NEWD, "index", True, "resources/platforms/fedora-45.yaml")
            with self.assertRaises(ValueError) as caught:
                self.validate(root, [wrong_entitled], changes)
            self.assertIn("needs_entitled_confirmation", str(caught.exception))

    def test_fedora_labelled_rhel_is_rejected_in_prepare(self) -> None:
        fedora_old = (ROOT / "resources/platforms/fedora-45.yaml").read_text(encoding="utf-8")
        doc = next(
            pin for pin in repo_pins()
            if pin.file == "resources/platforms/fedora-45.yaml" and pin.kind == "platform"
        )
        fedora_new = fedora_old.replace(doc.digest, NEWD, 1).replace(
            "# 45 index, resolved 2026-12-27, version 45.20261227.0.",
            "# 45 index, resolved 2026-12-28, version 45.20261228.0.",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            init_git_repo(root)
            write_repo_file(root, "track.yaml", (ROOT / "track.yaml").read_text(encoding="utf-8"))
            write_repo_file(root, "resources/platforms/fedora-45.yaml", fedora_old)
            write_repo_file(root, "tests/supply-chain/exceptions-fedora-45.json", exception_record(doc.image, doc.digest))
            write_repo_file(
                root,
                ".github/matrices/image-publish.json",
                json.dumps([{"token": "fedora-45", "exceptions": "tests/supply-chain/exceptions-fedora-45.json"}]),
            )
            commit_all(root)
            write_repo_file(root, "resources/platforms/fedora-45.yaml", fedora_new)
            moves = write_moves(pathlib.Path(tmp) / "moves.json", [
                platform_move("rhel-10", doc.image, doc.digest, NEWD, "index", True, "resources/platforms/fedora-45.yaml")
            ])

            def runner(command, cwd=None):
                raise AssertionError(f"disguised platform must not be planned: {command}")

            before_exception = (root / "tests/supply-chain/exceptions-fedora-45.json").read_text(encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                tool.prepare(root, deskosctl_bin(), moves, runner=runner)
            self.assertIn("original Platform pin", str(caught.exception))
            self.assertEqual(
                (root / "tests/supply-chain/exceptions-fedora-45.json").read_text(encoding="utf-8"),
                before_exception,
            )

    def test_artifact_identity_rejects_mixed_sources_and_checks_url(self) -> None:
        fedora_old = (ROOT / "resources/platforms/fedora-45.yaml").read_text(encoding="utf-8")
        sources = {
            pin.name: pin for pin in repo_pins()
            if pin.file == "resources/platforms/fedora-45.yaml" and pin.kind == "artifact"
        }
        dash = sources["dash-to-dock@micxgx.gmail.com"]
        app = sources["appindicatorsupport@rgcjonas.gmail.com"]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            write_repo_file(root, "track.yaml", (ROOT / "track.yaml").read_text(encoding="utf-8"))
            write_repo_file(root, "resources/platforms/fedora-45.yaml", fedora_old)
            write_repo_file(root, ".github/matrices/image-publish.json", "[]")
            before = tool.load_moves(root, write_moves(pathlib.Path(tmp) / "moves.json", [artifact_move(
                dash.name, "resources/platforms/fedora-45.yaml", dash.version, "112",
                dash.url, dash.url + ".new", dash.sha256, "c" * 64,
            )]))
            self.assertEqual(before[0].name, dash.name)
            wrong_url = artifact_move(
                dash.name, "resources/platforms/fedora-45.yaml", dash.version, "112",
                app.url, app.url + ".new", app.sha256, "c" * 64,
            )
            wrong_url["url"] = dash.url
            with self.assertRaises(ValueError) as caught:
                tool.load_moves(root, write_moves(pathlib.Path(tmp) / "bad-url.json", [wrong_url]))
            self.assertIn("url does not match old_url", str(caught.exception))
            mixed = artifact_move(
                dash.name, "resources/platforms/fedora-45.yaml", dash.version, "112",
                app.url, app.url + ".new", app.sha256, "c" * 64,
            )
            new_text = fedora_old.replace(dash.version, dash.version, 1)
            moves_path = write_moves(pathlib.Path(tmp) / "mixed.json", [mixed])
            with self.assertRaises(ValueError) as caught:
                tool.validate_full_changes(
                    root, tool.load_moves(root, moves_path),
                    {"resources/platforms/fedora-45.yaml": (fedora_old, new_text)},
                    deskosctl=deskosctl_bin(),
                )
            self.assertIn("original source", str(caught.exception))

    def test_artifact_duplicate_versions_allow_second_pin_only(self) -> None:
        first = scalar_artifact("51.0", "https://example.test/first.ttf", "1" * 64).replace("name: deskos", "name: first")
        second = scalar_artifact("51.0", "https://example.test/second.ttf", "2" * 64).replace("name: deskos", "name: second")
        old = first + "---\n" + second
        new_second = scalar_artifact("52.0", "https://example.test/second-52.ttf", "3" * 64).replace(
            "name: deskos", "name: second"
        )
        new = first + "---\n" + new_second
        move = artifact_move(
            "second", "resources/software/fonts.yaml", "51.0", "52.0",
            "https://example.test/second.ttf", "https://example.test/second-52.ttf", "2" * 64, "3" * 64,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            write_repo_file(root, "track.yaml", TRACK_YAML)
            write_repo_file(root, ".github/matrices/image-publish.json", "[]")
            write_repo_file(root, "resources/software/fonts.yaml", old)
            self.validate(root, [move], {"resources/software/fonts.yaml": (old, new)})
            wrong_new = first.replace('version: "51.0"', 'version: "52.0"').replace(
                "https://example.test/first.ttf", "https://example.test/second-52.ttf"
            ).replace("1" * 64, "3" * 64) + "---\n" + second
            with self.assertRaises(ValueError):
                self.validate(root, [move], {"resources/software/fonts.yaml": (old, wrong_new)})


class WorkflowPolicy(unittest.TestCase):
    def test_workflow_uses_moves_json_validator_status_and_schedule_opt_in(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("--moves-out", text)
        self.assertIn("--moves \"$RUNNER_TEMP/track-artifact/moves.json\"", text)
        self.assertIn("validate --root . --moves", text)
        self.assertNotIn("/activity?ref=", text)
        self.assertNotIn("gh api user", text)
        self.assertIn("deskos-track/published", text)
        self.assertIn("statuses: write", text)
        self.assertIn("target_url", text)
        self.assertIn("vars.TRACK_PUBLISH == 'true'", text)
        self.assertGreaterEqual(text.count("vars.TRACK_PUBLISH == 'true'"), 2)
        self.assertIn("fetch-depth: 0", text)
        self.assertRegex(text, r"dry_run:\n\s+description:.*?\n\s+type: boolean\n\s+default: true")
        self.assertIn("actions: read", text)
        self.assertIn("published status response", text)
        self.assertIn("Build deskosctl from main", text)
        self.assertIn("--deskosctl \"$deskosctl\"", text)
        self.assertIn("moves JSON already exists", text)
        self.assertIn('-L "$RUNNER_TEMP/track-artifact/moves.json"', text)
        docs = (ROOT / "docs/design/tracking.md").read_text(encoding="utf-8")
        self.assertIn("close the pull", docs)
        self.assertNotIn("/activity?ref=", text)


class DryRunEvidence(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash"), "bash required")
    def test_dry_run_prints_patch_stat_and_touched_exception_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            root.mkdir()
            init_git_repo(root)
            write_repo_file(root, "resources/platforms/foo.yaml", scalar_platform())
            write_repo_file(root, "tests/supply-chain/exceptions-foo.json", exception_record())
            write_repo_file(root, "tests/supply-chain/exceptions-other.json", exception_record())
            commit_all(root)
            write_repo_file(root, "resources/platforms/foo.yaml", scalar_platform(NEWD))
            write_repo_file(root, "tests/supply-chain/exceptions-foo.json", exception_record(digest=NEWD))
            artifact = pathlib.Path(tmp) / "track-artifact"
            artifact.mkdir()
            (artifact / "body.md").write_text("body\n", encoding="utf-8")
            output = pathlib.Path(tmp) / "github-output.txt"
            env = dict(os.environ)
            env.update({
                "RUNNER_TEMP": tmp,
                "GITHUB_OUTPUT": str(output),
                "DRY_RUN": "true",
            })
            result = subprocess.run(
                ["bash", "-c", workflow_step_script("Build the patch and verify changed paths")],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("track patch stat:", result.stdout)
            self.assertIn("resources/platforms/foo.yaml", result.stdout)
            self.assertIn("track exception record changes:", result.stdout)
            self.assertIn("tests/supply-chain/exceptions-foo.json", result.stdout)
            self.assertIn(f"-    \"digest\": \"{OLDD}\"", result.stdout)
            self.assertIn(f"+    \"digest\": \"{NEWD}\"", result.stdout)
            self.assertNotIn("exceptions-other.json", result.stdout)
            self.assertIn("changed=true", output.read_text(encoding="utf-8"))
            env["DRY_RUN"] = "false"
            output.unlink()
            result = subprocess.run(
                ["bash", "-c", workflow_step_script("Build the patch and verify changed paths")],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("track patch stat:", result.stdout)
            self.assertNotIn("track exception record changes:", result.stdout)


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "bash and jq required")
class PublishBranch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.remote = self.root / "remote.git"
        self.work = self.root / "work"
        self.fakebin = self.root / "bin"
        self.fakebin.mkdir()
        self.log = self.root / "gh.log"
        self.prs = self.root / "prs.json"
        self.prs.write_text("[]", encoding="utf-8")
        self.statuses = self.root / "statuses.json"
        self.statuses.write_text("[]", encoding="utf-8")
        self.runinfo = self.root / "run.json"
        self.runinfo.write_text(json.dumps({
            "path": ".github/workflows/track.yml",
            "head_branch": "main",
            "event": "schedule",
        }), encoding="utf-8")
        gh = self.fakebin / "gh"
        gh.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            "if [ \"$1\" = auth ] && [ \"$2\" = setup-git ]; then exit 0; fi\n"
            "if [ \"$1\" = pr ] && [ \"$2\" = list ]; then cat \"$FAKE_PRS\"; exit 0; fi\n"
            "if [ \"$1\" = pr ] && [ \"$2\" = create ]; then echo \"CREATE $*\" >> \"$FAKE_LOG\"; exit 0; fi\n"
            "if [ \"$1\" = pr ] && [ \"$2\" = edit ]; then echo \"EDIT $3\" >> \"$FAKE_LOG\"; exit 0; fi\n"
            "if [ \"$1\" = api ] && [ \"$2\" = --method ] && [ \"$3\" = POST ]; then\n"
            "  if [ \"${GH_TOKEN:-}\" != status-token ]; then echo \"POST used wrong token $GH_TOKEN\" >&2; exit 1; fi\n"
            "  endpoint=\"$4\"; shift 4; context=\"\"; target=\"\"; state=\"\"\n"
            "  while [ $# -gt 0 ]; do\n"
            "    if [ \"$1\" = -f ]; then pair=\"$2\"; shift 2; else shift; continue; fi\n"
            "    case \"$pair\" in\n"
            "      context=*) context=\"${pair#context=}\" ;;\n"
            "      target_url=*) target=\"${pair#target_url=}\" ;;\n"
            "      state=*) state=\"${pair#state=}\" ;;\n"
            "    esac\n"
            "  done\n"
            "  sha=\"${endpoint##*/}\"\n"
            "  echo \"STATUS $sha $state $context $target\" >> \"$FAKE_LOG\"\n"
            "  printf '%s\\n' \"$FAKE_STATUS_RESPONSE\"\n"
            "  exit 0\n"
            "fi\n"
            "if [ \"$1\" = api ]; then\n"
            "  if [ \"${GH_TOKEN:-}\" != status-token ]; then echo \"GET used wrong token $GH_TOKEN\" >&2; exit 1; fi\n"
            "  case \"$2\" in\n"
            "    *\"/commits/\"*) cat \"$FAKE_STATUSES\" ;;\n"
            "    *\"/actions/runs/\"*) cat \"$FAKE_RUN\" ;;\n"
            "    *) echo \"unexpected gh api $2\" >&2; exit 1 ;;\n"
            "  esac\n"
            "  exit 0\n"
            "fi\n"
            "echo \"unexpected gh $*\" >&2\n"
            "exit 1\n"
        )
        gh.chmod(0o755)
        subprocess.run(["git", "init", "--bare", "-q", str(self.remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.work)], check=True)
        self.git("config", "user.name", "Human")
        self.git("config", "user.email", "human@example.test")
        repo_with_changes(self.work)
        (self.work / "tools").mkdir()
        shutil.copy2(TOOL, self.work / "tools/track-bump.py")
        self.git("add", "tools/track-bump.py")
        self.git("commit", "-qm", "copy validator")
        self.git("branch", "-M", "main")
        self.git("push", "-q", "origin", "main")
        subprocess.run(["git", "-C", str(self.remote), "symbolic-ref", "HEAD", "refs/heads/main"], check=True)
        self.deskosctl = deskosctl_bin()
        self.artifact = self.root / "track-artifact"
        self.artifact.mkdir()
        self.body = self.artifact / "body.md"
        self.body.write_text("body\n", encoding="utf-8")
        self.moves = self.artifact / "moves.json"
        self.patch = self.artifact / "track.patch"
        write_moves(self.moves, [platform_move()])

    def git(self, *args: str, cwd: pathlib.Path | None = None):
        return subprocess.run(
            ["git", "-C", str(cwd or self.work), *args],
            check=True,
            text=True,
            capture_output=True,
        )

    def configure_human(self, repo: pathlib.Path) -> None:
        self.git("config", "user.name", "Human", cwd=repo)
        self.git("config", "user.email", "human@example.test", cwd=repo)

    def configure_bot(self, repo: pathlib.Path) -> None:
        self.git("config", "user.name", "deskos-track", cwd=repo)
        self.git("config", "user.email", "track@deskos.org", cwd=repo)

    def secondary_clone(self, name: str) -> pathlib.Path:
        path = self.root / name
        self.git("clone", "-q", "-b", "main", str(self.remote), str(path), cwd=self.root)
        self.configure_human(path)
        return path

    def default_changes(self, digest: str = NEWD, include_manifest: bool = True, include_record: bool = True,
                        include_golden: bool = False) -> dict[str, str]:
        changes = {
            "resources/platforms/foo.yaml": scalar_platform(digest),
        }
        if include_manifest:
            changes["resources/platforms/manifests/foo.txt"] = "alpha\nbeta\n"
        if include_record:
            changes["tests/supply-chain/exceptions-foo.json"] = exception_record(digest=digest)
        if include_golden:
            changes["internal/compiler/testdata/golden/foo.txt"] = "golden new\n"
        return changes

    def make_patch(self, moves: list[dict], changes: dict[str, str], extra_mutation=None) -> None:
        self.git("fetch", "-q", "origin", "main")
        self.git("checkout", "-qB", "main", "origin/main")
        self.git("reset", "--hard", "-q", "origin/main")
        try:
            for relpath, content in changes.items():
                path = self.work / relpath
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            if extra_mutation:
                extra_mutation(self.work)
            subprocess.run(["git", "-C", str(self.work), "add", "-N", "."], check=True)
            self.patch.write_bytes(subprocess.check_output(["git", "-C", str(self.work), "diff", "--binary", "HEAD"]))
            write_moves(self.moves, moves)
        finally:
            subprocess.run(["git", "-C", str(self.work), "reset", "-q", "HEAD"], check=True)
            subprocess.run(["git", "-C", str(self.work), "checkout", "--", "."], check=True)
            subprocess.run(["git", "-C", str(self.work), "clean", "-fdxq"], check=True)

    def run_publish(self, extra_env: dict[str, str] | None = None):
        env = dict(os.environ)
        env.update({
            "PATH": str(self.fakebin) + os.pathsep + env.get("PATH", ""),
            "RUNNER_TEMP": str(self.root),
            "GITHUB_REPOSITORY": "deskosproject/deskos-core",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": "12345",
            "PR_TITLE": "chore(pins): track the checksum-pinned resources",
            "FAKE_PRS": str(self.prs),
            "FAKE_LOG": str(self.log),
            "FAKE_STATUSES": str(self.statuses),
            "FAKE_RUN": str(self.runinfo),
            "GH_TOKEN": "test-token",
            "STATUS_TOKEN": "status-token",
            "DESKOSCTL": self.deskosctl,
            "FAKE_STATUS_RESPONSE": json.dumps({
                "creator": {"login": "github-actions[bot]"},
                "context": "deskos-track/published",
                "state": "success",
                "target_url": "https://github.com/deskosproject/deskos-core/actions/runs/12345",
            }),
        })
        if extra_env:
            env.update(extra_env)
        self.git("fetch", "-q", "origin", "main")
        self.git("checkout", "-qB", "main", "origin/main")
        self.git("reset", "--hard", "-q", "origin/main")
        return subprocess.run(
            ["bash", "-c", publish_script()],
            cwd=self.work,
            env=env,
            text=True,
            capture_output=True,
        )

    def remote_sha(self) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.remote), "rev-parse", "--verify", "refs/heads/track/pins"],
            text=True,
            capture_output=True,
        )
        return result.stdout.strip() if result.returncode == 0 else ""

    def open_prs(self, *numbers: int, title: str = "chore(pins): track the checksum-pinned resources") -> None:
        self.prs.write_text(json.dumps([
            {
                "number": number,
                "title": title,
                "headRefName": "track/pins",
                "baseRefName": "main",
                "headRepositoryOwner": {"login": "deskosproject"},
                "headRepository": {"name": "deskos-core"},
                "isCrossRepository": False,
            }
            for number in numbers
        ]), encoding="utf-8")

    def set_status(self, *, creator: str = "github-actions[bot]", state: str = "success",
                   target_url: str | None = None, path: str = ".github/workflows/track.yml",
                   branch: str = "main", event: str = "schedule") -> None:
        if target_url is None:
            target_url = "https://github.com/deskosproject/deskos-core/actions/runs/777"
        self.statuses.write_text(json.dumps([{
            "context": "deskos-track/published",
            "creator": {"login": creator},
            "state": state,
            "target_url": target_url,
        }]), encoding="utf-8")
        self.runinfo.write_text(json.dumps({"path": path, "head_branch": branch, "event": event}), encoding="utf-8")

    def push_branch_commit(self, text: str = "human change\n") -> str:
        other = self.secondary_clone("other")
        self.git("checkout", "-qb", "track/pins", cwd=other)
        (other / "resources/platforms/foo.yaml").write_text(text, encoding="utf-8")
        self.git("commit", "-qam", "change on track/pins", cwd=other)
        self.git("push", "-q", "origin", "track/pins", cwd=other)
        return self.remote_sha()

    def test_absent_branch_creates_pr_and_records_status(self) -> None:
        self.make_patch([platform_move()], self.default_changes())
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        log = self.log.read_text(encoding="utf-8")
        self.assertIn("CREATE", log)
        sha = self.remote_sha()
        self.assertIn(f"STATUS {sha} success deskos-track/published ", log)
        self.assertIn("/actions/runs/12345", log)
        content = subprocess.check_output(
            ["git", "-C", str(self.remote), "show", "track/pins:resources/platforms/foo.yaml"], text=True
        )
        self.assertIn(NEWD, content)
        commit = subprocess.check_output(
            ["git", "-C", str(self.remote), "log", "-1", "--format=%an|%ae|%cn|%ce", "track/pins"], text=True
        ).strip()
        self.assertEqual(commit, "deskos-track|track@deskos.org|deskos-track|track@deskos.org")

    def test_artifact_only_and_mixed_patches_are_allowed(self) -> None:
        artifact = artifact_move()
        self.make_patch(
            [artifact],
            {"resources/software/deskos.yaml": scalar_artifact("0.28.0", "https://example.test/deskos-0.28.0", "b" * 64)},
        )
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("CREATE", self.log.read_text(encoding="utf-8"))
        self.git("push", "-q", "origin", "--delete", "track/pins")
        self.log.unlink(missing_ok=True)
        changes = self.default_changes(include_golden=True)
        changes["resources/software/deskos.yaml"] = scalar_artifact(
            "0.28.0", "https://example.test/deskos-0.28.0", "b" * 64
        )
        self.make_patch([platform_move(), artifact], changes)
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("CREATE", self.log.read_text(encoding="utf-8"))

    def test_added_manifest_and_golden_are_rejected(self) -> None:
        self.make_patch(
            [platform_move()],
            {**self.default_changes(), "resources/platforms/manifests/new.txt": "pkg\n", "resources/software/new.yaml": "x\n"},
        )
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsupported git status A", result.stdout + result.stderr)
        self.assertFalse(self.remote_sha())
        self.make_patch(
            [platform_move()],
            {**self.default_changes(), "internal/compiler/testdata/golden/new.txt": "x\n"},
        )
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.remote_sha())

    def test_unrelated_content_and_exception_reason_changes_are_rejected(self) -> None:
        changes = self.default_changes()
        changes["resources/workstations/deskos-core-fedora-45.yaml"] = "x\n"
        self.make_patch([platform_move()], changes)
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside the track allowlist", result.stdout + result.stderr)
        self.assertFalse(self.remote_sha())

        changes = self.default_changes()
        changes["tests/supply-chain/exceptions-foo.json"] = exception_record(digest=NEWD).replace(
            "keeps the base", "changed reason"
        )
        self.make_patch([platform_move()], changes)
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exception change is not only base.digest", result.stdout + result.stderr)
        self.assertFalse(self.remote_sha())

    def test_executable_mode_change_is_rejected(self) -> None:
        changes = self.default_changes()

        def chmod(repo: pathlib.Path) -> None:
            (repo / "resources/platforms/manifests/foo.txt").chmod(0o755)

        self.make_patch([platform_move()], changes, extra_mutation=chmod)
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("non-regular mode", result.stdout + result.stderr)
        self.assertFalse(self.remote_sha())

    def test_status_post_response_must_match_expected_fields(self) -> None:
        base = {
            "creator": {"login": "github-actions[bot]"},
            "context": "deskos-track/published",
            "state": "success",
            "target_url": "https://github.com/deskosproject/deskos-core/actions/runs/12345",
        }
        variants = [
            ("creator", {**base, "creator": {"login": "human"}}),
            ("context", {**base, "context": "other"}),
            ("state", {**base, "state": "failure"}),
            ("target_url", {**base, "target_url": "https://github.com/deskosproject/deskos-core/actions/runs/999"}),
        ]
        for field, response in variants:
            with self.subTest(field=field):
                subprocess.run(
                    ["git", "-C", str(self.remote), "update-ref", "-d", "refs/heads/track/pins"],
                    check=False,
                )
                self.log.unlink(missing_ok=True)
                self.make_patch([platform_move()], self.default_changes())
                result = self.run_publish(extra_env={"FAKE_STATUS_RESPONSE": json.dumps(response)})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("published status response", result.stdout + result.stderr)
                if self.log.exists():
                    log = self.log.read_text(encoding="utf-8")
                    self.assertNotIn("CREATE", log)
                    self.assertNotIn("EDIT", log)

    def test_missing_or_empty_artifact_file_is_rejected(self) -> None:
        self.make_patch([platform_move()], self.default_changes())
        self.body.write_text("", encoding="utf-8")
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing or empty artifact file", result.stdout + result.stderr)
        self.assertFalse(self.log.exists())
        self.moves.unlink()
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing or empty artifact file", result.stdout + result.stderr)

    def test_untracked_file_is_rejected(self) -> None:
        self.make_patch([platform_move()], self.default_changes())
        (self.work / "untracked.txt").write_text("unexpected\n", encoding="utf-8")
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("untracked files are not supported", result.stdout + result.stderr)
        self.assertFalse(self.log.exists())

    def test_matching_fork_pr_does_not_block_or_receive_push(self) -> None:
        self.prs.write_text(json.dumps([{
            "number": 99,
            "title": "chore(pins): track the checksum-pinned resources",
            "headRefName": "track/pins",
            "baseRefName": "main",
            "headRepositoryOwner": {"login": "attacker"},
            "headRepository": {"name": "deskos-core"},
            "isCrossRepository": True,
        }]), encoding="utf-8")
        self.make_patch([platform_move()], self.default_changes())
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("CREATE", self.log.read_text(encoding="utf-8"))
        self.assertTrue(self.remote_sha())

    def test_multiple_matching_open_prs_fail(self) -> None:
        self.open_prs(1, 2)
        self.make_patch([platform_move()], self.default_changes())
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("multiple open track pull requests", result.stdout + result.stderr)
        self.assertFalse(self.remote_sha())
        self.assertFalse(self.log.exists())

    def test_occupied_branch_without_pr_and_not_in_main_fails(self) -> None:
        before = self.push_branch_commit()
        self.make_patch([platform_move()], self.default_changes())
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exists without an open pull request", result.stdout + result.stderr)
        self.assertEqual(self.remote_sha(), before)
        self.assertFalse(self.log.exists())

    def test_occupied_branch_tip_in_main_without_pr_is_reused(self) -> None:
        self.git("push", "-q", "origin", "HEAD:refs/heads/track/pins")
        self.make_patch([platform_move()], self.default_changes())
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("CREATE", self.log.read_text(encoding="utf-8"))
        self.assertIn("STATUS ", self.log.read_text(encoding="utf-8"))

    def test_open_pr_rejects_missing_status_and_human_same_account_tip(self) -> None:
        before = self.push_branch_commit()
        self.open_prs(5)
        self.make_patch([platform_move()], self.default_changes())
        self.statuses.write_text("[]", encoding="utf-8")
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no deskos-track/published status", result.stdout + result.stderr)
        self.assertEqual(self.remote_sha(), before)
        self.assertFalse(self.log.exists())

    def test_open_pr_rejects_status_from_other_creator(self) -> None:
        before = self.push_branch_commit()
        self.open_prs(5)
        self.set_status(creator="human")
        self.make_patch([platform_move()], self.default_changes())
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("creator is not github-actions[bot]", result.stdout + result.stderr)
        self.assertEqual(self.remote_sha(), before)
        self.assertFalse(self.log.exists())

    def test_open_pr_rejects_status_from_other_workflow(self) -> None:
        before = self.push_branch_commit()
        self.open_prs(5)
        self.set_status(path=".github/workflows/other.yml")
        self.make_patch([platform_move()], self.default_changes())
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("run is not track.yml", result.stdout + result.stderr)
        self.assertEqual(self.remote_sha(), before)
        self.assertFalse(self.log.exists())

    def test_open_pr_rejects_status_from_other_branch_or_event(self) -> None:
        before = self.push_branch_commit()
        self.open_prs(5)
        self.set_status(branch="feature")
        self.make_patch([platform_move()], self.default_changes())
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("run is not from main", result.stdout + result.stderr)
        self.assertEqual(self.remote_sha(), before)
        self.set_status(event="push")
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("event is not schedule or workflow_dispatch", result.stdout + result.stderr)

    def test_open_pr_with_valid_status_pushes_and_records_new_status(self) -> None:
        before = self.push_branch_commit()
        self.open_prs(5)
        self.set_status(event="workflow_dispatch")
        self.make_patch([platform_move()], self.default_changes())
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        after = self.remote_sha()
        self.assertNotEqual(after, before)
        log = self.log.read_text(encoding="utf-8")
        self.assertIn(f"STATUS {after} success deskos-track/published ", log)
        self.assertIn("EDIT 5", log)
        self.assertNotIn("CREATE", log)

    def test_equal_tree_skips_push_and_updates_body_after_status_check(self) -> None:
        self.make_patch([platform_move()], self.default_changes())
        other = self.secondary_clone("other")
        self.git("checkout", "-qb", "track/pins", cwd=other)
        subprocess.run(["git", "-C", str(other), "apply", "--binary", str(self.patch)], check=True)
        self.configure_bot(other)
        self.git("add", ".", cwd=other)
        self.git("commit", "-qm", "bot change", cwd=other)
        self.git("push", "-q", "origin", "track/pins", cwd=other)
        before = self.remote_sha()
        self.open_prs(8)
        self.set_status()
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.remote_sha(), before)
        log = self.log.read_text(encoding="utf-8")
        self.assertIn("EDIT 8", log)
        self.assertNotIn("CREATE", log)
        self.assertNotIn("STATUS ", log)

    def test_equal_tree_without_status_is_rejected(self) -> None:
        self.make_patch([platform_move()], self.default_changes())
        other = self.secondary_clone("other")
        self.git("checkout", "-qb", "track/pins", cwd=other)
        subprocess.run(["git", "-C", str(other), "apply", "--binary", str(self.patch)], check=True)
        self.configure_bot(other)
        self.git("add", ".", cwd=other)
        self.git("commit", "-qm", "human change", cwd=other)
        self.git("push", "-q", "origin", "track/pins", cwd=other)
        self.open_prs(8)
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no deskos-track/published status", result.stdout + result.stderr)
        self.assertFalse(self.log.exists())

    def test_open_pr_with_renamed_title_still_matches_exact_head(self) -> None:
        before = self.push_branch_commit()
        self.open_prs(7, title="renamed pull request")
        self.set_status()
        self.make_patch([platform_move()], self.default_changes())
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        log = self.log.read_text(encoding="utf-8")
        self.assertIn("EDIT 7", log)
        self.assertNotIn("CREATE", log)
        self.assertNotEqual(self.remote_sha(), before)

    def test_advanced_main_with_old_branch_tip_in_full_history(self) -> None:
        old_main = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("push", "-q", "origin", "HEAD:refs/heads/track/pins")
        other = self.secondary_clone("other")
        (other / "README.md").write_text("readme advanced\n", encoding="utf-8")
        self.git("commit", "-qam", "advance main", cwd=other)
        self.git("push", "-q", "origin", "main", cwd=other)
        self.git("fetch", "-q", "origin", "main", cwd=self.work)
        self.git("reset", "--hard", "FETCH_HEAD", cwd=self.work)
        self.make_patch([platform_move()], self.default_changes())
        result = self.run_publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("CREATE", self.log.read_text(encoding="utf-8"))

    def test_old_merged_tip_is_reachable_in_full_history_not_shallow(self) -> None:
        old_main = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("push", "-q", "origin", "HEAD:refs/heads/track/pins")
        other = self.secondary_clone("other")
        (other / "README.md").write_text("readme advanced\n", encoding="utf-8")
        self.git("commit", "-qam", "advance main", cwd=other)
        self.git("push", "-q", "origin", "main", cwd=other)
        full = self.root / "full"
        shallow = self.root / "shallow"
        self.git("clone", "-q", "-b", "main", str(self.remote), str(full), cwd=self.root)
        self.git("clone", "-q", "--depth", "1", "-b", "main", "file://" + str(self.remote), str(shallow), cwd=self.root)
        full_check = subprocess.run(
            ["git", "-C", str(full), "merge-base", "--is-ancestor", old_main, "HEAD"],
            text=True, capture_output=True,
        )
        shallow_check = subprocess.run(
            ["git", "-C", str(shallow), "merge-base", "--is-ancestor", old_main, "HEAD"],
            text=True, capture_output=True,
        )
        self.assertEqual(full_check.returncode, 0, full_check.stderr)
        self.assertNotEqual(shallow_check.returncode, 0)

    def test_publish_checkout_fetches_full_history(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("persist-credentials: false\n          fetch-depth: 0", text)

    def test_concurrent_branch_creation_is_rejected_by_empty_lease(self) -> None:
        self.make_patch([platform_move()], self.default_changes())
        race = self.secondary_clone("race")
        real_git = shutil.which("git")
        wrapper = self.fakebin / "git"
        wrapper.write_text(
            "#!/bin/sh\n"
            'for arg in "$@"; do\n'
            '  if [ "$arg" = "push" ]; then\n'
            '    "$REAL_GIT" -C "$RACE_REPO" push -q origin HEAD:refs/heads/track/pins\n'
            "    break\n"
            "  fi\n"
            "done\n"
            'exec "$REAL_GIT" "$@"\n'
        )
        wrapper.chmod(0o755)
        result = self.run_publish(extra_env={
            "REAL_GIT": real_git or "git",
            "RACE_REPO": str(race),
        })
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stale info", result.stdout + result.stderr)
        self.assertFalse(self.log.exists())

    def test_outside_allowlist_patch_is_rejected_before_apply(self) -> None:
        self.make_patch([platform_move()], {**self.default_changes(), "README.md": "changed\n"})
        result = self.run_publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside the track allowlist", result.stdout + result.stderr)
        self.assertEqual((self.work / "README.md").read_text(encoding="utf-8"), "readme\n")
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
