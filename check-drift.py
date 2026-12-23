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
import base64
import binascii
import difflib
import fnmatch
import json
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path, PurePosixPath

import yaml

CANON = Path(__file__).parent / "configs"
OWNERS = ("andornaut", "biniambekele")

# Where a copy is meant to differ. Everything else is compared.
GO_LOCAL = (
    ("linters", "settings", "gosec", "excludes"),
    ("formatters", "settings", "gci", "sections"),
)
PYTHON_LOCAL = (
    ("lint", "per-file-ignores"),
    ("extend-include",),
    ("extend-exclude",),
    ("target-version",),
    # The names a sandbox injects, which only the repository running in one has.
    ("builtins",),
)
SHELL_LOCAL = ("scandir", "ignore_paths")
# The Markdown ignore list names a repository's own test data, which is meant to
# differ, so it is not compared whole. What canon names in it is still required:
# dropped_ignores below reports an entry that went missing. The step takes no
# per-repository input, so it is compared whole.
MARKDOWN_LOCAL = (("ignores",),)
# One canon ignore entry, more than one acceptable spelling. A repository that
# commits its agent skills re-includes them in .gitignore, so CI's checkout has
# them and the Markdown gate should read them; the pair below ignores everything
# else under the directory, which is the half that is still local-only. Canon
# names the whole tree, which is right for a repository that commits none of it.
#
# Each alternative is a set, and all of it has to be present: the second entry
# is what excludes the subdirectories, so a copy naming only ".agents/*" would
# leave every one of them being linted rather than just the skills.
IGNORE_ALTERNATIVES = {
    ".agents/**": (
        {".agents/**"},
        {".agents/*", ".agents/!(skills)/**"},
    ),
}

# The half of the rationale comment that holds whatever the cap is: faramir says
# "eight minutes" where the rest say "six", so the sentinel cannot name a
# duration. The cap itself is still checked, as a number or the word below, or the
# comment would be free to name a number the file no longer declares.
TIMEOUT_RATIONALE = "has hung rather than"

# The cap as the comment spells it. A file capped at a number absent here is
# asked only for the sentinel: a rationale that cannot be checked word for word
# is better than one reported as missing because this table is short.
CAP_WORDS = {
    5: "five",
    10: "ten",
    15: "fifteen",
    20: "twenty",
    30: "thirty",
    45: "forty-five",
    60: "sixty",
}

# A release tag, or the commit it points at. A forty character SHA is the
# strictest pin there is, so it must not be read as a loose one.
RELEASE_REF = re.compile(r"^v?\d+\.\d+\.\d+$")
COMMIT_REF = re.compile(r"^[0-9a-f]{40}$")
MAJOR_TAG = re.compile(r"^v\d+$")

# rust-toolchain documents a channel name as its usage, and filectrl follows it
# at the declared Rust floor beside stable, so a channel and two refs are the
# point here rather than drift. Anything past that pair, or a ref that is neither
# a channel nor a Rust version, is drift like any other.
TOOLCHAIN = "dtolnay/rust-toolchain"
CHANNEL_REF = re.compile(r"^(stable|beta|nightly)(-\d{4}-\d{2}-\d{2})?$")
RUST_VERSION = re.compile(r"^\d+\.\d+(\.\d+)?$")

# Repositories that hold shell and are meant to have no canonical ShellCheck
# step. Everything else GitHub reports as Shell is expected to carry one: the
# comparison below finds the step and skips a repository that has none, so a
# gate that was never added reads exactly like a gate that passed.
SHELL_EXEMPT = {
    # tests/lint.sh runs ShellCheck itself. It renders Jinja templates to a
    # temporary copy before checking them, which the action cannot do.
    "andornaut/ansible-ctrl",
    # The only shell here is under fixtures/, which the suite feeds to the
    # program under test rather than running.
    "andornaut/filectrl",
    # make lint runs ShellCheck from the digest-pinned image, through
    # scripts/check-local.ts, so CI and a local run check the same files.
    "andornaut/game-kit",
}


# The files Dependabot reads for each ecosystem, matched against a file name. The
# first ecosystem is the one a finding names; any of them covers the file.
MANIFESTS = tuple(
    (ecosystems, re.compile(pattern))
    for ecosystems, pattern in (
        (("npm", "bun"), r"package\.json"),
        (("cargo",), r"Cargo\.toml"),
        (("gomod",), r"go\.mod"),
        (("bundler",), r"Gemfile|.+\.gemspec"),
        (("pip", "uv"), r".*requirements.*\.(txt|in)|pyproject\.toml|setup\.(py|cfg)|Pipfile"),
        (("docker",), r"(?i)(?!.*\.dockerignore$).*(dockerfile|containerfile).*"),
        (("docker-compose",), r"(?i)(docker-)?compose(-\w+)?(\.[\w-]+)?\.ya?ml"),
        (("gitsubmodule",), r"\.gitmodules"),
        (("composer",), r"composer\.json"),
        (("maven",), r"pom\.xml"),
        (("gradle",), r"build\.gradle(\.kts)?"),
        (("nuget",), r".+\.csproj|packages\.config"),
        (("terraform",), r".+\.tf"),
        (("github-actions",), r"action\.ya?ml"),
    )
)

# Directories whose manifests nobody here maintains, so none needs an entry. An
# entry that names one anyway still counts its manifests. A submodule needs no
# line: a tree lists it as one commit, without its files.
UNMAINTAINED = {
    # Installed dependencies, committed by an action that runs from its checkout.
    "node_modules",
    # Third-party source, updated as a copy of its upstream.
    "vendor",
    "third_party",
    # Test input: an old or broken version is often the point.
    "fixtures",
    "__fixtures__",
    "testdata",
}

# The package.json keys Dependabot updates. A peer range is not one of them.
NPM_DEPENDENCIES = ("dependencies", "devDependencies", "optionalDependencies")

# The answers that say this token may not read a setting: what a workflow token
# and a user without the access are told. A rate limit is also a 403 and is not
# one of these.
DENIALS = ("Resource not accessible by", "must have repository read permissions", "Must have admin rights")


class GhError(RuntimeError):
    """A gh call that could not be completed, as opposed to one that found nothing."""


# gh exits non-zero both for a file a repository does not carry and for a call
# that never reached an answer. Only the first is a result. Reading the second as
# absence is what turns a rate-limited sweep green: `holds_language` reports the
# language missing, and the check that would have named an unconfigured gate is
# skipped. 404 is the missing-file case; everything else is retried and then
# raised.
# A file no parser can read is drift rather than a crash. Left to raise, it ends
# the run with a traceback and exit 1, which is the code for drift found: the
# reader cannot tell a repository with a broken file from one with a drifted one.
UNREADABLE = (yaml.YAMLError, tomllib.TOMLDecodeError, json.JSONDecodeError, binascii.Error, UnicodeDecodeError)

# How many repositories a complaint names before it counts them instead. The
# outlier is what the reader needs; the majority carrying the right ref is noise.
NAMED_REPOS = 5

MISSING = "HTTP 404"
ATTEMPTS = 3

