"""Which repositories a sweep reads: the owners' listings, or the checkouts on disk."""

import json
import re
import subprocess

from drift import github

OWNERS = ("andornaut", "biniambekele")


def repositories():
    """Every public repository of either owner that is neither archived nor a fork.

    The public listing rather than the authenticated one: a workflow's
    GITHUB_TOKEN is not a user, so `user/repos` returns nothing for it.
    """
    names = []
    for owner in OWNERS:
        owned = github.gh(
            "api",
            f"users/{owner}/repos?per_page=100&type=owner",
            "--paginate",
            "--jq",
            ".[] | select(.archived==false and .fork==false) | .full_name",
        ).split()
        if not owned:
            raise github.GhError(f"the repository listing for @{owner} came back empty")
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
        raise github.GhError(f"cannot read the Git origin for {git_dir.parent}")
    return result.stdout.partition("\0")[0]


def source_checkouts(source_dir):
    """Map each GitHub origin of the audited owners to its checkouts under a source directory."""
    pattern = re.compile(
        r"(?:(?:https?://|ssh://git@|git://)github\.com/|git@github\.com:)"
        r"([a-z0-9-]+/[a-z0-9_.-]+?)(?:\.git)?/?",
        re.IGNORECASE | re.ASCII,
    )

    def raise_walk_error(error):
        raise error

    checkouts = {}
    try:
        root = source_dir.expanduser()
        if root.is_symlink():
            raise github.GhError(f"the source directory is a symbolic link: {root}")
        for directory, subdirs, files in root.walk(on_error=raise_walk_error):
            if ".git" not in subdirs and ".git" not in files:
                continue
            subdirs.clear()
            git_dir = directory / ".git"
            if git_dir.is_symlink():
                continue
            match = pattern.fullmatch(checkout_origin(git_dir))
            if not match:
                continue
            name = match[1].lower()
            if name.partition("/")[0] not in OWNERS:
                continue
            checkouts.setdefault(name, []).append(directory)
    except (OSError, RuntimeError) as error:
        raise github.GhError(f"cannot scan source directory {source_dir}: {error}") from error
    return checkouts


def active_repositories(origins):
    """Use GitHub metadata to filter archives, forks and outside transfers."""
    active = {}
    for origin in sorted(origins):
        try:
            metadata = json.loads(github.gh("api", f"repos/{origin}"))
        except json.JSONDecodeError as error:
            raise github.GhError(f"invalid GitHub repository metadata for {origin}") from error
        if (
            not isinstance(metadata, dict)
            or not isinstance(metadata.get("full_name"), str)
            or not isinstance(metadata.get("archived"), bool)
            or not isinstance(metadata.get("fork"), bool)
        ):
            raise github.GhError(f"incomplete GitHub repository metadata for {origin}")
        name = metadata["full_name"]
        key = name.lower()
        if not metadata["archived"] and not metadata["fork"] and key.partition("/")[0] in OWNERS:
            active[key] = name
    return sorted(active.values(), key=str.lower)


def qualified_repo(name):
    """Allow bare names as shorthand for repositories owned by @andornaut."""
    return name if "/" in name else f"andornaut/{name}"
