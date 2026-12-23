#!/usr/bin/env python3
"""Unit tests for check-drift.py."""

import base64

# Import the module by path: its name is not a Python identifier
import importlib.util
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

module_path = Path(__file__).parent / "check-drift.py"
spec = importlib.util.spec_from_file_location("check_drift", module_path)
cd = importlib.util.module_from_spec(spec)
sys.modules["check_drift"] = cd
# Compiled here rather than through the loader, which validates its bytecode
# cache on source size and mtime in whole seconds: an edit that keeps the size
# and lands within the same second would otherwise be run from the stale copy,
# and every test below would pass against a program that no longer exists.
exec(compile(module_path.read_text(), str(module_path), "exec"), cd.__dict__)  # noqa: S102

CANON = """
ignores:
  - "**/node_modules/**"
  - AGENTS.md
  - CLAUDE.md
config:
  MD013: false
"""


class TestDroppedIgnores:
    """An entry canon names is required; a repository may add to the list."""

    @pytest.mark.parametrize(
        ("theirs", "expected"),
        [
            pytest.param(
                CANON.replace("  - CLAUDE.md", '  - CLAUDE.md\n  - "fixtures/**"'),
                [],
                id="an-added-entry-is-not-drift",
            ),
            pytest.param(
                "ignores:\n  - AGENTS.md\nconfig:\n  MD013: false\n",
                ["**/node_modules/**", "CLAUDE.md"],
                id="every-dropped-entry-is-named",
            ),
        ],
    )
    def test_the_entries_a_repository_no_longer_names_are_reported(self, theirs, expected):
        assert cd.dropped_ignores(CANON, theirs) == expected

    @pytest.mark.parametrize(
        ("entries", "expected"),
        [
            pytest.param(
                ['".agents/*"', '".agents/!(skills)/**"'],
                [],
                id="the-skills-pair-satisfies-it",
            ),
            pytest.param(
                ['".agents/*"'],
                [".agents/**"],
                id="half-the-pair-does-not-satisfy-it",
            ),
        ],
    )
    def test_an_entry_with_alternatives_takes_any_whole_spelling(self, entries, expected):
        """The agent directory is ignored whole, or all but the skills, and canon names the first.

        A repository committing its skills wants them linted, so the pair is not
        drift. Half the pair is: it leaves every other subdirectory linted.
        """
        canon = 'ignores:\n  - ".agents/**"\n'
        theirs = "ignores:\n" + "".join(f"  - {e}\n" for e in entries) if entries else "config: {}"
        assert cd.dropped_ignores(canon, theirs) == expected

    def test_the_shipped_canon_names_the_entries_that_matter(self):
        """The list the sweep enforces, read from the file it ships rather than a fixture."""
        canon = (Path(__file__).parent / "configs" / "markdown" / "markdownlint-cli2.yaml").read_text()
        assert cd.dropped_ignores(canon, "config: {}") == [
            "**/node_modules/**",
            ".agents/**",
            ".claude/**",
            ".codex/**",
            "AGENTS.md",
            "CLAUDE.md",
            "GEMINI.md",
        ]


class TestStrip:
    """The keys a repository may set locally are dropped before the comparison."""

    @pytest.mark.parametrize(
        ("tree", "paths", "expected"),
        [
            pytest.param(
                {"target-version": "py312", "line-length": 120},
                (("target-version",),),
                {"line-length": 120},
                id="a-top-level-key-is-dropped",
            ),
            pytest.param(
                {"lint": {"select": ["E"]}},
                (("format", "quote-style"),),
                {"lint": {"select": ["E"]}},
                id="a-path-whose-parent-is-absent-changes-nothing",
            ),
            pytest.param(
                {"linters": {"settings": ["gosec"]}},
                (("linters", "settings", "gosec", "excludes"),),
                {"linters": {"settings": ["gosec"]}},
                id="a-parent-part-way-down-a-deep-path-that-is-not-a-mapping-changes-nothing",
            ),
        ],
    )
    def test_only_the_declared_local_keys_are_dropped(self, tree, paths, expected):
        assert cd.strip(tree, paths) == expected


class TestPrettierEntries:
    """The prettier entry is shared; the eslint entries name a repository's own types."""

    @pytest.mark.parametrize(
        ("tree", "expected"),
        [
            pytest.param(
                {"*": "prettier --write --ignore-unknown", "*.{js,ts}": "eslint --fix"},
                {"*": "prettier --write --ignore-unknown"},
                id="an-eslint-entry-is-the-repositorys-own",
            ),
            pytest.param(
                {"*.{js,ts}": ["eslint --fix", "prettier --write"]},
                {"*.{js,ts}": ["eslint --fix", "prettier --write"]},
                id="a-command-list-is-read-for-prettier-too",
            ),
        ],
    )
    def test_only_the_entries_running_prettier_are_compared(self, tree, expected):
        assert cd.prettier_entries(tree) == expected


class TestLocalRules:
    """A govet or tparallel exclusion is a repository's own; every other rule is compared."""

    def test_the_rules_a_repository_marks_as_its_own_are_dropped(self):
        tree = {
            "linters": {
                "exclusions": {
                    "rules": [
                        {"linters": ["govet"], "path": "x.go"},
                        {"linters": ["tparallel"], "path": "y.go"},
                        {"linters": ["errcheck"], "path": "z.go"},
                        {"path": "w.go"},
                    ]
                }
            }
        }
        assert cd.local_rules(tree)["linters"]["exclusions"]["rules"] == [
            {"linters": ["errcheck"], "path": "z.go"},
            {"path": "w.go"},
        ]


GO_RULE = "linters:\n  exclusions:\n    rules:\n      - linters: [govet]\n        path: x.go\n"
NO_GO_RULES = "linters:\n  exclusions:\n    rules: []\n"


class TestCompareStructured:
    """What counts as a difference, and what a repository is allowed to set itself."""

    def test_a_difference_confined_to_a_local_key_is_not_drift(self):
        canon = '[lint]\nselect = ["E"]\n\n[lint.per-file-ignores]\n"a.py" = ["S101"]\n'
        theirs = '[lint]\nselect = ["E"]\n\n[lint.per-file-ignores]\n"b.py" = ["T201"]\n'
        assert cd.compare_structured("python", canon, theirs, tomllib.loads, cd.PYTHON_LOCAL) is None

    def test_a_difference_in_a_shared_key_is_reported_as_a_diff(self):
        diff = cd.compare_structured(
            "python",
            '[lint]\nselect = ["E"]\n',
            '[lint]\nselect = ["E", "F"]\n',
            tomllib.loads,
            cd.PYTHON_LOCAL,
        )
        assert "--- canon" in diff
        assert "+++ repository" in diff
        assert "+  - F" in diff

    def test_a_go_rule_a_repository_marks_as_its_own_is_not_drift(self):
        assert cd.compare_structured("go", NO_GO_RULES, GO_RULE, yaml.safe_load, cd.GO_LOCAL) is None

    def test_the_same_rule_is_drift_where_the_language_is_not_go(self):
        assert cd.compare_structured("markdown", NO_GO_RULES, GO_RULE, yaml.safe_load, cd.MARKDOWN_LOCAL) is not None


@pytest.fixture(autouse=True)
def _forget_answers():
    """gh() reuses an answer for the life of a run, and each test is its own run."""
    cd._ANSWERED.clear()


class StubResult:
    """What subprocess.run returns, as much of it as gh() reads."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def run_returning(*results):
    """A subprocess.run stub that answers with each result in turn."""
    queue = list(results)
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    run.calls = calls
    return run


class TestGhDistinguishesAbsenceFromFailure:
    """A query that did not arrive must not be read as a repository lacking something."""

    def test_a_404_is_an_answer_when_the_caller_allows_one(self, monkeypatch):
        monkeypatch.setattr(cd.subprocess, "run", run_returning(StubResult(1, "", "gh: Not Found (HTTP 404)")))
        assert cd.gh("api", "whatever", allow_missing=True) is None

    def test_a_404_raises_without_retrying_where_the_caller_expects_an_answer(self, monkeypatch):
        run = run_returning(StubResult(1, "", "gh: Not Found (HTTP 404)"))
        monkeypatch.setattr(cd.subprocess, "run", run)
        try:
            cd.gh("api", "whatever")
        except cd.GhError:
            assert len(run.calls) == 1
            return
        raise AssertionError("a 404 must raise unless the caller allows a missing file")

    def test_a_failure_is_retried_and_then_raises(self, monkeypatch):
        run = run_returning(StubResult(1, "", "HTTP 403: rate limit exceeded"))
        monkeypatch.setattr(cd.subprocess, "run", run)
        monkeypatch.setattr(cd.time, "sleep", lambda _: None)
        try:
            cd.gh("api", "whatever", allow_missing=True)
        except cd.GhError:
            assert len(run.calls) == cd.ATTEMPTS
            return
        raise AssertionError("a rate limited call must raise rather than read as absence")

    def test_a_retry_that_succeeds_returns_its_output(self, monkeypatch):
        run = run_returning(StubResult(1, "", "HTTP 502"), StubResult(0, "Go\n"))
        monkeypatch.setattr(cd.subprocess, "run", run)
        monkeypatch.setattr(cd.time, "sleep", lambda _: None)
        assert cd.gh("api", "whatever") == "Go\n"


class TestAFailedQueryCannotReduceTheSweep:
    """The three call sites where a quiet failure used to skip a check."""

    def test_holds_language_raises_rather_than_reporting_the_language_absent(self, monkeypatch):
        monkeypatch.setattr(cd.subprocess, "run", run_returning(StubResult(1, "", "HTTP 403: rate limit exceeded")))
        monkeypatch.setattr(cd.time, "sleep", lambda _: None)
        try:
            cd.holds_language("faramir", "Go")
        except cd.GhError:
            return
        raise AssertionError("a failed languages query must not read as the language being absent")

    def test_workflow_names_still_allows_a_repository_with_no_workflows(self, monkeypatch):
        monkeypatch.setattr(cd, "tree_paths", lambda repo: {".github/workflows": "tree"})
        monkeypatch.setattr(cd.subprocess, "run", run_returning(StubResult(1, "", "gh: Not Found (HTTP 404)")))
        assert cd.workflow_names("whatever") == []

    def test_an_empty_owner_listing_cannot_shrink_the_hosted_sweep(self, monkeypatch):
        run = run_returning(StubResult(0, "andornaut/project\n"), StubResult(0, ""))
        monkeypatch.setattr(cd.subprocess, "run", run)
        with pytest.raises(cd.GhError, match="listing for @biniambekele came back empty"):
            cd.repositories()


class TestNamesAreReadOneToALine:
    """gh answers one name to a line, and a name can hold a space."""

    def test_a_language_name_holding_a_space_is_still_found(self, monkeypatch):
        monkeypatch.setattr(cd.subprocess, "run", run_returning(StubResult(0, "Jupyter Notebook\nPython\n")))
        assert cd.holds_language("whatever", "Jupyter Notebook")

    def test_a_workflow_name_holding_a_space_survives_whole(self, monkeypatch):
        monkeypatch.setattr(cd, "tree_paths", lambda repo: {".github/workflows": "tree"})
        monkeypatch.setattr(cd.subprocess, "run", run_returning(StubResult(0, "my workflow.yml\nREADME.md\n")))
        assert cd.workflow_names("whatever") == ["my workflow.yml"]


SOUND = """
name: Test
on:
  push:
    branches: ["**"]
