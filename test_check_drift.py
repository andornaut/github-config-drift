#!/usr/bin/env python3
"""Unit tests for check-drift.py's repository checks and CLI."""

import base64
import json
import runpy
from pathlib import Path

import pytest

from drift import configs, github, inventory
from test_support import (
    CANONICAL_STEPS,
    DIRECT_CONTAINER_ROUTE,
    GAME_KIT_LOOP,
    READ_ONLY,
    SCRATCH_CONTAINER_ROUTE,
    SOUND,
    cd,
    dependabot_yml,
    raising,
    repository,
    run_check,
    workflow_run,
)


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

    def test_a_content_error_is_one_repositorys_path_aware_finding_and_the_sweep_goes_on(self, monkeypatch, capsys):
        monkeypatch.setattr(inventory, "repositories", lambda: ["broken", "sound"])
        error = github.ContentError(".github/workflows/test.yml", "YAMLError: bad")
        monkeypatch.setattr(
            cd,
            "check",
            checking({"broken": error, "sound": [("ruff.toml", "drifted")]}),
        )
        assert cd.main() == 1
        out = capsys.readouterr().out
        assert "broken: .github/workflows/test.yml" in out
        assert "YAMLError: bad" in out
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


class TestContentBoundaries:
    @staticmethod
    def install_repository(monkeypatch, files, workflows=(), malformed_permissions=False):
        real_permissions = github.workflow_permissions
        patches, _ = repository(files, workflows=workflows)
        for name, value in patches.items():
            monkeypatch.setattr(github, name, value)
        if malformed_permissions:
            content_gh = patches["gh"]

            def gh(*args, **kwargs):
                if args[1].endswith("/actions/permissions/workflow"):
                    return "{"
                return content_gh(*args, **kwargs)

            monkeypatch.setattr(github, "gh", gh)
            monkeypatch.setattr(github, "workflow_permissions", real_permissions)

    @pytest.mark.parametrize(
        ("path", "text", "cause"),
        [
            (".github/workflows/test.yml", "[]", "expected a mapping"),
            (".lintstagedrc", "{", "JSONDecodeError"),
            (".lintstagedrc", "[]", "expected a mapping"),
        ],
    )
    def test_repository_content_names_its_path_and_later_repositories_run(self, monkeypatch, capsys, path, text, cause):
        real_check = cd.check
        seen = []

        def check(repo, uses=None, unread=None):
            seen.append(repo)
            if repo == "broken":
                names = ("test.yml",) if path.startswith(".github/workflows/") else ()
                self.install_repository(monkeypatch, {path: text}, workflows=names)
                return real_check(repo, uses, unread)
            return []

        monkeypatch.setattr(cd, "check", check)
        monkeypatch.setattr(inventory, "repositories", lambda: ["broken", "sound"])
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--all-remote"])

        assert cd.main() == 1
        captured = capsys.readouterr()
        assert f"broken: {path}" in captured.out
        assert cause in captured.out
        assert seen == ["broken", "sound"]
        assert "[2/2] sound" in captured.err

    def test_api_json_suppresses_the_partial_report_and_stops_later_repositories(self, monkeypatch, capsys):
        real_check = cd.check
        seen = []

        def check(repo, uses=None, unread=None):
            seen.append(repo)
            if repo == "first":
                return [("ruff.toml", "drifted")]
            if repo == "broken":
                self.install_repository(monkeypatch, {}, malformed_permissions=True)
                return real_check(repo, uses, unread)
            return []

        monkeypatch.setattr(cd, "check", check)
        monkeypatch.setattr(inventory, "repositories", lambda: ["first", "broken", "later"])
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--all-remote"])

        assert cd.main() == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "invalid workflow permissions for broken" in captured.err
        assert "Expecting property name" in captured.err
        assert seen == ["first", "broken"]


