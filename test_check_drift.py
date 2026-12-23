#!/usr/bin/env python3
"""Unit tests for check-drift.py: check() and main()."""

import base64
import json
from pathlib import Path

import pytest
import yaml

from drift import configs, github, inventory
from test_support import CANONICAL_STEPS, READ_ONLY, SOUND, cd, dependabot_yml, raising, repository, run_check


def checking(answers):
    """A check() stand-in answering per repository; an exception value is raised instead."""

    def check(repo, uses=None, unread=None):
        answer = answers[repo]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return check


class TestMain:
    """The exit code is the whole answer: 2 says the sweep did not finish, 1 says it found drift."""

    @pytest.fixture(autouse=True)
    def _sweep_every_repository(self, monkeypatch):
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--all-remote"])

    def test_a_sweep_that_fails_part_way_prints_none_of_what_it_found(self, monkeypatch, capsys):
        monkeypatch.setattr(inventory, "repositories", lambda: ["first", "second"])
        monkeypatch.setattr(
            cd,
            "check",
            checking({"first": [("ruff.toml", "drifted")], "second": github.GhError("rate limited")}),
        )
        assert cd.main() == 2
        assert capsys.readouterr().out == ""

    def test_a_clean_sweep_exits_0_and_counts_what_it_read(self, monkeypatch, capsys):
        monkeypatch.setattr(inventory, "repositories", lambda: ["gog", "mrs"])
        monkeypatch.setattr(cd, "check", checking({"gog": [], "mrs": []}))
        assert cd.main() == 0
        assert "2 repositories checked, no drift." in capsys.readouterr().out

    def test_an_unreadable_file_is_one_repositorys_finding_and_the_sweep_goes_on(self, monkeypatch, capsys):
        monkeypatch.setattr(inventory, "repositories", lambda: ["broken", "sound"])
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
        monkeypatch.setattr(inventory, "repositories", lambda: ["gog", "mrs"])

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
        monkeypatch.setattr(inventory, "repositories", lambda: ["andornaut/andornaut", "andornaut/gog"])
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
        monkeypatch.setattr(inventory, "repositories", raising(AssertionError("the listing must not be asked for")))
        seen = []

        def check(repo, uses=None, unread=None):
            seen.append((repo, uses))
            return []

        monkeypatch.setattr(cd, "check", check)
        assert cd.main() == 0
        assert seen == [(expected, None)]


class TestTokenSettings:
    @pytest.mark.parametrize(("rows", "code"), [([], 0), ([("ruff.toml", "drifted")], 1)])
    def test_the_repositories_not_read_are_named_whatever_the_result(self, monkeypatch, capsys, rows, code):
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--all-remote"])
        monkeypatch.setattr(inventory, "repositories", lambda: ["a/one", "a/two"])

        def check(repo, uses=None, unread=None):
            unread.append(repo)
            return rows

        monkeypatch.setattr(cd, "check", check)
        assert cd.main() == code
        out = capsys.readouterr().out
        assert "Not checked: default token permissions" in out
        assert "a/one, a/two" in out


class TestCheck:
    """What one repository is asked for, and what comes back."""

    run = staticmethod(run_check)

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
        assert configs.expects_formatting_hooks(base64.b64encode(b"{").decode())

    def test_a_repository_with_none_of_it_is_asked_for_each_gate_in_turn(self, monkeypatch):
        found, calls = self.run(monkeypatch, {})
        assert found == [
            (".markdownlint-cli2.yaml", "no markdownlint config, and every repository here holds Markdown"),
            (".github/workflows/ai-attributions.yml", "no attributions workflow"),
            (
                "markdownlint step",
                "no markdownlint step in any workflow, and every repository here holds Markdown",
            ),
            ("Prettier check", "CI does not run prettier --check . in this repository"),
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
        canon = (configs.CANON / "container" / "stock").read_text()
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
                    "      - uses: actions/checkout@v7.0.1\n"
                    + CANONICAL_STEPS
                    + "\n      - run: npx prettier --check .\n",
                ),
                ".github/dependabot.yml": dependabot_yml(("github-actions", "/")),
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
            "Prettier check",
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
            monkeypatch.setattr(github, name, value)
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--repo", "demo"])
        assert cd.main() == 2
        assert "Dockerfile is in the file tree but could not be read" in capsys.readouterr().err

    def test_the_tree_and_the_token_settings_are_checked(self, monkeypatch):
        patches, _ = repository({"go.mod": ""}, permissions={**READ_ONLY, "default_workflow_permissions": "write"})
        for name, value in patches.items():
            monkeypatch.setattr(github, name, value)
        unread = []
        found = dict(cd.check("demo", unread=unread))
        assert found[".github/dependabot.yml"] == "no gomod entry for / (go.mod)"
        assert "default_workflow_permissions" in found["default token permissions"]
        assert unread == []

    def test_a_repository_whose_token_settings_cannot_be_read_is_named_not_passed(self, monkeypatch):
        patches, _ = repository({}, permissions=None)
        for name, value in patches.items():
            monkeypatch.setattr(github, name, value)
        unread = []
        found = cd.check("demo", unread=unread)
        assert "default token permissions" not in dict(found)
        assert unread == ["demo"]

    def test_a_workflow_listed_but_no_longer_there_is_skipped_rather_than_fatal(self, monkeypatch):
        # In the tree and the listing, and then a 404: a push between the calls.
        patches, calls = repository({}, workflows=("gone.yml",))
        for name, value in patches.items():
            monkeypatch.setattr(github, name, value)
        found = cd.check("demo")
        assert ".github/workflows/gone.yml" in calls
        assert not any("gone.yml" in label for label, _ in found)


class TestNativeFormattingHooks:
    @staticmethod
    def run(monkeypatch, formatter="prettier --write --ignore-unknown", hook="npx lint-staged --concurrent false\n"):
        files = {".lintstagedrc": json.dumps({"*": formatter}), ".husky/pre-commit": hook}

        def forbidden(*args, **kwargs):
            raise AssertionError("formatting hook comparison must not query Git trees or blobs")

        monkeypatch.setattr(github.subprocess, "run", forbidden)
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
