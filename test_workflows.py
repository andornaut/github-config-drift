"""Unit tests for drift/workflows.py."""

import base64
import json

import pytest
import yaml

from drift import configs, github, workflows
from test_support import (
    CANONICAL_STEPS,
    DIRECT_CONTAINER_ROUTE,
    GAME_KIT_LOOP,
    NATIVE_GATES_SOURCE,
    READ_ONLY,
    SCRATCH_CONTAINER_ROUTE,
    SHELL_GLOB_PREFIXES,
    SOUND,
    STEPPED,
    StubResult,
    canon_step,
    native_route,
    no_package_json,
    package_json,
    pinning_package_json,
    run_returning,
    run_source,
    serving,
    stock_shell,
    workflow_steps,
)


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

    def test_duplicate_rationale_comments_are_reported(self):
        theirs = SOUND.replace(
            "    timeout-minutes: 15\n", "    # Another job has hung rather than failed.\n    timeout-minutes: 15\n"
        )
        assert workflows.workflow_shape(theirs) == ["declares timeout-minutes with duplicate rationale comments"]

    def test_a_rationale_after_the_first_declaration_is_reported(self):
        theirs = "\n".join(line for line in SOUND.splitlines() if not line.strip().startswith("#"))
        theirs = theirs.replace(
            "    timeout-minutes: 15\n",
            "    timeout-minutes: 15\n    # A job at fifteen has hung rather than failed.\n",
        )
        assert workflows.workflow_shape(theirs) == [
            "the rationale comment is not above the first timeout-minutes declaration"
        ]

    def test_a_quoted_timeout_key_is_a_declaration(self):
        theirs = SOUND.replace("    timeout-minutes: 15\n", "    'timeout-minutes': 15\n")
        assert workflows.workflow_shape(theirs) == []

    def test_a_run_block_timeout_is_not_a_declaration(self):
        theirs = SOUND.replace(
            """    name: Lint
    runs-on: ubuntu-latest
    # Capped well under the six-hour default: nothing here runs longer than
    # six minutes, so a job still going at fifteen has hung rather than failed.
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v7.0.1
""",
            """    name: Lint
    runs-on: ubuntu-latest
    steps:
      - run: |
          timeout-minutes: 99
    # A job at fifteen has hung rather than failed.
    timeout-minutes: 15
""",
        )
        assert workflows.workflow_shape(theirs) == []

    def test_a_reusable_call_timeout_is_not_a_declaration(self):
        theirs = SOUND.replace(
            "jobs:\n", "jobs:\n  call:\n    uses: ./.github/workflows/other.yml\n    timeout-minutes: 99\n"
        )
        assert workflows.workflow_shape(theirs) == []

    def test_a_missing_rationale_is_reported_without_a_run_block(self):
        theirs = "\n".join(line for line in SOUND.splitlines() if not line.strip().startswith("#"))
        assert workflows.workflow_shape(theirs) == ["declares timeout-minutes with no rationale comment"]

    def test_the_cap_may_be_on_an_adjacent_rationale_line(self):
        theirs = SOUND.replace(
            "    # Capped well under the six-hour default: nothing here runs longer than\n"
            "    # six minutes, so a job still going at fifteen has hung rather than failed.\n",
            "    # A job at fifteen minutes\n    # has hung rather than failed.\n",
        )
        assert workflows.workflow_shape(theirs) == []

    def test_the_cap_must_be_in_the_rationale_not_another_comment(self):
        theirs = SOUND.replace("going at fifteen", "going at sixteen") + "# fifteen\n"
        assert workflows.workflow_shape(theirs) == ["the rationale comment does not name the 15 minute cap"]

    def test_multiple_caps_keep_the_sentinel_only_rule(self):
        theirs = (
            SOUND
            + """
  other:
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps: []
"""
        )
        assert workflows.workflow_shape(theirs) == []

    def test_multiple_caps_still_require_a_rationale(self):
        theirs = "\n".join(line for line in SOUND.splitlines() if not line.strip().startswith("#"))
        theirs += """
  other:
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps: []
"""
        assert workflows.workflow_shape(theirs) == ["declares timeout-minutes with no rationale comment"]

    def test_a_called_workflow_needs_no_timeout_of_its_own(self):
        theirs = SOUND.replace("    runs-on: ubuntu-latest\n", "    uses: ./.github/workflows/other.yml\n")
        theirs = theirs.replace("    timeout-minutes: 15\n", "")
        assert "declares no timeout-minutes" not in " ".join(workflows.workflow_shape(theirs))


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

    canon_step = staticmethod(canon_step)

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

    with_steps = staticmethod(workflow_steps)

    def test_a_shape_complaint_names_the_workflow_it_is_in(self):
        theirs = SOUND.replace("    timeout-minutes: 15\n", "")
        found, _ = workflows.workflow_findings("test.yml", theirs)
        assert found == [("workflow shape (test.yml)", "job lint declares no timeout-minutes")]

    @pytest.mark.parametrize(
        ("text", "cause"),
        [
            ("jobs: []\n", "jobs must be a mapping"),
            ("jobs:\n  lint:\n    steps: {}\n", "job lint steps must be a list"),
            ("jobs:\n  lint:\n    steps:\n      - nope\n", "job lint steps must contain only mappings"),
        ],
    )
    def test_wrong_job_and_step_shapes_are_path_aware_content_errors(self, text, cause):
        with pytest.raises(github.ContentError) as caught:
            workflows.workflow_findings("test.yml", text)
        assert caught.value.path == ".github/workflows/test.yml"
        assert caught.value.cause == cause

    def test_a_drifted_step_is_reported_while_still_counting_as_carried(self):
        drifted = CANONICAL_STEPS.replace('globs: ""', 'globs: "**/*.md"')
        found, stepped = workflows.workflow_findings("test.yml", self.with_steps(drifted))
        assert [label for label, _ in found] == ["markdownlint step (test.yml)"]
        assert stepped == {"action-shellcheck", "markdownlint-cli2-action"}


