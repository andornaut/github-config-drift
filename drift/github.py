"""Reading GitHub through `gh`, where a failed query is never read as an absent file."""

import base64
import binascii
import json
import subprocess
import time
import tomllib
from pathlib import PurePosixPath

import yaml

# The answers that say this token may not read a setting: what a workflow token
# and a user without the access are told. A rate limit is also a 403 and is not
# one of these.
DENIALS = ("Resource not accessible by", "must have repository read permissions", "Must have admin rights")


class GhError(RuntimeError):
    """A sweep, query, or API envelope failure, as opposed to repository content."""


class ContentError(RuntimeError):
    """Invalid repository text or structure, carrying its path and cause."""

    def __init__(self, path, cause):
        self.path = path
        self.cause = cause
        super().__init__(f"{path}: {cause}")


CONTENT_PARSE_ERRORS = (yaml.YAMLError, tomllib.TOMLDecodeError, json.JSONDecodeError)


def parse_document(path, text, loader):
    """Parse repository text and classify parser failures as content errors."""
    try:
        return loader(text)
    except CONTENT_PARSE_ERRORS as error:
        raise ContentError(path, f"{type(error).__name__}: {error}") from error


def parse_mapping(path, text, loader, validate=None):
    """Parse one repository mapping, rejecting content errors at its owning boundary."""
    document = parse_document(path, text, loader)
    if not isinstance(document, dict):
        raise ContentError(path, "expected a mapping")
    if validate is not None and (cause := validate(document)):
        raise ContentError(path, cause)
    return document


def _api_json(answer, description):
    """Decode one API JSON envelope, which is protocol data rather than repository content."""
    try:
        return json.loads(answer)
    except (json.JSONDecodeError, TypeError) as error:
        raise GhError(f"invalid {description}: {error}") from error


# gh exits non-zero both for a file a repository does not carry and for a call
# that never reached an answer. Only the first is a result. Reading the second as
# absence is what turns a rate-limited sweep green: `holds_language` reports the
# language missing, and the check that would have named an unconfigured gate is
# skipped. 404 is the missing-file case; everything else is retried and then
# raised.
MISSING = "HTTP 404"

ATTEMPTS = 3
GH_TIMEOUT = 60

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
        try:
            result = subprocess.run(  # noqa: S603
                ["gh", *args],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,
                timeout=GH_TIMEOUT,
            )
        except subprocess.TimeoutExpired as error:
            if attempt == ATTEMPTS - 1:
                raise GhError(f"gh {' '.join(args)}: {GH_TIMEOUT}-second timeout") from error
        else:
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
            if attempt == ATTEMPTS - 1:
                raise GhError(f"gh {' '.join(args)}: {result.stderr.strip()}")
        if attempt < ATTEMPTS - 1:
            time.sleep(2**attempt)
    raise AssertionError("gh retry loop exhausted without a result")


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
    tree = _api_json(answer, f"file tree for {repo}")
    if (
        not isinstance(tree, dict)
        or not isinstance(tree.get("truncated"), bool)
        or not isinstance(tree.get("tree"), list)
    ):
        raise GhError(f"invalid file tree for {repo}")
    if tree["truncated"]:
        raise GhError(f"the file tree of {repo} came back truncated")
    entries = {}
    for entry in tree["tree"]:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("path"), str)
            or not isinstance(entry.get("type"), str)
        ):
            raise GhError(f"invalid file tree for {repo}")
        entries[entry["path"]] = entry["type"]
    return entries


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


def decode(repo, path, content):
    """Decode an API content envelope, then the repository text it carries."""
    if not isinstance(content, str):
        raise GhError(f"invalid base64 content envelope for {repo}: {path}")
    try:
        raw = base64.b64decode("".join(content.split()), validate=True)
    except (binascii.Error, ValueError) as error:
        raise GhError(f"invalid base64 content envelope for {repo}: {path}: {error}") from error
    try:
        return raw.decode()
    except UnicodeDecodeError as error:
        raise ContentError(path, f"invalid UTF-8: {error}") from error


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


def workflow_permissions(repo):
    """The repository's default workflow token settings, or None where unreadable.

    The endpoint needs admin access, which the scheduled workflow's token does
    not have.
    """
    out = gh("api", f"repos/{repo}/actions/permissions/workflow", allow_denied=True)
    if out is None:
        return None
    settings = _api_json(out, f"workflow permissions for {repo}")
    if (
        not isinstance(settings, dict)
        or not isinstance(settings.get("default_workflow_permissions"), str)
        or not isinstance(settings.get("can_approve_pull_request_reviews"), bool)
    ):
        raise GhError(f"invalid workflow permissions for {repo}")
    return settings
