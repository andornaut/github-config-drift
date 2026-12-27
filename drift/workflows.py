"""What workflows must carry: shape, action pins, canonical steps and token settings."""

import json
import re

import yaml
from yaml.nodes import MappingNode, ScalarNode

from drift import configs, github

# The rationale sentinel omits a duration so workflows can state different caps.
TIMEOUT_RATIONALE = "has hung rather than"

# Accepted words for integer caps; numeric spelling is also accepted.
CAP_WORDS = {5: "five", 10: "ten", 15: "fifteen", 20: "twenty", 30: "thirty", 45: "forty-five", 60: "sixty"}

# A release tag or its commit; a forty character SHA is never a loose pin.
RELEASE_REF = re.compile(r"^v?\d+\.\d+\.\d+$")

COMMIT_REF = re.compile(r"^[0-9a-f]{40}$")

MAJOR_TAG = re.compile(r"^v\d+$")

# rust-toolchain allows one channel and one declared Rust floor; more are drift.
# Release and commit pins follow the general rule; other ref forms are loose.
TOOLCHAIN = "dtolnay/rust-toolchain"

CHANNEL_REF = re.compile(r"^(stable|beta|nightly)(-\d{4}-\d{2}-\d{2})?$")

RUST_VERSION = re.compile(r"^\d+\.\d+(\.\d+)?$")

# Repositories that hold shell and are meant to have no canonical ShellCheck
# step. Every other repository GitHub reports as Shell is expected to carry one;
# absent_step_findings() reports a missing step rather than treating it as passed.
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

# Name affected repositories in small findings and count larger sets to keep
# the report readable.
NAMED_REPOS = 5


def _workflow_error(document):
    """A complaint for invalid job or step container shapes, or None."""
    jobs = document.get("jobs")
    if jobs is None:
        return None
    if not isinstance(jobs, dict):
        return "jobs must be a mapping"
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            return f"job {job_id} must be a mapping"
        if "steps" not in job:
            continue
        steps = job["steps"]
        if not isinstance(steps, list):
            return f"job {job_id} steps must be a list"
        if not all(isinstance(step, dict) for step in steps):
            return f"job {job_id} steps must contain only mappings"
    return None


def _workflow_document(path, text):
    return github.parse_mapping(path, text, yaml.safe_load, _workflow_error)


def _package_error(document):
    for key in ("scripts", "dependencies", "devDependencies"):
        if key in document and document[key] is not None and not isinstance(document[key], dict):
            return f"{key} must be a mapping"
    return None


def package_document(repo, path, content):
    text = github.decode(repo, path, content)
    return github.parse_mapping(path, text, json.loads, _package_error)