class TestAbsentStepFindings:
    """Missing canonical steps and duplicate lint tool pins."""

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
    def test_a_pin_without_native_command_evidence_is_reported(self, monkeypatch, section):
        pinning_package_json(monkeypatch, section)
        found = workflows.absent_step_findings(lambda _: False, "demo", {"action-shellcheck"})
        assert [label for label, _ in found] == ["markdownlint step"]
        assert "both a package.json pin and native command evidence" in found[0][1]

    def test_native_command_evidence_without_a_pin_is_reported(self, monkeypatch):
        no_package_json(monkeypatch)
        found = workflows.absent_step_findings(
            lambda _: False, "demo", {"action-shellcheck"}, {"markdownlint-cli2-action"}
        )
        assert [label for label, _ in found] == ["markdownlint step"]
        assert "both a package.json pin and native command evidence" in found[0][1]

    def test_a_metadata_free_native_set_cannot_waive_the_missing_action(self, monkeypatch):
        pinning_package_json(monkeypatch)
        found = workflows.absent_step_findings(
            lambda _: False, "demo", {"action-shellcheck"}, {"markdownlint-cli2-action"}
        )
        assert [label for label, _ in found] == ["markdownlint step"]
        assert "manifest used by that route" in found[0][1]

    def test_a_root_route_pin_and_native_command_waive_the_missing_action(self, monkeypatch):
        pinning_package_json(monkeypatch)
        assert (
            workflows.absent_step_findings(lambda _: False, "demo", {"action-shellcheck"}, native_route("package.json"))
            == []
        )

    @pytest.mark.parametrize("path", ["package.json", "tests/container/package.json"])
    def test_a_recognized_route_without_a_pin_is_reported(self, monkeypatch, path):
        serving(monkeypatch, {})
        found = workflows.absent_step_findings(lambda _: False, "demo", set(), native_route(path))
        assert [label for label, _ in found] == ["markdownlint step"]

    def test_an_unrelated_root_pin_cannot_waive_a_container_route(self, monkeypatch):
        calls = serving(
            monkeypatch, {"package.json": package_json(pinned=True), "tests/container/package.json": package_json()}
        )
        found = workflows.absent_step_findings(
            lambda _: False, "demo", set(), native_route("tests/container/package.json")
        )
        assert [label for label, _ in found] == ["markdownlint step"]
        assert calls == ["package.json", "tests/container/package.json"]

    def test_an_unused_container_pin_is_not_read_for_a_root_route(self, monkeypatch):
        calls = serving(
            monkeypatch, {"package.json": package_json(), "tests/container/package.json": package_json(pinned=True)}
        )
        found = workflows.absent_step_findings(lambda _: False, "demo", set(), native_route("package.json"))
        assert [label for label, _ in found] == ["markdownlint step"]
        assert calls == ["package.json"]

    @pytest.mark.parametrize(
        "route", ["package.json", "tests/container/package.json"], ids=["root-route", "container-route"]
    )
    def test_root_and_container_duplicate_pins_are_reported_with_either_route(self, monkeypatch, route):
        calls = serving(
            monkeypatch,
            {"package.json": package_json(pinned=True), "tests/container/package.json": package_json(pinned=True)},
        )
        found = workflows.absent_step_findings(lambda _: False, "demo", set(), native_route(route))
        assert found == [
            ("markdownlint step", "root package.json and tests/container/package.json both pin markdownlint-cli2")
        ]
        assert calls == ["package.json", "tests/container/package.json"]

    def test_duplicate_pins_are_reported_without_a_native_route(self, monkeypatch):
        calls = serving(
            monkeypatch,
            {"package.json": package_json(pinned=True), "tests/container/package.json": package_json(pinned=True)},
        )
        found = workflows.absent_step_findings(lambda _: False, "demo", set(), set())
        assert len(found) == 2
        assert found[1] == (
            "markdownlint step",
            "root package.json and tests/container/package.json both pin markdownlint-cli2",
        )
        assert calls == ["package.json", "tests/container/package.json"]

    @pytest.mark.parametrize("body", ["{", "[]"], ids=["invalid-json", "wrong-root"])
    def test_a_malformed_container_manifest_names_its_path(self, monkeypatch, body):
        serving(monkeypatch, {"tests/container/package.json": body})
        with pytest.raises(github.ContentError) as caught:
            workflows.absent_step_findings(lambda _: False, "demo", set(), native_route("tests/container/package.json"))
        assert caught.value.path == "tests/container/package.json"

    def test_a_reused_root_document_is_not_fetched_again(self, monkeypatch):
        calls = serving(monkeypatch, {})
        document = {"devDependencies": {"markdownlint-cli2": "0.25.0"}}
        found = workflows.absent_step_findings(
            lambda _: False, "demo", set(), native_route("package.json", root_document=document)
        )
        assert found == []
        assert calls == ["tests/container/package.json"]

    def test_a_real_action_is_sufficient_without_a_pin_or_native_evidence(self, monkeypatch):
        no_package_json(monkeypatch)
        stepped = {"action-shellcheck", "markdownlint-cli2-action"}
        assert workflows.absent_step_findings(lambda _: False, "demo", stepped) == []

    def test_carrying_an_action_and_native_command_is_reported(self, monkeypatch):
        no_package_json(monkeypatch)
        stepped = {"action-shellcheck", "markdownlint-cli2-action"}
        found = workflows.absent_step_findings(lambda _: False, "demo", stepped, {"markdownlint-cli2-action"})
        assert found == [("markdownlint step", "the action step and a native command both run markdownlint")]

    def test_carrying_both_the_step_and_a_pin_is_reported(self, monkeypatch):
        """Two pins of one tool, bumped by two ecosystems, free to drift apart."""
        pinning_package_json(monkeypatch)
        found = workflows.absent_step_findings(lambda _: False, "demo", {"markdownlint-cli2-action"})
        assert [label for label, _ in found] == ["markdownlint step"]
        assert "two pins of one tool" in found[0][1]

    def test_carrying_an_action_and_container_pin_is_reported(self, monkeypatch):
        calls = serving(monkeypatch, {"tests/container/package.json": package_json(pinned=True)})
        found = workflows.absent_step_findings(lambda _: False, "demo", {"markdownlint-cli2-action"})
        assert len(found) == 1
        assert found[0][0] == "markdownlint step"
        assert "tests/container/package.json" in found[0][1]
        assert calls == ["package.json", "tests/container/package.json"]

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