class TestCliBoundary:
    @staticmethod
    def run(monkeypatch, error):
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--source-dir", "unused"])
        monkeypatch.setattr(inventory, "source_checkouts", raising(error))
        runpy.run_path(cd.__file__, run_name="__main__")

    def test_an_unexpected_exception_prints_a_traceback_and_exits_2(self, monkeypatch, capsys):
        with pytest.raises(SystemExit) as caught:
            self.run(monkeypatch, RuntimeError("boom"))

        assert caught.value.code == 2
        error = capsys.readouterr().err
        assert "Traceback (most recent call last)" in error
        assert "RuntimeError: boom" in error

    def test_keyboard_interrupt_propagates_through_the_cli_boundary(self, monkeypatch):
        with pytest.raises(KeyboardInterrupt):
            self.run(monkeypatch, KeyboardInterrupt())

    def test_system_exit_propagates_its_status_through_the_cli_boundary(self, monkeypatch):
        with pytest.raises(SystemExit) as caught:
            self.run(monkeypatch, SystemExit(7))

        assert caught.value.code == 7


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

    def test_an_unreadable_manifest_is_a_path_aware_content_error(self):
        with pytest.raises(github.ContentError) as caught:
            configs.expects_formatting_hooks("demo", base64.b64encode(b"{").decode())
        assert caught.value.path == "package.json"
        assert "JSONDecodeError" in caught.value.cause

    def test_a_repository_with_none_of_it_is_asked_for_each_gate_in_turn(self, monkeypatch):
        found, calls = self.run(monkeypatch, {})
        assert found == [
            (".markdownlint-cli2.yaml", "no markdownlint config, and every repository here holds Markdown"),
            (".github/workflows/ai-attributions.yml", "no attributions workflow"),
            ("Makefile", "no Makefile with a check target and an isolation route"),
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
        ("path", "source"),
        [
            ("tests/container/check", DIRECT_CONTAINER_ROUTE),
            ("tests/container/markdown", SCRATCH_CONTAINER_ROUTE),
        ],
        ids=["direct", "scratch"],
    )
    def test_container_route_manifest_read_follows_discovery(self, monkeypatch, path, source):
        files = {
            "Makefile": "lint:\n\t@true\n",
            path: source,
            "tests/container/package.json": json.dumps({"devDependencies": {"markdownlint-cli2": "0.25.0"}}),
            "tests/container/package-lock.json": "{}",
            ".github/dependabot.yml": dependabot_yml(("npm", "/tests/container"), ("github-actions", "/")),
        }
        workflow = SOUND.replace(
            "      - uses: actions/checkout@v7.0.1\n",
            workflow_run("make lint") + "\n",
        )
        files[".github/workflows/test.yml"] = workflow
        found, calls = self.run(monkeypatch, files, workflows=("test.yml",))
        # The recognized route needs its container pin after discovery. The tree
        # rules out root package.json, so no root content request precedes it.
        assert calls == [
            "tree",
            "languages/Go",
            "languages/Python",
            "workflows/",
            ".github/workflows/test.yml",
            "Makefile",
            path,
            "tests/container/package.json",
            ".github/dependabot.yml",
            "permissions",
        ]
        assert not any(label == "markdownlint step" for label, _ in found)

    def test_raw_gates_do_not_hide_a_later_quoted_root_route(self, monkeypatch):
        canon = Path(__file__).parent / "configs"
        manifest = json.dumps(
            {
                "scripts": {
                    "lint:types": "shellcheck scripts/*.sh",
                    "lint:node": "prettier --check .",
                    "lint:markdown": "markdownlint-cli2",
                },
                "devDependencies": {"markdownlint-cli2": "0.25.0"},
            }
        )
        files = {
            ".lintstagedrc": (canon / "javascript" / "lintstagedrc").read_text(),
            ".husky/pre-commit": (canon / "javascript" / "husky-pre-commit").read_text(),
            ".github/dependabot.yml": dependabot_yml(("npm", "/"), ("github-actions", "/")),
            "package.json": manifest,
            "Makefile": "lint:\n\t@true\n",
            "scripts/check-local.ts": "shellcheck scripts/*.sh\nmarkdownlint-cli2\nprettier --check .\n",
            "scripts/container-check.ts": GAME_KIT_LOOP,
            "scripts/check-source.ts": "throw new Error('later route file');\n",
        }
        workflow = SOUND.replace(
            "      - uses: actions/checkout@v7.0.1\n",
            workflow_run("shellcheck scripts/*.sh\nmarkdownlint-cli2\nprettier --check .\nmake lint") + "\n",
        )
        files[".github/workflows/test.yml"] = workflow
        found, calls = self.run(monkeypatch, files, repo="andornaut/game-kit", workflows=("test.yml",))
        assert calls == [
            "tree",
            "languages/Go",
            "languages/Python",
            ".lintstagedrc",
            ".husky/pre-commit",
            "workflows/",
            ".github/workflows/test.yml",
            "Makefile",
            "scripts/check-local.ts",
            "scripts/container-check.ts",
            "package.json",
            "scripts/check-source.ts",
            ".github/dependabot.yml",
            "permissions",
        ]
        assert calls.count("package.json") == 1
        assert not any(label == "markdownlint step" for label, _ in found)

    def test_an_unpinned_container_route_does_not_hide_a_later_pinned_root_route(self, monkeypatch):
        canon = Path(__file__).parent / "configs"
        manifest = json.dumps(
            {
                "scripts": {
                    "lint:types": "shellcheck scripts/*.sh",
                    "lint:node": "prettier --check .",
                    "lint:markdown": "markdownlint-cli2",
                },
                "devDependencies": {"markdownlint-cli2": "0.25.0"},
            }
        )
        files = {
            ".lintstagedrc": (canon / "javascript" / "lintstagedrc").read_text(),
            ".husky/pre-commit": (canon / "javascript" / "husky-pre-commit").read_text(),
            ".github/dependabot.yml": dependabot_yml(
                ("npm", "/"), ("npm", "/tests/container"), ("github-actions", "/")
            ),
            "package.json": manifest,
            "tests/container/package.json": json.dumps({"devDependencies": {}}),
            "tests/container/package-lock.json": "{}",
            "Makefile": "lint:\n\t@true\n",
            "tests/container/check": DIRECT_CONTAINER_ROUTE,
            "scripts/container-check.ts": GAME_KIT_LOOP,
        }
        workflow = SOUND.replace(
            "      - uses: actions/checkout@v7.0.1\n",
            workflow_run("make lint") + "\n",
        )
        files[".github/workflows/test.yml"] = workflow
        found, calls = self.run(monkeypatch, files, repo="andornaut/game-kit", workflows=("test.yml",))
        assert calls == [
            "tree",
            "languages/Go",
            "languages/Python",
            ".lintstagedrc",
            ".husky/pre-commit",
            "workflows/",
            ".github/workflows/test.yml",
            "Makefile",
            "tests/container/check",
            "scripts/container-check.ts",
            "package.json",
            "tests/container/package.json",
            ".github/dependabot.yml",
            "permissions",
        ]
        assert not any(label == "markdownlint step" for label, _ in found)

    def test_listed_route_reuses_root_and_reads_later_files_for_route_completeness(self, monkeypatch):
        canon = Path(__file__).parent / "configs"
        manifest = json.dumps(
            {
                "scripts": {
                    "lint:types": "shellcheck scripts/*.sh",
                    "lint:node": "prettier --check .",
                    "lint:markdown": "markdownlint-cli2",
                },
                "devDependencies": {"markdownlint-cli2": "0.25.0"},
            }
        )
        files = {
            ".lintstagedrc": (canon / "javascript" / "lintstagedrc").read_text(),
            ".husky/pre-commit": (canon / "javascript" / "husky-pre-commit").read_text(),
            ".github/dependabot.yml": dependabot_yml(("npm", "/"), ("github-actions", "/")),
            "package.json": manifest,
            "Makefile": "lint:\n\t@true\n",
            "scripts/check-local.ts": 'import "./container-check.ts";\nconst stock = "tests/container/stock";\n',
            "scripts/container-check.ts": GAME_KIT_LOOP,
            "scripts/check-source.ts": "throw new Error('must not be read');\n",
        }
        workflow = SOUND.replace(
            "      - uses: actions/checkout@v7.0.1\n",
            workflow_run("make lint") + "\n",
        )
        files[".github/workflows/test.yml"] = workflow
        found, calls = self.run(monkeypatch, files, repo="andornaut/game-kit", workflows=("test.yml",))
        # The loop reads root scripts during discovery. That document is reused
        # for pin evaluation. Later files are still read because their routes
        # may be the pinned alternative when the first route is unpinned.
        assert calls == [
            "tree",
            "languages/Go",
            "languages/Python",
            ".lintstagedrc",
            ".husky/pre-commit",
            "workflows/",
            ".github/workflows/test.yml",
            "Makefile",
            "scripts/check-local.ts",
            "scripts/container-check.ts",
            "package.json",
            "scripts/check-source.ts",
            ".github/dependabot.yml",
            "permissions",
        ]
        assert calls.count("package.json") == 1
        assert "scripts/check-source.ts" in calls
        assert not any(label in {"markdownlint step", "Prettier check"} for label, _ in found)

    def test_root_pin_duplicate_read_stays_at_the_existing_pin_position(self, monkeypatch):
        canon = Path(__file__).parent / "configs"
        manifest = json.dumps({"devDependencies": {"markdownlint-cli2": "0.25.0"}})
        files = {
            ".lintstagedrc": (canon / "javascript" / "lintstagedrc").read_text(),
            ".husky/pre-commit": (canon / "javascript" / "husky-pre-commit").read_text(),
            ".github/dependabot.yml": dependabot_yml(("npm", "/"), ("npm", "/tests/container")),
            "package.json": manifest,
            "tests/container/package.json": manifest,
        }
        found, calls = self.run(monkeypatch, files)
        # Root is read at the existing pin position. The immediately following
        # container read is duplicate evaluation triggered by that root pin.
        assert calls == [
            "tree",
            "languages/Go",
            "languages/Python",
            ".lintstagedrc",
            ".husky/pre-commit",
            "languages/Shell",
            "package.json",
            "tests/container/package.json",
            ".github/dependabot.yml",
            "permissions",
        ]
        assert (
            "markdownlint step",
            "root package.json and tests/container/package.json both pin markdownlint-cli2",
        ) in found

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

    @pytest.mark.parametrize(
        ("repo", "mutation", "drift"),
        [
            ("andornaut/pi-roam-pi-sync", "exact", False),
            ("andornaut/pi-roam-pi-sync", "duplicate", True),
            ("andornaut/pi-roam-pi-sync", "deletion", True),
            ("andornaut/pi-roam-pi-sync", "changed", True),
            ("andornaut/pi-roam-pi-sync", "crlf", True),
            ("andornaut/pi-roam-pi-sync", "unterminated", True),
            ("andornaut/pi-roam-pi-sync", "other", True),
            ("andornaut/demo", "exact", True),
        ],
    )
    def test_stock_helper_allows_only_the_named_credential_addition(self, monkeypatch, repo, mutation, drift):
        path = "tests/container/stock"
        canon = (configs.CANON / "container" / "stock").read_text()
        addition = "        auth.json|*/auth.json|mcp-auth.json|*/mcp-auth.json) return 0 ;;\n"
        anchor = (
            "        credentials|credentials.*|*/credentials|*/credentials.*|"
            "*.pem|*.key|*.crt|*.cer|*.p12|*.pfx|*.age|*.gpg|*.sops.*) return 0 ;;\n"
        )
        added = canon.replace(anchor, anchor + addition, 1)
        texts = {
            "exact": added,
            "duplicate": canon.replace(anchor, anchor + addition * 2, 1),
            "deletion": added.replace(anchor, "", 1),
            "changed": canon.replace(anchor, anchor + addition.replace("return 0", "return 1"), 1),
            "crlf": canon.replace(anchor, anchor + addition.replace("\n", "\r\n"), 1),
            "unterminated": canon.replace(anchor, anchor + addition[:-1], 1),
            "other": added.replace('--cpus "${cpus}"', "--cpus 4", 1),
        }
        found, _ = self.run(monkeypatch, {path: texts[mutation]}, repo=repo)
        differences = [diff for label, diff in found if label == path]
        assert bool(differences) is drift

    def test_a_repository_matching_canon_reports_nothing_and_tallies_its_actions(self, monkeypatch):
        canon = Path(__file__).parent / "configs"
        uses = {}
        manifest = json.dumps(
            {
                "scripts": {
                    "lint:shell": 'cd "$INIT_CWD" && shellcheck scripts/*.sh',
                    "lint:node": 'cd "$INIT_CWD" && prettier --check .',
                    "lint:markdown": 'cd "$INIT_CWD" && markdownlint-cli2',
                },
                "devDependencies": {"markdownlint-cli2": "0.24.2", "prettier": "3.10.3"},
            }
        )
        route = (
            "npm ci --prefix tests/container --ignore-scripts\n"
            "npm --prefix tests/container run lint:shell\n"
            "npm --prefix tests/container run lint:node\n"
            "npm --prefix tests/container run lint:markdown\n"
        )
        found, calls = self.run(
            monkeypatch,
            {
                ".markdownlint-cli2.yaml": (canon / "markdown" / "markdownlint-cli2.yaml").read_text(),
                ".github/workflows/ai-attributions.yml": (canon / "attributions" / "ai-attributions.yml").read_text(),
                ".github/workflows/test.yml": SOUND.replace(
                    "      - uses: actions/checkout@v7.0.1\n",
                    "      - uses: actions/checkout@v7.0.1\n      - run: make lint\n",
                ),
                ".github/dependabot.yml": dependabot_yml(("npm", "/tests/container"), ("github-actions", "/")),
                "Makefile": "check lint test:\n\t@./tests/container/check-stock $@\n",
                "tests/container/check-stock": route,
                "tests/container/package.json": manifest,
                "tests/container/package-lock.json": "{}",
            },
            languages=("Shell",),
            workflows=("test.yml",),
            uses=uses,
        )
        assert found == []
        assert sorted(uses) == ["actions/checkout"]
        # The shell lookup is never made: the compliant native route answers it.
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
            "Makefile",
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
