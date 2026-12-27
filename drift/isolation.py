"""The Make isolation standard for project verification gates."""

import re
from pathlib import PurePosixPath

import yaml

from drift import github, workflows

# These workflows need credentials or Git history that the stock source view
# deliberately excludes. Their called verification workflows are checked separately.
CONTROL_PLANE = {
    "ai-attributions.yml": "attribution scans read Git history",
    "cloudflare-delivery.yml": "deploying frozen publication tools is not a verification gate",
    "drift.yml": "the control-plane sweep uses the host gh authentication",
    "release.yml": "publishing is not a verification gate",
}

# Direct lint actions bypass Make isolation. Setup and publishing actions are not listed.
DIRECT_ACTIONS = {
    "ludeeus/action-shellcheck": "ShellCheck",
    "DavidAnson/markdownlint-cli2-action": "markdownlint",
}

BOUNDARY = r"(?:^|[\n;|&])"
WRAPPERS = r"[ \t]*(?:@[ \t]*)?(?:(?:exec|command)[ \t]+)?"
MAKE_COMMAND = re.compile(BOUNDARY + WRAPPERS + r"make(?=[ \t]|$)", re.MULTILINE)
DIRECT_COMMAND = re.compile(
    BOUNDARY
    + WRAPPERS
    + r"(?:npm[ \t]+(?:ci|run|exec)|npx|cargo[ \t]+(?:test|clippy|fmt|build|check|run)"
    + r"|poetry[ \t]+run|go[ \t]+(?:test|build|vet|fmt)|pytest|ruff|prettier|markdownlint-cli2"
    + r"|shellcheck|pip[ \t]+install|python(?:3)?[ \t]+-m[ \t]+(?:pytest|ruff|build))\b",
    re.MULTILINE,
)
HELPER_COMMAND = re.compile(r"tests/container/|\bstock_(?:run|readonly|run_image)\b|\bscripts/check-[\w.-]+")
ISOLATION_ROUTE = re.compile(r"tests/container/|\bstock_|\bdocker[ \t]|\bpodman[ \t]|\bsandbox\b")
NPM_DIRECT = re.compile(
    BOUNDARY
    + WRAPPERS
    + r"(?:\S*node_modules/\.bin/)?(?:prettier|markdownlint-cli2)\b"
    + "|"
    + BOUNDARY
    + WRAPPERS
    + r"(?:npx|npm[ \t]+exec)\b",
    re.MULTILINE,
)
NODE_PRETTIER = re.compile(r"\bnode\s*(?:\(\s*|[ \t]+)['\"]?\S*prettier(?:\.cjs)?\b")
INIT_CWD = re.compile(r"cd[ \t]+(?P<quote>['\"])\$\{?INIT_CWD\}?(?P=quote)")
SUPPORTED_MANIFESTS = frozenset({workflows.ROOT_PACKAGE, workflows.CONTAINER_PACKAGE})
NPM_GATES = frozenset(workflows.NATIVE_GATES)
NPM_INSTALL = re.compile(BOUNDARY + WRAPPERS + r"npm[ \t]+ci(?P<args>[^\n;|&]*)", re.MULTILINE)
NPM_RUN = re.compile(
    BOUNDARY + WRAPPERS + r"npm[ \t]+(?:(?P<args>[^\n;|&]*?)[ \t]+)?run[ \t]+(?:--?[\w-]+[ \t]+)*(?P<script>[\w:-]+)",
    re.MULTILINE,
)


def _regions(text):
    return workflows.evidence_regions(text)


def _masked(text):
    return "\n".join(masked for _original, masked, _code in _regions(text))


def _make_targets(text):
    found = set()
    for line in text.splitlines():
        if not line or line[0].isspace() or line.lstrip().startswith("#") or ":" not in line:
            continue
        left = line.split(":", 1)[0]
        if left.startswith(".") or "=" in left:
            continue
        found.update(name for name in re.split(r"\s+", left.strip()) if re.fullmatch(r"[\w.%/-]+", name))
    return found


def _manifest(prefix):
    if not prefix or prefix == ".":
        return "package.json"
    return prefix.rstrip("/") + "/package.json"


def _prefix(args):
    match = re.search(r"(?:^|\s)--prefix(?:=|\s+)([^\s]+)", args or "")
    return match.group(1) if match else None


def _direct_npm(original, masked, code):
    if NPM_DIRECT.search(masked):
        return True
    return any(code[match.start()] for match in NODE_PRETTIER.finditer(original))


def _has_init_cwd(text):
    for original, _masked, code in _regions(text):
        if any(code[match.start()] for match in INIT_CWD.finditer(original)):
            return True
    return False