def workflow_step(text, action, document=None):
    """The step running `action` out of a workflow, as a dict, or None when absent."""
    if document is None:
        document = yaml.safe_load(text)
    if not isinstance(document, dict):
        return None
    for job in (document.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            if action in str(step.get("uses", "")):
                return step
    return None


def _timeout_declaration_lines(text, document):
    """Zero-based lines of actual, non-reusable job timeout keys."""

    def values(node, key):
        return [value for key_node, value in node.value if isinstance(key_node, ScalarNode) and key_node.value == key]

    root = yaml.compose(text, Loader=yaml.SafeLoader)
    if not isinstance(root, MappingNode):
        return []
    jobs = values(root, "jobs")
    if not jobs or not isinstance(jobs[-1], MappingNode):
        return []
    parsed_jobs = document.get("jobs") or {}
    declarations = []
    for job_key, job_node in jobs[-1].value:
        if not isinstance(job_key, ScalarNode) or not isinstance(job_node, MappingNode):
            continue
        job = parsed_jobs.get(job_key.value)
        if not isinstance(job, dict) or "uses" in job:
            continue
        declarations.extend(
            key_node.start_mark.line
            for key_node, _ in job_node.value
            if isinstance(key_node, ScalarNode) and key_node.value == "timeout-minutes"
        )
    return declarations


def _comment_block(lines, number):
    """The contiguous comment block containing one zero-based comment line."""
    start = number
    end = number + 1
    while start > 0 and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    while end < len(lines) and lines[end].lstrip().startswith("#"):
        end += 1
    return "\n".join(lines[start:end])


def workflow_shape(text, document=None):
    """Return complaints for required workflow properties, read from the fetched body.
    Losing one is invisible because the workflow still runs and reports success.
    """
    if document is None:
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

    # Exactly one rationale belongs above the first actual `timeout-minutes` key.
    # Key marks exclude run-block text; parsed jobs exclude reusable calls.
    lines = text.splitlines()
    declarations = _timeout_declaration_lines(text, document) if caps else []
    first_timeout = declarations[0] if declarations else None
    rationales = [
        (number, line)
        for number, line in enumerate(lines)
        if line.lstrip().startswith("#") and TIMEOUT_RATIONALE in line
    ]
    if caps and not rationales:
        complaints.append("declares timeout-minutes with no rationale comment")
    elif caps and len(rationales) > 1:
        complaints.append("declares timeout-minutes with duplicate rationale comments")
    elif caps and (first_timeout is None or rationales[0][0] > first_timeout):
        complaints.append("the rationale comment is not above the first timeout-minutes declaration")
    elif caps and len(caps) == 1:
        # Multiple caps and unlisted integer caps skip only the wording check. For
        # one listed integer cap, its contiguous rationale block must name the cap
        # numerically or with the word above.
        cap = next(iter(caps))
        word = CAP_WORDS.get(cap)
        rationale = _comment_block(lines, rationales[0][0])
        if word and word not in rationale and not re.search(rf"\b{cap}\b", rationale):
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
    """Report loose refs or versions across repositories, which one repository cannot show."""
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
    """Return a canon diff or None; drop names local with: keys removed from both sides."""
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


# Gates compared as steps: action, finding label, canonical step, and local `with:` keys.
WORKFLOW_STEPS = (
    ("action-shellcheck", "ShellCheck step", ("shell", "shellcheck-step.yml"), configs.SHELL_LOCAL),
    ("markdownlint-cli2-action", "markdownlint step", ("markdown", "markdownlint-step.yml"), ()),
    ("setup-docker-action", "Docker setup step", ("container", "docker-setup-step.yml"), ()),
    ("setup-buildx-action", "Buildx setup step", ("container", "setup-buildx-step.yml"), ()),
)


# Prettier in any supported spelling must check the whole repository;
# a check of named files does not count.
PRETTIER_CHECK = re.compile(r"\bprettier(?:\.cjs)?[\"']?,?\s+[\"']?--check[\"']?,?\s+[\"']?\.(?![\w/*])")
_PRETTIER_PATH = r"(?P<path_quote>['\"])[^'\"]*\bprettier(?:\.cjs)?[^'\"]*(?P=path_quote)"
_PRETTIER_CALL_ARGS = (
    r"\s*,\s*(?P<check_quote>['\"])--check(?P=check_quote)"
    r"\s*,\s*(?P<dot_quote>['\"])\.(?P=dot_quote)\s*\)"
)
_PRETTIER_SHELL_ARGS = (
    r"[ \t]+(?P<check_quote>['\"]?)--check(?P=check_quote)"
    r"[ \t]+(?P<dot_quote>['\"]?)\.(?P=dot_quote)(?![\w/*])"
)
NODE_PRETTIER_CALL = re.compile(r"\bnode\s*\(\s*" + _PRETTIER_PATH + _PRETTIER_CALL_ARGS)
NODE_PRETTIER_COMMAND = re.compile(r"\bnode[ \t]+" + _PRETTIER_PATH + _PRETTIER_SHELL_ARGS)
QUOTED_PRETTIER_COMMAND = re.compile(_PRETTIER_PATH + _PRETTIER_SHELL_ARGS)
SHELL_WRAPPER = re.compile(r"(?:exec|command|npx)(?:\s+--?[\w-]+)*")

NPM_RUN = re.compile(r"\bnpm\s+run\s+(?:--?[\w-]+\s+)*([\w:-]+)")
SHELL_C_START = re.compile(r"\b(?:sh|bash)[ \t]+-e?c[ \t]*(?P<quote>['\"])")
STOCK_RUN_PREFIX = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_]*=\S+[ \t]+)*stock_run(?:[ \t]+.*)?[ \t]+--")