# One run is one snapshot, and several files are asked for twice: the languages
# endpoint once per language, and a workflow once for its own comparison and
# again when the steps are read out of it. Answering the repeat from here keeps
# the run well under the token's hourly ceiling, which matters now that a call
# that cannot be completed ends the sweep rather than shrinking it.
_ANSWERED = {}


def gh(*args, allow_missing=False, allow_denied=False):
    """Run gh and return stdout, reusing an answer already given in this run.

    Raises GhError when the call cannot be completed, so a failure stops the
    sweep rather than reducing what it covers. Returns None only when
    allow_missing is set and the API answered 404, which is a repository that
    does not carry the file rather than a query that did not arrive.
    allow_denied returns None where this token may not read the answer, which
    GitHub says with a 403 naming the access or, for a private repository, a 404.

    A 404 is not retried: it is the answer. Anything else is, since the failures
    worth surviving here are transient, and one unattended run makes several
    hundred calls on a token that is rate limited.
    """
    key = (args, allow_missing, allow_denied)
    if key in _ANSWERED:
        return _ANSWERED[key]
    for attempt in range(ATTEMPTS):
        result = subprocess.run(  # noqa: S603
            ["gh", *args],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            _ANSWERED[key] = result.stdout
            return result.stdout
        if allow_denied and (
            MISSING in result.stderr or ("HTTP 403" in result.stderr and any(d in result.stderr for d in DENIALS))
        ):
            _ANSWERED[key] = None
            return None
        if MISSING in result.stderr:
            if allow_missing:
                _ANSWERED[key] = None
                return None
            raise GhError(f"gh {' '.join(args)}: {result.stderr.strip()}")
        if attempt < ATTEMPTS - 1:
            time.sleep(2**attempt)
    raise GhError(f"gh {' '.join(args)}: {result.stderr.strip()}")


def repositories():
    """Every public repository of either owner that is neither archived nor a fork.

    The public listing rather than the authenticated one: a workflow's
    GITHUB_TOKEN is not a user, so `user/repos` returns nothing for it.
    """
    names = []
    for owner in OWNERS:
        owned = gh(
            "api",
            f"users/{owner}/repos?per_page=100&type=owner",
            "--paginate",
            "--jq",
            ".[] | select(.archived==false and .fork==false) | .full_name",
        ).split()
        if not owned:
            raise GhError(f"the repository listing for @{owner} came back empty")
        names.extend(owned)
    return sorted(names, key=str.lower)


def checkout_origin(git_dir):
    """Return the first configured fetch URL without consulting includes or rewriting it."""
    result = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "git",
            f"--git-dir={git_dir}",
            "config",
            "--local",
            "--no-includes",
            "--null",
            "--get-all",
            "remote.origin.url",
        ],
        capture_output=True,
        text=True,
        errors="surrogateescape",
        check=False,
    )
    if result.returncode == 1 and not result.stderr:
        return ""
    if result.returncode:
        raise GhError(f"cannot read the Git origin for {git_dir.parent}")
    return result.stdout.partition("\0")[0]


def source_repositories(source_dir):
    """Find GitHub origins of the audited owners under a source directory."""
    pattern = re.compile(
        r"(?:(?:https?://|ssh://git@|git://)github\.com/|git@github\.com:)"
        r"([a-z0-9-]+/[a-z0-9_.-]+?)(?:\.git)?/?",
        re.IGNORECASE | re.ASCII,
    )

    def raise_walk_error(error):
        raise error

    names = set()
    try:
        root = source_dir.expanduser()
        if root.is_symlink():
            raise GhError(f"the source directory is a symbolic link: {root}")
        for directory, subdirs, files in root.walk(on_error=raise_walk_error):
            if ".git" not in subdirs and ".git" not in files:
                continue
            subdirs.clear()
            git_dir = directory / ".git"
            if not git_dir.is_symlink() and (match := pattern.fullmatch(checkout_origin(git_dir))):
                name = match[1].lower()
                if name.partition("/")[0] in OWNERS:
                    names.add(name)
    except (OSError, RuntimeError) as error:
        raise GhError(f"cannot scan source directory {source_dir}: {error}") from error
    return names


def active_repositories(origins):
    """Use GitHub metadata to filter archives, forks and outside transfers."""
    active = {}
    for origin in sorted(origins):
        try:
            metadata = json.loads(gh("api", f"repos/{origin}"))
        except json.JSONDecodeError as error:
            raise GhError(f"invalid GitHub repository metadata for {origin}") from error
        if (
            not isinstance(metadata, dict)
            or not isinstance(metadata.get("full_name"), str)
            or not isinstance(metadata.get("archived"), bool)
            or not isinstance(metadata.get("fork"), bool)
        ):
            raise GhError(f"incomplete GitHub repository metadata for {origin}")
        name = metadata["full_name"]
        key = name.lower()
        if not metadata["archived"] and not metadata["fork"] and key.partition("/")[0] in OWNERS:
            active[key] = name
    return sorted(active.values(), key=str.lower)


def qualified_repo(name):
    """Allow bare names as shorthand for repositories owned by @andornaut."""
    return name if "/" in name else f"andornaut/{name}"


def tree_paths(repo):
    """Every entry on the default branch as {path: type}, from one call per run.

    A file is a blob, as is a symlink, and a submodule is a commit. A truncated
    tree is unknown rather than short: a file it left out would read as one the
    repository does not hold. A repository with no commits holds nothing.
    """
    try:
        answer = gh("api", f"repos/{repo}/git/trees/HEAD?recursive=1")
    except GhError as error:
        if "Git Repository is empty" in str(error):
            return {}
        raise
    try:
        tree = json.loads(answer)
        if tree["truncated"]:
            raise GhError(f"the file tree of {repo} came back truncated")
        return {entry["path"]: entry["type"] for entry in tree["tree"]}
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise GhError(f"invalid file tree for {repo}") from error


def may_hold(repo, path):
    """Whether the default branch can answer for a path, so the call is worth making.

    The tree names every path except what lies behind a submodule or a symlink,
    which it lists as one entry. Those are still asked for.
    """
    entries = tree_paths(repo)
    above = PurePosixPath(path).parents
    return path in entries or any(entries.get(str(parent)) in ("blob", "commit") for parent in above)


def fetch(repo, path):
    """A repository's file at its default branch, or None when it has none."""
    if not may_hold(repo, path):
        return None
    return gh("api", f"repos/{repo}/contents/{path}", "--jq", ".content", allow_missing=True)


def decode(content):
    return base64.b64decode(content).decode()


def strip(tree, paths):
    """Drop the declared-local keys so what remains is the shared part."""
    for path in paths:
        node = tree
        for key in path[:-1]:
            node = node.get(key) if isinstance(node, dict) else None
            if node is None:
                break
        if isinstance(node, dict):
            node.pop(path[-1], None)
    return tree


