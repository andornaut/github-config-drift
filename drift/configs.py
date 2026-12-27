"""The canonical files under configs/, and how a repository's copy is compared with them."""

import difflib
import json
from pathlib import Path

import yaml

from drift import github

CANON = Path(__file__).parent.parent / "configs"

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


def expects_formatting_hooks(repo, content):
    """Private manifests that only install Coordination Kit need no npm formatting hooks."""
    if content is None:
        return False
    manifest = github.parse_mapping("package.json", github.decode(repo, "package.json", content), json.loads)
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
    run from walking a dependency tree that CI's checkout does not have, and local
    instruction files would otherwise be linted even though CI's checkout does not
    have them.

    An entry IGNORE_ALTERNATIVES names is satisfied by any one of its spellings,
    and is reported under the canonical one so the finding still says what to go
    and add.
    """
    canon = yaml.safe_load(canon_text).get("ignores") or []
    theirs = set(yaml.safe_load(repo_text).get("ignores") or [])
    return [entry for entry in canon if not any(form <= theirs for form in IGNORE_ALTERNATIVES.get(entry, ({entry},)))]


def local_rules(tree):
    """Drop local linters while keeping the shared part of a mixed rule compared."""
    rules = tree.get("linters", {}).get("exclusions", {}).get("rules")
    if isinstance(rules, list):
        kept = []
        for rule in rules:
            linters = rule.get("linters") or []
            shared = [name for name in linters if name not in ("govet", "tparallel")]
            if shared:
                rule["linters"] = shared
                kept.append(rule)
            elif not linters:
                kept.append(rule)
        tree["linters"]["exclusions"]["rules"] = kept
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


def _compare_trees(name, canon, theirs, locals_):
    canon = strip(canon, locals_)
    theirs = strip(theirs, locals_)
    if name == "go":
        canon, theirs = local_rules(canon), local_rules(theirs)
    if canon == theirs:
        return None
    return diff_trees(canon, theirs)


def compare_structured(name, canon_text, repo_text, loader, locals_):
    return _compare_trees(name, loader(canon_text), loader(repo_text), locals_)


# pi-roam-pi-sync also excludes Pi Roam and MCP authentication files from the
# stock source copy. This exact LF-terminated line is its only additive
# stock-helper exception; every other byte remains compared.
STOCK_HELPER_ADDITIONS = {
    "andornaut/pi-roam-pi-sync": ("        auth.json|*/auth.json|mcp-auth.json|*/mcp-auth.json) return 0 ;;\n"),
}


def _only_added_line(canon_text, repo_text, addition):
    """Whether repo_text adds exactly one whole, exact line to canon_text."""
    canon_lines = canon_text.splitlines(keepends=True)
    repo_lines = repo_text.splitlines(keepends=True)
    if len(repo_lines) != len(canon_lines) + 1 or repo_lines.count(addition) != 1:
        return False
    return any(
        line == addition and repo_lines[:index] + repo_lines[index + 1 :] == canon_lines
        for index, line in enumerate(repo_lines)
    )


def compare_bytes(canon_text, repo_text, allowed_addition=None):
    if canon_text == repo_text or (
        allowed_addition is not None and _only_added_line(canon_text, repo_text, allowed_addition)
    ):
        return None
    return "\n".join(
        difflib.unified_diff(canon_text.splitlines(), repo_text.splitlines(), "canon", "repository", lineterm="")
    )


def _config_error(label, document):
    """A complaint for an invalid nested config shape, or None."""
    if label == "go":
        linters = document.get("linters", {})
        if not isinstance(linters, dict):
            return "linters must be a mapping"
        exclusions = linters.get("exclusions", {})
        if not isinstance(exclusions, dict):
            return "linters.exclusions must be a mapping"
        if "rules" in exclusions:
            rules = exclusions["rules"]
            if not isinstance(rules, list):
                return "linters.exclusions.rules must be a list"
            for rule in rules:
                if not isinstance(rule, dict):
                    return "each Go exclusion rule must be a mapping"
                if "linters" in rule and (
                    not isinstance(rule["linters"], list) or not all(isinstance(name, str) for name in rule["linters"])
                ):
                    return "each Go exclusion rule's linters must be a list of names"
    if (
        label == "markdown"
        and "ignores" in document
        and (
            not isinstance(document["ignores"], list)
            or not all(isinstance(entry, str) for entry in document["ignores"])
        )
    ):
        return "ignores must be a list of patterns"
    return None


def _dropped_ignores(canon, theirs):
    canon_entries = canon.get("ignores") or []
    their_entries = set(theirs.get("ignores") or [])
    return [
        entry
        for entry in canon_entries
        if not any(form <= their_entries for form in IGNORE_ALTERNATIVES.get(entry, ({entry},)))
    ]


def config_findings(loader, locals_, label, path, canon_text, repo_text):
    """Every finding for one lint config a repository does carry."""
    canon = loader(canon_text)
    theirs = github.parse_mapping(path, repo_text, loader, lambda document: _config_error(label, document))
    found = []
    # strip() rewrites its inputs, so read the ignore lists before comparing.
    missing = _dropped_ignores(canon, theirs) if label == "markdown" else []
    diff = _compare_trees(label, canon, theirs, locals_)
    if diff:
        found.append((path, diff))
    # The Markdown ignore list is not compared whole, so the entries canon names
    # in it are asked for separately.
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
    # Go and Python are skipped where the language is absent. Where GitHub reports
    # the language, a missing config is reported as a gate nobody added rather than
    # a passing gate.
    for label, path, language in (("go", ".golangci.yml", "Go"), ("python", "ruff.toml", "Python")):
        if label not in present and holds(language):
            found.append((path, f"no {label} config, and GitHub reports {language}"))
    return found
