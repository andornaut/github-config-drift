"""Tests for the Make isolation standard."""

import base64
import json
from pathlib import Path

import pytest

from drift import github, isolation, workflows
from test_support import (
    ASSIGNMENT_PATH_MAKEFILE,
    LATER_SHELL_EVIDENCE,
    NATIVE_GATES_SOURCE,
    QUOTED_BLOCK_COMMENT_SOURCES,
    QUOTED_GLOB_PREFIXES,
    SHELLCHECK_COMMAND,
    STATEZERO_RELEASE_GLOB,
    serving,
    workflow_run,
    workflow_steps,
)

MAKEFILE = "check lint test:\n\t@./tests/container/check-stock $@\n"
WORKFLOW = """
name: Test
on: push
permissions:
  contents: read
jobs:
  lint:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - run: make lint
"""
CONTAINER_SCRIPTS = """\
npm ci --prefix tests/container --ignore-scripts
npm --prefix tests/container run lint:node
npm --prefix tests/container run lint:markdown
"""


def compliant_sources():
    return {
        "Makefile": MAKEFILE,
        ".github/workflows/test.yml": WORKFLOW,
        "tests/container/markdown": CONTAINER_SCRIPTS,
    }


def test_the_standard_chain_has_no_findings():
    assert isolation.standard_findings(compliant_sources()) == []


def test_assignment_attached_source_path_preserves_later_native_evidence():
    source = ASSIGNMENT_PATH_MAKEFILE + NATIVE_GATES_SOURCE
    assert workflows.declared_steps(source) == workflows.NATIVE_GATES


@pytest.mark.parametrize("prefix", QUOTED_GLOB_PREFIXES, ids=["quoted", "expansion", "command-substitution"])
def test_quoted_extension_globs_preserve_later_shell_evidence(prefix):
    source = prefix + LATER_SHELL_EVIDENCE
    masked = workflows._mask_noncode(source)
    assert "/bin/shellcheck" in masked
    assert "make test" in masked
    assert workflows.declared_steps(source) == {"action-shellcheck"}


def test_release_glob_preserves_accumulated_shellcheck(monkeypatch):
    release = workflow_steps(workflow_run(STATEZERO_RELEASE_GLOB))
    test = workflow_steps("      - run: make test\n")
    serving(
        monkeypatch,
        {
            "Makefile": "check:\n\t@./tests/container/check-stock\n",
            "tests/container/check-stock": SHELLCHECK_COMMAND,
            "package.json": "{}",
        },
    )
    native = workflows.native_steps("example", {"release.yml": release, "test.yml": test}, for_standard=True)
    assert native == {"action-shellcheck"}
    assert isolation.apply_standard("example", native) == []
    found = workflows.absent_step_findings(lambda _: True, "example", set(), native)
    assert "ShellCheck step" not in {label for label, _ in found}


@pytest.mark.parametrize("source", QUOTED_BLOCK_COMMENT_SOURCES, ids=["multiline", "same-line", "same-line-extension"])
def test_quoted_block_comments_remain_masked(source):
    assert workflows.declared_steps(source) == set()


def test_a_makefile_with_a_check_target_and_isolation_route_is_required():
    assert isolation.standard_findings({}) == [("Makefile", "no Makefile with a check target and an isolation route")]
    found = isolation.standard_findings({"Makefile": "lint:\n\t@true\n"})
    assert found == [
        ("Makefile", "no check target for the complete verification gate"),
        ("Makefile", "the check route does not invoke an isolation helper"),
    ]


@pytest.mark.parametrize("command", ["npm ci && npm run lint", "cargo test --locked", "poetry run pytest"])
def test_ci_direct_tool_commands_are_reported(command):
    sources = compliant_sources()
    sources[".github/workflows/test.yml"] = WORKFLOW.replace("make lint", command)
    found = isolation.standard_findings(sources)
    assert found == [
        (
            "CI command route (.github/workflows/test.yml: lint, step 1)",
            "CI verification must enter through Make, not a direct tool command",
        )
    ]