permissions:
  contents: read
jobs:
  lint:
    name: Lint
    runs-on: ubuntu-latest
    # Capped well under the six-hour default: nothing here runs longer than
    # six minutes, so a job still going at fifteen has hung rather than failed.
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v7.0.1
"""


class TestWorkflowShape:
    """Properties every workflow here holds, whose loss the workflow itself survives."""

    def test_a_cap_other_than_fifteen_may_reword_its_comment(self):
        theirs = SOUND.replace("timeout-minutes: 15", "timeout-minutes: 30")
        theirs = theirs.replace("going at fifteen", "going at thirty")
        assert cd.workflow_shape(theirs) == []

    def test_a_cap_may_be_named_numerically_in_its_rationale(self):
        theirs = SOUND.replace("timeout-minutes: 15", "timeout-minutes: 30")
        theirs = theirs.replace("going at fifteen", "going at 30 minutes")
        assert cd.workflow_shape(theirs) == []

    @pytest.mark.parametrize("number", [130, 300])
    def test_a_numeric_cap_must_be_a_whole_number(self, number):
        theirs = SOUND.replace("timeout-minutes: 15", "timeout-minutes: 30")
        theirs = theirs.replace("going at fifteen", f"going at {number} minutes")
        assert cd.workflow_shape(theirs) == ["the rationale comment does not name the 30 minute cap"]

    def test_a_comment_naming_a_cap_the_file_no_longer_declares_is_reported(self):
        theirs = SOUND.replace("timeout-minutes: 15", "timeout-minutes: 30")
        assert cd.workflow_shape(theirs) == ["the rationale comment does not name the 30 minute cap"]

    def test_the_sentinel_in_a_run_block_does_not_stand_in_for_a_comment(self):
        theirs = "\n".join(line for line in SOUND.splitlines() if not line.strip().startswith("#"))
        theirs += '\n      - run: echo "has hung rather than failed"\n'
        assert cd.workflow_shape(theirs) == ["declares timeout-minutes with no rationale comment"]

    def test_a_called_workflow_needs_no_timeout_of_its_own(self):
        theirs = SOUND.replace("    runs-on: ubuntu-latest\n", "    uses: ./.github/workflows/other.yml\n")
        theirs = theirs.replace("    timeout-minutes: 15\n", "")
        assert "declares no timeout-minutes" not in " ".join(cd.workflow_shape(theirs))


STEPPED = """
name: Test
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7.0.1
      - uses: ludeeus/action-shellcheck@2.0.0
        with:
          severity: error
  build:
    runs-on: ubuntu-latest
