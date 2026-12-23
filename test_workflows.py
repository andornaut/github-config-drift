"""Unit tests for drift/workflows.py."""

import base64
import json
from pathlib import Path

import pytest
import yaml

from drift import configs, github, workflows
from test_support import CANONICAL_STEPS, READ_ONLY, SOUND, StubResult, run_returning


class TestWorkflowShape:
    """Properties every workflow here holds, whose loss the workflow itself survives."""

    def test_a_cap_other_than_fifteen_may_reword_its_comment(self):
        theirs = SOUND.replace("timeout-minutes: 15", "timeout-minutes: 30")
        theirs = theirs.replace("going at fifteen", "going at thirty")
        assert workflows.workflow_shape(theirs) == []

    def test_a_cap_may_be_named_numerically_in_its_rationale(self):
        theirs = SOUND.replace("timeout-minutes: 15", "timeout-minutes: 30")
        theirs = theirs.replace("going at fifteen", "going at 30 minutes")
        assert workflows.workflow_shape(theirs) == []

    @pytest.mark.parametrize("number", [130, 300])
    def test_a_numeric_cap_must_be_a_whole_number(self, number):
        theirs = SOUND.replace("timeout-minutes: 15", "timeout-minutes: 30")
        theirs = theirs.replace("going at fifteen", f"going at {number} minutes")
        assert workflows.workflow_shape(theirs) == ["the rationale comment does not name the 30 minute cap"]

    def test_a_comment_naming_a_cap_the_file_no_longer_declares_is_reported(self):
        theirs = SOUND.replace("timeout-minutes: 15", "timeout-minutes: 30")
        assert workflows.workflow_shape(theirs) == ["the rationale comment does not name the 30 minute cap"]

    def test_the_sentinel_in_a_run_block_does_not_stand_in_for_a_comment(self):
        theirs = "\n".join(line for line in SOUND.splitlines() if not line.strip().startswith("#"))
        theirs += '\n      - run: echo "has hung rather than failed"\n'
        assert workflows.workflow_shape(theirs) == ["declares timeout-minutes with no rationale comment"]

    def test_a_called_workflow_needs_no_timeout_of_its_own(self):
        theirs = SOUND.replace("    runs-on: ubuntu-latest\n", "    uses: ./.github/workflows/other.yml\n")
        theirs = theirs.replace("    timeout-minutes: 15\n", "")
        assert "declares no timeout-minutes" not in " ".join(workflows.workflow_shape(theirs))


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
        assert workflows.workflow_step(STEPPED, "action-shellcheck") == {
            "uses": "ludeeus/action-shellcheck@2.0.0",
            "with": {"severity": "error"},
        }

    def test_an_action_no_job_runs_is_absent(self):
        assert workflows.workflow_step(STEPPED, "markdownlint-cli2-action") is None

    def test_a_workflow_declaring_no_jobs_is_absent(self):
        assert workflows.workflow_step("name: Test\n", "action-shellcheck") is None

    def test_a_document_that_is_not_a_mapping_is_absent(self):
        assert workflows.workflow_step("just a string", "action-shellcheck") is None


class TestPinning:
    """One version per action, unless following a loose ref is the point."""

    def test_one_version_everywhere_reports_nothing(self):
        assert workflows.pinning({"actions/checkout": {"v7.0.1": ["gog", "mrs"]}}) == []

    def test_two_versions_across_repositories_is_reported(self):
        found = workflows.pinning({"actions/checkout": {"v7.0.1": ["gog"], "v6.0.0": ["mrs"]}})
        assert len(found) == 1
        assert "2 versions" in found[0][1]

    def test_the_operators_own_action_at_a_major_tag_is_deliberate(self):
        assert workflows.pinning({"andornaut/ai-attributions": {"v1": ["gog", "mrs"]}}) == []

    def test_a_major_tag_on_someone_elses_action_is_still_loose(self):
        found = workflows.pinning({"someone/else": {"v1": ["gog"]}})
        assert len(found) == 1
        assert "not a release" in found[0][1]

    def test_rust_toolchain_may_carry_a_channel_and_a_floor(self):
        assert workflows.pinning({workflows.TOOLCHAIN: {"stable": ["filectrl"], "1.97": ["filectrl"]}}) == []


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
        assert workflows.actions_used(text) == expected


