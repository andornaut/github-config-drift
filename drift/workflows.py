"""What workflows must carry: shape, action pins, canonical steps and token settings."""

import json
import re

import yaml

from drift import configs, github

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

# Repositories whose CI runs npm scripts from a list of names in a program, which
# native_steps() cannot follow: the program, and the script that checks formatting.
PRETTIER_LISTED = {
    "andornaut/game-kit": ("scripts/container-check.ts", "lint:node"),
}

# How many repositories a complaint names before it counts them instead. The
# outlier is what the reader needs; the majority carrying the right ref is noise.
NAMED_REPOS = 5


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
    answer = github.gh("api", f"repos/{repo}/commits/{version}", "--jq", ".sha", allow_missing=True)
    if answer is None:
        return None
    sha = answer.strip()
    if not COMMIT_REF.fullmatch(sha):
        raise github.GhError(f"invalid GitHub commit for {repo}@{version}")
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
    return (label, configs.diff_trees(canon_step, theirs))


# Each gate that is compared as a step rather than as a file: the action naming
# it, the label a finding carries, the canonical step under configs/, and the
# `with:` keys a repository sets itself.
WORKFLOW_STEPS = (
    ("action-shellcheck", "ShellCheck step", ("shell", "shellcheck-step.yml"), configs.SHELL_LOCAL),
    ("markdownlint-cli2-action", "markdownlint step", ("markdown", "markdownlint-step.yml"), ()),
    ("setup-docker-action", "Docker setup step", ("container", "docker-setup-step.yml"), ()),
    ("setup-buildx-action", "Buildx setup step", ("container", "setup-buildx-step.yml"), ()),
)


# The Prettier gate, in any spelling a repository uses: the bare command, a path
# into node_modules or an argument list naming prettier.cjs. It has to cover the
# whole repository, so a check of named files does not count.
PRETTIER_CHECK = re.compile(r"\bprettier(?:\.cjs)?[\"']?,?\s+[\"']?--check[\"']?,?\s+[\"']?\.(?![\w/*])")

NPM_RUN = re.compile(r"\bnpm\s+run\s+(?:--?[\w-]+\s+)*([\w:-]+)")

CONTAINER_ROUTE = re.compile(r"tests/|\bstock_|\bmake\s")

# Where a repository keeps the commands its make targets run, in the order they
# are read. Reading stops once every gate is found.
CHECK_FILES = (
    "Makefile",
    "tests/container/check",
    "tests/container/check-stock",
    "tests/container/Dockerfile",
    "tests/container/markdown",
    "tests/container/node",
    "tests/container/python",
    "tests/container/format",
    "tests/container/checks",
    "tests/container/check.mjs",
    "tests/container/node-check",
    "tests/native/check",
    "tests/lint.sh",
    "scripts/check-local.ts",
    "scripts/check-source.ts",
)


# Every gate native_steps() can find.
NATIVE_GATES = {"action-shellcheck", "markdownlint-cli2-action", "prettier"}


def uncommented(text):
    """The text without its comment lines, so a gate named only in one is not credited."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", "//")))


def declared_steps(text):
    """Which gates these commands run."""
    found = set()
    if re.search(r"\bshellcheck\b", text, re.IGNORECASE):
        found.add("action-shellcheck")
    if "markdownlint-cli2" in text:
        found.add("markdownlint-cli2-action")
    if PRETTIER_CHECK.search(text):
        found.add("prettier")
    return found


def npm_commands(scripts, text):
    """The commands behind every `npm run` in the text, followed through the scripts."""
    commands = []
    seen = set()
    pending = NPM_RUN.findall(text)
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        command = scripts.get(name)
        if isinstance(command, str):
            commands.append(command)
            pending.extend(NPM_RUN.findall(command))
    return "\n".join(commands)


def native_steps(repo, workflows):
    """Discover native lint declarations without source approval registries."""
    commands = []
    for workflow in workflows.values():
        document = yaml.safe_load(workflow)
        if not isinstance(document, dict):
            continue
        for job in (document.get("jobs") or {}).values():
            commands.extend(step["run"] for step in job.get("steps") or [] if isinstance(step.get("run"), str))
    text = uncommented("\n".join(commands))
    scripts = None

    def carried():
        """The gates in the text so far, reading package.json once a script is called."""
        nonlocal scripts
        found = declared_steps(text)
        if found == NATIVE_GATES or not NPM_RUN.search(text):
            return found
        if scripts is None:
            content = github.fetch(repo, "package.json")
            scripts = {} if content is None else json.loads(github.decode(content)).get("scripts") or {}
        return declared_steps(text + "\n" + npm_commands(scripts, text))

    found = carried()
    if found == NATIVE_GATES or not CONTAINER_ROUTE.search(text):
        return found
    for path in CHECK_FILES:
        content = github.fetch(repo, path)
        if content is not None:
            text += "\n" + uncommented(github.decode(content))
            found = carried()
            if found == NATIVE_GATES:
                break
    return found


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
                    canon_step = yaml.safe_load(configs.CANON.joinpath(*canon_path).read_text())[0]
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
        canon_step = yaml.safe_load(configs.CANON.joinpath(*canon_path).read_text())[0]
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
    content = github.fetch(repo, "package.json")
    if content is None:
        return False
    tree = json.loads(github.decode(content))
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


def listed_prettier(repo):
    """Whether the program in PRETTIER_LISTED names its script, and that script checks formatting."""
    if repo.lower() not in PRETTIER_LISTED:
        return False
    path, script = PRETTIER_LISTED[repo.lower()]
    program = github.fetch(repo, path)
    if program is None or f'"{script}"' not in uncommented(github.decode(program)):
        return False
    package = github.fetch(repo, "package.json")
    if package is None:
        return False
    scripts = json.loads(github.decode(package)).get("scripts") or {}
    return "prettier" in declared_steps(npm_commands(scripts, f"npm run {script}"))


def prettier_findings(repo, native):
    """A finding where nothing CI runs checks the whole repository with Prettier.

    A commit hook formats staged files only, and can be skipped, so a repository
    with the hook alone is reported.
    """
    if "prettier" in native or listed_prettier(repo):
        return []
    return [("Prettier check", "CI does not run prettier --check . in this repository")]


def permission_findings(settings):
    """A repository's default token is read-only and cannot approve a pull request."""
    wanted = {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False}
    return [
        ("default token permissions", f"{key} is {json.dumps(settings.get(key))}, expected {json.dumps(value)}")
        for key, value in wanted.items()
        if settings.get(key) != value
    ]