ROOT_PACKAGE = "package.json"
CONTAINER_PACKAGE = "tests/container/package.json"


class NativeSteps(set):
    """Gate names, route manifests, reused documents, and fetched source texts."""

    def __init__(self, values=(), manifest_paths=(), root_document=None, sources=None):
        super().__init__(values)
        self.manifest_paths = frozenset(manifest_paths)
        self.root_document = root_document
        self.sources = dict(sources or {})
        self.container_document = None


CONTAINER_ROUTE = re.compile(r"tests/|\bstock_|\bmake\s")

# Where a repository keeps the commands its make targets run, in the order they
# are read. Later files remain relevant when all gates are found before their routes.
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
    "scripts/container-check.ts",
    "scripts/check-source.ts",
)


# Every gate native_steps() can find.
NATIVE_GATES = {"action-shellcheck", "markdownlint-cli2-action", "prettier"}

LISTED_LOOP = re.compile(
    r"for\s*\(\s*const\s+script\s+of\s*\[(?P<names>[^\]]*)\]\s*\)\s*\{\s*"
    r"run\s*\(\s*(?P<npm_quote>['\"])npm(?P=npm_quote)\s*,\s*"
    r"\[\s*(?P<run_quote>['\"])run(?P=run_quote)\s*,\s*script\s*\]\s*\)\s*;?\s*\}",
    re.DOTALL,
)


def _array_script_names(text):
    """Names in a quoted, comma-separated array, or no names for another shape."""
    names = []
    position = 0
    while True:
        while position < len(text) and text[position].isspace():
            position += 1
        if position == len(text) or text[position] not in ("'", '"'):
            return []
        quote = text[position]
        end = text.find(quote, position + 1)
        if end < 0:
            return []
        name = text[position + 1 : end]
        if not re.fullmatch(r"[\w:-]+", name):
            return []
        names.append(name)
        position = end + 1
        while position < len(text) and text[position].isspace():
            position += 1
        if position == len(text):
            return names
        if text[position] != ",":
            return []
        position += 1


def _starts_regex(text, position):
    """Whether a slash starts a regex literal rather than division."""
    prefix = text[:position].rstrip()
    if not prefix:
        return True
    if prefix[-1] in "=([{!?,;:%&|+-*^~<>":
        return True
    word = re.search(r"([A-Za-z]+)$", prefix)
    return bool(
        word
        and word.group(1)
        in {"return", "case", "throw", "else", "do", "typeof", "instanceof", "in", "of", "yield", "await"}
    )


def _regex_literal_end(text, position):
    """The end of a regex literal, or the line end for an unsupported unclosed form."""
    position += 1
    match = re.search(r"[\r\n]", text[position:])
    line_end = position + match.start() if match else len(text)
    in_class = False
    while position < line_end:
        char = text[position]
        if char == "\\":
            position += 2
            continue
        if char == "[" and not in_class:
            in_class = True
        elif char == "]" and in_class:
            in_class = False
        elif char == "/" and not in_class:
            position += 1
            while position < line_end and text[position].isalpha():
                position += 1
            return position
        position += 1
    return line_end


def _starts_block_comment(text, position):
    """Whether slash-star starts a comment rather than a path-attached shell glob."""
    if not text.startswith("/*", position):
        return False
    previous = text[position - 1] if position else ""
    if not (previous.isalnum() or previous in "._-/\"'`})"):
        return True
    line_end = text.find("\n", position)
    line = text[position : line_end if line_end >= 0 else len(text)]
    if "*/" in line:
        return True
    if not text.startswith("/*.", position):
        return previous in "\"'`})" or not position or not re.fullmatch(r"/\*[ \t]*\\?\r?", line)
    return not re.match(r"/\*\.[A-Za-z0-9_.-]+(?=$|[\s);|&])", line)