class TestPinningRefinements:
    """The exemptions are for the refs that are deliberate, not for the action."""

    def test_a_commit_pin_is_the_strictest_pin_not_a_loose_one(self):
        assert workflows.pinning({"actions/checkout": {"a" * 40: ["gog"]}}) == []

    def test_a_release_and_its_commit_are_one_version(self, monkeypatch):
        sha = "a" * 40
        run = run_returning(StubResult(stdout=sha + "\n"))
        monkeypatch.setattr(github.subprocess, "run", run)
        versions = {"v7.0.1": ["gog"], sha: ["delivery-kit"]}
        assert workflows.pinning({"owner/action/subpath": versions}) == []
        assert run.calls == [["gh", "api", "repos/owner/action/commits/v7.0.1", "--jq", ".sha"]]

    def test_a_release_and_another_commit_are_still_drift(self, monkeypatch):
        monkeypatch.setattr(github.subprocess, "run", run_returning(StubResult(stdout="a" * 40)))
        versions = {"v7.0.1": ["gog"], "b" * 40: ["delivery-kit"]}
        assert "2 versions" in workflows.pinning({"owner/action": versions})[0][1]

    def test_the_toolchain_at_a_branch_is_still_reported(self):
        found = workflows.pinning({workflows.TOOLCHAIN: {"master": ["filectrl"]}})
        assert len(found) == 1
        assert "not a release" in found[0][1]

    def test_two_declared_floors_and_no_channel_is_reported(self):
        found = workflows.pinning({workflows.TOOLCHAIN: {"1.90": ["filectrl"], "1.97": ["other"]}})
        assert len(found) == 1
        assert "2 versions" in found[0][1]

    def test_two_channels_is_reported(self):
        found = workflows.pinning({workflows.TOOLCHAIN: {"beta": ["a"], "nightly": ["b"]}})
        assert len(found) == 1
        assert "2 versions" in found[0][1]

    def test_a_dated_channel_is_documented_usage(self):
        assert workflows.pinning({workflows.TOOLCHAIN: {"nightly-2026-01-01": ["filectrl"]}}) == []

    def test_the_majority_is_counted_rather_than_listed(self):
        many = {"some/action": {"main": [f"repo{n}" for n in range(9)]}}
        found = workflows.pinning(many)
        assert "9 repositories" in found[0][1]
        assert "repo0" not in found[0][1]

    def test_a_few_carriers_are_still_named(self):
        found = workflows.pinning({"some/action": {"main": ["gog", "mrs"]}})
        assert "gog, mrs" in found[0][1]


class TestTokenSettings:
    def test_the_read_only_settings_report_nothing(self):
        assert workflows.permission_findings(READ_ONLY) == []

    @pytest.mark.parametrize(
        ("key", "value"), [("default_workflow_permissions", "write"), ("can_approve_pull_request_reviews", True)]
    )
    def test_each_looser_setting_is_reported(self, key, value):
        [(_, body)] = workflows.permission_findings({**READ_ONLY, key: value})
        assert body.startswith(f"{key} is {json.dumps(value)}")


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
        assert workflows.step_finding(configs.SHELL_LOCAL, "ShellCheck step", self.canon_step(), theirs) is None

    def test_a_difference_in_a_shared_key_is_reported_against_the_label(self):
        theirs = self.canon_step()
        theirs["with"]["version"] = "v0.10.0"
        label, diff = workflows.step_finding(configs.SHELL_LOCAL, "ShellCheck step", self.canon_step(), theirs)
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
        found, _ = workflows.workflow_findings("test.yml", theirs)
        assert found == [("workflow shape (test.yml)", "job lint declares no timeout-minutes")]

    def test_a_drifted_step_is_reported_while_still_counting_as_carried(self):
        drifted = CANONICAL_STEPS.replace('globs: ""', 'globs: "**/*.md"')
        found, stepped = workflows.workflow_findings("test.yml", self.with_steps(drifted))
        assert [label for label, _ in found] == ["markdownlint step (test.yml)"]
        assert stepped == {"action-shellcheck", "markdownlint-cli2-action"}


def no_package_json(monkeypatch):
    """The repository carries no package.json, so it pins markdownlint nowhere."""
    monkeypatch.setattr(github, "fetch", lambda repo, path: None)


def pinning_package_json(monkeypatch, section="devDependencies"):
    """The repository pins markdownlint-cli2 itself."""
    body = json.dumps({section: {"markdownlint-cli2": "0.23.2"}})
    monkeypatch.setattr(github, "fetch", lambda repo, path: base64.b64encode(body.encode()).decode())