def expects_formatting_hooks(content):
    """Private manifests that only install Coordination Kit need no npm formatting hooks."""
    if content is None:
        return False
    try:
        manifest = json.loads(decode(content))
    except ValueError:
        return True
    if not isinstance(manifest, dict) or manifest.keys() - {"name"} != {"private", "devDependencies"}:
        return True
    dependencies = manifest["devDependencies"]
    if manifest["private"] is not True or not isinstance(dependencies, dict):
        return True
    if dependencies.keys() != {"@andornaut/coordination-kit"}:
        return True
    version = dependencies["@andornaut/coordination-kit"]
    return not isinstance(version, str) or not version.strip()


def prettier_entries(tree):
    """The lint-staged entries that run prettier, which every repository shares.

    The eslint entries name the script types a repository actually holds, so they
    are its own. The prettier entry is not: a hand-written type list is how the
    hook came to cover less than `prettier --check .` does, and `*` with
    --ignore-unknown is what keeps the two the same set.
    """
    return {glob: cmd for glob, cmd in tree.items() if "prettier" in str(cmd)}


def dropped_ignores(canon_text, repo_text):
    """Canonical Markdown ignore entries a repository no longer names.

    Adding to this list is a local decision, which is why the key is not
    compared whole. Dropping from it is not: node_modules is what keeps a local
    run from walking a dependency tree that CI's checkout does not have, and the
    agent instruction files are local-only, so a copy that stops naming them
    starts linting files that are not in the repository.

    An entry IGNORE_ALTERNATIVES names is satisfied by any one of its spellings,
    and is reported under the canonical one so the finding still says what to go
    and add.
    """
    canon = yaml.safe_load(canon_text).get("ignores") or []
    theirs = set(yaml.safe_load(repo_text).get("ignores") or [])
    return [entry for entry in canon if not any(form <= theirs for form in IGNORE_ALTERNATIVES.get(entry, ({entry},)))]


def local_rules(tree):
    """Exclusion rules a repository has marked as its own are not drift."""
    rules = tree.get("linters", {}).get("exclusions", {}).get("rules")
    if isinstance(rules, list):
        tree["linters"]["exclusions"]["rules"] = [
            r for r in rules if "govet" not in (r.get("linters") or []) and "tparallel" not in (r.get("linters") or [])
        ]
    return tree


def diff_trees(canon, theirs):
    """A unified diff of two parsed configs, rendered through yaml for reading."""
    return "\n".join(
        difflib.unified_diff(
            yaml.dump(canon, sort_keys=True).splitlines(),
            yaml.dump(theirs, sort_keys=True).splitlines(),
            "canon",
            "repository",
            lineterm="",
        )
    )


def compare_structured(name, canon_text, repo_text, loader, locals_):
    canon = strip(loader(canon_text), locals_)
    theirs = strip(loader(repo_text), locals_)
    if name == "go":
        canon, theirs = local_rules(canon), local_rules(theirs)
    if canon == theirs:
        return None
    return diff_trees(canon, theirs)


def compare_bytes(canon_text, repo_text):
    if canon_text == repo_text:
        return None
    return "\n".join(
        difflib.unified_diff(canon_text.splitlines(), repo_text.splitlines(), "canon", "repository", lineterm="")
    )


class WorkflowLoader(yaml.SafeLoader):
    """Use workflow boolean spelling without changing the general YAML loader."""


WorkflowLoader.yaml_implicit_resolvers = {
    key: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:bool"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def workflow_mapping(loader, node):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if not isinstance(key, str) or key in mapping:
            raise ValueError("workflow mappings require unique string keys")
        mapping[key] = loader.construct_object(value_node, deep=True)
    return mapping


WorkflowLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$", re.IGNORECASE), list("tTfF")
)
WorkflowLoader.add_constructor("tag:yaml.org,2002:map", workflow_mapping)


def workflow_document(text):
    """Parse literal workflow mappings, rejecting duplicate and nonstring keys."""
    loader = WorkflowLoader(text)
    try:
        document = loader.get_single_data()
        return document if isinstance(document, dict) else {}
    finally:
        loader.dispose()


def same_workflow_shape(expected, subject):
    """Compare workflow values without Python's boolean and numeric coercion."""
    return json.dumps(expected, sort_keys=True) == json.dumps(subject, sort_keys=True)


def workflow_ancestors(jobs):
    """Resolve literal job dependencies, rejecting unknown jobs and cycles."""
    dependencies = {}
    for name, job in jobs.items():
        if not isinstance(job, dict):
            raise TypeError(f"job {name} is not a mapping")
        needs = job.get("needs", [])
        if isinstance(needs, str):
            needs = [needs]
        if not isinstance(needs, list) or not all(isinstance(item, str) for item in needs):
            raise ValueError(f"job {name} has nonliteral dependencies")
        dependencies[name] = needs
    ancestors = {}
    for name in jobs:
        seen, pending = set(), list(dependencies[name])
        while pending:
            dependency = pending.pop()
            if dependency == name:
                raise ValueError(f"job {name} has cyclic dependencies")
            if dependency not in jobs:
                raise ValueError(f"job {name} needs unknown job {dependency}")
            if dependency not in seen:
                seen.add(dependency)
                pending.extend(dependencies[dependency])
        ancestors[name] = seen
    return ancestors


def success_aggregate(dependencies, job):
    """Recognize only literal, fail-closed result checks for every dependency."""
    if set(job) != {"name", "needs", "if", "runs-on", "timeout-minutes", "steps"}:
        return False
    needs = job["needs"]
    if isinstance(needs, str):
        needs = [needs]
    steps = job["steps"]
    return (
        needs == dependencies
        and job["if"] in ("always()", "${{ always() }}")
        and job["runs-on"] == "ubuntu-latest"
        and type(job["timeout-minutes"]) is int
        and job["timeout-minutes"] == 15
        and isinstance(steps, list)
        and len(steps) == 1
        and isinstance(steps[0], dict)
        and set(steps[0]) <= {"name", "run"}
        and steps[0].get("run", "").strip().splitlines()
        == [f'[ "${{{{ needs.{dependency}.result }}}}" = success ]' for dependency in dependencies]
    )