def _npm_route_findings(path, text):
    found = []
    unsupported = set()
    for original, masked, code in _regions(text):
        if _direct_npm(original, masked, code):
            found.append(
                (
                    f"npm command route ({path})",
                    "npm verification must run through scripts in the manifest that owns the pin",
                )
            )
        installs = [(match.start(), _manifest(_prefix(match.group("args")))) for match in NPM_INSTALL.finditer(masked)]
        for match in NPM_RUN.finditer(masked):
            manifest = _manifest(_prefix(match.group("args")))
            if manifest not in SUPPORTED_MANIFESTS:
                if manifest not in unsupported:
                    found.append(
                        (
                            f"npm command route ({path})",
                            "npm routes support only package.json and tests/container/package.json",
                        )
                    )
                    unsupported.add(manifest)
                continue
            if not any(start < match.start() and installed == manifest for start, installed in installs):
                found.append(
                    (
                        f"npm command route ({path})",
                        "npm installation and script execution must use the same manifest in one isolation route",
                    )
                )
    return found


def _workflow_findings(path, text):
    if PurePosixPath(path).name in CONTROL_PLANE:
        return []
    document = github.parse_mapping(path, text, yaml.safe_load)
    found = []
    for job_id, job in (document.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        for index, step in enumerate(job.get("steps") or [], 1):
            if not isinstance(step, dict):
                continue
            label = f"CI command route ({path}: {job_id}, step {index})"
            uses = step.get("uses")
            if isinstance(uses, str) and uses.split("@", 1)[0] in DIRECT_ACTIONS:
                action = uses.split("@", 1)[0]
                found.append(
                    (label, f"CI verification must run {DIRECT_ACTIONS[action]} through Make, not a direct action")
                )
                continue
            if not isinstance(step.get("run"), str):
                continue
            run = step["run"]
            masked = _masked(run)
            if DIRECT_COMMAND.search(masked):
                found.append((label, "CI verification must enter through Make, not a direct tool command"))
            elif HELPER_COMMAND.search(masked) and not MAKE_COMMAND.search(masked):
                found.append((label, "CI verification must invoke Make rather than the isolation helper directly"))
    return found


def _route_scripts(text):
    """Yield each script with a matching earlier install in one evidence region."""
    seen = set()
    for _original, masked, _code in _regions(text):
        installs = [(match.start(), _manifest(_prefix(match.group("args")))) for match in NPM_INSTALL.finditer(masked)]
        for match in NPM_RUN.finditer(masked):
            manifest = _manifest(_prefix(match.group("args")))
            if manifest not in SUPPORTED_MANIFESTS:
                continue
            script = match.group("script")
            if (manifest, script) in seen:
                continue
            if any(start < match.start() and installed == manifest for start, installed in installs):
                seen.add((manifest, script))
                yield manifest, script


def _route_document(repo, manifest, native):
    if manifest == workflows.ROOT_PACKAGE and native.root_document is not None:
        return native.root_document
    if manifest == workflows.CONTAINER_PACKAGE and native.container_document is not None:
        return native.container_document
    content = github.fetch(repo, manifest)
    document = {} if content is None else workflows.package_document(repo, manifest, content)
    if manifest == workflows.ROOT_PACKAGE:
        native.root_document = document
    elif manifest == workflows.CONTAINER_PACKAGE:
        native.container_document = document
    return document


def apply_standard(repo, native):
    """Apply the standard and credit compliant npm routes to the existing gate checks."""
    found = standard_findings(native.sources)
    markdown_manifests = set()
    for path, text in native.sources.items():
        if path.startswith(".github/workflows/"):
            continue
        for manifest, script in _route_scripts(text):
            document = _route_document(repo, manifest, native)
            scripts = document.get("scripts") or {}
            resolved = workflows.npm_commands(scripts, f"npm run {script}")
            gates = workflows.declared_steps(resolved)
            if manifest != workflows.ROOT_PACKAGE and gates & NPM_GATES and not _has_init_cwd(resolved):
                found.append(
                    (
                        f"npm command route ({path})",
                        "non-root npm scripts must cd to INIT_CWD for whole-repository checks",
                    )
                )
                continue
            native.update(gates)
            if "markdownlint-cli2-action" in gates:
                markdown_manifests.add(manifest)
    if markdown_manifests:
        native.manifest_paths = native.manifest_paths | markdown_manifests
    return found


def standard_findings(sources):
    """Find deviations from CI -> Make -> isolation -> ecosystem commands."""
    found = []
    makefile = sources.get("Makefile")
    if makefile is None:
        found.append(("Makefile", "no Makefile with a check target and an isolation route"))
    else:
        if "check" not in _make_targets(makefile):
            found.append(("Makefile", "no check target for the complete verification gate"))
        if not ISOLATION_ROUTE.search(_masked(makefile)):
            found.append(("Makefile", "the check route does not invoke an isolation helper"))
    for path, text in sources.items():
        if path.startswith(".github/workflows/"):
            found += _workflow_findings(path, text)
        else:
            found += _npm_route_findings(path, text)
    return found
