#!/usr/bin/env python3
"""Report where a repository's lint config has drifted from the canonical one.

None of these tools can inherit a config from elsewhere, so every repository
carries a copy and copies drift. This reads each copy through `gh api`, compares
it with configs/, and prints what differs.

It reports rather than repairs. Drift runs both ways: a repository can fall
behind, and it can also be ahead, having reached a stricter position on its own,
which is worth adopting rather than reverting. Deciding which is which needs the
diff, so the diff is what this prints.

Exits 1 when anything has drifted, 0 when nothing has, and 2 when the sweep
could not be completed. That third state exists because a query that failed and
a gate nobody added both read as absence otherwise, and only one of them is an
answer.
"""

import argparse
import binascii
import json
import sys
import tomllib
from pathlib import Path

import yaml

from drift import attribution, configs, dependabot, github, inventory, workflows

# A file no parser can read is drift rather than a crash. Left to raise, it ends
# the run with a traceback and exit 1, which is the code for drift found: the
# reader cannot tell a repository with a broken file from one with a drifted one.
UNREADABLE = (yaml.YAMLError, tomllib.TOMLDecodeError, json.JSONDecodeError, binascii.Error, UnicodeDecodeError)


def check(repo, uses=None, unread=None):
    """Every drifted artifact in one repository, as (label, diff) pairs.

    `uses` accumulates the action refs seen, for the cross-repository tally that
    one repository on its own cannot produce. `unread` accumulates the
    repositories whose token settings this token may not read.
    """

    def holds(language):
        return github.holds_language(repo, language)

    found = []

    present = set()
    for label, path, canon_name, loader, locals_ in (
        ("go", ".golangci.yml", "golangci.yml", yaml.safe_load, configs.GO_LOCAL),
        ("python", "ruff.toml", "ruff.toml", tomllib.loads, configs.PYTHON_LOCAL),
        ("markdown", ".markdownlint-cli2.yaml", "markdownlint-cli2.yaml", yaml.safe_load, configs.MARKDOWN_LOCAL),
    ):
        content = github.fetch(repo, path)
        if content is None:
            continue
        present.add(label)
        canon_text = (configs.CANON / label / canon_name).read_text()
        found += configs.config_findings(loader, locals_, label, path, canon_text, github.decode(content))

    found += configs.absent_config_findings(holds, present)

    content = github.fetch(repo, "eslint.config.base.mjs")
    if content is not None:
        canon_text = (configs.CANON / "javascript" / "eslint.config.base.mjs").read_text()
        diff = configs.compare_bytes(canon_text, github.decode(content))
        if diff:
            found.append(("eslint.config.base.mjs", diff))

    content = github.fetch(repo, ".lintstagedrc")
    if content is not None:
        canon = configs.prettier_entries(json.loads((configs.CANON / "javascript" / "lintstagedrc").read_text()))
        theirs = configs.prettier_entries(json.loads(github.decode(content)))
        if canon != theirs:
            found.append((".lintstagedrc", configs.diff_trees(canon, theirs)))
    elif configs.expects_formatting_hooks(github.fetch(repo, "package.json")):
        # Reported rather than skipped, on the reasoning the step checks share:
        # a repository that never added the hook reads exactly like one whose
        # hook matched.
        found.append((".lintstagedrc", "no lint-staged config, and the repository has a package.json"))

    content = github.fetch(repo, ".husky/pre-commit")
    if content is not None:
        canon_text = (configs.CANON / "javascript" / "husky-pre-commit").read_text()
        diff = configs.compare_bytes(canon_text, github.decode(content))
        if diff:
            found.append((".husky/pre-commit", diff))
    elif configs.expects_formatting_hooks(github.fetch(repo, "package.json")):
        found.append((".husky/pre-commit", "no commit hook, and the repository has a package.json"))

    # Keep this fetch in its existing position. A call-only helper is validated
    # after its caller bodies arrive, without fetching any workflow twice more.
    attribution_index = len(found)
    bodies = {}
    content = github.fetch(repo, ".github/workflows/ai-attributions.yml")
    if content is not None:
        bodies["ai-attributions.yml"] = github.decode(content)

    stepped = set()
    for name in github.workflow_names(repo):
        content = github.fetch(repo, f".github/workflows/{name}")
        if content is None:
            continue
        text = github.decode(content)
        bodies[name] = text
        rows, carried = workflows.workflow_findings(name, text, workflows.action_release_commit)
        found += rows
        stepped |= carried
        if uses is not None:
            for action, version in workflows.actions_used(text):
                uses.setdefault(action, {}).setdefault(version, []).append(repo)

    canon_text = (configs.CANON / "attributions" / "ai-attributions.yml").read_text()
    found[attribution_index:attribution_index] = attribution.attribution_findings(canon_text, bodies)

    native = workflows.native_steps(repo, bodies)
    found += workflows.absent_step_findings(holds, repo, stepped, native)
    found += workflows.prettier_findings(repo, native)

    path = "tests/container/stock"
    content = github.fetch(repo, path)
    if content is not None:
        canon_text = (configs.CANON / "container" / "stock").read_text()
        diff = configs.compare_bytes(canon_text, github.decode(content))
        if diff:
            found.append((path, diff))

    files = [path for path, kind in github.tree_paths(repo).items() if kind == "blob"]

    def read(path):
        content = github.fetch(repo, path)
        if content is None:
            raise github.GhError(f"{repo}: {path} is in the file tree but could not be read")
        return github.decode(content)

    found += dependabot.dependabot_findings(read, files)

    settings = github.workflow_permissions(repo)
    if settings is not None:
        found += workflows.permission_findings(settings)
    elif unread is not None:
        unread.append(repo)

    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--repo", type=inventory.qualified_repo, help="check one repo (OWNER/NAME or bare @andornaut name)"
    )
    scope.add_argument(
        "--source-dir",
        type=Path,
        default=Path("~/src"),
        metavar="DIR",
        help="find @andornaut and @biniambekele checkouts under DIR (default: ~/src)",
    )
    scope.add_argument(
        "--all-remote",
        action="store_true",
        help="check all public, active, non-fork @andornaut and @biniambekele repositories",
    )
    parser.add_argument("--list-repos", action="store_true", help="print the selected names and exit")
    parser.add_argument(
        "--exclude",
        type=inventory.qualified_repo,
        action="append",
        default=[],
        metavar="REPO",
        help="drop a repository from the sweep, repeatable. --repo names one outright and is not filtered",
    )
    args = parser.parse_args()

    # The whole sweep, not each repository: a failure part way through leaves the
    # repositories after it unread, so the run has no clean result to report.
    # Collected rather than printed as it is found, so that a run which cannot be
    # completed prints nothing at all. Half a report reads as a whole one: the
    # repositories after the failure are unread, and a reader has no way to tell
    # which half is missing.
    try:
        if args.repo:
            # A repository named outright is read whatever --exclude says: the
            # exclusions describe the estate sweep, and naming one is a request
            # to look at it.
            names = [args.repo]
        else:
            excluded = {name.lower() for name in args.exclude}
            if args.all_remote:
                names = inventory.repositories()
            else:
                names = inventory.active_repositories(inventory.source_repositories(args.source_dir) - excluded)
            names = [name for name in names if name.lower() not in excluded]
            if not names:
                raise github.GhError("no active repositories match the selected scope")
            # On stderr rather than dropped quietly: the count printed at the end
            # says how many repositories were read, and a reader who cannot see
            # what was left out reads it as the whole estate.
            for name in sorted(excluded):
                print(f"excluded: {name}", file=sys.stderr)
        if args.list_repos:
            print("\n".join(names))
            return 0
        # The action tally only says something across the estate: one repository
        # cannot show that another follows the same action at a different version,
        # so --repo collects nothing and reports nothing.
        uses = None if args.repo else {}
        report = []
        unread = []
        for number, name in enumerate(names, start=1):
            # On stderr, and before the repository is read rather than after: the
            # report is buffered, so a run killed by the job's own timeout prints
            # none of it, and the last name here is the only thing that says how
            # far it reached. stdout stays the report and nothing else.
            print(f"[{number}/{len(names)}] {name}", file=sys.stderr)
            try:
                rows = check(name, uses, unread)
            except UNREADABLE as err:
                rows = [("unreadable file", f"{type(err).__name__}: {err}")]
            report += [(f"{name}: {label}", diff) for label, diff in rows]
        report += workflows.pinning(uses or {})
    except github.GhError as err:
        print(f"sweep incomplete, so nothing is reported: {err}", file=sys.stderr)
        return 2

    for heading, body in report:
        print(f"\n===== {heading}")
        print(body)

    if report:
        print(f"\n{len(report)} finding(s). Where one is a difference from configs/, read the diff")
        print("before deciding which side moves: a repository ahead of canon is worth adopting,")
        print("not reverting.")
    else:
        print(f"{len(names)} repositories checked, no drift.")
    # Said on every run it applies to, clean or not: a setting nobody could read
    # is otherwise indistinguishable from one that passed.
    if unread:
        print(f"\nNot checked: default token permissions, which this token cannot read, in {len(unread)}")
        print("repositories: " + ", ".join(unread))
    return 1 if report else 0


if __name__ == "__main__":
    sys.exit(main())