def attribution_release(checkout_action, workflows, publisher):
    """A local publisher receives and verifies the event SHA after all gates."""
    if set(publisher) != {"needs", "if", "uses", "permissions", "with"}:
        return "publisher has unsupported overrides"
    if publisher["if"] != (
        "github.event_name == 'push' && (startsWith(github.ref, 'refs/tags/v') || github.ref == 'refs/heads/main')"
    ):
        return "publisher must retain the push-only success condition"
    if publisher["permissions"] != {"contents": "write"} or publisher["with"] != {"source_sha": "${{ github.sha }}"}:
        return "publisher must pass the event SHA with explicit release permissions"
    path = publisher["uses"]
    if not isinstance(path, str) or not re.fullmatch(r"\./\.github/workflows/[\w-]+\.ya?ml", path):
        return "publisher must call a literal local workflow"
    release = workflow_document(workflows.get(path.removeprefix("./.github/workflows/"), ""))
    admission = release.get("on")
    if not isinstance(admission, dict) or set(admission) != {"workflow_call"}:
        return "release workflow must be call-only"
    call = admission["workflow_call"]
    if not isinstance(call, dict) or set(call) != {"inputs"} or set(call["inputs"]) != {"source_sha"}:
        return "release workflow must declare only the required source_sha input"
    source = call["inputs"]["source_sha"]
    if not isinstance(source, dict) or not same_workflow_shape(
        {"required": True, "type": "string"}, {k: v for k, v in source.items() if k != "description"}
    ):
        return "release source_sha must be a required string without a default"
    if set(release) != {"name", "on", "permissions", "jobs"} or release["permissions"] != {"contents": "read"}:
        return "release workflow has unsupported token or shell defaults"
    jobs = release.get("jobs") or {}
    ancestors = workflow_ancestors(jobs)
    guard = {
        "name": "Verify release source",
        "runs-on": "ubuntu-latest",
        "timeout-minutes": 15,
        "steps": [
            {
                "name": "Require the validated event revision",
                "env": {"SOURCE_SHA": "${{ inputs.source_sha }}", "EVENT_SHA": "${{ github.sha }}"},
                "run": '[ "$SOURCE_SHA" = "$EVENT_SHA" ]',
            }
        ],
    }
    guards = [name for name, job in jobs.items() if same_workflow_shape(guard, job)]
    if len(guards) != 1:
        return "release workflow must verify source_sha against the event SHA"
    for name, job in jobs.items():
        if name == guards[0]:
            continue
        if guards[0] not in ancestors[name] or job.get("if") not in (
            "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')",
            "github.event_name == 'push' && github.ref == 'refs/heads/main'",
        ):
            return "each release job must depend on the source guard and retain success gating"
        if "uses" in job or job.get("continue-on-error") or "defaults" in job or "concurrency" in job:
            return "release job has unsupported status or shell overrides"
        checkouts = [step for step in job.get("steps", []) if str(step.get("uses", "")).startswith("actions/checkout@")]
        if len(checkouts) != 1 or checkouts[0].get("uses") != checkout_action:
            return "each release job must use the canonical checkout action once"
        if checkouts[0].get("with", {}).get("ref") != "${{ inputs.source_sha }}":
            return "each release checkout must use the validated source_sha"
        if any(step.get("continue-on-error") or "if" in step for step in job.get("steps", [])):
            return "release steps must run without status overrides"
    return None


def attribution_dag(canon, workflows):
    """Recognize the bounded call-only attribution contract, not expressions."""
    target = "./.github/workflows/ai-attributions.yml"
    documents = {name: workflow_document(text) for name, text in workflows.items()}
    for name, document in documents.items():
        if name == "ai-attributions.yml":
            continue
        if any(
            str(step.get("uses", "")).startswith("andornaut/ai-attributions@")
            for job in (document.get("jobs") or {}).values()
            if isinstance(job, dict)
            for step in job.get("steps", [])
        ):
            return "the canonical helper must own the only attribution action"
    callers = [
        (name, job_id)
        for name, document in documents.items()
        for job_id, job in (document.get("jobs") or {}).items()
        if isinstance(job, dict) and job.get("uses") == target
    ]
    if len(callers) != 1:
        return "call-only helper needs exactly one literal local caller"
    name, scan_id = callers[0]
    caller = documents[name]
    if set(caller) != {"name", "on", "permissions", "concurrency", "jobs"}:
        return "caller has unsupported workflow defaults or admission fields"
    admission = caller["on"]
    if not isinstance(admission, dict) or set(admission) != {"push", "pull_request", "workflow_dispatch"}:
        return "caller must own branch push, pull request and manual admission"
    push = admission["push"]
    if not isinstance(push, dict) or set(push) - {"branches", "tags"} or push.get("branches") != ["**"]:
        return "caller must admit every branch push without path filters"
    if admission["pull_request"] not in (None, {}, {"branches": ["main"]}) or admission["workflow_dispatch"] not in (
        None,
        {},
    ):
        return "caller pull request and manual admission must remain unconditional"
    if caller["permissions"] != canon["permissions"]:
        return "caller must retain canonical read permissions"
    concurrency = caller["concurrency"]
    tail = "${{" + canon["concurrency"]["group"].split("${{", 1)[1]
    group = concurrency.get("group", "") if isinstance(concurrency, dict) else ""
    prefix = group.removesuffix(tail) if isinstance(group, str) and group.endswith(tail) else ""
    if (
        not isinstance(concurrency, dict)
        or set(concurrency) != {"group", "cancel-in-progress"}
        or concurrency["cancel-in-progress"] is not True
        or re.fullmatch(r"[\w-]+-", prefix) is None
    ):
        return "caller must own canonical event, fork and branch cancellation"
    jobs = caller["jobs"]
    ancestors = workflow_ancestors(jobs)
    if jobs[scan_id] != {"uses": target}:
        return "attribution call must be unconditional without overrides"
    aggregates = [job_id for job_id, job in jobs.items() if job.get("name") == "AI attributions"]
    if len(aggregates) != 1 or not success_aggregate([scan_id], jobs[aggregates[0]]):
        return "stable AI attributions aggregate must always run and accept only scan success"
    aggregate_id = aggregates[0]
    checkout_action = canon["jobs"]["ai-attributions"]["steps"][0]["uses"]
    for job_id, job in jobs.items():
        if job_id != scan_id and "uses" not in job:
            if job.get("continue-on-error") or "defaults" in job or "concurrency" in job:
                return "validation jobs cannot override failure or shell behavior"
            if "permissions" in job and job["permissions"] != canon["permissions"]:
                return "write-permission publishing must use the validated local release workflow"
            if "if" in job:
                needs = job.get("needs", [])
                if isinstance(needs, str):
                    needs = [needs]
                if not needs or not success_aggregate(needs, job):
                    return "conditional validation jobs must check every dependency fail-closed"
        for step in job.get("steps", []):
            if step.get("continue-on-error") or step.get("if") not in (None, "always()", "${{ always() }}"):
                return "validation steps cannot mask failure or skip checks conditionally"
            if str(step.get("uses", "")).startswith("actions/checkout@") and (
                step["uses"] != checkout_action or step.get("with", {}).get("ref") != "${{ github.sha }}"
            ):
                return "caller checkouts must use the canonical action at the event SHA"
    publishers = {job_id for job_id, job in jobs.items() if job_id != scan_id and "uses" in job}
    for job_id in publishers:
        job = jobs[job_id]
        if not set(jobs) - publishers <= ancestors[job_id] or aggregate_id not in ancestors[job_id]:
            return "publisher must depend on the attribution aggregate and every validation job"
        if push.get("tags") not in (["v[0-9]+.[0-9]+.[0-9]+"], ["v*"], ["**"]):
            return "publishing caller must admit release tags"
        complaint = attribution_release(checkout_action, workflows, job)
        if complaint:
            return complaint
    allowed = {(name, node) for node in publishers | {scan_id}}
    actual = {
        (workflow_name, node)
        for workflow_name, document in documents.items()
        for node, candidate in (document.get("jobs") or {}).items()
        if isinstance(candidate, dict) and "uses" in candidate
    }
    if actual != allowed:
        return "reusable workflow calls must be the validated scan and publisher nodes"
    return None


