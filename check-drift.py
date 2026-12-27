#!/usr/bin/env python3
"""Report canonical configuration drift across GitHub repositories.

Reads each repository through `gh api`, compares shared configuration with
`configs/`, checks required gates, and prints findings rather than repairing
them. Drift runs both ways: a repository can be behind or ahead of canon, so the
diff informs which side should move.

Exits 0 when clean, 1 when drift is found, and 2 when the sweep is incomplete.
A failed query must not read as an absent file or gate.
"""

import argparse
import json
import sys
import tomllib
import traceback
from pathlib import Path

import yaml

from drift import attribution, configs, dependabot, github, inventory, isolation, ownership, workflows


def _byte_finding(repo, path, canon_path, content):
    """The finding for one fetched file compared byte for byte, or None."""
    canon_text = (configs.CANON / canon_path).read_text()
    allowed_addition = configs.STOCK_HELPER_ADDITIONS.get(repo.lower()) if path == "tests/container/stock" else None
    diff = configs.compare_bytes(canon_text, github.decode(repo, path, content), allowed_addition)
    return (path, diff) if diff else None


def _dependabot_coverage(repo):
    """Dependabot findings for one repository, reading only its file blobs."""
    files = [path for path, kind in github.tree_paths(repo).items() if kind == "blob"]

    def read(path):
        content = github.fetch(repo, path)
        if content is None:
            raise github.GhError(f"{repo}: {path} is in the file tree but could not be read")
        return github.decode(repo, path, content)

    return dependabot.dependabot_findings(read, files)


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
        found += configs.config_findings(loader, locals_, label, path, canon_text, github.decode(repo, path, content))

    found += configs.absent_config_findings(holds, present)

    content = github.fetch(repo, "eslint.config.base.mjs")
    if content is not None:
        finding = _byte_finding(repo, "eslint.config.base.mjs", "javascript/eslint.config.base.mjs", content)
        if finding:
            found.append(finding)

    content = github.fetch(repo, ".lintstagedrc")
    if content is not None:
        canon = configs.prettier_entries(json.loads((configs.CANON / "javascript" / "lintstagedrc").read_text()))
        text = github.decode(repo, ".lintstagedrc", content)
        theirs = configs.prettier_entries(github.parse_mapping(".lintstagedrc", text, json.loads))
        if canon != theirs:
            found.append((".lintstagedrc", configs.diff_trees(canon, theirs)))
    elif configs.expects_formatting_hooks(repo, github.fetch(repo, "package.json")):
        # Reported rather than skipped, on the reasoning the step checks share:
        # a repository that never added the hook reads exactly like one whose
        # hook matched.
        found.append((".lintstagedrc", "no lint-staged config, and the repository has a package.json"))

    content = github.fetch(repo, ".husky/pre-commit")
    if content is not None:
        finding = _byte_finding(repo, ".husky/pre-commit", "javascript/husky-pre-commit", content)
        if finding:
            found.append(finding)
    elif configs.expects_formatting_hooks(repo, github.fetch(repo, "package.json")):
        found.append((".husky/pre-commit", "no commit hook, and the repository has a package.json"))

    # Fetch the helper before listing workflows. Graph validation needs its body
    # alongside every caller body, and gh() answers the listing's repeated fetch
    # from cache.
    attribution_index = len(found)
    bodies = {}
    content = github.fetch(repo, ".github/workflows/ai-attributions.yml")
    if content is not None:
        bodies["ai-attributions.yml"] = github.decode(repo, ".github/workflows/ai-attributions.yml", content)

    stepped = set()
    for name in github.workflow_names(repo):
        content = github.fetch(repo, f".github/workflows/{name}")
        if content is None:
            continue
        text = github.decode(repo, f".github/workflows/{name}", content)
        bodies[name] = text
        rows, carried = workflows.workflow_findings(name, text, workflows.action_release_commit)
        found += rows
        stepped |= carried
        if uses is not None:
            for action, version in workflows.actions_used(text):
                uses.setdefault(action, {}).setdefault(version, []).append(repo)

    canon_text = (configs.CANON / "attributions" / "ai-attributions.yml").read_text()
    found[attribution_index:attribution_index] = attribution.attribution_findings(canon_text, bodies)

    native = workflows.native_steps(repo, bodies, for_standard=True)
    found += isolation.apply_standard(repo, native)
    found += workflows.absent_step_findings(holds, repo, stepped, native)
    found += workflows.prettier_findings(repo, native)

    path = "tests/container/stock"
    content = github.fetch(repo, path)
    if content is not None:
        finding = _byte_finding(repo, path, "container/stock", content)
        if finding:
            found.append(finding)

    found += _dependabot_coverage(repo)

    settings = github.workflow_permissions(repo)
    if settings is not None:
        found += workflows.permission_findings(settings)
    elif unread is not None:
        unread.append(repo)

    return found


def _parse_args():
    parser = argparse.ArgumentParser(
        description="Report canonical configuration drift across GitHub repositories.",
        epilog="Exit 0 when clean, 1 when drift is found, and 2 when the sweep is incomplete.",
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--repo",
        type=inventory.qualified_repo,
        help="check one repo (OWNER/NAME, or NAME for andornaut/NAME)",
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
        help="omit a repository from the sweep; repeatable (ignored with --repo)",
    )
    return parser.parse_args()


def main():
    args = _parse_args()

    # Buffer the whole sweep: a GhError leaves later repositories unread, so a
    # partial report could be mistaken for a complete one.
    try:
        directories = []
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
                checkouts = inventory.source_checkouts(args.source_dir)
                names = inventory.active_repositories(checkouts.keys() - excluded)
                # Archived repositories and forks too: their checkouts are as hard to delete.
                directories = [path for name, paths in checkouts.items() if name not in excluded for path in paths]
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
        report = ownership.ownership_findings(directories)
        unread = []
        for number, name in enumerate(names, start=1):
            # On stderr, and before the repository is read rather than after: the
            # report is buffered, so a run killed by the job's own timeout prints
            # none of it, and the last name here is the only thing that says how
            # far it reached. stdout stays the report and nothing else.
            print(f"[{number}/{len(names)}] {name}", file=sys.stderr)
            try:
                rows = check(name, uses, unread)
            except github.ContentError as err:
                rows = [(err.path, err.cause)]
            report += [(f"{name}: {label}", diff) for label, diff in rows]
        report += workflows.pinning(uses or {})
    except github.GhError as err:
        print(f"sweep incomplete, so nothing is reported: {err}", file=sys.stderr)
        return 2

    for heading, body in report:
        print(f"\n===== {heading}")
        print(body)

    if report:
        print(f"\n{len(report)} finding(s). For a finding with a diff, read it before deciding which side moves.")
        print("A repository ahead of canon may be worth adopting rather than reverting.")
    else:
        print(f"{len(names)} repositories checked, no drift.")
    # Said on every run it applies to, clean or not: a setting nobody could read
    # is otherwise indistinguishable from one that passed.
    if unread:
        print(f"\nNot checked: default token permissions, which this token cannot read, in {len(unread)}")
        print("repositories: " + ", ".join(unread))
    return 1 if report else 0


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception:  # noqa: BLE001 - ordinary failures only; BaseException keeps its normal behavior
        traceback.print_exc()
        exit_code = 2
    sys.exit(exit_code)