"""


class TestWorkflowStep:
    """The step running an action, found wherever in the file it was put."""

    def test_the_step_is_returned_whole(self):
        assert cd.workflow_step(STEPPED, "action-shellcheck") == {
            "uses": "ludeeus/action-shellcheck@2.0.0",
            "with": {"severity": "error"},
        }

    def test_an_action_no_job_runs_is_absent(self):
        assert cd.workflow_step(STEPPED, "markdownlint-cli2-action") is None

    def test_a_workflow_declaring_no_jobs_is_absent(self):
        assert cd.workflow_step("name: Test\n", "action-shellcheck") is None

    def test_a_document_that_is_not_a_mapping_is_absent(self):
        assert cd.workflow_step("just a string", "action-shellcheck") is None


class TestPinning:
    """One version per action, unless following a loose ref is the point."""

    def test_one_version_everywhere_reports_nothing(self):
        assert cd.pinning({"actions/checkout": {"v7.0.1": ["gog", "mrs"]}}) == []

    def test_two_versions_across_repositories_is_reported(self):
        found = cd.pinning({"actions/checkout": {"v7.0.1": ["gog"], "v6.0.0": ["mrs"]}})
        assert len(found) == 1
        assert "2 versions" in found[0][1]

    def test_the_operators_own_action_at_a_major_tag_is_deliberate(self):
        assert cd.pinning({"andornaut/ai-attributions": {"v1": ["gog", "mrs"]}}) == []

    def test_a_major_tag_on_someone_elses_action_is_still_loose(self):
        found = cd.pinning({"someone/else": {"v1": ["gog"]}})
        assert len(found) == 1
        assert "not a release" in found[0][1]

    def test_rust_toolchain_may_carry_a_channel_and_a_floor(self):
        assert cd.pinning({cd.TOOLCHAIN: {"stable": ["filectrl"], "1.97": ["filectrl"]}}) == []


class TestActionsUsed:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param(
                "jobs:\n  a:\n    steps:\n      - uses: ./.github/workflows/x.yml\n      - uses: bare/action\n",
                [],
                id="local-and-unversioned-refs-are-skipped",
            ),
            pytest.param(
                '      - uses: "actions/checkout@v7.0.1"\n',
                [("actions/checkout", "v7.0.1")],
                id="a-quoted-ref-is-collected-without-its-quotes",
            ),
        ],
    )
    def test_every_versioned_ref_is_collected(self, text, expected):
        assert cd.actions_used(text) == expected


class TestPinningRefinements:
    """The exemptions are for the refs that are deliberate, not for the action."""

    def test_a_commit_pin_is_the_strictest_pin_not_a_loose_one(self):
        assert cd.pinning({"actions/checkout": {"a" * 40: ["gog"]}}) == []

    def test_a_release_and_its_commit_are_one_version(self, monkeypatch):
        sha = "a" * 40
        run = run_returning(StubResult(stdout=sha + "\n"))
        monkeypatch.setattr(cd.subprocess, "run", run)
        versions = {"v7.0.1": ["gog"], sha: ["delivery-kit"]}
        assert cd.pinning({"owner/action/subpath": versions}) == []
        assert run.calls == [["gh", "api", "repos/owner/action/commits/v7.0.1", "--jq", ".sha"]]

    def test_a_release_and_another_commit_are_still_drift(self, monkeypatch):
        monkeypatch.setattr(cd.subprocess, "run", run_returning(StubResult(stdout="a" * 40)))
        versions = {"v7.0.1": ["gog"], "b" * 40: ["delivery-kit"]}
        assert "2 versions" in cd.pinning({"owner/action": versions})[0][1]

    def test_the_toolchain_at_a_branch_is_still_reported(self):
        found = cd.pinning({cd.TOOLCHAIN: {"master": ["filectrl"]}})
        assert len(found) == 1
        assert "not a release" in found[0][1]

    def test_two_declared_floors_and_no_channel_is_reported(self):
        found = cd.pinning({cd.TOOLCHAIN: {"1.90": ["filectrl"], "1.97": ["other"]}})
        assert len(found) == 1
        assert "2 versions" in found[0][1]

    def test_two_channels_is_reported(self):
        found = cd.pinning({cd.TOOLCHAIN: {"beta": ["a"], "nightly": ["b"]}})
        assert len(found) == 1
        assert "2 versions" in found[0][1]

    def test_a_dated_channel_is_documented_usage(self):
        assert cd.pinning({cd.TOOLCHAIN: {"nightly-2026-01-01": ["filectrl"]}}) == []

    def test_the_majority_is_counted_rather_than_listed(self):
        many = {"some/action": {"main": [f"repo{n}" for n in range(9)]}}
        found = cd.pinning(many)
        assert "9 repositories" in found[0][1]
        assert "repo0" not in found[0][1]

    def test_a_few_carriers_are_still_named(self):
        found = cd.pinning({"some/action": {"main": ["gog", "mrs"]}})
        assert "gog, mrs" in found[0][1]


def raising(error):
    """A stand-in that raises rather than answering."""

    def call(*args, **kwargs):
        raise error

    return call


def checking(answers):
    """A check() stand-in answering per repository; an exception value is raised instead."""

    def check(repo, uses=None, unread=None):
        answer = answers[repo]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return check


def source_git(directory, *args):
    subprocess.run(  # noqa: S603 Git commands operate only on test fixtures.
        ["/usr/bin/git", "-C", str(directory), *args],
        check=True,
        capture_output=True,
    )


def source_checkout(directory, origin=None):
    directory.mkdir(parents=True)
    source_git(directory, "init", "--quiet")
    if origin is not None:
        source_git(directory, "remote", "add", "origin", origin)


class TestSourceScope:
    def test_default_lists_active_owned_checkouts_and_linked_worktrees(self, monkeypatch, tmp_path, capsys):
        source = tmp_path / "src"
        source_checkout(source / "deep" / "renamed", "git@github.com:Andornaut/PROJECT.git")
        source_checkout(source / "duplicate", "https://github.com/andornaut/project")
        source_checkout(source / "archived", "https://github.com/andornaut/archived.git")
        source_checkout(source / "other", "https://github.com/BiniamBekele/Project.git")
        source_checkout(source / "fork", "https://github.com/biniambekele/fork.git")
        source_checkout(source / "third-owner", "https://github.com/another-owner/Project.git")
        source_checkout(source / "transferred", "https://github.com/andornaut/transferred.git")
        source_checkout(source / "foreign-host", "https://example.invalid/andornaut/foreign-host.git")
        source_checkout(source / "no-origin")
        source_checkout(source / "duplicate" / "nested", "https://github.com/andornaut/nested.git")
        outside = tmp_path / "outside"
        source_checkout(outside, "https://github.com/andornaut/outside.git")
        (source / "directory-link").symlink_to(outside, target_is_directory=True)
        original = tmp_path / "original"
        source_checkout(original, "ssh://git@github.com/andornaut/worktree.git")
        source_git(
            original,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "Initial",
        )
        source_git(original, "worktree", "add", "--detach", str(source / "worktree"))

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--list-repos"])
        metadata = {
            "andornaut/archived": ("andornaut/archived", True, False),
            "andornaut/project": ("andornaut/project", False, False),
            "andornaut/transferred": ("another-owner/transferred", False, False),
            "andornaut/worktree": ("andornaut/worktree", False, False),
            "biniambekele/fork": ("biniambekele/fork", False, True),
            "biniambekele/project": ("biniambekele/Project", False, False),
        }
        seen = []

        def gh(command, endpoint):
            assert command == "api"
            slug = endpoint.removeprefix("repos/")
            seen.append(slug)
            name, archived, fork = metadata[slug]
            return json.dumps({"full_name": name, "archived": archived, "fork": fork})

        monkeypatch.setattr(cd, "gh", gh)
        monkeypatch.setattr(cd, "check", raising(AssertionError("listing must not fetch repository findings")))

        assert cd.main() == 0
        assert capsys.readouterr().out.splitlines() == [
            "andornaut/project",
            "andornaut/worktree",
            "biniambekele/Project",
        ]
        assert sorted(seen) == sorted(metadata)

    def test_explicit_source_honors_exclude_and_refuses_empty_sweep(self, monkeypatch, tmp_path, capsys):
        source_checkout(tmp_path / "gog", "https://github.com/andornaut/gog")
        source_checkout(tmp_path / "other", "https://github.com/biniambekele/gog")

        def gh(command, endpoint):
            return json.dumps({"full_name": endpoint.removeprefix("repos/"), "archived": False, "fork": False})

        monkeypatch.setattr(cd, "gh", gh)
        args = ["check-drift.py", "--source-dir", str(tmp_path), "--list-repos"]
        monkeypatch.setattr(cd.sys, "argv", args)
        assert cd.main() == 0
        assert capsys.readouterr().out == "andornaut/gog\nbiniambekele/gog\n"

        args.extend(["--exclude", "gog"])
        assert cd.main() == 0
        assert capsys.readouterr().out == "biniambekele/gog\n"

        args.extend(["--exclude", "BiniamBekele/GOG"])
        assert cd.main() == 2
        assert capsys.readouterr().out == ""

    def test_a_broken_checkout_aborts_before_printing_a_partial_listing(self, monkeypatch, tmp_path, capsys):
        source_checkout(tmp_path / "gog", "https://github.com/andornaut/gog")
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / ".git").write_text("gitdir: missing\n")
        monkeypatch.setattr(cd, "gh", raising(AssertionError("broken discovery must prevent repository API calls")))
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--source-dir", str(tmp_path), "--list-repos"])

        assert cd.main() == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "broken" in captured.err

    def test_an_unavailable_origin_prevents_a_partial_listing(self, monkeypatch, tmp_path, capsys):
        source_checkout(tmp_path / "project", "https://github.com/andornaut/project")
        source_checkout(tmp_path / "missing", "https://github.com/biniambekele/missing")

        def gh(command, endpoint):
            if endpoint == "repos/biniambekele/missing":
                raise cd.GhError("HTTP 404 for biniambekele/missing")
            return json.dumps({"full_name": "andornaut/project", "archived": False, "fork": False})

        monkeypatch.setattr(cd, "gh", gh)
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--source-dir", str(tmp_path), "--list-repos"])

        assert cd.main() == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "biniambekele/missing" in captured.err

    def test_all_remote_listing_bypasses_source_discovery(self, monkeypatch, capsys):
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--all-remote", "--list-repos"])
        monkeypatch.setattr(cd, "source_repositories", raising(AssertionError("hosted mode must not scan locally")))

        listings = {
            "users/andornaut/repos?per_page=100&type=owner": "andornaut/project\nandornaut/tool\n",
            "users/biniambekele/repos?per_page=100&type=owner": "biniambekele/project\n",
        }
        seen = []

        def gh(command, endpoint, *args):
            assert command == "api"
            assert args == ("--paginate", "--jq", ".[] | select(.archived==false and .fork==false) | .full_name")
            seen.append(endpoint)
            return listings[endpoint]

        monkeypatch.setattr(cd, "gh", gh)

        assert cd.main() == 0
        assert capsys.readouterr().out == "andornaut/project\nandornaut/tool\nbiniambekele/project\n"
        assert sorted(seen) == sorted(listings)


class TestMain:
    """The exit code is the whole answer: 2 says the sweep did not finish, 1 says it found drift."""

    @pytest.fixture(autouse=True)
    def _sweep_every_repository(self, monkeypatch):
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--all-remote"])

    def test_a_sweep_that_fails_part_way_prints_none_of_what_it_found(self, monkeypatch, capsys):
        monkeypatch.setattr(cd, "repositories", lambda: ["first", "second"])
        monkeypatch.setattr(
            cd,
            "check",
            checking({"first": [("ruff.toml", "drifted")], "second": cd.GhError("rate limited")}),
        )
        assert cd.main() == 2
        assert capsys.readouterr().out == ""

    def test_a_clean_sweep_exits_0_and_counts_what_it_read(self, monkeypatch, capsys):
        monkeypatch.setattr(cd, "repositories", lambda: ["gog", "mrs"])
        monkeypatch.setattr(cd, "check", checking({"gog": [], "mrs": []}))
        assert cd.main() == 0
        assert "2 repositories checked, no drift." in capsys.readouterr().out

    def test_an_unreadable_file_is_one_repositorys_finding_and_the_sweep_goes_on(self, monkeypatch, capsys):
        monkeypatch.setattr(cd, "repositories", lambda: ["broken", "sound"])
        monkeypatch.setattr(
            cd,
            "check",
            checking({"broken": yaml.YAMLError("bad"), "sound": [("ruff.toml", "drifted")]}),
        )
        assert cd.main() == 1
        out = capsys.readouterr().out
        assert "broken: unreadable file" in out
        assert "YAMLError" in out
        assert "sound: ruff.toml" in out

    def test_the_cross_repository_tally_is_reported_even_where_no_repository_drifted(self, monkeypatch, capsys):
        monkeypatch.setattr(cd, "repositories", lambda: ["gog", "mrs"])

        def check(repo, uses=None, unread=None):
            uses.setdefault("some/action", {}).setdefault("main", []).append(repo)
            return []

        monkeypatch.setattr(cd, "check", check)
        assert cd.main() == 1
        out = capsys.readouterr().out
        assert "some/action" in out
        assert "not a release" in out

    def test_an_excluded_repository_is_left_out_of_the_sweep_and_named_on_stderr(self, monkeypatch, capsys):
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--all-remote", "--exclude", "andornaut"])
        monkeypatch.setattr(cd, "repositories", lambda: ["andornaut/andornaut", "andornaut/gog"])
        seen = []

        def check(repo, uses=None, unread=None):
            seen.append(repo)
            return [("ruff.toml", "drifted")]

        monkeypatch.setattr(cd, "check", check)
        assert cd.main() == 1
        assert seen == ["andornaut/gog"]
        captured = capsys.readouterr()
        assert "excluded: andornaut/andornaut" in captured.err
        assert "andornaut/andornaut" not in captured.out

    def test_a_repository_named_outright_is_read_though_it_is_excluded(self, monkeypatch):
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--repo", "andornaut", "--exclude", "andornaut"])
        seen = []

        def check(repo, uses=None, unread=None):
            seen.append(repo)
            return []

        monkeypatch.setattr(cd, "check", check)
        assert cd.main() == 0
        assert seen == ["andornaut/andornaut"]

    @pytest.mark.parametrize(("name", "expected"), [("gog", "andornaut/gog"), ("Another/Gog", "Another/Gog")])
    def test_one_repository_is_checked_without_asking_for_the_listing_or_the_tally(self, monkeypatch, name, expected):
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--repo", name])
        monkeypatch.setattr(cd, "repositories", raising(AssertionError("the listing must not be asked for")))
        seen = []

        def check(repo, uses=None, unread=None):
            seen.append((repo, uses))
            return []

        monkeypatch.setattr(cd, "check", check)
        assert cd.main() == 0
        assert seen == [(expected, None)]


def dependabot(*entries):
    """A dependabot.yml holding (ecosystem, directory or directories) entries."""
    updates = [
        {"package-ecosystem": eco, ("directories" if isinstance(where, list) else "directory"): where}
        for eco, where in entries
    ]
    return yaml.safe_dump({"version": 2, "updates": updates})


def coverage(files, *entries):
    """The complaints about a repository holding `files` and these entries."""
    if entries:
        files = {**files, ".github/dependabot.yml": dependabot(*entries)}
    found = cd.dependabot_findings(files.__getitem__, list(files))
    return found[0][1].splitlines() if found else []


DEPENDS = '{"dependencies": {"a": "1.0.0"}}'


class TestDependabotCoverage:
    def test_a_nested_manifest_with_no_entry_is_named_beside_the_covered_one(self):
        files = {"package.json": DEPENDS, "tests/e2e/package.json": DEPENDS}
        assert coverage(files, ("npm", "/")) == ["no npm entry for /tests/e2e (tests/e2e/package.json)"]

    def test_a_repository_with_no_dependabot_file_is_told_each_entry_it_lacks(self):
        files = {"go.mod": "", ".github/workflows/test.yml": ""}
        assert coverage(files) == [
            "no github-actions entry for /, and the repository has workflows",
            "no gomod entry for / (go.mod)",
        ]

    @pytest.mark.parametrize("directory", ["/", "/.github/workflows"])
    def test_either_spelling_covers_the_workflows(self, directory):
        assert coverage({".github/workflows/a.yml": ""}, ("github-actions", directory)) == []

    def test_an_entry_of_another_ecosystem_does_not_cover_a_manifest(self):
        assert coverage({"go.mod": "", "Cargo.toml": ""}, ("cargo", "/")) == ["no gomod entry for / (go.mod)"]

    @pytest.mark.parametrize(
        ("name", "ecosystem"),
        [
            ("Cargo.toml", "cargo"),
            ("go.mod", "gomod"),
            ("Gemfile", "bundler"),
            ("x.gemspec", "bundler"),
            ("requirements-dev.txt", "pip"),
            ("requirements.in", "uv"),
            ("Pipfile", "pip"),
            (".gitmodules", "gitsubmodule"),
            ("composer.json", "composer"),
            ("pom.xml", "maven"),
            ("build.gradle.kts", "gradle"),
            ("x.csproj", "nuget"),
            ("main.tf", "terraform"),
        ],
    )
    def test_each_manifest_name_asks_for_its_ecosystem(self, name, ecosystem):
        assert coverage({name: ""}, (ecosystem, "/")) == []
        assert len(coverage({name: ""})) == 1

    def test_bun_covers_a_package_json(self):
        assert coverage({"package.json": DEPENDS}, ("bun", "/")) == []

    @pytest.mark.parametrize(
        ("pattern", "expected"),
        [("/.github/actions/*", []), ("/**", []), ("/.github/*", 2)],
    )
    def test_directories_take_a_glob(self, pattern, expected):
        files = {".github/actions/a/action.yml": "runs:\n  steps:\n    - uses: a/b@v1.0.0\n"}
        complaints = coverage(files, ("github-actions", [pattern]))
        assert (len(complaints) if expected else complaints) == expected

    def test_the_singular_directory_takes_no_glob(self):
        assert coverage({"a/go.mod": ""}, ("gomod", "/*")) == [
            "no gomod entry for /a (a/go.mod)",
            "the gomod entry names no directory, or a glob outside `directories`",
        ]

    @pytest.mark.parametrize(
        "path", ["node_modules/a", "vendor/a", "third_party/a", "fixtures/a", "a/__fixtures__", "testdata"]
    )
    def test_a_manifest_nobody_here_maintains_needs_no_entry(self, path):
        assert coverage({f"{path}/go.mod": ""}) == []

    def test_an_entry_naming_an_unmaintained_manifest_still_counts_it(self):
        assert coverage({"vendor/go.mod": ""}, ("gomod", "/vendor")) == []

    @pytest.mark.parametrize(
        ("path", "empty", "declaring"),
        [
            ("package.json", '{"peerDependencies": {"a": "1"}}', DEPENDS),
            ("package.json", "{}", '{"devDependencies": {"a": "1"}}'),
            ("package.json", "{}", '{"optionalDependencies": {"a": "1"}}'),
            ("pyproject.toml", "[tool.ruff]", '[project]\ndependencies = ["a"]'),
            ("pyproject.toml", "[project]", '[project.optional-dependencies]\nd = ["a"]'),
            ("pyproject.toml", "[project]", '[dependency-groups]\nd = ["a"]'),
            ("pyproject.toml", "[project]", '[build-system]\nrequires = ["a"]'),
            ("pyproject.toml", "[project]", '[tool.poetry]\nname = "a"'),
            ("setup.cfg", "[flake8]\n", "[options]\ninstall_requires =\n    a\n"),
            ("Dockerfile", "# notes\n", "FROM alpine:3\n"),
            ("a.Containerfile", "", "from alpine:3\n"),
            ("compose.yaml", "services:\n  a:\n    build: .\n", "services:\n  a:\n    image: a:1\n"),
            ("action.yml", "runs:\n  using: composite\n", "    - uses: a/b@v1.0.0\n"),
        ],
    )
    def test_only_a_manifest_declaring_something_to_update_needs_an_entry(self, path, empty, declaring):
        assert coverage({path: empty}) == []
        assert len(coverage({path: declaring})) == 1

    def test_a_dockerignore_file_is_not_a_dockerfile(self):
        assert coverage({"Dockerfile.dockerignore": "FROM\n"}) == []

    def test_a_covered_manifest_is_not_read(self):
        def read(path):
            assert path == ".github/dependabot.yml"
            return dependabot(("npm", "/"))

        assert cd.dependabot_findings(read, ["package.json", ".github/dependabot.yml"]) == []

    @pytest.mark.parametrize(
        ("root", "extra"),
        [
            pytest.param('{"workspaces": ["packages/*"]}', {}, id="list"),
            pytest.param('{"workspaces": {"packages": ["./packages/*/"]}}', {}, id="object"),
            pytest.param("{}", {"pnpm-workspace.yaml": "packages:\n  - packages/*\n"}, id="pnpm"),
        ],
    )
    def test_an_npm_workspace_member_is_covered_by_its_root(self, root, extra):
        files = {"package.json": root, "packages/a/package.json": DEPENDS, "other/package.json": DEPENDS, **extra}
        assert coverage(files, ("npm", "/")) == ["no npm entry for /other (other/package.json)"]

    def test_an_excluded_workspace_member_needs_its_own_entry(self):
        root = '{"workspaces": ["packages/*", "!packages/b"]}'
        files = {"package.json": root, "packages/a/package.json": DEPENDS, "packages/b/package.json": DEPENDS}
        assert coverage(files, ("npm", "/")) == ["no npm entry for /packages/b (packages/b/package.json)"]

    def test_a_workspace_whose_root_is_uncovered_covers_nothing(self):
        files = {"package.json": '{"workspaces": ["a"]}', "a/package.json": DEPENDS}
        assert coverage(files) == ["no npm entry for /a (a/package.json)"]

    def test_a_cargo_workspace_member_is_covered_unless_excluded(self):
        root = '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/b"]'
        files = {"Cargo.toml": root, "crates/a/Cargo.toml": "", "crates/b/Cargo.toml": ""}
        assert coverage(files, ("cargo", "/")) == ["no cargo entry for /crates/b (crates/b/Cargo.toml)"]

    @pytest.mark.parametrize("path", ["docs/requirements.txt", "requirements/dev.txt", "requirements/dev.in"])
    def test_a_pip_entry_reads_requirements_one_directory_down(self, path):
        assert coverage({path: ""}, ("pip", "/")) == []

    @pytest.mark.parametrize("path", ["a/b/requirements.txt", "docs/pyproject.toml"])
    def test_a_pip_entry_reads_no_further(self, path):
        files = {path: '[project]\ndependencies = ["a"]'}
        assert len(coverage(files, ("pip", "/"))) == 2

    def test_an_entry_with_no_manifest_is_named(self):
        assert coverage({"go.mod": ""}, ("gomod", "/"), ("cargo", "/")) == ["the cargo entry for / has no manifest"]

    def test_each_listed_directory_needs_a_manifest(self):
        assert coverage({"a/go.mod": ""}, ("gomod", ["/a", "/b"])) == ["the gomod entry for /b has no manifest"]

    def test_a_github_actions_entry_with_nothing_to_read_is_named(self):
        assert coverage({}, ("github-actions", "/")) == ["the github-actions entry for / has no manifest"]

    def test_an_entry_this_cannot_check_is_said_rather_than_passed(self):
        assert coverage({}, ("elm", "/")) == ["cannot check the elm entry: MANIFESTS does not list its files"]

    def test_an_entry_naming_no_directory_is_named(self):
        files = {".github/dependabot.yml": "updates:\n  - package-ecosystem: gomod\n"}
        assert coverage(files) == ["the gomod entry names no directory, or a glob outside `directories`"]

    @pytest.mark.parametrize("text", ["", "updates: 1\n", "updates:\n  - gomod\n"])
    def test_a_file_with_no_list_of_updates_is_reported(self, text):
        assert coverage({".github/dependabot.yml": text}) == ["no list of updates"]

    def test_a_docker_entry_over_kubernetes_yaml_has_its_manifest(self):
        files = {"k8s/pod.yaml": "apiVersion: v1\nkind: Pod\n", "other/a.yaml": "a: 1\n"}
        assert coverage(files, ("docker", ["/k8s", "/other"])) == ["the docker entry for /other has no manifest"]


class TestTokenSettings:
    def test_the_read_only_settings_report_nothing(self):
        assert cd.permission_findings(READ_ONLY) == []

    @pytest.mark.parametrize(
        ("key", "value"), [("default_workflow_permissions", "write"), ("can_approve_pull_request_reviews", True)]
    )
    def test_each_looser_setting_is_reported(self, key, value):
        [(_, body)] = cd.permission_findings({**READ_ONLY, key: value})
        assert body.startswith(f"{key} is {json.dumps(value)}")

    @pytest.mark.parametrize(
        "stderr",
        [
            "gh: Resource not accessible by integration (HTTP 403)",
            "gh: You must have repository read permissions. (HTTP 403)",
            "gh: Must have admin rights to Repository. (HTTP 403)",
            "gh: Not Found (HTTP 404)",
        ],
    )
    def test_a_lack_of_access_is_unread_without_retrying(self, monkeypatch, stderr):
        run = run_returning(StubResult(1, "", stderr))
        monkeypatch.setattr(cd.subprocess, "run", run)
        assert cd.workflow_permissions("a/b") is None
        assert len(run.calls) == 1

    @pytest.mark.parametrize(
        "stderr", ["gh: API rate limit exceeded (HTTP 403)", "Resource not accessible by (HTTP 500)"]
    )
    def test_any_other_failure_is_retried_and_ends_the_sweep(self, monkeypatch, stderr):
        run = run_returning(StubResult(1, "", stderr))
        monkeypatch.setattr(cd.subprocess, "run", run)
        monkeypatch.setattr(cd.time, "sleep", lambda _: None)
        with pytest.raises(cd.GhError):
            cd.workflow_permissions("a/b")
        assert len(run.calls) == cd.ATTEMPTS

    def test_readable_settings_are_returned(self, monkeypatch):
        monkeypatch.setattr(cd.subprocess, "run", run_returning(StubResult(stdout=json.dumps(READ_ONLY))))
        assert cd.workflow_permissions("a/b") == READ_ONLY

    @pytest.mark.parametrize(("rows", "code"), [([], 0), ([("ruff.toml", "drifted")], 1)])
    def test_the_repositories_not_read_are_named_whatever_the_result(self, monkeypatch, capsys, rows, code):
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--all-remote"])
        monkeypatch.setattr(cd, "repositories", lambda: ["a/one", "a/two"])

        def check(repo, uses=None, unread=None):
            unread.append(repo)
            return rows

        monkeypatch.setattr(cd, "check", check)
        assert cd.main() == code
        out = capsys.readouterr().out
        assert "Not checked: default token permissions" in out
        assert "a/one, a/two" in out


class TestTreePaths:
    @staticmethod
    def answer(monkeypatch, body):
        run = run_returning(StubResult(stdout=body))
        monkeypatch.setattr(cd.subprocess, "run", run)
        return run

    def test_every_entry_comes_from_one_call_with_its_type(self, monkeypatch):
        tree = [{"path": "a", "type": "tree"}, {"path": "a/b", "type": "blob"}, {"path": "s", "type": "commit"}]
        run = self.answer(monkeypatch, json.dumps({"truncated": False, "tree": tree}))
        assert cd.tree_paths("o/r") == {"a": "tree", "a/b": "blob", "s": "commit"}
        assert run.calls == [["gh", "api", "repos/o/r/git/trees/HEAD?recursive=1"]]

    def test_a_repository_with_no_commits_holds_nothing(self, monkeypatch):
        monkeypatch.setattr(
            cd.subprocess, "run", run_returning(StubResult(1, "", "gh: Git Repository is empty. (HTTP 409)"))
        )
        monkeypatch.setattr(cd.time, "sleep", lambda _: None)
        assert cd.tree_paths("o/r") == {}

    def test_any_other_failure_to_read_the_tree_ends_the_sweep(self, monkeypatch):
        monkeypatch.setattr(cd.subprocess, "run", run_returning(StubResult(1, "", "HTTP 500")))
        monkeypatch.setattr(cd.time, "sleep", lambda _: None)
        with pytest.raises(cd.GhError):
            cd.tree_paths("o/r")

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            pytest.param("a/b", True, id="listed-file"),
            pytest.param("a", True, id="listed-directory"),
            pytest.param("s", True, id="submodule-itself"),
            pytest.param("s/x/y", True, id="behind-a-submodule"),
            pytest.param("link/x", True, id="behind-a-symlink"),
            pytest.param("a/c", False, id="absent-from-a-listed-directory"),
            pytest.param("c", False, id="absent"),
        ],
    )
    def test_only_a_path_the_tree_rules_out_is_not_asked_for(self, monkeypatch, path, expected):
        entries = {"a": "tree", "a/b": "blob", "s": "commit", "link": "blob"}
        monkeypatch.setattr(cd, "tree_paths", lambda repo: entries)
        asked = []
        monkeypatch.setattr(cd, "gh", lambda *args, **kwargs: asked.append(args) or "")
        cd.fetch("o/r", path)
        assert bool(asked) is expected

    def test_a_repository_with_no_workflows_directory_is_not_asked_to_list_it(self, monkeypatch):
        monkeypatch.setattr(cd, "tree_paths", lambda repo: {".github": "tree"})
        monkeypatch.setattr(cd, "gh", raising(AssertionError("the listing must not be asked for")))
        assert cd.workflow_names("o/r") == []

    def test_a_truncated_tree_ends_the_run_as_incomplete(self, monkeypatch, capsys):
        self.answer(monkeypatch, '{"truncated": true, "tree": []}')
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--repo", "o/r"])
        assert cd.main() == 2
        assert "truncated" in capsys.readouterr().err

    @pytest.mark.parametrize("body", ['{"truncated": true, "tree": []}', "{}", "not json"])
    def test_a_tree_that_cannot_be_read_whole_is_unknown(self, monkeypatch, body):
        self.answer(monkeypatch, body)
        with pytest.raises(cd.GhError):
            cd.tree_paths("o/r")


def test_repository_reads_use_the_qualified_owner_and_name(monkeypatch):
    run = run_returning(StubResult(0, "body"), StubResult(0, "Shell\n"), StubResult(0, "ci.yml\n"))
    monkeypatch.setattr(cd.subprocess, "run", run)
    monkeypatch.setattr(cd, "tree_paths", lambda repo: {"README.md": "blob", ".github/workflows": "tree"})

    assert cd.fetch("other/project", "README.md") == "body"
    assert cd.holds_language("other/project", "Shell")
    assert cd.workflow_names("other/project") == ["ci.yml"]
    assert [args[2] for args in run.calls] == [
        "repos/other/project/contents/README.md",
        "repos/other/project/languages",
        "repos/other/project/contents/.github/workflows",
    ]


class TestConfigFindings:
    """One lint config a repository does carry."""

    def test_markdown_reports_the_diff_and_the_dropped_entries_together(self):
        theirs = "config:\n  MD013: true\n"
        found = cd.config_findings(
            yaml.safe_load, cd.MARKDOWN_LOCAL, "markdown", ".markdownlint-cli2.yaml", CANON, theirs
        )
        assert [label for label, _ in found] == [".markdownlint-cli2.yaml", ".markdownlint-cli2.yaml"]
        assert "MD013" in found[0][1]
        assert found[1][1] == "ignores no longer names: **/node_modules/**, AGENTS.md, CLAUDE.md"

    def test_only_markdown_is_asked_about_its_ignore_list(self):
        theirs = "config:\n  MD013: false\n"
        found = cd.config_findings(yaml.safe_load, cd.MARKDOWN_LOCAL, "go", ".golangci.yml", CANON, theirs)
        assert found == []


class TestAbsentConfigFindings:
    """A lint config a repository does not carry, where one is expected."""

    def test_the_languages_are_not_asked_for_where_every_config_is_there(self):
        asked = []

        def holds(language):
            asked.append(language)
            return True

        assert cd.absent_config_findings(holds, {"go", "python", "markdown"}) == []
        assert asked == []


class TestStepFinding:
    """A step compared against canon, with the keys a repository sets itself dropped."""

    @staticmethod
    def canon_step():
        text = (Path(__file__).parent / "configs" / "shell" / "shellcheck-step.yml").read_text()
        return yaml.safe_load(text)[0]

    def test_a_repository_sets_its_own_scandir_and_ignore_paths(self):
        theirs = self.canon_step()
        theirs["with"]["scandir"] = "./scripts"
        theirs["with"]["ignore_paths"] = "vendor"
        assert cd.step_finding(cd.SHELL_LOCAL, "ShellCheck step", self.canon_step(), theirs) is None

    def test_a_difference_in_a_shared_key_is_reported_against_the_label(self):
        theirs = self.canon_step()
        theirs["with"]["version"] = "v0.10.0"
        label, diff = cd.step_finding(cd.SHELL_LOCAL, "ShellCheck step", self.canon_step(), theirs)
        assert label == "ShellCheck step"
        assert "v0.10.0" in diff


class TestWorkflowFindings:
    """One workflow body: what it fails, and which canonical steps it carries."""

    @staticmethod
    def with_steps(steps):
        return SOUND.replace(
            "      - uses: actions/checkout@v7.0.1\n",
            "      - uses: actions/checkout@v7.0.1\n" + steps + "\n",
        )

    def test_a_shape_complaint_names_the_workflow_it_is_in(self):
        theirs = SOUND.replace("    timeout-minutes: 15\n", "")
        found, _ = cd.workflow_findings("test.yml", theirs)
        assert found == [("workflow shape (test.yml)", "job lint declares no timeout-minutes")]

    def test_a_drifted_step_is_reported_while_still_counting_as_carried(self):
        drifted = CANONICAL_STEPS.replace('globs: ""', 'globs: "**/*.md"')
        found, stepped = cd.workflow_findings("test.yml", self.with_steps(drifted))
        assert [label for label, _ in found] == ["markdownlint step (test.yml)"]
        assert stepped == {"action-shellcheck", "markdownlint-cli2-action"}


def no_package_json(monkeypatch):
    """The repository carries no package.json, so it pins markdownlint nowhere."""
    monkeypatch.setattr(cd, "fetch", lambda repo, path: None)


def pinning_package_json(monkeypatch, section="devDependencies"):
    """The repository pins markdownlint-cli2 itself."""
    body = json.dumps({section: {"markdownlint-cli2": "0.23.2"}})
    monkeypatch.setattr(cd, "fetch", lambda repo, path: base64.b64encode(body.encode()).decode())


class TestAbsentStepFindings:
    """A canonical step no workflow in the repository carries."""

    def test_a_repository_holding_shell_with_no_step_is_reported(self, monkeypatch):
        no_package_json(monkeypatch)
        assert cd.absent_step_findings(lambda _: True, "demo", {"markdownlint-cli2-action"}) == [
            ("ShellCheck step", "no ShellCheck step in any workflow, and the repository holds shell")
        ]

    def test_a_repository_that_lints_shell_some_other_way_is_exempt(self, monkeypatch):
        no_package_json(monkeypatch)
        exempt = next(iter(cd.SHELL_EXEMPT))
        assert cd.absent_step_findings(lambda _: True, exempt, {"markdownlint-cli2-action"}) == []
        foreign = f"other/{exempt.rsplit('/', 1)[-1]}"
        found = cd.absent_step_findings(lambda _: True, foreign, {"markdownlint-cli2-action"})
        assert [label for label, _ in found] == ["ShellCheck step"]

    @pytest.mark.parametrize("section", ["devDependencies", "dependencies"])
    def test_a_repository_holding_its_own_pin_needs_no_action_step(self, monkeypatch, section):
        """It runs the tool out of its lockfile, at the version a commit there declares."""
        pinning_package_json(monkeypatch, section)
        assert cd.absent_step_findings(lambda _: False, "demo", {"action-shellcheck"}) == []

    def test_carrying_both_the_step_and_a_pin_is_reported(self, monkeypatch):
        """Two pins of one tool, bumped by two ecosystems, free to drift apart."""
        pinning_package_json(monkeypatch)
        found = cd.absent_step_findings(lambda _: False, "demo", {"markdownlint-cli2-action"})
        assert [label for label, _ in found] == ["markdownlint step"]
        assert "two pins of one tool" in found[0][1]

    def test_a_package_json_naming_some_other_tool_is_not_a_pin(self, monkeypatch):
        body = json.dumps({"devDependencies": {"prettier": "^3.9.6"}})
        monkeypatch.setattr(cd, "fetch", lambda repo, path: base64.b64encode(body.encode()).decode())
        assert cd.absent_step_findings(lambda _: False, "demo", {"action-shellcheck"}) == [
            ("markdownlint step", "no markdownlint step in any workflow, and every repository here holds Markdown")
        ]


CANONICAL_STEPS = (
    (Path(__file__).parent / "configs" / "shell" / "shellcheck-step.yml").read_text().rstrip("\n")
    + "\n"
    + (Path(__file__).parent / "configs" / "markdown" / "markdownlint-step.yml").read_text().rstrip("\n")
)


READ_ONLY = {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False}


def repository(files, languages=(), workflows=(), permissions=READ_ONLY):
    """Stand-ins for the calls check() makes to reach a repository.

    Returns the patches to apply and the list the calls are recorded into, so a
    test can assert what was asked for as well as what came back.

    fetch() and workflow_names() are left real and gh() is replaced under them,
    so the list holds only the requests the tree did not rule out.
    """
    calls = []

    def gh(*args, **kwargs):
        path = args[1].partition("/contents/")[2]
        if path == ".github/workflows":
            calls.append("workflows/")
            return "".join(f"{name}\n" for name in workflows)
        calls.append(path)
        text = files.get(path)
        return None if text is None else base64.b64encode(text.encode()).decode()

    def holds_language(repo, language):
        calls.append(f"languages/{language}")
        return language in languages

    def tree_paths(repo):
        # One request a run, however often it is asked: gh() holds the answer.
        if "tree" not in calls:
            calls.append("tree")
        entries = dict.fromkeys(files, "blob")
        if workflows:
            entries[".github/workflows"] = "tree"
            entries |= {f".github/workflows/{name}": "blob" for name in workflows}
        return entries

    def workflow_permissions(repo):
        calls.append("permissions")
        return permissions

    return {
        "gh": gh,
        "holds_language": holds_language,
        "tree_paths": tree_paths,
        "workflow_permissions": workflow_permissions,
    }, calls


class TestAttributionDag:
    HELPER = """name: AI attributions