class TestAbsentStepFindings:
    """A canonical step no workflow in the repository carries."""

    def test_a_repository_holding_shell_with_no_step_is_reported(self, monkeypatch):
        no_package_json(monkeypatch)
        assert workflows.absent_step_findings(lambda _: True, "demo", {"markdownlint-cli2-action"}) == [
            ("ShellCheck step", "no ShellCheck step in any workflow, and the repository holds shell")
        ]

    def test_a_repository_that_lints_shell_some_other_way_is_exempt(self, monkeypatch):
        no_package_json(monkeypatch)
        exempt = next(iter(workflows.SHELL_EXEMPT))
        assert workflows.absent_step_findings(lambda _: True, exempt, {"markdownlint-cli2-action"}) == []
        foreign = f"other/{exempt.rsplit('/', 1)[-1]}"
        found = workflows.absent_step_findings(lambda _: True, foreign, {"markdownlint-cli2-action"})
        assert [label for label, _ in found] == ["ShellCheck step"]

    @pytest.mark.parametrize("section", ["devDependencies", "dependencies"])
    def test_a_repository_holding_its_own_pin_needs_no_action_step(self, monkeypatch, section):
        """It runs the tool out of its lockfile, at the version a commit there declares."""
        pinning_package_json(monkeypatch, section)
        assert workflows.absent_step_findings(lambda _: False, "demo", {"action-shellcheck"}) == []

    def test_carrying_both_the_step_and_a_pin_is_reported(self, monkeypatch):
        """Two pins of one tool, bumped by two ecosystems, free to drift apart."""
        pinning_package_json(monkeypatch)
        found = workflows.absent_step_findings(lambda _: False, "demo", {"markdownlint-cli2-action"})
        assert [label for label, _ in found] == ["markdownlint step"]
        assert "two pins of one tool" in found[0][1]

    def test_a_package_json_naming_some_other_tool_is_not_a_pin(self, monkeypatch):
        body = json.dumps({"devDependencies": {"prettier": "^3.9.6"}})
        monkeypatch.setattr(github, "fetch", lambda repo, path: base64.b64encode(body.encode()).decode())
        assert workflows.absent_step_findings(lambda _: False, "demo", {"action-shellcheck"}) == [
            ("markdownlint step", "no markdownlint step in any workflow, and every repository here holds Markdown")
        ]


class TestDockerSetupStep:
    def test_an_equivalent_sha_pin_matches_the_canonical_step(self, monkeypatch):
        sha = "a" * 40
        run = run_returning(StubResult(stdout=sha))
        monkeypatch.setattr(github.subprocess, "run", run)
        step = (configs.CANON / "container" / "docker-setup-step.yml").read_text().replace("v5.8.0", sha)
        text = "permissions: {}\n# A fifteen minute job has hung rather than run slowly.\njobs:\n"
        text += "  test:\n    timeout-minutes: 15\n    runs-on: ubuntu-latest\n    steps:\n"
        text += "\n".join("      " + line for line in step.splitlines()) + "\n"
        found, _ = workflows.workflow_findings("test.yml", text, workflows.action_release_commit)
        assert found == []
        assert run.calls == [["gh", "api", "repos/docker/setup-docker-action/commits/v5.8.0", "--jq", ".sha"]]

    def test_a_present_docker_setup_step_matches_its_engine_pin(self):
        step = (configs.CANON / "container" / "docker-setup-step.yml").read_text()
        text = TestWorkflowFindings.with_steps("\n".join("      " + line for line in step.splitlines()))
        found, stepped = workflows.workflow_findings("test.yml", text)
        assert found == []
        assert stepped == {"setup-docker-action"}

    def test_a_correct_first_bootstrap_cannot_hide_a_later_job_engine_mismatch(self):
        step = (configs.CANON / "container" / "docker-setup-step.yml").read_text()
        text = TestWorkflowFindings.with_steps("\n".join("      " + line for line in step.splitlines()))
        later = step.replace(yaml.safe_load(step)[0]["with"]["version"], "v28.1.0")
        text += "\n  release:\n    timeout-minutes: 15\n    runs-on: ubuntu-latest\n    steps:\n"
        text += "\n".join("      " + line for line in later.splitlines()) + "\n"
        found, _ = workflows.workflow_findings("test.yml", text)
        assert [label for label, _ in found] == ["Docker setup step (test.yml: release, step 1)"]


def serving(monkeypatch, files):
    """Answer each fetch from `files`, and with nothing for any other path."""

    def fetch(repo, path):
        return base64.b64encode(files[path].encode()).decode() if path in files else None

    monkeypatch.setattr(github, "fetch", fetch)