def listed_script_names(text):
    """Names in complete documented loops, ignoring comments and string contents."""
    names = []
    position = 0
    state = "code"
    quote = ""
    while position < len(text):
        char = text[position]
        if state == "line":
            if char == "\n":
                state = "code"
            position += 1
            continue
        if state == "block":
            if text.startswith("*/", position):
                state = "code"
                position += 2
            else:
                position += 1
            continue
        if state == "string":
            if char == "\\":
                position += 2
            elif char == quote:
                state = "code"
                position += 1
            else:
                position += 1
            continue
        if text.startswith("//", position):
            state = "line"
            position += 2
            continue
        if _starts_block_comment(text, position):
            state = "block"
            position += 2
            continue
        if char == "/" and _starts_regex(text, position):
            position = _regex_literal_end(text, position)
            continue
        if char == "#":
            state = "line"
            position += 1
            continue
        if char in ("'", '"', "`"):
            state = "string"
            quote = char
            position += 1
            continue
        previous = text[position - 1] if position else ""
        if char == "f" and (not previous or not (previous.isalnum() or previous in "._$")):
            match = LISTED_LOOP.match(text, position)
            if match:
                listed = _array_script_names(match.group("names"))
                if listed:
                    names.extend(listed)
                    position = match.end()
                    continue
        position += 1
    return names


def _mask_noncode(text, code=None):
    """Blank noncode, optionally recording whether each position starts in code."""
    masked = list(text)
    if code is not None:
        code[:] = [False] * len(text)
    position = 0
    state = "code"
    quote = ""

    def blank(index):
        if masked[index] not in "\r\n":
            masked[index] = " "

    while position < len(text):
        if code is not None:
            code[position] = state == "code"
        char = text[position]
        if state == "line":
            match = SHELL_C_START.match(text, position)
            if match:
                end = _shell_block_end(text, match.end(), match.group("quote"))
                stop = len(text) if end is None else end + 1
                for index in range(position, stop):
                    blank(index)
                position = stop
                continue
            if char == "\n":
                state = "code"
            else:
                blank(position)
            position += 1
            continue
        if state == "block":
            if text.startswith("*/", position):
                blank(position)
                blank(position + 1)
                state = "code"
                position += 2
            else:
                blank(position)
                position += 1
            continue
        if state == "string":
            blank(position)
            if char == "\\":
                if position + 1 < len(text):
                    blank(position + 1)
                position += 2
            else:
                if char == quote:
                    state = "code"
                position += 1
            continue
        if text.startswith("//", position):
            blank(position)
            blank(position + 1)
            state = "line"
            position += 2
            continue
        if _starts_block_comment(text, position):
            blank(position)
            blank(position + 1)
            state = "block"
            position += 2
            continue
        if char == "/" and _starts_regex(text, position):
            end = _regex_literal_end(text, position)
            for index in range(position, end):
                blank(index)
            position = end
            continue
        if char == "#":
            blank(position)
            state = "line"
            position += 1
            continue
        if char in ("'", '"', "`"):
            blank(position)
            state = "string"
            quote = char
        position += 1
    return "".join(masked)


def _shell_block_end(text, position, quote):
    """The closing quote for a simple shell -c body, or None when unsupported."""
    while position < len(text):
        char = text[position]
        if char == "\\" and quote == '"':
            position += 2
            continue
        if char == quote:
            return position
        position += 1
    return None


def _shell_block_prefix(text, code, position):
    """Whether a shell -c word starts an approved command or stock_run form."""
    boundary = 0
    for index in range(position - 1, -1, -1):
        if text[index] == "\n" or (code[index] and text[index] in ";|&"):
            boundary = index + 1
            break
    prefix = text[boundary:position].strip()
    if prefix.startswith("@"):
        prefix = prefix[1:].strip()
    parts = prefix.split()
    while parts and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S+", parts[0]):
        parts.pop(0)
    if not parts or (len(parts) == 1 and parts[0] in {"exec", "command"}):
        return True
    return bool(STOCK_RUN_PREFIX.fullmatch(prefix))


def _shell_blocks(text, code):
    """Approved shell -c bodies and their spans, excluding strings and comments."""
    blocks = []
    for match in SHELL_C_START.finditer(text):
        if not code[match.start()] or not code[match.end() - 1]:
            continue
        if not _shell_block_prefix(text, code, match.start()):
            continue
        end = _shell_block_end(text, match.end(), match.group("quote"))
        if end is not None:
            blocks.append((match.start(), match.end(), end))
    return blocks