"on":
  workflow_call:
permissions:
  contents: read
jobs:
  ai-attributions:
    name: AI attributions
    runs-on: ubuntu-latest
    # A scan still going at fifteen has hung rather than completed.
    timeout-minutes: 15
    steps:
      - name: Checkout code
        uses: actions/checkout@v7.0.1
        with:
          persist-credentials: false
          fetch-depth: 0
          ref: ${{ github.sha }}
      - name: Scan for AI attributions
        uses: andornaut/ai-attributions@v1
        with:
          agents-files: true
          emdashes: true
"""

    CALLER = """name: Test
"on":
  push:
    branches: ["**"]
    tags: ["v[0-9]+.[0-9]+.[0-9]+"]
  pull_request:
    branches: [main]
  workflow_dispatch:
permissions:
  contents: read
concurrency:
  group: CONTRACT_GROUP
  cancel-in-progress: true
jobs:
  attribution-scan:
    uses: ./.github/workflows/ai-attributions.yml
  ai-attributions:
    name: AI attributions
    needs: attribution-scan
    if: always()
    runs-on: ubuntu-latest
    # A job still going at fifteen has hung rather than completed.
    timeout-minutes: 15
    steps:
      - name: Require scan success
        run: '[ "${{ needs.attribution-scan.result }}" = success ]'
  test:
    name: Test
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v7.0.1
        with:
          ref: ${{ github.sha }}
          persist-credentials: false
      - run: echo checked
  publish:
    needs: [test, ai-attributions]
    if: github.event_name == 'push' && (startsWith(github.ref, 'refs/tags/v') || github.ref == 'refs/heads/main')
    uses: ./.github/workflows/release.yml
    permissions:
      contents: write
    with:
      source_sha: ${{ github.sha }}
