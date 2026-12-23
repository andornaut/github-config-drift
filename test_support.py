"""Stubs and fixture text shared by the tests, and check-drift.py loaded as a module."""

import base64
import importlib.util
import sys
from pathlib import Path

import yaml

from drift import github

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
    """A subprocess.run stub that answers with each result in turn."""
    queue = list(results)
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    run.calls = calls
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