def test_ci_cannot_invoke_the_isolation_helper_directly():
    sources = compliant_sources()
    sources[".github/workflows/test.yml"] = WORKFLOW.replace("make lint", "./tests/container/check-stock lint")
    assert isolation.standard_findings(sources) == [
        (
            "CI command route (.github/workflows/test.yml: lint, step 1)",
            "CI verification must invoke Make rather than the isolation helper directly",
        )
    ]


@pytest.mark.parametrize(
    ("uses", "tool"),
    [
        ("ludeeus/action-shellcheck@00cae500b08a931fb5698e11e79bfbd38e612a38", "ShellCheck"),
        ("DavidAnson/markdownlint-cli2-action@v25.1.0", "markdownlint"),
    ],
)
def test_direct_lint_actions_are_reported(uses, tool):
    sources = compliant_sources()
    sources[".github/workflows/test.yml"] = WORKFLOW.replace("      - run: make lint", f"      - uses: {uses}")
    assert isolation.standard_findings(sources) == [
        (
            "CI command route (.github/workflows/test.yml: lint, step 1)",
            f"CI verification must run {tool} through Make, not a direct action",
        )
    ]


def test_docker_setup_actions_remain_allowed():
    sources = compliant_sources()
    sources[".github/workflows/test.yml"] = WORKFLOW.replace(
        "      - run: make lint",
        "      - uses: docker/setup-docker-action@v5.8.0\n      - run: make lint",
    )
    assert isolation.standard_findings(sources) == []


@pytest.mark.parametrize("name", ["drift.yml", "release.yml", "cloudflare-delivery.yml"])
def test_control_plane_workflows_are_not_project_verification_gates(name):
    sources = compliant_sources()
    sources[f".github/workflows/{name}"] = WORKFLOW.replace("make lint", "npm ci && npm run lint")
    assert isolation.standard_findings(sources) == []


def test_comments_and_quoted_arguments_are_not_ci_commands():
    sources = compliant_sources()
    sources[".github/workflows/test.yml"] = WORKFLOW.replace("make lint", 'echo "npm run lint"')
    assert isolation.standard_findings(sources) == []


@pytest.mark.parametrize(
    "command",
    [
        "tests/container/node_modules/.bin/markdownlint-cli2",
        "prettier --check .",
        "npx --no-install prettier --check .",
        "npm exec prettier --check .",
        "node node_modules/prettier/bin/prettier.cjs --check .",
        'node("node_modules/prettier/bin/prettier.cjs", "--check", ".")',
    ],
)
def test_npm_tools_must_run_through_manifest_scripts(command):
    sources = compliant_sources()
    sources["tests/container/markdown"] = command + "\n"
    assert isolation.standard_findings(sources) == [
        (
            "npm command route (tests/container/markdown)",
            "npm verification must run through scripts in the manifest that owns the pin",
        )
    ]


def test_npm_install_and_script_execution_must_share_one_manifest_route():
    sources = compliant_sources()
    sources["tests/container/markdown"] = "npm ci --prefix tests/container\nnpm run lint:markdown\n"
    assert isolation.standard_findings(sources) == [
        (
            "npm command route (tests/container/markdown)",
            "npm installation and script execution must use the same manifest in one isolation route",
        )
    ]


def test_root_install_and_script_execution_share_the_root_manifest():
    sources = compliant_sources()
    sources["Makefile"] += "\tnpm ci\n\tnpm run lint\n"
    assert isolation.standard_findings(sources) == []


def container_manifest(markdown_command='cd "$INIT_CWD" && markdownlint-cli2'):
    return json.dumps(
        {
            "scripts": {
                "lint:node": 'cd "$INIT_CWD" && prettier --check .',
                "lint:markdown": markdown_command,
            },
            "devDependencies": {"markdownlint-cli2": "0.24.2", "prettier": "3.10.3"},
        }
    )


def test_container_scripts_credit_their_own_manifest_and_native_gates(monkeypatch):
    calls = []

    def fetch(repo, path):
        calls.append(path)
        return base64.b64encode(container_manifest().encode()).decode()

    monkeypatch.setattr(github, "fetch", fetch)
    native = workflows.NativeSteps(sources=compliant_sources())
    assert isolation.apply_standard("example", native) == []
    assert native == {"markdownlint-cli2-action", "prettier"}
    assert native.manifest_paths == frozenset({"tests/container/package.json"})
    assert native.container_document is not None
    assert calls == ["tests/container/package.json"]


