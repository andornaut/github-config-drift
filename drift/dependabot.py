"""Dependabot coverage: every manifest has an entry and every entry a manifest."""

import fnmatch
import json
import re
import tomllib
from pathlib import PurePosixPath

import yaml

from drift import workflows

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
        return not workflows.actions_used(text)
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
    workflow_files = [p for p in paths if re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", p)]
    if workflow_files and not covers(("github-actions",), ["/", "/.github/workflows"]):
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
                found = found or bool(workflow_files)
            if ecosystem == "docker":
                found = found or kubernetes_manifest(paths, read, pattern)
            if not found:
                complaints.append(f"the {ecosystem} entry for {pattern} has no manifest")

    return [(label, "\n".join(complaints))] if complaints else []