def attribution_findings(canon_text, workflows):
    """Keep exact legacy bytes, or verify the complete call-only contract."""
    label = ".github/workflows/ai-attributions.yml"
    text = workflows.get("ai-attributions.yml")
    if text is None:
        return [(label, "no attributions workflow")]
    diff = compare_bytes(canon_text, text)
    if diff is None:
        return []
    try:
        canon = workflow_document(canon_text)
        expected = workflow_document(canon_text)
        expected["on"] = {"workflow_call": None}
        expected.pop("concurrency")
        expected["jobs"]["ai-attributions"]["steps"][0]["with"]["ref"] = "${{ github.sha }}"
        if not same_workflow_shape(expected, workflow_document(text)):
            return [(label, diff)]
        complaint = attribution_dag(canon, workflows)
    except (ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError) as error:
        complaint = f"invalid literal attribution graph: {error}"
    return [(label, complaint)] if complaint else []


def workflow_step(text, action):
    """The step running `action` out of a workflow, as a dict, or None when absent."""
    document = yaml.safe_load(text)
    if not isinstance(document, dict):
        return None
    for job in (document.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            if action in str(step.get("uses", "")):
                return step
    return None


def holds_language(repo, language):
    """Whether GitHub detects a language in the repository.

    The languages endpoint rather than a sweep for an extension: most of the
    shell scripts carry none, and linguist reads the shebang.

    One name per line, compared after splitting on lines: a name can hold a
    space, and gh ends its output with a newline that would otherwise ride along
    on the last name and stop it matching.
    """
    out = gh("api", f"repos/{repo}/languages", "--jq", "keys[]")
    return language in out.splitlines()


def workflow_names(repo):
    """Every workflow file name, so a step is found wherever it was put.

    Named files rather than test.yml alone: a step that moves is otherwise
    skipped silently, which reads the same as having no drift.
    """
    if not may_hold(repo, ".github/workflows"):
        return []
    out = gh(
        "api",
        f"repos/{repo}/contents/.github/workflows",
        "--jq",
        ".[].name",
        allow_missing=True,
    )
    # Split on lines rather than whitespace: a file name can hold a space, and a
    # name broken in two fetches as a path that does not exist, which drops the
    # whole workflow from every check below without saying so.
    return [n for n in (out or "").splitlines() if n.endswith((".yml", ".yaml"))]


def workflow_shape(text):
    """What a workflow must carry whatever it runs, as a list of complaints.

    Read out of the body already fetched to compare the steps, so these cost no
    further calls. Each is a property every workflow here holds, and losing one
    is invisible: the workflow still runs and still reports success.
    """
    document = yaml.safe_load(text)
    if not isinstance(document, dict):
        return []
    complaints = []

    # Without one a hung job runs to the six-hour default, holding a runner and
    # telling nobody.
    caps = set()
    for job_id, job in (document.get("jobs") or {}).items():
        if not isinstance(job, dict) or "uses" in job:
            continue
        if "timeout-minutes" not in job:
            complaints.append(f"job {job_id} declares no timeout-minutes")
        elif isinstance(job["timeout-minutes"], int):
            caps.add(job["timeout-minutes"])

    # Once per file, above the first declaration. Read out of the comment lines
    # rather than the whole body, so a `run:` block quoting the sentence cannot
    # stand in for the comment.
    comments = "\n".join(line for line in text.splitlines() if line.lstrip().startswith("#"))
    if caps and TIMEOUT_RATIONALE not in comments:
        complaints.append("declares timeout-minutes with no rationale comment")
    elif len(caps) == 1:
        # One cap only: the comment is written once per file and names a single
        # number, so a file declaring two would have no one right word to carry
        # and is asked for the sentinel alone.
        #
        # A comment naming a cap the file no longer declares is worse than none:
        # it reads as a reason and is not one.
        cap = next(iter(caps))
        word = CAP_WORDS.get(cap)
        if word and word not in comments and not re.search(rf"\b{cap}\b", comments):
            complaints.append(f"the rationale comment does not name the {cap} minute cap")

    # Without a top-level block the workflow takes the repository default, which
    # is read today and is a setting rather than a property of this file.
    if "permissions" not in document:
        complaints.append("declares no top-level permissions")

    return complaints


def actions_used(text):
    """Every `uses:` ref in a workflow, as (action, version) pairs."""
    pairs = []
    for line in text.splitlines():
        match = re.match(r"\s*(?:-\s+)?uses:\s*([^\s#]+)", line)
        if not match:
            continue
        ref = match.group(1).strip("\"'")
        if ref.startswith("./") or "@" not in ref:
            continue
        action, _, version = ref.rpartition("@")
        pairs.append((action, version))
    return pairs


def deliberate_ref(action, version):
    """Whether following `action` at `version` is a choice rather than a loose pin."""
    if RELEASE_REF.match(version) or COMMIT_REF.match(version):
        return True
    # The operator's own actions are followed at a major tag, so a consumer moves
    # with the releases that keep faith with it and stops at the one that does not.
    if action.startswith("andornaut/") and MAJOR_TAG.match(version):
        return True
    if action == TOOLCHAIN:
        return bool(CHANNEL_REF.match(version) or RUST_VERSION.match(version))
    return False


def carriers(repos):
    """The repositories carrying a ref, named while there are few enough to name."""
    unique = sorted(set(repos))
    if len(unique) > NAMED_REPOS:
        return f"{len(unique)} repositories"
    return ", ".join(unique)


def action_release_commit(action, version):
    """Resolve a release tag in the upstream action repository."""
    repo = "/".join(action.split("/", 2)[:2])
    answer = gh("api", f"repos/{repo}/commits/{version}", "--jq", ".sha", allow_missing=True)
    if answer is None:
        return None
    sha = answer.strip()
    if not COMMIT_REF.fullmatch(sha):
        raise GhError(f"invalid GitHub commit for {repo}@{version}")
    return sha


def action_version_count(action, versions):
    """Resolve release tags only when comparing them with immutable pins."""
    if not any(COMMIT_REF.fullmatch(version) for version in versions):
        return len(versions)
    resolved = set(versions)
    for version in versions:
        if RELEASE_REF.fullmatch(version) and (sha := action_release_commit(action, version)):
            resolved.remove(version)
            resolved.add(sha)
    return len(resolved)


def pinning(uses):
    """Actions followed at a loose ref, or at more than one version across repositories.

    Cross-repository by nature: one repository cannot show that another pins the
    same action differently, which is the drift worth hearing about.
    """
    found = []
    for action in sorted(uses):
        versions = uses[action]
        loose = sorted(v for v in versions if not deliberate_ref(action, v))
        if loose:
            # Named with the repositories that carry them: the point of the tally
            # is to say where to go, and the caller already holds that list.
            where = "; ".join(f"{v} in {carriers(versions[v])}" for v in loose)
            found.append((action, f"followed at a ref that is not a release: {where}"))
            continue
        if action == TOOLCHAIN:
            # A channel and a floor is the pair that is deliberate. Two channels,
            # or two declared floors, is the same drift as anywhere else.
            channels = [v for v in versions if CHANNEL_REF.match(v)]
            floors = [v for v in versions if RUST_VERSION.match(v)]
            if len(channels) > 1 or len(floors) > 1:
                spread = "; ".join(f"{v} in {carriers(versions[v])}" for v in sorted(versions))
                found.append((action, f"followed at {len(versions)} versions across repositories: {spread}"))
            continue
        count = action_version_count(action, versions)
        if count > 1:
            spread = "; ".join(f"{v} in {carriers(versions[v])}" for v in sorted(versions))
            found.append((action, f"followed at {count} versions across repositories: {spread}"))
    return found


def config_findings(loader, locals_, label, path, canon_text, repo_text):
    """Every finding for one lint config a repository does carry."""
    found = []
    diff = compare_structured(label, canon_text, repo_text, loader, locals_)
    if diff:
        found.append((path, diff))
    # The Markdown ignore list is not compared whole, so the entries canon names
    # in it are asked for separately.
    if label == "markdown":
        missing = dropped_ignores(canon_text, repo_text)
        if missing:
            found.append((path, "ignores no longer names: " + ", ".join(missing)))
    return found


def absent_config_findings(holds, present):
    """Findings for a lint config a repository is expected to carry and does not.

    `holds` answers whether GitHub reports a language, and is asked only where a
    config is missing, so a repository carrying both costs no languages call.
    """
    found = []
    # Every repository here holds at least a README.md, so a missing Markdown
    # config is a gate nobody added rather than one that does not apply.
    if "markdown" not in present:
        found.append((".markdownlint-cli2.yaml", "no markdownlint config, and every repository here holds Markdown"))
    # Go and Python are skipped where the language is absent. A repository that
    # holds the language and carries no config has a gate nobody added, which
    # reads exactly like one every file passed.
    for label, path, language in (("go", ".golangci.yml", "Go"), ("python", "ruff.toml", "Python")):
        if label not in present and holds(language):
            found.append((path, f"no {label} config, and GitHub reports {language}"))
    return found


def step_finding(drop, label, canon_step, theirs, resolve_release=None):
    """A diff of one workflow step against canon, or None where they agree.

    `drop` names the `with:` keys a repository sets itself, removed from both
    sides first.
    """
    for key in drop:
        (canon_step.get("with") or {}).pop(key, None)
        (theirs.get("with") or {}).pop(key, None)
    canon_action, _, tag = str(canon_step.get("uses", "")).rpartition("@")
    their_action, _, sha = str(theirs.get("uses", "")).rpartition("@")
    if (
        resolve_release is not None
        and canon_action == their_action
        and RELEASE_REF.fullmatch(tag)
        and COMMIT_REF.fullmatch(sha)
        and resolve_release(canon_action, tag) == sha
    ):
        theirs["uses"] = canon_step["uses"]
    if canon_step == theirs:
        return None
    return (label, diff_trees(canon_step, theirs))


# Each gate that is compared as a step rather than as a file: the action naming
# it, the label a finding carries, the canonical step under configs/, and the
# `with:` keys a repository sets itself.
WORKFLOW_STEPS = (
    ("action-shellcheck", "ShellCheck step", ("shell", "shellcheck-step.yml"), SHELL_LOCAL),
    ("markdownlint-cli2-action", "markdownlint step", ("markdown", "markdownlint-step.yml"), ()),
    ("setup-docker-action", "Docker setup step", ("container", "docker-setup-step.yml"), ()),
    ("setup-buildx-action", "Buildx setup step", ("container", "setup-buildx-step.yml"), ()),
)


def native_steps(repo, workflows):
    """Discover native lint declarations without source approval registries."""
    commands = []
    for workflow in workflows.values():
        document = yaml.safe_load(workflow)
        if not isinstance(document, dict):
            continue
        for job in (document.get("jobs") or {}).values():
            commands.extend(step["run"] for step in job.get("steps") or [] if isinstance(step.get("run"), str))
    text = "\n".join(commands)

    def declared():
        found = set()
        if re.search(r"\bshellcheck\b", text, re.IGNORECASE):
            found.add("action-shellcheck")
        if "markdownlint-cli2" in text:
            found.add("markdownlint-cli2-action")
        return found

    carried = declared()
    if len(carried) == 2:
        return carried
    npm_run = re.compile(r"\bnpm\s+run\s+([\w:-]+)")
    pending = npm_run.findall(text)
    if pending:
        content = fetch(repo, "package.json")
        if content is not None:
            scripts = json.loads(decode(content)).get("scripts") or {}
            seen = set()
            while pending:
                name = pending.pop()
                if name in seen:
                    continue
                seen.add(name)
                command = scripts.get(name)
                if isinstance(command, str):
                    commands.append(command)
                    pending.extend(npm_run.findall(command))
            text = "\n".join(commands)
            carried = declared()
    container_route = r"tests/container/|\bstock_|\bmake\s+(?:(?:check|lint)(?:\s|$)|\$\{\{\s*matrix\.)"
    if len(carried) == 2 or not re.search(container_route, text):
        return carried
    for path in (
        "Makefile",
        "tests/container/check",
        "tests/container/check-stock",
        "tests/container/Dockerfile",
        "tests/container/markdown",
        "tests/container/node",
        "tests/container/python",
    ):
        content = fetch(repo, path)
        if content is not None:
            text += "\n" + decode(content)
            carried = declared()
            if len(carried) == 2:
                break
    return carried


def workflow_findings(name, text, resolve_release=None):
    """Every finding in one workflow body, and which canonical steps it carries.

    The steps carried are returned rather than their absence reported here: a
    repository is asked for a step once across every workflow it has, not once
    per file.
    """
    found = [(f"workflow shape ({name})", complaint) for complaint in workflow_shape(text)]
    stepped = set()
    for action, label, canon_path, drop in WORKFLOW_STEPS:
        if action in {"setup-docker-action", "setup-buildx-action"}:
            document = yaml.safe_load(text)
            for job_id, job in (document.get("jobs") or {}).items():
                for index, step in enumerate(job.get("steps") or [], 1):
                    if f"docker/{action}@" not in str(step.get("uses", "")):
                        continue
                    stepped.add(action)
                    canon_step = yaml.safe_load(CANON.joinpath(*canon_path).read_text())[0]
                    compared = dict(step)
                    if compared.get("if") == "runner.os == 'Linux'":
                        compared.pop("if")
                    finding = step_finding(
                        drop, f"{label} ({name}: {job_id}, step {index})", canon_step, compared, resolve_release
                    )
                    if finding:
                        found.append(finding)
            continue
        theirs = workflow_step(text, action)
        if theirs is None:
            continue
        stepped.add(action)
        canon_step = yaml.safe_load(CANON.joinpath(*canon_path).read_text())[0]
        finding = step_finding(drop, f"{label} ({name})", canon_step, theirs, resolve_release)
        if finding:
            found.append(finding)
    return found, stepped


def pins_markdownlint(repo):
    """Whether the repository pins markdownlint-cli2 itself.

    A repository that names the tool in package.json runs it from its own
    lockfile, so a local run and CI gate on the version a commit here declares.
    The action bundles its own copy, and its tag is bumped through the
    github-actions ecosystem while the lockfile is bumped through npm: carrying
    both is two pins of one tool, free to drift apart, and the local run is then
    checking against a version CI does not use.
    """
    content = fetch(repo, "package.json")
    if content is None:
        return False
    tree = json.loads(decode(content))
    return any("markdownlint-cli2" in (tree.get(key) or {}) for key in ("dependencies", "devDependencies"))


def absent_step_findings(holds, repo, stepped, container_stepped=(), container_shell=False):
    """Findings for a canonical step no workflow in the repository carries.

    Comparing a step only where one exists says nothing about a repository that
    holds shell and never added it, and that repository is the one worth hearing
    about. SHELL_EXEMPT names the ones that lint shell some other way.

    The Markdown gate has the same escape, derived rather than listed: a
    repository holding its own pin is running the tool from that.
    """
    found = []
    if (
        "action-shellcheck" not in set(stepped) | set(container_stepped)
        and repo.lower() not in SHELL_EXEMPT
        and (container_shell or holds("Shell"))
    ):
        found.append(("ShellCheck step", "no ShellCheck step in any workflow, and the repository holds shell"))
    pinned = pins_markdownlint(repo)
    if "markdownlint-cli2-action" not in set(stepped) | set(container_stepped) and not pinned:
        found.append(
            ("markdownlint step", "no markdownlint step in any workflow, and every repository here holds Markdown")
        )
    if "markdownlint-cli2-action" in stepped and pinned:
        found.append(
            (
                "markdownlint step",
                (
                    "the action step and a package.json pin, which are two pins of one tool: "
                    "the lockfile is bumped through npm and the action's tag through github-actions, "
                    "so a local run and this gate can end up on different versions"
                ),
            )
        )
    if "markdownlint-cli2-action" in stepped and "markdownlint-cli2-action" in container_stepped:
        found.append(("markdownlint step", "the action step and a container pin are two pins of one tool"))
    return found


def workflow_permissions(repo):
    """The repository's default workflow token settings, or None where unreadable.

    The endpoint needs admin access, which the scheduled workflow's token does
    not have.
    """
    out = gh("api", f"repos/{repo}/actions/permissions/workflow", allow_denied=True)
    return None if out is None else json.loads(out)


def permission_findings(settings):
    """A repository's default token is read-only and cannot approve a pull request."""
    wanted = {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False}
    return [
        ("default token permissions", f"{key} is {json.dumps(settings.get(key))}, expected {json.dumps(value)}")
        for key, value in wanted.items()
        if settings.get(key) != value
    ]


def manifest_ecosystems(path):
    """The ecosystems that read a file, or none where it is not a manifest."""
    name = PurePosixPath(path).name
    for ecosystems, pattern in MANIFESTS:
        if pattern.fullmatch(name):
            return ecosystems
    if PurePosixPath(path).parent.name == "requirements" and name.endswith((".txt", ".in")):
        return ("pip", "uv")
    return ()


def manifest_directories(path):
    """The `directory` values from which Dependabot reads a manifest.

    For Python requirements files it also reads one level of subdirectories.
    """
    parent = PurePosixPath("/", path).parent
    directories = [str(parent)]
    if "pip" in manifest_ecosystems(path) and path.endswith((".txt", ".in")) and parent.name:
        directories.append(str(parent.parent))
    return directories


def entry_directories(update):
    """The directory patterns of one entry. Only `directories` takes a glob, so a
    `directory` holding one names nothing.
    """
    single = update.get("directory")
    listed = update.get("directories") or []
    if single is not None:
        listed = [] if "*" in str(single) else [single]
    return ["/" + str(item).strip("/") for item in listed]


def glob_match(path, pattern):
    """Path matching where `*` is one segment and `**` any number of them.

    PurePosixPath.full_match does this from Python 3.13.
    """

    def match(parts, wanted):
        if not wanted:
            return not parts
        if wanted[0] == "**":
            return any(match(parts[i:], wanted[1:]) for i in range(len(parts) + 1))
        return bool(parts) and fnmatch.fnmatchcase(parts[0], wanted[0]) and match(parts[1:], wanted[1:])

    return match(PurePosixPath(path).parts, PurePosixPath(pattern).parts)


def matches(directories, pattern):
    return any(glob_match(directory, pattern) for directory in directories)


def has_nothing_to_update(path, text):
    """Whether an uncovered manifest declares nothing Dependabot would update."""
    name = PurePosixPath(path).name
    ecosystems = manifest_ecosystems(path)
    if name == "package.json":
        return not any(json.loads(text).get(key) for key in NPM_DEPENDENCIES)
    if name == "pyproject.toml":
        tree = tomllib.loads(text)
        project = tree.get("project", {})
        return not (
            project.get("dependencies")
            or project.get("optional-dependencies")
            or tree.get("dependency-groups")
            or tree.get("build-system", {}).get("requires")
            or tree.get("tool", {}).get("poetry")
        )
    if name == "setup.cfg":
        return not re.search(r"^(install_requires|setup_requires|\[options\.extras_require\])", text, re.MULTILINE)
    if "docker" in ecosystems:
        return not re.search(r"^\s*FROM\s", text, re.MULTILINE | re.IGNORECASE)
    if "docker-compose" in ecosystems:
        # A service that only builds is updated through its Dockerfile.
        return not re.search(r"^\s*image:", text, re.MULTILINE)
    if "github-actions" in ecosystems:
        return not actions_used(text)
    return False


def workspace_patterns(paths, read, path):
    """The member patterns, and the excluded ones, of a workspace root manifest."""
    if path.name == "Cargo.toml":
        workspace = tomllib.loads(read(str(path))).get("workspace", {})
        return workspace.get("members", []), workspace.get("exclude", [])
    declared = json.loads(read(str(path))).get("workspaces") or []
    patterns = list(declared.get("packages", []) if isinstance(declared, dict) else declared)
    pnpm = str(path.with_name("pnpm-workspace.yaml"))
    if pnpm in paths:
        patterns += (yaml.safe_load(read(pnpm)) or {}).get("packages", [])
    members = [p for p in patterns if not p.startswith("!")]
    return members, [p[1:] for p in patterns if p.startswith("!")]


def workspace_member(paths, read, covered, path):
    """Whether a covered workspace root above a manifest names it as a member."""
    manifest = PurePosixPath(path)
    if manifest.name not in ("package.json", "Cargo.toml"):
        return False
    for above in manifest.parent.parents:
        root = above / manifest.name
        if str(root) not in paths or not covered(str(root)):
            continue
        member = manifest.parent.relative_to(above)
        members, excluded = workspace_patterns(paths, read, root)
        if any(glob_match(member, p) for p in members) and not any(glob_match(member, p) for p in excluded):
            return True
    return False


def kubernetes_manifest(paths, read, pattern):
    """Whether a directory holds the YAML the docker ecosystem also reads."""
    return any(
        path.endswith((".yml", ".yaml"))
        and matches(manifest_directories(path), pattern)
        and re.search(r"^apiVersion:", read(path), re.MULTILINE)
        for path in paths
    )


def dependabot_findings(read, paths):
    """Manifests no Dependabot entry covers, and entries that cover no manifest.

    `paths` is every file in the repository and `read` returns the text of one,
    asked only where the names alone do not settle it.
    """
    label = ".github/dependabot.yml"
    document = yaml.safe_load(read(label)) if label in paths else {"updates": []}
    updates = document.get("updates") if isinstance(document, dict) else None
    if not isinstance(updates, list) or not all(isinstance(update, dict) for update in updates):
        return [(label, "no list of updates")]
    entries = [(update.get("package-ecosystem"), entry_directories(update)) for update in updates]

    def covers(ecosystems, directories):
        return any(
            ecosystem in ecosystems and any(matches(directories, pattern) for pattern in patterns)
            for ecosystem, patterns in entries
        )

    def covered(path):
        return covers(manifest_ecosystems(path), manifest_directories(path))

    complaints = []
    workflows = [p for p in paths if re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", p)]
    if workflows and not covers(("github-actions",), ["/", "/.github/workflows"]):
        complaints.append("no github-actions entry for /, and the repository has workflows")

    held = set(paths)
    for path in sorted(held):
        ecosystems = manifest_ecosystems(path)
        if (
            not ecosystems
            or UNMAINTAINED & set(PurePosixPath(path).parts[:-1])
            or covered(path)
            or workspace_member(held, read, covered, path)
            or has_nothing_to_update(path, read(path))
        ):
            continue
        complaints.append(f"no {ecosystems[0]} entry for {manifest_directories(path)[0]} ({path})")

    known = {ecosystem for ecosystems, _ in MANIFESTS for ecosystem in ecosystems}
    for ecosystem, patterns in entries:
        if ecosystem not in known:
            complaints.append(f"cannot check the {ecosystem} entry: MANIFESTS does not list its files")
            continue
        if not patterns:
            complaints.append(f"the {ecosystem} entry names no directory, or a glob outside `directories`")
        for pattern in patterns:
            found = any(
                ecosystem in manifest_ecosystems(path) and matches(manifest_directories(path), pattern)
                for path in paths
            )
            if ecosystem == "github-actions" and pattern in ("/", "/.github/workflows"):
                found = found or bool(workflows)
            if ecosystem == "docker":
                found = found or kubernetes_manifest(paths, read, pattern)
            if not found:
                complaints.append(f"the {ecosystem} entry for {pattern} has no manifest")

    return [(label, "\n".join(complaints))] if complaints else []


def check(repo, uses=None, unread=None):
    """Every drifted artifact in one repository, as (label, diff) pairs.

    `uses` accumulates the action refs seen, for the cross-repository tally that
    one repository on its own cannot produce. `unread` accumulates the
    repositories whose token settings this token may not read.
    """

    def holds(language):
        return holds_language(repo, language)

    found = []

    present = set()
    for label, path, canon_name, loader, locals_ in (
        ("go", ".golangci.yml", "golangci.yml", yaml.safe_load, GO_LOCAL),
        ("python", "ruff.toml", "ruff.toml", tomllib.loads, PYTHON_LOCAL),
        ("markdown", ".markdownlint-cli2.yaml", "markdownlint-cli2.yaml", yaml.safe_load, MARKDOWN_LOCAL),
    ):
        content = fetch(repo, path)
        if content is None:
            continue
        present.add(label)
        canon_text = (CANON / label / canon_name).read_text()
        found += config_findings(loader, locals_, label, path, canon_text, decode(content))

    found += absent_config_findings(holds, present)

    content = fetch(repo, "eslint.config.base.mjs")
    if content is not None:
        canon_text = (CANON / "javascript" / "eslint.config.base.mjs").read_text()
        diff = compare_bytes(canon_text, decode(content))
        if diff:
            found.append(("eslint.config.base.mjs", diff))

    content = fetch(repo, ".lintstagedrc")
    if content is not None:
        canon = prettier_entries(json.loads((CANON / "javascript" / "lintstagedrc").read_text()))
        theirs = prettier_entries(json.loads(decode(content)))
        if canon != theirs:
            found.append((".lintstagedrc", diff_trees(canon, theirs)))
    elif expects_formatting_hooks(fetch(repo, "package.json")):
        # Reported rather than skipped, on the reasoning the step checks share:
        # a repository that never added the hook reads exactly like one whose
        # hook matched.
        found.append((".lintstagedrc", "no lint-staged config, and the repository has a package.json"))

    content = fetch(repo, ".husky/pre-commit")
    if content is not None:
        canon_text = (CANON / "javascript" / "husky-pre-commit").read_text()
        diff = compare_bytes(canon_text, decode(content))
        if diff:
            found.append((".husky/pre-commit", diff))
    elif expects_formatting_hooks(fetch(repo, "package.json")):
        found.append((".husky/pre-commit", "no commit hook, and the repository has a package.json"))

    # Keep this fetch in its existing position. A call-only helper is validated
    # after its caller bodies arrive, without fetching any workflow twice more.
    attribution_index = len(found)
    workflows = {}
    content = fetch(repo, ".github/workflows/ai-attributions.yml")
    if content is not None:
        workflows["ai-attributions.yml"] = decode(content)

    stepped = set()
    for name in workflow_names(repo):
        content = fetch(repo, f".github/workflows/{name}")
        if content is None:
            continue
        text = decode(content)
        workflows[name] = text
        rows, carried = workflow_findings(name, text, action_release_commit)
        found += rows
        stepped |= carried
        if uses is not None:
            for action, version in actions_used(text):
                uses.setdefault(action, {}).setdefault(version, []).append(repo)

    canon_text = (CANON / "attributions" / "ai-attributions.yml").read_text()
    found[attribution_index:attribution_index] = attribution_findings(canon_text, workflows)

    native = native_steps(repo, workflows)
    found += absent_step_findings(holds, repo, stepped, native)

    path = "tests/container/stock"
    content = fetch(repo, path)
    if content is not None:
        canon_text = (CANON / "container" / "stock").read_text()
        diff = compare_bytes(canon_text, decode(content))
        if diff:
            found.append((path, diff))

    files = [path for path, kind in tree_paths(repo).items() if kind == "blob"]

    def read(path):
        content = fetch(repo, path)
        if content is None:
            raise GhError(f"{repo}: {path} is in the file tree but could not be read")
        return decode(content)

    found += dependabot_findings(read, files)

    settings = workflow_permissions(repo)
    if settings is not None:
        found += permission_findings(settings)
    elif unread is not None:
        unread.append(repo)

    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--repo", type=qualified_repo, help="check one repo (OWNER/NAME or bare @andornaut name)")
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
        type=qualified_repo,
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
                names = repositories()
            else:
                names = active_repositories(source_repositories(args.source_dir) - excluded)
            names = [name for name in names if name.lower() not in excluded]
            if not names:
                raise GhError("no active repositories match the selected scope")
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
        report += pinning(uses or {})
    except GhError as err:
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
