# github-config-drift

[![Test](https://github.com/andornaut/github-config-drift/actions/workflows/test.yml/badge.svg)](https://github.com/andornaut/github-config-drift/actions/workflows/test.yml)
[![Release](https://github.com/andornaut/github-config-drift/actions/workflows/release.yml/badge.svg)](https://github.com/andornaut/github-config-drift/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/license/MIT)

The canonical configuration every repository here is meant to carry, and the sweep
that reports where a copy has drifted from it.

Every repository carries its own copy, because none of these tools can inherit from
somewhere else: `golangci-lint` has no include mechanism at all, and `ruff`'s
`extend` takes a local path only. Copies drift, so this reports the drift rather
than pretending it cannot happen.

## What it covers

`check-drift.py` discovers checkouts under `~/src` by default. It deduplicates
GitHub origins owned by `andornaut` or `biniambekele` and uses GitHub to exclude archived
repositories and forks. It reads the selected repositories' published files
through `gh api` and compares them with [`configs/`](./configs).

Use `--source-dir DIR` for a different checkout root. The scheduled workflow
uses `--all-remote` to sweep the active, non-fork public repositories of both
owners. The public owner listings are available to the workflow's
`GITHUB_TOKEN`. Local checks can include private repositories visible to the
current GitHub CLI account.

`--list-repos` prints the selected names as `OWNER/REPO`. Use that form with
`--exclude` or `--repo`. A bare name is shorthand for a repository owned by
`andornaut`. A repository named with `--repo` is read regardless of the exclusions.

## Reconciling

For a version mismatch, update canon and the repositories to the newer supported
release after checking compatibility. Do not downgrade a newer copy to match the
majority. Review non-version differences before deciding which side moves.

Where the copies are meant to differ, they differ in named places:

| Language   | Per-repository, by design                                                                                                                                                                                           |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Go         | the `gci` import prefix, the `gosec` suppression list, exclusion rules a repository states are local                                                                                                                |
| Python     | `per-file-ignores`, `extend-include`, `extend-exclude`, `builtins` where a sandbox injects names, and `target-version` where a repository states a floor                                                            |
| JavaScript | the eslint entries in `.lintstagedrc`, which name the script types a repository holds; `eslint.config.base.mjs` is byte-identical everywhere, and each repository's own `eslint.config.mjs` applies it to its paths |
| Shell      | `scandir` and `ignore_paths`, which name a repository's own vendored trees                                                                                                                                          |
| Markdown   | `ignores`, where a repository adds its own test data to the shared entries. Additions only: an entry canon names and a copy does not is reported                                                                    |

The sweep skips those and compares the rest.

A repository that carries `tests/container/stock` uses the canonical stock
container helper byte for byte. A repository that needs different limits sets
`CHECK_MEMORY`, `CHECK_CPUS`, `CHECK_NOFILE` or `CHECK_TIMEOUT_SECONDS` rather
than editing its copy.

## Workflow shape

Beside the file comparison, each workflow is read for the properties every one of
them holds, out of the body already fetched to compare the steps, so these cost no
further calls:

- every job declares `timeout-minutes`, since without one a hung job runs to the
  six-hour default while holding a runner and telling nobody. A job that calls
  another workflow is exempt: the jobs in that workflow carry their own
- a file declaring `timeout-minutes` carries the rationale comment once, so the next
  reader has a reason for the number
- every workflow declares a top-level `permissions:` block rather than taking the
  repository default, which is a setting rather than a property of the file
- an action is followed at one version across the estate, and at a ref that cannot
  move: a release tag, or a commit sha where the action's tags are not watched
  upstream. The operator's own actions at a major tag and `rust-toolchain` at a
  channel are the deliberate exceptions, the second of which also carries the
  declared Rust floor beside `stable`.

The version tally is the one check that means nothing for a single repository, so
`--repo` collects and reports none of it.

## Token permissions

`default_workflow_permissions` is `read` and `can_approve_pull_request_reviews`
is `false`. Reading them needs admin access, which the scheduled workflow's
`GITHUB_TOKEN` does not have. A repository whose settings the token may not read
is listed as not checked at the end of the output, without changing the exit
code. Run the sweep locally with an admin account to check it. A rate limit or any
other failure ends the run with exit 2.

## Dependabot coverage

The default branch's file tree, read in one call, is compared with
`.github/dependabot.yml`: every manifest needs an entry of its ecosystem for its
directory, workflows need a `github-actions` entry for `/`, and every entry needs
a manifest. A truncated tree ends the run with exit 2.

No entry is asked for where there is nothing to maintain:

- a workspace member whose npm, pnpm or Cargo workspace root is covered
- a manifest declaring nothing Dependabot updates, such as a `package.json` with
  only peer dependencies or a compose file that only builds
- files under the directories `UNMAINTAINED` names in `drift/dependabot.py`, and in
  submodules

`MANIFESTS` lists the ecosystems and file names known. An entry of any other
ecosystem is reported as unchecked. Kubernetes and Helm files are not asked for a
`docker` entry, and `exclude-paths` is not read.

## Absence is reported, not skipped

A gate nobody added reads exactly like one that passed, so presence is checked
separately from content.

Language presence comes from `repos/{r}/languages` rather than from a file glob:
most of the shell scripts here carry no extension, and linguist reads the shebang.
A repository GitHub reports as holding Shell is expected to carry the ShellCheck
step at all. `SHELL_EXEMPT` in `drift/workflows.py` names the repositories that lint
shell some other way, each with the reason. Go and Python are checked the same way,
from the same languages endpoint: the config is skipped where the language is
absent and reported where the language is present and the config is not.

Markdown has no exemption list. Every repository here carries at least a
`README.md`, so both `.markdownlint-cli2.yaml` and the step are expected everywhere.
The step has one escape, derived rather than named: a repository that pins
markdownlint-cli2 in its own `package.json` runs the tool from that lockfile, at
the version a commit there declares, and needs no action step. Carrying both is
reported, because the action bundles a second copy whose tag is bumped through the
github-actions ecosystem while the lockfile is bumped through npm, so the two are
free to drift and a local run then checks against a version the gate does not use.

CI in every repository must run `prettier --check .`, directly, through an npm
script or from the files its make targets run. `CHECK_FILES` in `drift/workflows.py`
lists the files that are read. A commit hook does not count, because it formats
staged files only and can be skipped. Where a program runs npm scripts from a list
of names, `PRETTIER_LISTED` gives the program and the script, and both are checked.

A query that failed is neither presence nor absence, and the two are easy to
confuse: `gh` exits non-zero for a file a repository does not carry and for a call
that never reached an answer. Read the second as absence and a rate limited run
goes quiet exactly where it should speak, since the language lookup that decides
whether a config is expected would report the language missing. Only a 404 counts
as an answer here. Anything else is retried, and a call that still fails ends the
run with exit 2 rather than letting it report on the repositories it did reach.

### npm formatting hooks

A root `package.json` normally requires both `.lintstagedrc` and `.husky/pre-commit`.
Missing files are allowed when the manifest has only `private: true`,
`devDependencies` and an optional `name`, and the only development dependency is
`@andornaut/coordination-kit` with a nonempty version string. That manifest
installs a coordination tool. Present files are always checked.

The checker compares only the Prettier entry in `.lintstagedrc`. The canonical
`*` selector with `--ignore-unknown` covers the same files as `prettier --check .`.
The canonical hook runs `npx lint-staged --concurrent false` so Prettier and
ESLint cannot rewrite the same file concurrently.

### Attribution workflows

`.github/workflows/ai-attributions.yml` normally matches canon byte for byte.
A call-only helper may instead retain its canonical scan job with an explicit
event-SHA checkout, while one caller owns event admission and cancellation.
The checker verifies that literal local call, a stable `AI attributions` aggregate
that always runs and accepts only scan success, and same-SHA release dependencies
when publishing is present. Unknown graph shapes remain drift. Both forms retain
the canonical action pins, `agents-files`, `emdashes` and `fetch-depth`.

## Related

[ai-attributions](https://github.com/andornaut/ai-attributions) is the other
estate-wide checker, arranged the opposite way: it is a published GitHub Action
that each repository runs on itself, over its own git history. This is one
workflow, in one repository, reading all the others through the API. Local
checkouts determine scope, and the comparison uses GitHub's published files.

## Running it

```bash
python3 check-drift.py                     # audit eligible checkouts under ~/src
python3 check-drift.py --list-repos        # print the names selected for the audit
python3 check-drift.py --exclude andornaut/gog # omit a repository, repeatable
python3 check-drift.py --repo andornaut/gog    # one named repository
python3 check-drift.py --all-remote        # audit both public GitHub inventories
```

It reads each file through `gh api`, so it needs `gh` authenticated. It reads each
repository's file tree first and requests only the files the tree does not rule
out, which keeps a hosted run within the workflow token's rate limit. The `Drift`
workflow runs it on Mondays at 07:00 UTC, and on a push to `main` touching
`configs/`, the script, or the workflow itself.

The audit exits 0 when clean, 1 when it finds drift, and 2 when it cannot finish.

## Developing

`check-drift.py` is the entry point: the command line, and `check()`, which reads
one repository. The rest is the [`drift/`](./drift) package:

| Module           | Owns                                                                             |
| ---------------- | -------------------------------------------------------------------------------- |
| `github.py`      | reading GitHub through `gh`, and what counts as absent, unreadable or incomplete |
| `inventory.py`   | which repositories a sweep reads                                                 |
| `configs.py`     | the canonical files and how a copy is compared with them                         |
| `workflows.py`   | workflow shape, action pins, canonical steps and token settings                  |
| `attribution.py` | the attribution workflow contract                                                |
| `dependabot.py`  | Dependabot coverage                                                              |

The [container check contract](./docs/container-checks.md) defines command direction,
isolation, image choice and ownership. Native commands run directly on the host;
CI uses native commands in a suitable prebuilt image, or Make when a custom image
is required.

Checks require Make, Bash, Git, GNU coreutils/findutils and Docker. CI uses Docker
29.10.2. Checks run in pinned stock images with a read-only public source view.
Each frozen dependency graph is installed once for its checks.

```bash
make check
```

The full gate runs lint, a Prettier format check, the unit suite and archive packaging. Its artifacts remain
in scratch. Additional Make targets are project-owned.