"""

    RELEASE = """name: Release
"on":
  workflow_call:
    inputs:
      source_sha:
        description: Validated source revision
        required: true
        type: string
permissions:
  contents: read
jobs:
  source:
    name: Verify release source
    runs-on: ubuntu-latest
    # A job still going at fifteen has hung rather than completed.
    timeout-minutes: 15
    steps:
      - name: Require the validated event revision
        env:
          SOURCE_SHA: ${{ inputs.source_sha }}
          EVENT_SHA: ${{ github.sha }}
        run: '[ "$SOURCE_SHA" = "$EVENT_SHA" ]'
  dev-release:
    needs: source
    runs-on: ubuntu-latest
    timeout-minutes: 15
    if: github.event_name == 'push' && github.ref == 'refs/heads/main'
    permissions:
      contents: write
    steps:
      - uses: actions/checkout@v7.0.1
        with:
          ref: ${{ inputs.source_sha }}
      - run: echo publish
"""

    @classmethod
    def files(cls):
        group = (
            "test-${{ github.workflow }}-${{ github.event_name }}-"
            "${{ github.event.pull_request.head.repo.full_name || github.repository }}-"
            "${{ github.head_ref || github.ref_name }}"
        )
        return {
            "ai-attributions.yml": cls.HELPER,
            "test.yml": cls.CALLER.replace("CONTRACT_GROUP", group),
            "release.yml": cls.RELEASE,
        }

    @staticmethod
    def change(files, filename, path, value):
        tree = yaml.safe_load(files[filename])
        subject = tree
        for key in path[:-1]:
            subject = subject[key]
        if value is ...:
            del subject[path[-1]]
        else:
            subject[path[-1]] = value
        files[filename] = yaml.safe_dump(tree, sort_keys=False)

    @staticmethod
    def findings(files):
        return cd.attribution_findings((cd.CANON / "attributions" / "ai-attributions.yml").read_text(), files)

    def test_exact_canonical_bytes_retain_the_standalone_contract(self):
        canon = (cd.CANON / "attributions" / "ai-attributions.yml").read_text()
        assert self.findings({"ai-attributions.yml": canon}) == []

    def test_call_only_scan_and_same_sha_fail_closed_publisher_are_accepted(self):
        assert self.findings(self.files()) == []

    def test_call_only_pipeline_without_publication_needs_no_release_workflow(self):
        files = self.files()
        self.change(files, "test.yml", ("jobs", "publish"), ...)
        self.change(files, "test.yml", ("on", "push", "tags"), ...)
        del files["release.yml"]
        assert self.findings(files) == []

    def test_canonical_scalar_types_cannot_be_replaced_by_equal_python_values(self):
        files = self.files()
        self.change(files, "ai-attributions.yml", ("jobs", "ai-attributions", "steps", 1, "with", "agents-files"), 1)
        assert self.findings(files)

    def test_a_literal_boolean_key_cannot_stand_in_for_event_admission(self):
        files = self.files()
        files["test.yml"] = files["test.yml"].replace('"on":', "true:")
        assert self.findings(files)

    def test_duplicate_keys_cannot_hide_a_different_scan_setting(self):
        files = self.files()
        files["ai-attributions.yml"] = self.HELPER.replace(
            "agents-files: true", "agents-files: false\n          agents-files: true"
        )
        assert self.findings(files)

    def test_the_workflow_parser_does_not_change_other_yaml_boolean_resolution(self):
        assert "on" in cd.workflow_document("on:\n  workflow_call:\n")
        assert True in yaml.safe_load("on:\n  workflow_call:\n")

    def test_release_has_no_other_entrypoint_callers(self):
        files = self.files()
        files["bypass.yml"] = """name: Other publisher
