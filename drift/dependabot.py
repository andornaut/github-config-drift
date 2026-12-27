"""Dependabot coverage: every manifest has an entry and every entry a manifest."""

import fnmatch
import json
import re
import tomllib
from pathlib import PurePosixPath

import yaml

from drift import github, workflows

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


def _npm_error(document):
    for key in NPM_DEPENDENCIES:
        if key in document and document[key] is not None and not isinstance(document[key], dict):
            return f"{key} must be a mapping"
    return None


def _pyproject_error(document):
    for key in ("project", "build-system", "tool"):
        if key in document and not isinstance(document[key], dict):
            return f"{key} must be a mapping"
    return None


def _cargo_error(document):
    if "workspace" in document and not isinstance(document["workspace"], dict):
        return "workspace must be a mapping"
    workspace = document.get("workspace", {})
    for key in ("members", "exclude"):
        if key in workspace and (
            not isinstance(workspace[key], list) or not all(isinstance(item, str) for item in workspace[key])
        ):
            return f"workspace.{key} must be a list of patterns"
    return None


def _npm_workspace_error(document):
    if "workspaces" not in document:
        return None
    declared = document["workspaces"]
    if isinstance(declared, list):
        return None if all(isinstance(item, str) for item in declared) else "workspaces must contain only patterns"
    if isinstance(declared, dict):
        packages = declared.get("packages", [])
        if isinstance(packages, list) and all(isinstance(item, str) for item in packages):
            return None
        return "workspaces.packages must be a list of patterns"
    return "workspaces must be a list or a mapping"


def _pnpm_error(document):
    if "packages" in document and (
        not isinstance(document["packages"], list) or not all(isinstance(item, str) for item in document["packages"])
    ):
        return "packages must be a list of patterns"
    return None


def _update_error(update):
    ecosystem = update.get("package-ecosystem")
    if ecosystem is not None and not isinstance(ecosystem, str):
        return "package-ecosystem must be a name"
    if update.get("directory") is not None and not isinstance(update["directory"], str):
        return "directory must be a path"
    if update.get("directories") is not None and (
        not isinstance(update["directories"], list) or not all(isinstance(item, str) for item in update["directories"])
    ):
        return "directories must be a list of paths"
    return None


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
        tree = github.parse_mapping(path, text, json.loads, _npm_error)
        return not any(tree.get(key) for key in NPM_DEPENDENCIES)
    if name == "pyproject.toml":
        tree = github.parse_mapping(path, text, tomllib.loads, _pyproject_error)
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
        tree = github.parse_mapping(str(path), read(str(path)), tomllib.loads, _cargo_error)
        workspace = tree.get("workspace", {})
        return workspace.get("members", []), workspace.get("exclude", [])
    tree = github.parse_mapping(str(path), read(str(path)), json.loads, _npm_workspace_error)
    declared = tree.get("workspaces") or []
    patterns = list(declared.get("packages", []) if isinstance(declared, dict) else declared)
    pnpm = str(path.with_name("pnpm-workspace.yaml"))
    if pnpm in paths:
        pnpm_tree = github.parse_mapping(pnpm, read(pnpm), yaml.safe_load, _pnpm_error)
        patterns += pnpm_tree.get("packages", [])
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
    document = github.parse_document(label, read(label), yaml.safe_load) if label in paths else {"updates": []}
    updates = document.get("updates") if isinstance(document, dict) else None
    if not isinstance(updates, list) or not all(isinstance(update, dict) for update in updates):
        return [(label, "no list of updates")]
    for update in updates:
        if cause := _update_error(update):
            raise github.ContentError(label, cause)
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
