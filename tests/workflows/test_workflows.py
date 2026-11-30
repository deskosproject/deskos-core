"""Workflow YAML must be what GitHub accepts, not only what PyYAML accepts.

GitHub rejects a mapping with a repeated key at startup, with a message as vague
as "workflow file issue". PyYAML keeps the last value and says nothing, so a
duplicate `env:` key shipped a workflow that every local check passed
(2026-10-28, `mirror-iso.yml`). This test parses every workflow with a loader
that refuses repeated keys, which is the only difference that matters here.
"""
from __future__ import annotations

import pathlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


class UniqueKeyLoader(yaml.SafeLoader):
    """A SafeLoader that fails on a repeated key instead of keeping the last."""


def _construct_mapping(loader, node, deep=False):
    seen = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise ValueError(
                f"duplicate key {key!r} at line {key_node.start_mark.line + 1}"
            )
        seen[key] = loader.construct_object(value_node, deep=deep)
    return seen


UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)


class Workflows(unittest.TestCase):
    def test_every_workflow_parses_without_duplicate_keys(self):
        self.assertTrue(WORKFLOWS, "no workflows found; the path moved")

        for path in WORKFLOWS:
            with self.subTest(workflow=path.name):
                data = yaml.load(path.read_text(), Loader=UniqueKeyLoader)
                self.assertIsInstance(data, dict)
                self.assertIn("jobs", data)
                for name, job in data["jobs"].items():
                    self.assertIsInstance(job, dict, f"job {name} is not a mapping")

    def test_every_scheduled_workflow_can_also_be_dispatched(self):
        # A schedule is best effort: GitHub runs it hours late and drops ticks
        # (2026-10-28). A workflow that only runs on a schedule has no way back
        # when that happens, so every one of them must also accept a dispatch.
        for path in WORKFLOWS:
            data = yaml.load(path.read_text(), Loader=UniqueKeyLoader)
            triggers = data.get(True) or data.get("on") or {}
            if not isinstance(triggers, dict) or "schedule" not in triggers:
                continue
            with self.subTest(workflow=path.name):
                self.assertIn(
                    "workflow_dispatch",
                    triggers,
                    f"{path.name} is scheduled but cannot be dispatched by hand",
                )

    def test_every_pull_request_workflow_has_a_ref_keyed_concurrency_group(self):
        # A pull request that is pushed again while its previous run is still
        # going pays for the whole suite twice, and the superseded run still
        # reports. Every workflow a pull request can trigger declares a group
        # keyed on the ref, so two pull requests never cancel each other.
        # Whether it cancels is a per-workflow decision: image-bootcheck
        # deliberately lets a boot finish, and the reusable checks workflow
        # must not cancel a release run.
        for path in WORKFLOWS:
            data = yaml.load(path.read_text(), Loader=UniqueKeyLoader)
            triggers = data.get(True) or data.get("on") or {}
            if not isinstance(triggers, dict) or "pull_request" not in triggers:
                continue
            with self.subTest(workflow=path.name):
                concurrency = data.get("concurrency")
                self.assertIsInstance(
                    concurrency, dict, f"{path.name} has no concurrency block"
                )
                self.assertIn(
                    "github.ref",
                    str(concurrency.get("group", "")),
                    f"{path.name} must key its concurrency group on github.ref",
                )
                self.assertIn(
                    "cancel-in-progress",
                    concurrency,
                    f"{path.name} must say whether it cancels a superseded run",
                )
                if "workflow_call" in triggers:
                    # checks.yml is reused by release.yml. A plain `true` would
                    # let a later push cancel the validate run a release waits
                    # on, so cancellation is limited to pull_request events.
                    self.assertNotEqual(
                        str(concurrency["cancel-in-progress"]).lower(),
                        "true",
                        f"{path.name} is reusable and must not cancel a caller's run",
                    )

    def test_the_validate_workflow_cancels_superseded_pull_request_runs(self):
        # The required validate job runs the Go and Python suites and the
        # renders; leaving a superseded pull request run going is pure cost.
        # The same workflow is called by release.yml, so the cancellation must
        # name pull_request and cannot be unconditional.
        data = yaml.load(
            (ROOT / ".github" / "workflows" / "checks.yml").read_text(),
            Loader=UniqueKeyLoader,
        )
        concurrency = data["concurrency"]
        self.assertIn("github.ref", concurrency["group"])
        cancel = str(concurrency["cancel-in-progress"])
        self.assertIn("pull_request", cancel)
        self.assertNotEqual(cancel.lower(), "true")

    def test_the_validate_job_runs_every_make_check_prerequisite(self):
        # `make check` is the documented way to reproduce CI, and CONTRIBUTING,
        # docs/style.md and AGENTS.md all say so. The required validate job
        # skipped `links` and `style`, so a dead relative link, a bad anchor or
        # a new em dash merged green. Every prerequisite of `make check` must
        # have a step; the mapping names the command that stands in for it.
        makefile = (ROOT / "Makefile").read_text()
        match = re.search(r"^check:\s*(.+)$", makefile, re.MULTILINE)
        self.assertIsNotNone(match, "the Makefile has no check target")
        prerequisites = match.group(1).split()

        commands = {
            "fmt-check": r"\bgofmt\b",
            "vet": r"\bgo vet\b",
            "test": r"\bgo test\b",
            "test-evidence": r"tests/evidence",
            "validate": r"\bdeskosctl validate\b",
            "links": r"make links|check-links\.py",
            "style": r"make style|check-style\.py",
        }

        data = yaml.load(
            (ROOT / ".github" / "workflows" / "checks.yml").read_text(),
            Loader=UniqueKeyLoader,
        )
        steps = data["jobs"]["validate"]["steps"]
        runs = "\n".join(str(step.get("run", "")) for step in steps)

        for prerequisite in prerequisites:
            with self.subTest(prerequisite=prerequisite):
                self.assertIn(
                    prerequisite,
                    commands,
                    f"add the command that covers `make {prerequisite}` to the "
                    "validate job and to this mapping",
                )
                self.assertRegex(
                    runs,
                    commands[prerequisite],
                    f"the validate job does not run `make {prerequisite}`",
                )

    def test_the_loader_refuses_a_duplicate_key(self):
        # The test above is only worth something if it fails on the real defect.
        with self.assertRaises(ValueError):
            yaml.load("env:\n  A: one\n  A: two\n", Loader=UniqueKeyLoader)


if __name__ == "__main__":
    unittest.main()
