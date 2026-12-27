"""Files in the local checkouts that root owns, which their owner needs sudo to delete."""

import subprocess

from drift import github


def root_owned(directory):
    """Return the topmost root-owned paths under a directory, ignored files included.

    A root-owned directory stands for its contents, which may be unreadable.
    """
    try:
        result = subprocess.run(  # noqa: S603
            # Builds may delete files during the scan, which is not a failure to read.
            ["find", str(directory.absolute()), "-ignore_readdir_race", "-xdev", "-uid", "0", "-prune", "-print"],  # noqa: S607
            capture_output=True,
            text=True,
            errors="backslashreplace",
            check=False,
        )
    except OSError as error:
        raise github.GhError(f"cannot scan {directory} for root-owned files: {error}") from error
    if result.returncode:
        raise github.GhError(f"cannot scan {directory} for root-owned files: {result.stderr.strip()}")
    return result.stdout.splitlines()


def ownership_findings(checkouts):
    """One finding for each checkout that holds root-owned paths, as (label, paths) pairs."""
    return [
        (f"{directory}: root-owned files", "\n".join(paths))
        for directory in sorted(checkouts)
        if (paths := root_owned(directory))
    ]