def _evidence_region(text):
    code = []
    masked = _mask_noncode(text, code)
    return text, masked, code


def evidence_regions(text):
    """Independent ordinary and genuine shell -c evidence regions."""
    code = []
    masked = _mask_noncode(text, code)
    blocks = _shell_blocks(text, code)
    if not blocks:
        return [(text, masked, code)]
    regions = []
    cursor = 0
    for start, body_start, end in blocks:
        if cursor < start:
            regions.append(_evidence_region(text[cursor:start]))
        regions.append(_evidence_region(text[body_start:end]))
        cursor = end + 1
    if cursor < len(text):
        regions.append(_evidence_region(text[cursor:]))
    return regions


_DIRECT_INSTALL = re.compile(r"(?m)^[ \t]*npm[ \t]+ci[ \t]+--prefix[ \t]+tests/container(?=[ \t]|$)")
_DIRECT_COMMAND = re.compile(
    r"(?m)^[ \t]*(?:exec[ \t]+)?tests/container/node_modules/\.bin/markdownlint-cli2(?=[ \t]|$)"
)
_SCRATCH_COPY = re.compile(
    r"(?m)^[ \t]*cp[ \t]+tests/container/package\.json[ \t]+tests/container/package-lock\.json"
    r"[ \t]+/scratch/markdown/?(?=[ \t]|$)"
)
_SCRATCH_INSTALL = re.compile(r"(?m)^[ \t]*npm[ \t]+ci[ \t]+--prefix[ \t]+/scratch/markdown(?=[ \t]|$)")
_SCRATCH_COMMAND = re.compile(
    r"(?m)^[ \t]*(?:exec[ \t]+)?/scratch/markdown/node_modules/\.bin/markdownlint-cli2(?=[ \t]|$)"
)


def _container_evidence(text):
    """Whether one independent evidence region links installation to markdownlint."""
    for _original, masked, _code in evidence_regions(text):
        direct_install = _DIRECT_INSTALL.search(masked)
        direct_command = _DIRECT_COMMAND.search(masked)
        direct = bool(direct_install and direct_command and direct_install.start() < direct_command.start())
        copy = _SCRATCH_COPY.search(masked)
        install = _SCRATCH_INSTALL.search(masked)
        command = _SCRATCH_COMMAND.search(masked)
        scratch = bool(copy and install and command and copy.start() < install.start() < command.start())
        if direct or scratch:
            return True
    return False


