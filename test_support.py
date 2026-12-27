"""Stubs and fixture text shared by the tests, and check-drift.py loaded as a module."""

import base64
import importlib.util
import json
import sys
from pathlib import Path

import yaml

from drift import github, workflows

# The entry point is loaded by path: its name is not a Python identifier.
module_path = Path(__file__).parent / "check-drift.py"
spec = importlib.util.spec_from_file_location("check_drift", module_path)
cd = importlib.util.module_from_spec(spec)
sys.modules["check_drift"] = cd
spec.loader.exec_module(cd)


def dependabot_yml(*entries):
    """A dependabot.yml holding (ecosystem, directory or directories) entries."""
    updates = [
        {"package-ecosystem": eco, ("directories" if isinstance(where, list) else "directory"): where}
        for eco, where in entries
    ]
    return yaml.safe_dump({"version": 2, "updates": updates})


class StubResult:
    """What subprocess.run returns, as much of it as gh() reads."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def run_returning(*results):
    """A subprocess.run stub that answers or raises with each result in turn."""
    queue = list(results)
    calls = []
    kwargs_received = []

    def run(args, **kwargs):
        calls.append(args)
        kwargs_received.append(kwargs)
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    run.calls = calls
    run.kwargs = kwargs_received
    return run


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

DIRECT_CONTAINER_ROUTE = """\
shellcheck scripts/*.sh
npm ci --prefix tests/container --ignore-scripts --no-audit
tests/container/node_modules/.bin/prettier --check .
exec tests/container/node_modules/.bin/markdownlint-cli2
"""

SCRATCH_CONTAINER_ROUTE = """\
shellcheck scripts/*.sh
mkdir -p /scratch/markdown
cp tests/container/package.json tests/container/package-lock.json /scratch/markdown/
npm ci --prefix /scratch/markdown --ignore-scripts --no-audit
/scratch/markdown/node_modules/.bin/prettier --check .
exec /scratch/markdown/node_modules/.bin/markdownlint-cli2
"""

GAME_KIT_LOOP = """\
for (const script of ["lint:types", "lint:node", "lint:markdown"]) {
  run("npm", ["run", script]);
}
"""

ASSIGNMENT_PATH_MAKEFILE = """\
DOCKER_RUN := docker run \\
\t--mount type=bind,src="$$snapshot",dst=/source,readonly \\
"""

SHELL_CASE_PATTERN = """\
case "$path" in
            */AGENTS.md|*/CLAUDE.md|*/GEMINI.md) continue ;;
esac
"""

DOCKERFILE_GLOB = """\
RUN rm -rf /var/lib/apt/lists/* \\
    && true
"""

STATEZERO_RELEASE_GLOB = """\
cp "${output_directory}"/*.tgz "${RUNNER_TEMP}/npm-package/"
"""

EXPANSION_RELEASE_GLOB = """\
cp ${output_directory}/*.tgz "${RUNNER_TEMP}/npm-package/"
"""

COMMAND_SUBSTITUTION_RELEASE_GLOB = """\
cp $(dirname "$0")/*.tgz "${RUNNER_TEMP}/npm-package/"
"""

SHELL_GLOB_PREFIXES = (SHELL_CASE_PATTERN, DOCKERFILE_GLOB)
QUOTED_GLOB_PREFIXES = (STATEZERO_RELEASE_GLOB, EXPANSION_RELEASE_GLOB, COMMAND_SUBSTITUTION_RELEASE_GLOB)

NATIVE_GATES_SOURCE = """\
shellcheck scripts/*.sh
markdownlint-cli2
prettier --check .
"""

SHELLCHECK_COMMAND = """\
stock_readonly "${shellcheck_image}" /bin/shellcheck -x -P SCRIPTDIR \\
"""
LATER_SHELL_EVIDENCE = SHELLCHECK_COMMAND + "make test\n"
QUOTED_BLOCK_COMMENT_SOURCES = (
    '"a"/*\n' + NATIVE_GATES_SOURCE + "*/\n",
    '"a"/* comment shellcheck markdownlint-cli2 prettier --check . */\n',
    '"a"/*.tgz shellcheck */\n',
)


def native_route(*paths, root_document=None):
    return workflows.NativeSteps(
        {"markdownlint-cli2-action"},
        manifest_paths=paths,
        root_document=root_document,
    )


def stock_shell(body):
    """Wrap commands in the stock_run sh -ec form used by container checks."""
    return 'STOCK_NETWORK=bridge stock_run "${markdown_image}" -- sh -ec \'\n' + body + "\n'\n"


def workflow_steps(steps):
    return SOUND.replace(
        "      - uses: actions/checkout@v7.0.1\n",
        "      - uses: actions/checkout@v7.0.1\n" + steps + "\n",
    )


def canon_step():
    text = (Path(__file__).parent / "configs" / "shell" / "shellcheck-step.yml").read_text()
    return yaml.safe_load(text)[0]


def workflow_run(source):
    """Put source in one workflow run block without joining it to another source."""
    return "      - run: |\n" + "\n".join(f"          {line}" for line in source.splitlines())


def serving(monkeypatch, files):
    """Answer each fetch from `files`, recording logical requests in path order."""
    calls = []

    def fetch(repo, path):
        calls.append(path)
        return base64.b64encode(files[path].encode()).decode() if path in files else None

    monkeypatch.setattr(github, "fetch", fetch)
    return calls


def no_package_json(monkeypatch):
    """The repository carries no package manifest, so it pins markdownlint nowhere."""
    serving(monkeypatch, {})


def package_json(*, scripts=None, pinned=False, section="devDependencies"):
    document = {}
    if scripts is not None:
        document["scripts"] = scripts
    if pinned:
        document[section] = {"markdownlint-cli2": "0.25.0"}
    return json.dumps(document)


def pinning_package_json(monkeypatch, section="devDependencies", path="package.json"):
    """Pin markdownlint-cli2 in one named manifest and no other."""
    return serving(monkeypatch, {path: package_json(pinned=True, section=section)})


def run_source(monkeypatch, source, scripts=None):
    calls = serving(monkeypatch, {"package.json": package_json(scripts=scripts or {})})
    workflow = workflow_steps(workflow_run(source))
    native = workflows.native_steps("example", {"test.yml": workflow})
    return native, calls


def raising(error):
    """A stand-in that raises rather than answering."""

    def call(*args, **kwargs):
        raise error

    return call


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


def run_check(monkeypatch, files, languages=(), workflows=(), repo="demo", uses=None):
    """check() over the fake repository, returning its findings and the calls made."""
    patches, calls = repository(files, languages, workflows)
    for name, value in patches.items():
        monkeypatch.setattr(github, name, value)
    return cd.check(repo, uses), calls
