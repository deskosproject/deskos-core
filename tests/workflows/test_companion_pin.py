"""The release pin rewrite must set the companion pin it is given, or refuse.

`tools/set-companion-pin.py` rewrites `version:`, the asset `url:` and the
`sha256:` of `resources/software/deskos.yaml` while a release runs, so the pin
is a build input rather than a line in the tagged commit. Nothing tested it: its
only callers are two `release.yml` steps, which run on a release tag, so a
narrowed pattern or a re-indented resource failed a release after its artifacts
had already been built.

The suite lives here because `checks.yml` already runs `tests/workflows`, so
these tests run in the required validate job with no workflow change. Each test
feeds the tool a temporary file and asserts the bytes it leaves behind, the exit
code, and the message, because the failure that matters is a rewrite that exits
0 with the wrong pin.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import pathlib
import sys
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "set-companion-pin.py"


def load():
    """Load the tool by path: its hyphenated name is not importable as written."""
    spec = importlib.util.spec_from_file_location("set_companion_pin", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = load()

PIN = """\
apiVersion: software.deskos.org/v1alpha1
kind: BinaryArtifact
metadata:
  name: deskos
spec:
  # The pin names a published release asset and its checksum.
  version: 0.26.0
  source:
    url: https://github.com/deskosproject/deskos-core/releases/download/v0.26.0/deskos-v0.26.0-linux-amd64
    sha256: 723fc0e1aede805010f7fdf7b60213c662945f5aca3f6718c7ce73bfe0274b5c
  archive: none
  files:
    - destination: /usr/bin/deskos
      mode: "0755"
"""

SHA = "b" * 64


def run(*args):
    """Call the tool's main() with argv replaced, and capture its output."""
    out, err = io.StringIO(), io.StringIO()
    original = sys.argv
    sys.argv = ["set-companion-pin.py", *args]
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main()
    finally:
        sys.argv = original
    return code, out.getvalue(), err.getvalue()


class Pin(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = pathlib.Path(self.tmp.name, "deskos.yaml")
        self.path.write_text(PIN, encoding="utf-8")

    def rewrite(self, tag: str, repo: str = "deskosproject/deskos-core"):
        return run(tag, SHA, repo, str(self.path))

    def spec(self) -> dict:
        return yaml.safe_load(self.path.read_text(encoding="utf-8"))["spec"]


class Rewrite(Pin):
    def test_a_v_prefixed_tag_names_the_asset_it_pins(self) -> None:
        code, out, _ = self.rewrite("v0.27.0")

        self.assertEqual(code, 0)
        self.assertEqual(self.spec()["version"], "0.27.0")
        self.assertEqual(
            self.spec()["source"]["url"],
            "https://github.com/deskosproject/deskos-core/releases/download/"
            "v0.27.0/deskos-v0.27.0-linux-amd64",
        )
        self.assertEqual(self.spec()["source"]["sha256"], SHA)
        self.assertIn("version 0.27.0", out)
        self.assertIn(SHA, out)

    def test_a_tag_without_the_prefix_is_used_as_written(self) -> None:
        code, _, _ = self.rewrite("0.27.0")

        self.assertEqual(code, 0)
        self.assertEqual(self.spec()["version"], "0.27.0")
        self.assertTrue(self.spec()["source"]["url"].endswith(
            "/0.27.0/deskos-0.27.0-linux-amd64"))

    def test_the_repository_names_the_asset_owner(self) -> None:
        code, _, _ = self.rewrite("v0.27.0", repo="another/core")

        self.assertEqual(code, 0)
        self.assertIn("/another/core/releases/download/", self.spec()["source"]["url"])

    def test_every_line_but_the_three_pin_lines_is_untouched(self) -> None:
        # A rewrite that reformats or drops a comment is a change to a reviewed
        # resource that the release never asked for.
        self.rewrite("v0.27.0")
        text = self.path.read_text(encoding="utf-8")

        for line in PIN.splitlines():
            if line.lstrip().startswith(("version:", "url:", "sha256:")):
                continue
            self.assertIn(line, text)

    def test_the_default_path_is_the_repository_pin(self) -> None:
        cwd = pathlib.Path(self.tmp.name, "repo")
        pinned = cwd / "resources" / "software" / "deskos.yaml"
        pinned.parent.mkdir(parents=True)
        pinned.write_text(PIN, encoding="utf-8")
        original = os.getcwd()
        os.chdir(cwd)
        try:
            code, _, _ = run("v0.27.0", SHA, "deskosproject/deskos-core")
        finally:
            os.chdir(original)

        self.assertEqual(code, 0)
        self.assertIn("version: 0.27.0", pinned.read_text(encoding="utf-8"))


class Refusal(Pin):
    def test_a_missing_pin_line_is_refused_and_the_file_kept(self) -> None:
        before = PIN.replace("  version: 0.26.0\n", "")
        self.path.write_text(before, encoding="utf-8")

        code, _, err = self.rewrite("v0.27.0")

        self.assertEqual(code, 1)
        self.assertIn("want one", err)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_a_duplicated_pin_line_is_refused_and_the_file_kept(self) -> None:
        # The regexes are anchored on indentation, not on the `source:` mapping,
        # so a second line at the same depth must stop the rewrite rather than
        # leave one of them stale.
        before = PIN + "    url: https://example.invalid/second\n"
        self.path.write_text(before, encoding="utf-8")

        code, _, err = self.rewrite("v0.27.0")

        self.assertEqual(code, 1)
        self.assertIn("matched 2 lines", err)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_the_wrong_argument_count_prints_usage(self) -> None:
        code, _, err = run("v0.27.0", SHA)

        self.assertEqual(code, 2)
        self.assertIn("usage: set-companion-pin.py", err)
        self.assertEqual(self.path.read_text(encoding="utf-8"), PIN)


class RepositoryPin(unittest.TestCase):
    def test_the_resource_the_release_rewrites_still_holds_the_pin(self) -> None:
        # The fixture above is the shape the tool expects; this is the file the
        # release actually rewrites. A re-indentation of the pin has to fail
        # here, in the required job, rather than in a tagged release.
        source = ROOT / "resources" / "software" / "deskos.yaml"
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "deskos.yaml")
            path.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")

            code, _, err = run("v9.9.9", SHA, "deskosproject/deskos-core", str(path))

            self.assertEqual(code, 0, err)
            spec = yaml.safe_load(path.read_text(encoding="utf-8"))["spec"]
        self.assertEqual(spec["version"], "9.9.9")
        self.assertEqual(
            spec["source"]["url"],
            "https://github.com/deskosproject/deskos-core/releases/download/"
            "v9.9.9/deskos-v9.9.9-linux-amd64",
        )
        self.assertEqual(spec["source"]["sha256"], SHA)


if __name__ == "__main__":
    unittest.main()