class TestNativeLintDeclarations:
    def test_direct_native_steps_need_no_repository_profile(self, monkeypatch):
        def unexpected(*args):
            raise AssertionError("direct declarations need no extra fetch")

        monkeypatch.setattr(github, "fetch", unexpected)
        workflow = TestWorkflowFindings.with_steps(
            "      - run: |\n          shellcheck scripts/*.sh\n          markdownlint-cli2"
        )
        assert workflows.native_steps("example", {"test.yml": workflow}) == {
            "action-shellcheck",
            "markdownlint-cli2-action",
        }

    def test_custom_make_checks_find_the_project_lint_commands(self, monkeypatch):
        files = {"tests/container/check": "shellcheck scripts/*.sh\nmarkdownlint-cli2\n"}

        def fetch(repo, path):
            return base64.b64encode(files[path].encode()).decode() if path in files else None

        monkeypatch.setattr(github, "fetch", fetch)
        workflow = TestWorkflowFindings.with_steps("      - run: make check")
        assert workflows.native_steps("example", {"test.yml": workflow}) == {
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

        monkeypatch.setattr(github, "fetch", fetch)
        workflow = TestWorkflowFindings.with_steps("      - run: make ${{ matrix.targets }}")
        assert workflows.native_steps("example", {"test.yml": workflow}) == {"action-shellcheck"}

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

        monkeypatch.setattr(github, "fetch", fetch)
        workflow = TestWorkflowFindings.with_steps("      - run: npm run lint")
        assert workflows.native_steps("example", {"test.yml": workflow}) == {"action-shellcheck"}
        assert calls == ["package.json"]

    def test_flags_before_the_script_name_do_not_hide_the_script(self, monkeypatch):
        serving(monkeypatch, {"package.json": json.dumps({"scripts": {"lint": "prettier --check ."}})})
        workflow = TestWorkflowFindings.with_steps("      - run: npm run --silent lint")
        assert workflows.native_steps("example", {"test.yml": workflow}) == {"prettier"}

    def test_a_script_called_from_a_check_file_is_followed(self, monkeypatch):
        serving(
            monkeypatch,
            {
                "package.json": json.dumps({"scripts": {"lint": "prettier --check . && eslint ."}}),
                "tests/container/check": "exec npm run lint\n",
            },
        )
        workflow = TestWorkflowFindings.with_steps("      - run: make lint")
        assert workflows.native_steps("example", {"test.yml": workflow}) == {"prettier"}


class TestPrettierCheck:
    """Which commands count as checking the whole repository, and the finding without one."""

    @pytest.mark.parametrize(
        ("command", "counts"),
        [
            ("npx --no-install prettier --check .", True),
            ("/scratch/markdown/node_modules/.bin/prettier --check .", True),
            ("node node_modules/prettier/bin/prettier.cjs --check .", True),
            ('node("node_modules/prettier/bin/prettier.cjs", "--check", ".")', True),
            ("prettier --check . && eslint .", True),
            ("prettier --check ./docs", False),
            ("prettier --check README.md", False),
            ("prettier --write .", False),
            ("# prettier --check .", False),
        ],
    )
    def test_only_a_check_of_the_whole_repository_counts(self, monkeypatch, command, counts):
        serving(monkeypatch, {"tests/container/check": command + "\n"})
        workflow = TestWorkflowFindings.with_steps("      - run: make check")
        assert ("prettier" in workflows.native_steps("example", {"test.yml": workflow})) is counts

    def test_a_repository_without_the_check_is_reported(self):
        found = workflows.prettier_findings("andornaut/demo", {"markdownlint-cli2-action"})
        assert [label for label, _ in found] == ["Prettier check"]
        assert workflows.prettier_findings("andornaut/demo", {"prettier"}) == []

    @pytest.mark.parametrize(
        ("program", "script", "reported"),
        [
            ('for (const script of ["lint:types", "lint:node"]) {}', "prettier --check . && eslint .", False),
            ('for (const script of ["lint:types"]) {}', "prettier --check .", True),
            ('// "lint:node"', "prettier --check .", True),
            ('for (const script of ["lint:node"]) {}', "eslint .", True),
            ('for (const script of ["lint:node"]) {}', None, True),
            (None, "prettier --check .", True),
        ],
    )
    def test_a_listed_script_is_followed_from_its_program(self, monkeypatch, program, script, reported):
        files = {"package.json": json.dumps({"scripts": {"lint:node": script} if script else {}})}
        if program is not None:
            files["scripts/container-check.ts"] = program
        serving(monkeypatch, files)
        assert bool(workflows.prettier_findings("andornaut/game-kit", set())) is reported

    def test_only_the_named_repository_has_its_program_read(self, monkeypatch):
        serving(
            monkeypatch,
            {
                "scripts/container-check.ts": '["lint:node"]',
                "package.json": json.dumps({"scripts": {"lint:node": "prettier --check ."}}),
            },
        )
        assert workflows.prettier_findings("andornaut/game-kit", set()) == []
        assert workflows.prettier_findings("other/game-kit", set())