def test_an_unrelated_container_script_does_not_credit_the_manifest(monkeypatch):
    monkeypatch.setattr(
        github,
        "fetch",
        lambda repo, path: base64.b64encode(container_manifest("echo unrelated").encode()).decode(),
    )
    native = workflows.NativeSteps(sources=compliant_sources())
    assert isolation.apply_standard("example", native) == []
    assert native == {"prettier"}
    assert native.manifest_paths == frozenset()


def test_an_unsupported_manifest_prefix_is_reported_without_a_fetch(monkeypatch):
    def unexpected(*args):
        raise AssertionError("an unsupported manifest must not be fetched")

    monkeypatch.setattr(github, "fetch", unexpected)
    sources = compliant_sources()
    sources["tests/container/markdown"] = CONTAINER_SCRIPTS.replace("tests/container", "packages/lint")
    native = workflows.NativeSteps(sources=sources)
    assert isolation.apply_standard("example", native) == [
        (
            "npm command route (tests/container/markdown)",
            "npm routes support only package.json and tests/container/package.json",
        )
    ]
    assert native == set()


def test_a_non_root_script_must_return_to_init_cwd(monkeypatch):
    monkeypatch.setattr(
        github,
        "fetch",
        lambda repo, path: base64.b64encode(container_manifest("markdownlint-cli2").encode()).decode(),
    )
    native = workflows.NativeSteps(sources=compliant_sources())
    assert isolation.apply_standard("example", native) == [
        (
            "npm command route (tests/container/markdown)",
            "non-root npm scripts must cd to INIT_CWD for whole-repository checks",
        )
    ]
    assert native == {"prettier"}
    assert native.manifest_paths == frozenset()


def test_a_non_root_shell_script_must_return_to_init_cwd(monkeypatch):
    manifest = json.dumps({"scripts": {"lint:shell": "shellcheck scripts/*.sh"}})
    monkeypatch.setattr(github, "fetch", lambda repo, path: base64.b64encode(manifest.encode()).decode())
    sources = compliant_sources()
    sources["tests/container/markdown"] = (
        "npm ci --prefix tests/container\nnpm --prefix tests/container run lint:shell\n"
    )
    native = workflows.NativeSteps(sources=sources)
    assert isolation.apply_standard("example", native) == [
        (
            "npm command route (tests/container/markdown)",
            "non-root npm scripts must cd to INIT_CWD for whole-repository checks",
        )
    ]
    assert native == set()


def test_a_root_script_does_not_need_init_cwd(monkeypatch):
    manifest = json.dumps({"scripts": {"lint": "prettier --check ."}})
    monkeypatch.setattr(github, "fetch", lambda repo, path: base64.b64encode(manifest.encode()).decode())
    sources = {"Makefile": MAKEFILE + "\tnpm ci\n\tnpm run lint\n", ".github/workflows/test.yml": WORKFLOW}
    native = workflows.NativeSteps(sources=sources)
    assert isolation.apply_standard("example", native) == []
    assert native == {"prettier"}


def test_this_checkout_complies_with_the_standard(monkeypatch):
    root = Path(__file__).parent
    sources = {
        path: (root / path).read_text()
        for path in ("Makefile", ".github/workflows/test.yml", "tests/container/markdown")
    }
    calls = []

    def fetch(repo, path):
        calls.append(path)
        return base64.b64encode((root / path).read_bytes()).decode()

    monkeypatch.setattr(github, "fetch", fetch)
    native = workflows.NativeSteps(sources=sources)
    found = isolation.apply_standard("andornaut/github-config-drift", native)
    found += workflows.absent_step_findings(lambda _: False, "andornaut/github-config-drift", set(), native)
    found += workflows.prettier_findings("andornaut/github-config-drift", native)
    assert found == []
    assert native.manifest_paths == frozenset({"tests/container/package.json"})
    assert calls.count("tests/container/package.json") == 1