class TestNativeLintDeclarations:
    run_source = staticmethod(run_source)

    def test_the_complete_game_kit_loop_resolves_markdown_and_prettier(self, monkeypatch):
        fake_loop = 'for (const script of ["fake"]) { run("npm", ["run", script]); }'
        source = (
            f"// {fake_loop}\n"
            f"const inline = 1; // {fake_loop}\n"
            f"/* {fake_loop} */\n"
            f"const template = `{fake_loop}`;\n"
            'const unrelated = "fake";\n'
            "const pattern = /for \\(const script/;\n"
            "const cachePattern = /^cache mode is ['\"]only-if-cached['\"] but no cached response is available\\.?$/;\n"
            + GAME_KIT_LOOP
        )
        native, calls = self.run_source(
            monkeypatch,
            source,
            scripts={
                "fake": "shellcheck scripts/*.sh",
                "lint:types": "node scripts/typecheck.ts",
                "lint:node": "prettier --check .",
                "lint:markdown": "markdownlint-cli2",
            },
        )
        assert native == {"markdownlint-cli2-action", "prettier"}
        assert native.manifest_paths == frozenset({"package.json"})
        assert native.root_document["scripts"]["lint:node"] == "prettier --check ."
        assert calls == ["package.json"]

    @pytest.mark.parametrize(
        "source",
        [
            'const unrelated = "lint:markdown";',
            '// for (const script of ["lint:markdown"]) { run("npm", ["run", script]); }',
            'const inline = 1; // for (const script of ["lint:markdown"]) { run("npm", ["run", script]); }',
            '/* for (const script of ["lint:markdown"]) { run("npm", ["run", script]); } */',
            ('const value = foo /*. for (const script of ["lint:markdown"]) { run("npm", ["run", script]); } */;'),
            ('const value = foo/*. for (const script of ["lint:markdown"]) { run("npm", ["run", script]); } */;'),
            'const template = `for (const script of ["lint:markdown"]) { run("npm", ["run", script]); }`;',
            'const pattern = /for (const script of ["lint:markdown"]) { run("npm", ["run", script]); }/;',
            'for (const script of ["lint:markdown"]) {}',
            'for (const script of ["lint:markdown"]) { run("npm", ["run", script]); extra(); }',
            'for (const script of scripts) { run("npm", ["run", script]); }',
            'for (const script of ["lint:markdown",]) { run("npm", ["run", script]); }',
        ],
        ids=[
            "unrelated-string",
            "full-line-comment",
            "inline-comment",
            "block-comment",
            "dot-block-comment",
            "attached-dot-block-comment",
            "template-string",
            "regex-literal",
            "missing-run",
            "extra-statement",
            "variable-array",
            "trailing-comma",
        ],
    )
    def test_unrelated_or_unsupported_listed_sources_are_not_followed(self, monkeypatch, source):
        native, calls = self.run_source(monkeypatch, source, scripts={"lint:markdown": "markdownlint-cli2"})
        assert native == set()
        assert native.manifest_paths == frozenset()
        assert calls == []

    def test_raw_gates_resolve_a_quoted_route_before_return(self, monkeypatch):
        source = "shellcheck scripts/*.sh\nmarkdownlint-cli2\nprettier --check .\n" + GAME_KIT_LOOP
        native, calls = self.run_source(
            monkeypatch,
            source,
            scripts={
                "lint:types": "shellcheck scripts/*.sh",
                "lint:node": "prettier --check .",
                "lint:markdown": "markdownlint-cli2",
            },
        )
        assert native == workflows.NATIVE_GATES
        assert native.manifest_paths == frozenset({"package.json"})
        assert calls == ["package.json"]

    def test_native_evidence_survives_shell_globs_but_not_block_comments(self):
        for prefix in SHELL_GLOB_PREFIXES:
            assert workflows.declared_steps(prefix + NATIVE_GATES_SOURCE) == workflows.NATIVE_GATES
        assert workflows.declared_steps("/*" + NATIVE_GATES_SOURCE + "*/") == set()

    @pytest.mark.parametrize(
        "source",
        ['const example = "npm run lint:markdown";', "true // npm run lint:markdown"],
        ids=["quoted-string", "inline-comment"],
    )
    def test_noncode_npm_run_is_not_followed(self, monkeypatch, source):
        scripts = {"lint:markdown": "markdownlint-cli2"}
        native, calls = self.run_source(monkeypatch, source, scripts=scripts)
        assert native == set()
        assert native.manifest_paths == frozenset()
        assert calls == []
        assert workflows.npm_commands(scripts, source) == ""

    @pytest.mark.parametrize(
        "source",
        [
            'const example = "markdownlint-cli2";',
            "true // markdownlint-cli2",
            'const example = "shellcheck";',
            "true // shellcheck",
            'const example = "prettier --check .";',
            "true // prettier --check .",
            'example="node_modules/prettier/bin/prettier.cjs" --check .',
            'echo "node_modules/prettier/bin/prettier.cjs" --check .',
        ],
        ids=[
            "quoted-markdown",
            "commented-markdown",
            "quoted-shell",
            "commented-shell",
            "quoted-prettier",
            "commented-prettier",
            "assignment-quoted-path",
            "echo-quoted-path",
        ],
    )
    def test_noncode_direct_gate_names_are_not_evidence(self, monkeypatch, source):
        native, calls = self.run_source(monkeypatch, source)
        assert native == set()
        assert native.manifest_paths == frozenset()
        assert calls == []

    @pytest.mark.parametrize(
        "command",
        [
            'prettier --check "."',
            'prettier "--check" "."',
            'node "node_modules/prettier/bin/prettier.cjs" "--check" "."',
            'node "node_modules/prettier/bin/prettier.cjs" --check .',
            '"node_modules/prettier/bin/prettier.cjs" --check .',
        ],
        ids=[
            "quoted-dot",
            "quoted-check-and-dot",
            "node-quoted-path",
            "node-quoted-path-unquoted-check",
            "quoted-command-path",
        ],
    )
    def test_quoted_executable_prettier_forms_count(self, monkeypatch, command):
        native, calls = self.run_source(monkeypatch, command)
        assert native == {"prettier"}
        assert calls == []

    def test_root_script_comment_is_not_gate_evidence(self, monkeypatch):
        scripts = {"lint": "true # markdownlint-cli2"}
        native, calls = self.run_source(monkeypatch, "npm run lint", scripts=scripts)
        assert native == set()
        assert native.manifest_paths == frozenset()
        assert calls == ["package.json"]
        assert workflows.npm_commands(scripts, "npm run lint").strip() == "true"

    def test_commented_npm_run_in_root_script_is_not_followed(self, monkeypatch):
        scripts = {"lint": "true # npm run lint:markdown", "lint:markdown": "markdownlint-cli2"}
        native, calls = self.run_source(monkeypatch, "npm run lint", scripts=scripts)
        assert native == set()
        assert native.manifest_paths == frozenset()
        assert calls == ["package.json"]
        assert workflows.npm_commands(scripts, "npm run lint").strip() == "true"

    def test_quoted_npm_run_in_root_script_is_not_followed(self, monkeypatch):
        scripts = {"lint": 'echo "npm run lint:markdown"', "lint:markdown": "markdownlint-cli2"}
        native, calls = self.run_source(monkeypatch, "npm run lint", scripts=scripts)
        assert native == set()
        assert native.manifest_paths == frozenset()
        assert calls == ["package.json"]
        assert workflows.npm_commands(scripts, "npm run lint") == 'echo "npm run lint:markdown"'

    @pytest.mark.parametrize(
        "command",
        [
            'prettier --check "." # formatting',
            'node("node_modules/prettier/bin/prettier.cjs", "--check", ".") # formatting',
        ],
        ids=["shell-arguments", "node-arguments"],
    )
    def test_root_script_comment_stripping_preserves_quoted_prettier_arguments(self, monkeypatch, command):
        native, calls = self.run_source(monkeypatch, "npm run lint", scripts={"lint": command})
        assert native == {"prettier"}
        assert native.manifest_paths == frozenset()
        assert calls == ["package.json"]

    def test_a_complete_loop_with_an_unused_script_reads_root_once_without_credit(self, monkeypatch):
        native, calls = self.run_source(
            monkeypatch,
            'for (const script of ["unused"]) { run("npm", ["run", script]); }',
            scripts={"lint:markdown": "markdownlint-cli2"},
        )
        assert native == set()
        assert native.manifest_paths == frozenset()
        assert calls == ["package.json"]

    def test_listed_loop_sources_are_never_paired_across_files(self, monkeypatch):
        calls = serving(
            monkeypatch,
            {
                "package.json": package_json(scripts={"lint:markdown": "markdownlint-cli2"}),
                "scripts/check-local.ts": 'for (const script of ["lint:markdown"]) {',
                "scripts/container-check.ts": 'run("npm", ["run", script]); }',
            },
        )
        workflow = TestWorkflowFindings.with_steps("      - run: make lint\n")
        native = workflows.native_steps("example", {"test.yml": workflow})
        assert native == set()
        assert native.manifest_paths == frozenset()
        assert "package.json" not in calls

    @pytest.mark.parametrize(
        ("path", "source"),
        [("tests/container/check", DIRECT_CONTAINER_ROUTE), ("tests/container/markdown", SCRATCH_CONTAINER_ROUTE)],
        ids=["direct", "scratch"],
    )
    def test_container_routes_establish_the_container_manifest(self, monkeypatch, path, source):
        calls = serving(monkeypatch, {path: source})
        workflow = TestWorkflowFindings.with_steps("      - run: make lint\n")
        native = workflows.native_steps("example", {"test.yml": workflow})
        assert native == workflows.NATIVE_GATES
        assert native.manifest_paths == frozenset({"tests/container/package.json"})
        assert native.root_document is None
        assert calls == list(workflows.CHECK_FILES)
        assert "package.json" not in calls

    @pytest.mark.parametrize(
        ("path", "source"),
        [
            ("tests/container/check", stock_shell(DIRECT_CONTAINER_ROUTE)),
            (
                "tests/container/markdown",
                stock_shell(
                    SCRATCH_CONTAINER_ROUTE.replace("--no-audit\n", "--no-audit --no-fund --maxsockets=1\n")
                    + "bash -n tests/container/check\n"
                    + "bash -n tests/container/stock\n"
                    + "sh -n tests/container/check\n"
                ),
            ),
        ],
        ids=["stock-direct", "stock-scratch"],
    )
    def test_stock_run_shell_routes_establish_the_container_manifest(self, monkeypatch, path, source):
        calls = serving(monkeypatch, {path: source})
        workflow = TestWorkflowFindings.with_steps("      - run: make lint\n")
        native = workflows.native_steps("example", {"test.yml": workflow})
        assert native == workflows.NATIVE_GATES
        assert native.manifest_paths == frozenset({"tests/container/package.json"})
        assert calls == list(workflows.CHECK_FILES)
        assert "package.json" not in calls

    def test_stock_run_shell_preserves_native_markdown_and_prettier(self, monkeypatch):
        native, calls = self.run_source(monkeypatch, stock_shell("markdownlint-cli2\nprettier --check .\n"))
        assert native == {"markdownlint-cli2-action", "prettier"}
        assert native.manifest_paths == frozenset()
        assert calls == list(workflows.CHECK_FILES)

    @pytest.mark.parametrize(
        "source",
        ["sh -c 'markdownlint-cli2\nprettier --check .'", 'bash -ec "markdownlint-cli2\nprettier --check ."'],
        ids=["sh-c-single", "bash-ec-double"],
    )
    def test_plain_shell_c_forms_preserve_native_evidence(self, monkeypatch, source):
        native, calls = self.run_source(monkeypatch, source)
        assert native == {"markdownlint-cli2-action", "prettier"}
        assert native.manifest_paths == frozenset()
        assert calls == []

    def test_unsupported_shell_option_is_not_followed(self):
        source = "sh -euc 'markdownlint-cli2\nprettier --check .'"
        assert workflows.declared_steps(source) == set()
        assert not workflows._container_evidence(source)

    def test_shell_block_after_comment_preserves_native_evidence(self, monkeypatch):
        source = "# a comment\n" + stock_shell(DIRECT_CONTAINER_ROUTE)
        native, calls = self.run_source(monkeypatch, source)
        assert native == workflows.NATIVE_GATES
        assert native.manifest_paths == frozenset({"tests/container/package.json"})
        assert calls == list(workflows.CHECK_FILES)

    def test_stock_run_shell_preserves_unquoted_npm_route(self, monkeypatch):
        native, calls = self.run_source(
            monkeypatch, stock_shell("npm run lint\n"), scripts={"lint": "markdownlint-cli2\nprettier --check ."}
        )
        assert native == {"markdownlint-cli2-action", "prettier"}
        assert native.manifest_paths == frozenset({"package.json"})
        assert calls == ["package.json", *list(workflows.CHECK_FILES)]

    def test_stock_run_shell_does_not_accept_quoted_npm_script_names(self, monkeypatch):
        scripts = {"lint": "markdownlint-cli2"}
        source = stock_shell('npm run "lint"\n')
        native, calls = self.run_source(monkeypatch, source, scripts=scripts)
        assert native == set()
        assert native.manifest_paths == frozenset()
        assert calls == list(workflows.CHECK_FILES)
        assert workflows.npm_commands(scripts, source) == ""

    @pytest.mark.parametrize(
        "source",
        [
            f'const example = "{stock_shell(DIRECT_CONTAINER_ROUTE)}"',
            f"echo {stock_shell(DIRECT_CONTAINER_ROUTE)}",
            f"/* {stock_shell(DIRECT_CONTAINER_ROUTE)} */",
            "# sh -ec 'markdownlint-cli2\nprettier --check .'",
        ],
        ids=["typescript-string", "echo-argument", "block-comment", "line-comment"],
    )
    def test_shell_block_lookalikes_do_not_establish_evidence(self, source):
        assert not workflows._container_evidence(source)
        assert workflows.declared_steps(source) == set()

    def test_shell_blocks_are_not_paired_into_a_container_route(self):
        source = stock_shell("npm ci --prefix tests/container --ignore-scripts\n") + stock_shell(
            "exec tests/container/node_modules/.bin/markdownlint-cli2\n"
        )
        assert not workflows._container_evidence(source)

    @pytest.mark.parametrize(
        "source",
        [
            DIRECT_CONTAINER_ROUTE.replace("npm ci --prefix tests/container", "npm ci --prefix ${PREFIX}"),
            DIRECT_CONTAINER_ROUTE.replace("npm ci --prefix tests/container --ignore-scripts --no-audit\n", ""),
            (
                "shellcheck scripts/*.sh\n"
                "exec tests/container/node_modules/.bin/markdownlint-cli2\n"
                "npm ci --prefix tests/container --ignore-scripts --no-audit\n"
                "tests/container/node_modules/.bin/prettier --check .\n"
            ),
            SCRATCH_CONTAINER_ROUTE.replace(
                "tests/container/package.json tests/container/package-lock.json", "tests/container/package.json"
            ),
            SCRATCH_CONTAINER_ROUTE.replace("npm ci --prefix /scratch/markdown", "npm ci --prefix ${PREFIX}"),
            SCRATCH_CONTAINER_ROUTE.replace(
                "cp tests/container/package.json tests/container/package-lock.json /scratch/markdown/\n"
                "npm ci --prefix /scratch/markdown --ignore-scripts --no-audit",
                "npm ci --prefix /scratch/markdown --ignore-scripts --no-audit\n"
                "cp tests/container/package.json tests/container/package-lock.json /scratch/markdown/",
            ),
            "/*\n" + DIRECT_CONTAINER_ROUTE + "*/\n",
            "const value = foo /*.\n" + DIRECT_CONTAINER_ROUTE + "\n*/",
        ],
        ids=[
            "variable-direct",
            "missing-install",
            "direct-reversed",
            "missing-lockfile-copy",
            "variable-scratch",
            "scratch-reversed",
            "block-comment",
            "dot-block-comment",
        ],
    )
    def test_unsupported_container_routes_do_not_establish_a_manifest(self, monkeypatch, source):
        serving(monkeypatch, {"tests/container/check": source})
        workflow = TestWorkflowFindings.with_steps("      - run: make lint\n")
        native = workflows.native_steps("example", {"test.yml": workflow})
        assert native.manifest_paths == frozenset()

    def test_container_install_and_command_are_never_paired_across_files(self, monkeypatch):
        serving(
            monkeypatch,
            {
                "tests/container/check": "npm ci --prefix tests/container --ignore-scripts\n",
                "tests/container/markdown": (
                    "shellcheck scripts/*.sh\n"
                    "tests/container/node_modules/.bin/prettier --check .\n"
                    "exec tests/container/node_modules/.bin/markdownlint-cli2\n"
                ),
            },
        )
        workflow = TestWorkflowFindings.with_steps("      - run: make lint\n")
        native = workflows.native_steps("example", {"test.yml": workflow})
        assert native.manifest_paths == frozenset()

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
                }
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

    def test_the_retired_prettier_fallback_makes_no_fetches(self, monkeypatch):
        calls = serving(
            monkeypatch,
            {
                "scripts/container-check.ts": '["lint:node"]',
                "package.json": package_json(scripts={"lint:node": "prettier --check ."}),
            },
        )
        assert workflows.prettier_findings("andornaut/game-kit", set()) == [
            ("Prettier check", "CI does not run prettier --check . in this repository")
        ]
        assert calls == []

    @pytest.mark.parametrize("repo", ["andornaut/game-kit", "other/game-kit"])
    def test_prettier_acceptance_has_no_repository_specific_fetch(self, monkeypatch, repo):
        calls = serving(monkeypatch, {})
        assert workflows.prettier_findings(repo, {"prettier"}) == []
        assert calls == []