def uncommented(text):
    """The text without its comment lines, so a gate named only in one is not credited."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", "//")))


def shell_uncommented(text):
    """Blank shell comments outside quotes, preserving executable arguments."""
    masked = list(text)
    quote = ""
    escaped = False
    comment = False
    for position, char in enumerate(text):
        if comment:
            if char in "\r\n":
                comment = False
            else:
                masked[position] = " "
            continue
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
            continue
        previous = text[position - 1] if position else ""
        if char == "#" and (not previous or previous.isspace() or previous in ";|&()<>"):
            masked[position] = " "
            comment = True
    return "".join(masked)


def _shell_command_start(text, code, position):
    """Whether a quoted command starts a shell command, not an argument or assignment."""
    boundary = 0
    for index in range(position - 1, -1, -1):
        if code[index] and text[index] in "\n;|&":
            boundary = index + 1
            break
    prefix = text[boundary:position].strip()
    return not prefix or bool(SHELL_WRAPPER.fullmatch(prefix))


def _prettier_evidence(text, code):
    """Whether executable code, rather than a string or comment, checks with Prettier."""
    for pattern in (PRETTIER_CHECK, NODE_PRETTIER_CALL):
        for match in pattern.finditer(text):
            if code[match.start()]:
                return True
    for pattern in (NODE_PRETTIER_COMMAND, QUOTED_PRETTIER_COMMAND):
        for match in pattern.finditer(text):
            if code[match.start()] and _shell_command_start(text, code, match.start()):
                return True
    return False


def declared_steps(text):
    """Which gates executable code in these commands runs."""
    found = set()
    for original, masked, code in evidence_regions(text):
        if re.search(r"\bshellcheck\b", masked, re.IGNORECASE):
            found.add("action-shellcheck")
        if "markdownlint-cli2" in masked:
            found.add("markdownlint-cli2-action")
        if _prettier_evidence(original, code):
            found.add("prettier")
    return found


def npm_commands(scripts, text):
    """Commands behind executable npm calls and complete listed loops in one source."""
    commands = []
    seen = set()
    pending = listed_script_names(text)
    for _original, masked, _code in evidence_regions(text):
        pending.extend(NPM_RUN.findall(masked))
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        command = scripts.get(name)
        if isinstance(command, str):
            command = shell_uncommented(command)
            commands.append(command)
            for _original, masked, _code in evidence_regions(command):
                pending.extend(NPM_RUN.findall(masked))
    return "\n".join(commands)


def native_steps(repo, workflows, for_standard=False):
    """Discover native lint declarations and the manifests their routes use."""
    commands = []
    evidence_sources = []
    sources = {}
    manifest_paths = set()

    def add_source(path, source, evidence=None):
        sources[path] = source
        evidence = source if evidence is None else evidence
        evidence_sources.append(evidence)
        if _container_evidence(evidence):
            manifest_paths.add(CONTAINER_PACKAGE)

    for name, workflow in workflows.items():
        path = f".github/workflows/{name}"
        document = _workflow_document(path, workflow)
        workflow_commands = []
        for job in (document.get("jobs") or {}).values():
            workflow_commands.extend(step["run"] for step in job.get("steps") or [] if isinstance(step.get("run"), str))
        commands.extend(workflow_commands)
        add_source(path, workflow, "\n".join(workflow_commands))
    text = uncommented("\n".join(commands))
    scripts = None
    root_document = None

    def carried():
        """The gates so far, reading root package.json once scripts need it."""
        nonlocal scripts, root_document
        found = declared_steps(text)
        listed = any(listed_script_names(source) for source in evidence_sources)
        npm_route = any(NPM_RUN.search(masked) for _original, masked, _code in evidence_regions(text))
        if not (npm_route or listed):
            return found
        if scripts is None:
            content = github.fetch(repo, ROOT_PACKAGE)
            root_document = {} if content is None else package_document(repo, ROOT_PACKAGE, content)
            scripts = root_document.get("scripts") or {}
        resolved_sources = [npm_commands(scripts, source) for source in evidence_sources]
        for resolved in resolved_sources:
            if "markdownlint-cli2-action" in declared_steps(resolved):
                manifest_paths.add(ROOT_PACKAGE)
        return declared_steps(text + "\n" + "\n".join(resolved_sources))

    found = carried()
    if for_standard:
        content = github.fetch(repo, "Makefile")
        if content is not None:
            source = github.decode(repo, "Makefile", content)
            add_source("Makefile", source)
            text += "\n" + uncommented(source)
            found = carried()
    if not CONTAINER_ROUTE.search(text):
        return NativeSteps(found, manifest_paths, root_document, sources)
    # Gate completeness is not route completeness: the caller evaluates pins
    # later, so a later file may hold the pinned alternative route.
    for path in CHECK_FILES:
        if for_standard and path == "Makefile":
            continue
        content = github.fetch(repo, path)
        if content is not None:
            source = github.decode(repo, path, content)
            add_source(path, source)
            text += "\n" + uncommented(source)
            found = carried()
    return NativeSteps(found, manifest_paths, root_document, sources)


def _docker_step_findings(name, document, action, label, canon_path, drop, resolve_release):
    """Findings for every Docker setup step in one workflow, and whether one was present."""
    found = []
    carried = False
    for job_id, job in (document.get("jobs") or {}).items():
        for index, step in enumerate(job.get("steps") or [], 1):
            if f"docker/{action}@" not in str(step.get("uses", "")):
                continue
            carried = True
            canon_step = yaml.safe_load(configs.CANON.joinpath(*canon_path).read_text())[0]
            compared = dict(step)
            if compared.get("if") == "runner.os == 'Linux'":
                compared.pop("if")
            finding = step_finding(
                drop, f"{label} ({name}: {job_id}, step {index})", canon_step, compared, resolve_release
            )
            if finding:
                found.append(finding)
    return found, carried


def workflow_findings(name, text, resolve_release=None):
    """Return findings and carried steps for one body; absence is reported once per repository,
    not once per file."""
    path = f".github/workflows/{name}"
    document = _workflow_document(path, text)
    found = [(f"workflow shape ({name})", complaint) for complaint in workflow_shape(text, document)]
    stepped = set()
    for action, label, canon_path, drop in WORKFLOW_STEPS:
        if action in {"setup-docker-action", "setup-buildx-action"}:
            rows, carried = _docker_step_findings(name, document, action, label, canon_path, drop, resolve_release)
            found += rows
            if carried:
                stepped.add(action)
            continue
        theirs = workflow_step(text, action, document)
        if theirs is None:
            continue
        stepped.add(action)
        canon_step = yaml.safe_load(configs.CANON.joinpath(*canon_path).read_text())[0]
        finding = step_finding(drop, f"{label} ({name})", canon_step, theirs, resolve_release)
        if finding:
            found.append(finding)
    return found, stepped


def _has_markdown_pin(document):
    return any("markdownlint-cli2" in (document.get(key) or {}) for key in ("dependencies", "devDependencies"))


def pins_markdownlint(repo, path=ROOT_PACKAGE, document=None):
    """Whether one manifest pins markdownlint-cli2, reusing a parsed document when supplied."""
    if document is None:
        content = github.fetch(repo, path)
        if content is None:
            return False
        document = package_document(repo, path, content)
    return _has_markdown_pin(document)


def absent_step_findings(holds, repo, stepped, container_stepped=(), container_shell=False):
    """Find missing steps and duplicate pins. Without an action, native evidence
    needs a pin in its route manifest; plain sets cannot satisfy that waiver.
    """
    carried = set(stepped) | set(container_stepped)
    found = []
    if "action-shellcheck" not in carried and repo.lower() not in SHELL_EXEMPT and (container_shell or holds("Shell")):
        found.append(("ShellCheck step", "no ShellCheck step in any workflow, and the repository holds shell"))
    action = "markdownlint-cli2-action"
    native = action in container_stepped
    manifest_paths = getattr(container_stepped, "manifest_paths", frozenset())
    root_document = getattr(container_stepped, "root_document", None)
    container_document = getattr(container_stepped, "container_document", None)
    root_pinned = pins_markdownlint(repo, document=root_document)
    pinned = {ROOT_PACKAGE} if root_pinned else set()
    if (CONTAINER_PACKAGE in manifest_paths or root_pinned or action in stepped) and pins_markdownlint(
        repo, CONTAINER_PACKAGE, document=container_document
    ):
        pinned.add(CONTAINER_PACKAGE)
    route_pinned = bool(manifest_paths & pinned)
    if action not in stepped and not (native and route_pinned):
        message = "no markdownlint step in any workflow, and every repository here holds Markdown"
        if pinned or native:
            message = (
                "markdownlint needs both a package.json pin and native command evidence, "
                "with the pin in a manifest used by that route, without an action step"
            )
        found.append(("markdownlint step", message))
    if {ROOT_PACKAGE, CONTAINER_PACKAGE} <= pinned:
        found.append(
            ("markdownlint step", "root package.json and tests/container/package.json both pin markdownlint-cli2")
        )
    if action in stepped and pinned:
        if pinned == {ROOT_PACKAGE}:
            message = (
                "the action step and a package.json pin, which are two pins of one tool: "
                "the lockfile is bumped through npm and the action's tag through github-actions, "
                "so a local run and this gate can end up on different versions"
            )
        else:
            message = (
                f"the action step and package manifest pin(s) {', '.join(sorted(pinned))}, "
                "which are two pins of one tool: the lockfile is bumped through npm and the action's tag "
                "through github-actions, so a local run and this gate can end up on different versions"
            )
        found.append(("markdownlint step", message))
    if action in stepped and native:
        found.append(("markdownlint step", "the action step and a native command both run markdownlint"))
    return found


def prettier_findings(_repo, native):
    """Report missing whole-repository Prettier checks; staged-only hooks do not count."""
    if "prettier" in native:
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
