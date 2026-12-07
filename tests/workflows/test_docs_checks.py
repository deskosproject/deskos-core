"""The docs link and style checkers must detect what they exist to detect.

`tools/check-links.py` and `tools/check-style.py` enforce the link integrity and
the mechanical part of `docs/style.md`. Neither had a test: a rewrite that
narrowed a pattern still exits 0 on the clean tree, so a green run proved only
that the walker found no violation, not that it could find one.

The suite lives here because `checks.yml` already runs `tests/workflows`, so
these tests run in the required validate job with no workflow change. Each test
feeds a checker a tree with one violation and one clean tree of the same shape,
and asserts the verdict, not only the exit code.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"


def load(name: str):
    """Load a tools script, whose hyphenated name is not importable as written."""
    path = TOOLS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_links = load("check-links")
check_style = load("check-style")


class Tree:
    """A temporary tree the checker is pointed at in place of the repository."""

    def __init__(self, module, files: dict[str, str]) -> None:
        self.module = module
        self.root = tempfile.TemporaryDirectory()
        for rel, text in files.items():
            path = pathlib.Path(self.root.name, rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def run(self) -> tuple[int, str]:
        out = io.StringIO()
        original = self.module.ROOT
        self.module.ROOT = self.root.name
        try:
            with contextlib.redirect_stdout(out):
                code = self.module.main()
        finally:
            self.module.ROOT = original
        return code, out.getvalue()

    def close(self) -> None:
        self.root.cleanup()


class Links(unittest.TestCase):
    def check(self, files: dict[str, str]) -> tuple[int, str]:
        tree = Tree(check_links, files)
        self.addCleanup(tree.close)
        return tree.run()

    def test_missing_relative_file_is_reported(self):
        code, out = self.check({"docs/a.md": "[b](missing.md)\n"})
        self.assertEqual(code, 1, out)
        self.assertIn("docs/a.md:1: missing file missing.md", out)

    def test_missing_anchor_is_reported(self):
        code, out = self.check(
            {"docs/a.md": "[b](b.md#elsewhere)\n", "docs/b.md": "# Present\n"}
        )
        self.assertEqual(code, 1, out)
        self.assertIn("docs/a.md:1: missing anchor b.md#elsewhere", out)

    def test_resolved_link_and_anchor_pass(self):
        # The same target as the failing case, so the only difference is the
        # anchor: a checker that reported nothing at all would also pass this.
        code, out = self.check(
            {"docs/a.md": "[b](b.md#present)\n", "docs/b.md": "# Present\n"}
        )
        self.assertEqual(code, 0, out)
        self.assertIn("0 broken link(s)", out)

    def test_links_in_fenced_code_are_not_checked(self):
        code, out = self.check(
            {"docs/a.md": "```\n[b](missing.md)\n```\n[b](b.md)\n", "docs/b.md": "# B\n"}
        )
        self.assertEqual(code, 0, out)

    def test_external_and_same_page_links_are_skipped(self):
        code, out = self.check(
            {
                "docs/a.md": (
                    "[w](https://example.com)\n"
                    "[m](mailto:a@example.com)\n"
                    "[here](#top)\n"
                    "# Top\n"
                )
            }
        )
        self.assertEqual(code, 0, out)

    def test_heading_slug_matches_the_github_anchor(self):
        self.assertEqual(check_links.slug("Validation status"), "validation-status")
        self.assertEqual(
            check_links.slug("ADR 0012: severity & policy"),
            "adr-0012-severity-policy",
        )


class Style(unittest.TestCase):
    def check(self, files: dict[str, str]) -> tuple[int, str]:
        tree = Tree(check_style, files)
        self.addCleanup(tree.close)
        return tree.run()

    def test_em_dash_is_reported(self):
        code, out = self.check({"docs/a.md": "One thing \u2014 another.\n"})
        self.assertEqual(code, 1, out)
        self.assertIn("docs/a.md:1: em dash", out)

    def test_en_dash_in_prose_is_reported(self):
        code, out = self.check({"docs/a.md": "One thing \u2013 another.\n"})
        self.assertEqual(code, 1, out)
        self.assertIn("docs/a.md:1: en dash in prose", out)

    def test_numeric_en_dash_range_is_allowed(self):
        # docs/style.md allows a range such as 60-150 written with an en dash.
        code, out = self.check({"docs/a.md": "A page is 60\u2013150 lines.\n"})
        self.assertEqual(code, 0, out)

    def test_filler_word_is_reported_regardless_of_case(self):
        code, out = self.check({"docs/a.md": "Robust defaults.\n"})
        self.assertEqual(code, 1, out)
        self.assertIn("docs/a.md:1: filler: robust", out)

    def test_inline_code_and_link_targets_are_skipped(self):
        code, out = self.check(
            {"docs/a.md": "Set `robust` and read [the guide](https://example.com/robust).\n"}
        )
        self.assertEqual(code, 0, out)

    def test_fenced_code_is_skipped(self):
        code, out = self.check({"docs/a.md": "```\nrobust \u2014 seamless\n```\n"})
        self.assertEqual(code, 0, out)

    def test_the_style_guide_itself_is_skipped(self):
        # docs/style.md names the banned words as examples and would always fail.
        code, out = self.check({"docs/style.md": "Do not write \u201crobust\u201d.\n"})
        self.assertEqual(code, 0, out)