"on":
  push:
jobs:
  publish:
    uses: ./.github/workflows/release.yml
    permissions:
      contents: write
    with:
      source_sha: ${{ github.sha }}
"""
        assert self.findings(files)

    @pytest.mark.parametrize(
        ("filename", "path"),
        [
            ("test.yml", ("jobs", "test", "concurrency")),
            ("release.yml", ("concurrency",)),
        ],
    )
    def test_the_entrypoint_owns_all_cancellation(self, filename, path):
        files = self.files()
        self.change(files, filename, path, yaml.safe_load(files["test.yml"])["concurrency"])
        assert self.findings(files)

    @pytest.mark.parametrize(
        ("path", "value"),
        [
            (("jobs", "ai-attributions", "steps", 1, "with", "agents-files"), False),
            (("jobs", "ai-attributions", "steps", 0, "with", "fetch-depth"), 1),
            (("on", "push"), None),
        ],
    )
    def test_helper_deltas_cannot_weaken_the_canonical_scan(self, path, value):
        files = self.files()
        self.change(files, "ai-attributions.yml", path, value)
        assert self.findings(files)

    @pytest.mark.parametrize(
        ("path", "value"),
        [
            (("on", "push", "paths"), ["src/**"]),
            (("on", "push", "tags"), ...),
            (("on", "pull_request"), ...),
            (("permissions", "contents"), "write"),
            (("concurrency", "cancel-in-progress"), False),
            (("concurrency", "group"), "test-${{ github.ref }}"),
            (("jobs", "attribution-scan", "if"), "false"),
            (("jobs", "ai-attributions", "name"), "Optional scan"),
            (("jobs", "ai-attributions", "if"), "!cancelled()"),
            (("jobs", "ai-attributions", "needs"), "test"),
            (("jobs", "test", "steps", 0, "with", "ref"), "main"),
            (("jobs", "test", "steps", 1, "continue-on-error"), True),
            (("jobs", "test", "needs"), "test"),
            (("jobs", "publish", "needs"), ["test"]),
            (("jobs", "publish", "if"), "always()"),
            (("jobs", "publish", "with", "source_sha"), "${{ github.ref }}"),
            (("jobs", "publish", "uses"), "owner/repo/.github/workflows/release.yml@main"),
        ],
    )
    def test_caller_must_prove_admission_same_sha_and_failure_propagation(self, path, value):
        files = self.files()
        self.change(files, "test.yml", path, value)
        assert self.findings(files)

    @pytest.mark.parametrize(
        ("path", "value"),
        [
            (("on", "push"), None),
            (("on", "workflow_call", "inputs", "source_sha", "default"), "main"),
            (("jobs", "source", "steps", 0, "run"), "true"),
            (("jobs", "dev-release", "needs"), ...),
            (("jobs", "dev-release", "if"), "always()"),
            (("jobs", "dev-release", "continue-on-error"), True),
            (("jobs", "dev-release", "steps", 0, "with", "ref"), "main"),
            (("jobs", "dev-release", "steps", 0, "if"), "false"),
        ],
    )
    def test_release_cannot_change_source_or_bypass_its_guard(self, path, value):
        files = self.files()
        self.change(files, "release.yml", path, value)
        assert self.findings(files)

    def test_an_unreachable_helper_or_a_missing_release_is_reported(self):
        assert self.findings({"ai-attributions.yml": self.HELPER})
        files = self.files()
        del files["release.yml"]
        assert self.findings(files)

    def test_a_second_caller_or_an_inline_scan_is_rejected(self):
        files = self.files()
        files["duplicate.yml"] = files["test.yml"]
        assert self.findings(files)
        files = self.files()
        self.change(files, "test.yml", ("jobs", "test", "steps", 1), {"uses": "andornaut/ai-attributions@v1"})
        assert self.findings(files)

    def test_transitive_validation_aggregates_must_check_every_result(self):
        files = self.files()
        aggregate = {
            "name": "Validation",
            "needs": ["test"],
            "if": "always()",
            "runs-on": "ubuntu-latest",
            "timeout-minutes": 15,
            "steps": [{"run": '[ "${{ needs.test.result }}" = success ]'}],
        }
        self.change(files, "test.yml", ("jobs", "validated"), aggregate)
        self.change(files, "test.yml", ("jobs", "publish", "needs"), ["validated", "ai-attributions"])
        assert self.findings(files) == []
        self.change(files, "test.yml", ("jobs", "validated", "steps", 0, "run"), "true")
        assert self.findings(files)

    def test_check_reuses_fetched_bodies_and_keeps_helper_fetch_position(self, monkeypatch):
        files = {f".github/workflows/{name}": text for name, text in self.files().items()}
        findings, calls = TestCheck.run(
            monkeypatch, files, workflows=("test.yml", "release.yml", "ai-attributions.yml")
        )
        assert not any(label == ".github/workflows/ai-attributions.yml" for label, _ in findings)
        helper = ".github/workflows/ai-attributions.yml"
        assert calls.index(helper) < calls.index("workflows/")
        assert calls.count(helper) == 2
        assert calls.count(".github/workflows/release.yml") == 1


class TestCheck:
    """What one repository is asked for, and what comes back."""

    @staticmethod
    def run(monkeypatch, files, languages=(), workflows=(), repo="demo", uses=None):
        patches, calls = repository(files, languages, workflows)
        for name, value in patches.items():
            monkeypatch.setattr(cd, name, value)
        return cd.check(repo, uses), calls

    @pytest.mark.parametrize(
        ("manifest", "expected"),
        [
            ({"private": True, "devDependencies": {"@andornaut/coordination-kit": "24.2.1"}}, False),
            (
                {"name": "app", "private": True, "devDependencies": {"@andornaut/coordination-kit": "24.2.1"}},
                False,
            ),
            ({"private": False, "devDependencies": {"@andornaut/coordination-kit": "24.2.1"}}, True),
            ({"private": True, "devDependencies": {"other-tool": "1.0.0"}}, True),
            (
                {"private": True, "devDependencies": {"@andornaut/coordination-kit": "24.2.1"}, "scripts": {}},
                True,
            ),
            ({"private": True, "devDependencies": {"@andornaut/coordination-kit": ""}}, True),
        ],
    )
    def test_only_the_private_coordination_kit_manifest_waives_missing_formatting_hooks(
        self, monkeypatch, manifest, expected
    ):
        found, _ = self.run(monkeypatch, {"package.json": json.dumps(manifest)})
        labels = {label for label, _ in found}
        hooks = {".lintstagedrc", ".husky/pre-commit"}
        assert labels & hooks == (hooks if expected else set())

    def test_the_private_coordination_kit_manifest_keeps_present_formatting_hooks_checked(self, monkeypatch):
        manifest = {"private": True, "devDependencies": {"@andornaut/coordination-kit": "24.2.1"}}
        found, _ = self.run(
            monkeypatch,
            {
                "package.json": json.dumps(manifest),
                ".lintstagedrc": json.dumps({"*": "prettier --write"}),
                ".husky/pre-commit": "make staged\n",
            },
        )
        assert {label for label, _ in found} >= {".lintstagedrc", ".husky/pre-commit"}

    def test_unreadable_manifest_does_not_waive_formatting_hooks(self):
        assert cd.expects_formatting_hooks(base64.b64encode(b"{").decode())

    def test_a_repository_with_none_of_it_is_asked_for_each_gate_in_turn(self, monkeypatch):
        found, calls = self.run(monkeypatch, {})
        assert found == [
            (".markdownlint-cli2.yaml", "no markdownlint config, and every repository here holds Markdown"),
            (".github/workflows/ai-attributions.yml", "no attributions workflow"),
            (
                "markdownlint step",
                "no markdownlint step in any workflow, and every repository here holds Markdown",
            ),
        ]
        # No file is asked for: the tree already says each one is absent, and a
        # request that can only answer 404 spends the workflow token's budget.
        assert calls == [
            "tree",
            "languages/Go",
            "languages/Python",
            "languages/Shell",
            "permissions",
        ]

    def test_only_the_files_the_tree_holds_are_asked_for_and_in_gate_order(self, monkeypatch):
        files = dict.fromkeys(
            [
                ".golangci.yml",
                "ruff.toml",
                ".markdownlint-cli2.yaml",
                "eslint.config.base.mjs",
                ".lintstagedrc",
                ".husky/pre-commit",
                ".github/workflows/ai-attributions.yml",
                "tests/container/stock",
            ],
            "{}",
        )
        files["ruff.toml"] = ""
        _, calls = self.run(monkeypatch, files, workflows=("ai-attributions.yml",))
        assert [call for call in calls if not call.startswith("languages/")] == [
            "tree",
            ".golangci.yml",
            "ruff.toml",
            ".markdownlint-cli2.yaml",
            "eslint.config.base.mjs",
            ".lintstagedrc",
            ".husky/pre-commit",
            ".github/workflows/ai-attributions.yml",
            "workflows/",
            # Asked for again by the listing, and answered from the cache in gh().
            ".github/workflows/ai-attributions.yml",
            "tests/container/stock",
            "permissions",
        ]

    @pytest.mark.parametrize(
        ("repo", "canonical", "drift"),
        [
            ("andornaut/demo", True, False),
            ("andornaut/demo", False, True),
            ("andornaut/game-kit", False, True),
        ],
    )
    def test_stock_helper_matches_canon_in_every_repository(self, monkeypatch, repo, canonical, drift):
        path = "tests/container/stock"
        canon = (cd.CANON / "container" / "stock").read_text()
        text = canon if canonical else canon.replace('--cpus "${cpus}"', "--cpus 4")
        found, _ = self.run(monkeypatch, {path: text}, repo=repo)
        differences = [diff for label, diff in found if label == path]
        assert bool(differences) is drift
        if drift:
            assert "--cpus 4" in differences[0]

    def test_a_repository_matching_canon_reports_nothing_and_tallies_its_actions(self, monkeypatch):
        canon = Path(__file__).parent / "configs"
        uses = {}
        found, calls = self.run(
            monkeypatch,
            {
                ".markdownlint-cli2.yaml": (canon / "markdown" / "markdownlint-cli2.yaml").read_text(),
                ".github/workflows/ai-attributions.yml": (canon / "attributions" / "ai-attributions.yml").read_text(),
                ".github/workflows/test.yml": SOUND.replace(
                    "      - uses: actions/checkout@v7.0.1\n",
                    "      - uses: actions/checkout@v7.0.1\n" + CANONICAL_STEPS + "\n",
                ),
                ".github/dependabot.yml": dependabot(("github-actions", "/")),
            },
            languages=("Shell",),
            workflows=("test.yml",),
            uses=uses,
        )
        assert found == []
        assert sorted(uses) == [
            "DavidAnson/markdownlint-cli2-action",
            "actions/checkout",
            "ludeeus/action-shellcheck",
        ]
        # The shell lookup is never made: a workflow carrying the step answers it.
        assert "languages/Shell" not in calls

    def test_a_repository_that_drifted_and_a_gate_it_never_added_are_reported_in_order(self, monkeypatch):
        canon = (Path(__file__).parent / "configs" / "markdown" / "markdownlint-cli2.yaml").read_text()
        found, _ = self.run(
            monkeypatch,
            {".markdownlint-cli2.yaml": canon.replace("MD013: false", "MD013: true")},
            languages=("Go",),
        )
        assert [label for label, _ in found] == [
            ".markdownlint-cli2.yaml",
            ".golangci.yml",
            ".github/workflows/ai-attributions.yml",
            "markdownlint step",
        ]
        assert "MD013" in found[0][1]
        assert found[1][1] == "no go config, and GitHub reports Go"

    def test_a_workflow_that_drifted_is_reported_against_its_own_name(self, monkeypatch):
        drifted = SOUND.replace("permissions:\n  contents: read\n", "").replace(
            "      - uses: actions/checkout@v7.0.1\n",
            "      - uses: actions/checkout@v7.0.1\n" + CANONICAL_STEPS.replace('globs: ""', 'globs: "**/*.md"') + "\n",
        )
        found, _ = self.run(monkeypatch, {".github/workflows/build.yml": drifted}, workflows=("build.yml",))
        labels = [label for label, _ in found]
        assert "workflow shape (build.yml)" in labels
        assert "markdownlint step (build.yml)" in labels

    def test_a_file_gone_between_the_tree_and_its_read_ends_the_run_as_incomplete(self, monkeypatch, capsys):
        patches, _ = repository({"Dockerfile": None})
        for name, value in patches.items():
            monkeypatch.setattr(cd, name, value)
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--repo", "demo"])
        assert cd.main() == 2
        assert "Dockerfile is in the file tree but could not be read" in capsys.readouterr().err

    def test_the_tree_and_the_token_settings_are_checked(self, monkeypatch):
        patches, _ = repository({"go.mod": ""}, permissions={**READ_ONLY, "default_workflow_permissions": "write"})
        for name, value in patches.items():
            monkeypatch.setattr(cd, name, value)
        unread = []
        found = dict(cd.check("demo", unread=unread))
        assert found[".github/dependabot.yml"] == "no gomod entry for / (go.mod)"
        assert "default_workflow_permissions" in found["default token permissions"]
        assert unread == []

    def test_a_repository_whose_token_settings_cannot_be_read_is_named_not_passed(self, monkeypatch):
        patches, _ = repository({}, permissions=None)
        for name, value in patches.items():
            monkeypatch.setattr(cd, name, value)
        unread = []
        found = cd.check("demo", unread=unread)
        assert "default token permissions" not in dict(found)
        assert unread == ["demo"]

    def test_a_workflow_listed_but_no_longer_there_is_skipped_rather_than_fatal(self, monkeypatch):
        # In the tree and the listing, and then a 404: a push between the calls.
        patches, calls = repository({}, workflows=("gone.yml",))
        for name, value in patches.items():
            monkeypatch.setattr(cd, name, value)
        found = cd.check("demo")
        assert ".github/workflows/gone.yml" in calls
        assert not any("gone.yml" in label for label, _ in found)


class TestDockerSetupStep:
    def test_an_equivalent_sha_pin_matches_the_canonical_step(self, monkeypatch):
        sha = "a" * 40
        run = run_returning(StubResult(stdout=sha))
        monkeypatch.setattr(cd.subprocess, "run", run)
        step = (cd.CANON / "container" / "docker-setup-step.yml").read_text().replace("v5.8.0", sha)
        text = "permissions: {}\n# A fifteen minute job has hung rather than run slowly.\njobs:\n"
        text += "  test:\n    timeout-minutes: 15\n    runs-on: ubuntu-latest\n    steps:\n"
        text += "\n".join("      " + line for line in step.splitlines()) + "\n"
        found, _ = cd.workflow_findings("test.yml", text, cd.action_release_commit)
        assert found == []
        assert run.calls == [["gh", "api", "repos/docker/setup-docker-action/commits/v5.8.0", "--jq", ".sha"]]

    def test_a_present_docker_setup_step_matches_its_engine_pin(self):
        step = (cd.CANON / "container" / "docker-setup-step.yml").read_text()
        text = TestWorkflowFindings.with_steps("\n".join("      " + line for line in step.splitlines()))
        found, stepped = cd.workflow_findings("test.yml", text)
        assert found == []
        assert stepped == {"setup-docker-action"}

    def test_a_correct_first_bootstrap_cannot_hide_a_later_job_engine_mismatch(self):
        step = (cd.CANON / "container" / "docker-setup-step.yml").read_text()
        text = TestWorkflowFindings.with_steps("\n".join("      " + line for line in step.splitlines()))
        later = step.replace(yaml.safe_load(step)[0]["with"]["version"], "v28.1.0")
        text += "\n  release:\n    timeout-minutes: 15\n    runs-on: ubuntu-latest\n    steps:\n"
        text += "\n".join("      " + line for line in later.splitlines()) + "\n"
        found, _ = cd.workflow_findings("test.yml", text)
        assert [label for label, _ in found] == ["Docker setup step (test.yml: release, step 1)"]


class TestNativeFormattingHooks:
    @staticmethod
    def run(monkeypatch, formatter="prettier --write --ignore-unknown", hook="npx lint-staged --concurrent false\n"):
        files = {".lintstagedrc": json.dumps({"*": formatter}), ".husky/pre-commit": hook}

        def forbidden(*args, **kwargs):
            raise AssertionError("formatting hook comparison must not query Git trees or blobs")

        monkeypatch.setattr(cd.subprocess, "run", forbidden)
        return TestCheck.run(monkeypatch, files)

    def test_native_automatic_formatting_keeps_its_canonical_commands_without_extra_api_reads(self, monkeypatch):
        found, calls = self.run(monkeypatch)
        assert not any(label in {".lintstagedrc", ".husky/pre-commit"} for label, _ in found)
        assert ".lintstagedrc" in calls
        assert ".husky/pre-commit" in calls
        assert "Makefile" not in calls
        # The repository holds no container file, so the tree rules each one out.
        assert [path for path in calls if path.startswith("tests/container/")] == []

    @pytest.mark.parametrize(
        ("formatter", "hook", "labels"),
        [
            (
                "./tests/container/staged prettier --write --ignore-unknown",
                "./tests/container/staged orchestrate\n",
                [".lintstagedrc", ".husky/pre-commit"],
            ),
            ("prettier --write --ignore-unknown", "make staged\n", [".husky/pre-commit"]),
            ("prettier --write", "npx lint-staged --concurrent false\n", [".lintstagedrc"]),
        ],
    )
    def test_retired_wrappers_and_changed_formatter_arguments_remain_visible_drift(
        self,
        monkeypatch,
        formatter,
        hook,
        labels,
    ):
        found, _ = self.run(monkeypatch, formatter, hook)
        assert [label for label, _ in found if label in {".lintstagedrc", ".husky/pre-commit"}] == labels


class TestNativeLintDeclarations:
    def test_direct_native_steps_need_no_repository_profile(self, monkeypatch):
        def unexpected(*args):
            raise AssertionError("direct declarations need no extra fetch")

        monkeypatch.setattr(cd, "fetch", unexpected)
        workflow = TestWorkflowFindings.with_steps(
            "      - run: |\n          shellcheck scripts/*.sh\n          markdownlint-cli2"
        )
        assert cd.native_steps("example", {"test.yml": workflow}) == {
            "action-shellcheck",
            "markdownlint-cli2-action",
        }

    def test_custom_make_checks_find_the_project_lint_commands(self, monkeypatch):
        files = {"tests/container/check": "shellcheck scripts/*.sh\nmarkdownlint-cli2\n"}

        def fetch(repo, path):
            return base64.b64encode(files[path].encode()).decode() if path in files else None

        monkeypatch.setattr(cd, "fetch", fetch)
        workflow = TestWorkflowFindings.with_steps("      - run: make check")
        assert cd.native_steps("example", {"test.yml": workflow}) == {
            "action-shellcheck",
            "markdownlint-cli2-action",
        }

    def test_matrix_make_targets_discover_the_configured_linter(self, monkeypatch):
        def fetch(repo, path):
            if path == "tests/container/Dockerfile":
                return base64.b64encode(
                    b"COPY --from=koalaman/shellcheck:v0.11.0 /bin/shellcheck /bin/shellcheck"
                ).decode()
            return None

        monkeypatch.setattr(cd, "fetch", fetch)
        workflow = TestWorkflowFindings.with_steps("      - run: make ${{ matrix.targets }}")
        assert cd.native_steps("example", {"test.yml": workflow}) == {"action-shellcheck"}

    def test_npm_lint_reads_the_called_scripts_without_crediting_unused_scripts(self, monkeypatch):
        calls = []

        def fetch(repo, path):
            calls.append(path)
            assert path == "package.json"
            manifest = {
                "scripts": {
                    "lint": "npm run lint:shell",
                    "lint:shell": "shellcheck scripts/*.sh && npm run lint",
                    "unused": "markdownlint-cli2",
                },
            }
            return base64.b64encode(json.dumps(manifest).encode()).decode()

        monkeypatch.setattr(cd, "fetch", fetch)
        workflow = TestWorkflowFindings.with_steps("      - run: npm run lint")
        assert cd.native_steps("example", {"test.yml": workflow}) == {"action-shellcheck"}
        assert calls == ["package.json"]
