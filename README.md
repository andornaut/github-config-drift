# github-config-drift

[![Test](https://github.com/andornaut/github-config-drift/actions/workflows/test.yml/badge.svg)](https://github.com/andornaut/github-config-drift/actions/workflows/test.yml)
[![Release](https://github.com/andornaut/github-config-drift/actions/workflows/release.yml/badge.svg)](https://github.com/andornaut/github-config-drift/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/license/MIT)

The canonical configuration every repository here is meant to carry, and the sweep
that reports where a copy has drifted from it.

Every repository carries its own copy rather than inheriting a shared remote
configuration. `golangci-lint` has no include mechanism, and `ruff`'s `extend`
takes a local path only. Copies drift, so this reports the drift rather than
pretending it cannot happen.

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

A sweep of local checkouts also reports the root-owned files in them, which need
`sudo` to delete. Containers started without `--user` leave such files, and Docker
creates missing mount directories as root. The scan covers ignored files, and the
checkouts of archived repositories and forks. `--repo` and `--all-remote` read
GitHub only and skip it.

`--list-repos` prints the selected names as `OWNER/REPO`. Use that form with
`--exclude` or `--repo`. A bare name is shorthand for a repository owned by
`andornaut`. A repository named with `--repo` is read regardless of the exclusions.

## Verification standard

Project verification uses one command direction:

```text
CI -> Make -> isolation -> ecosystem command
```

- Every repository has a `Makefile` with a `check` target and an isolation route. Make owns images, mounts, limits and orchestration.
- CI verification jobs call Make, not direct ecosystem tools, direct lint actions or isolation helpers.
- The ecosystem's manifest, lockfile and native commands own dependency resolution and execution inside isolation.
- npm installation and script execution use the same manifest. Scripts in non-root manifests use `cd "$INIT_CWD"` before whole-repository checks.
- Cargo and other ecosystems use native locked commands, such as `cargo fmt --check`, `cargo clippy --locked` and `cargo test --locked`.

Direct lint actions, direct `node_modules/.bin` execution, `npx`, global binaries, scratch copies and cross-file install/run chains produce findings. Release and Cloudflare delivery publishing, attribution scans and the Drift control-plane sweep are exempt because they publish artifacts and tools, need Git history or use host `gh` authentication; separate project verification workflows remain checked.

See the [container check contract](./docs/container-checks.md) for the complete rule, examples, isolation requirements and finding labels.

## Reconciling

For a version mismatch, update canon and the repositories to the newer supported
release after checking compatibility. Do not downgrade a newer copy to match the
majority. Review non-version differences before deciding which side moves.

Where the copies are meant to differ, they differ in named places:

| Language   | Per-repository, by design                                                                                                                                                                                                       |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Go         | the `gci` sections, `gosec` excludes, and `govet` and `tparallel` entries in exclusion rules; mixed rules retain their other linters                                                                                            |
| Python     | `per-file-ignores`, `extend-include`, `extend-exclude`, `builtins` where a sandbox injects names, and `target-version` where a repository states a floor                                                                        |
| JavaScript | the eslint entries in `.lintstagedrc`, which name the script types a repository holds; `eslint.config.base.mjs` is byte-identical everywhere, and each repository's own `eslint.config.mjs` applies it to its paths             |
| Shell      | `scandir` and `ignore_paths`, which name a repository's own vendored trees                                                                                                                                                      |
| Markdown   | `ignores`, where a repository adds its own test data to the shared entries. Additions only: dropping a canonical entry is reported, except for the declared `.agents` alternatives in `configs/markdown/markdownlint-cli2.yaml` |

The sweep skips those and compares the rest.

A repository that carries `tests/container/stock` uses the canonical stock
container helper byte for byte, with one additive exception:
`andornaut/pi-roam-pi-sync` may add only this line, including its LF line
ending, to exclude Pi Roam and MCP authentication files:

```text
        auth.json|*/auth.json|mcp-auth.json|*/mcp-auth.json) return 0 ;;
```

Duplicate additions, deletions and every other byte difference remain drift. A
repository that needs different limits sets `CHECK_MEMORY`, `CHECK_CPUS`,
`CHECK_NOFILE` or `CHECK_TIMEOUT_SECONDS` rather than editing its copy.

## Workflow shape

Workflow shape is read from the body already fetched to compare the steps, so
these checks cost no further calls:

- every job declares `timeout-minutes`, since without one a hung job runs to the
  six-hour default while holding a runner and telling nobody. A job that calls
  another workflow is exempt: the jobs in that workflow carry their own
- for integer `timeout-minutes` caps, exactly one rationale comment is required
  above the first declaration. A single cap is named in that rationale, numerically
  or with its word, when `CAP_WORDS` defines that word; multiple caps retain the
  sentinel-only rule
- every workflow declares a top-level `permissions:` block rather than taking the
  repository default, which is a setting rather than a property of the file

Action refs are also tallied across the estate:

- an action is followed at one version across the estate, at a release tag or a
  full commit SHA. The operator's own actions may use a major tag. For
  `rust-toolchain`, one channel and one declared Rust version floor are allowed;
  more than one of either is drift

The version tally is the one check that means nothing for a single repository, so
`--repo` collects and reports none of it.

## Token permissions

`default_workflow_permissions` is `read` and `can_approve_pull_request_reviews`
is `false`. Reading them needs admin access, which the scheduled workflow's
`GITHUB_TOKEN` does not have. A repository whose settings the token may not read
is listed as not checked at the end of the output, without changing the exit
code. Run the sweep locally with an admin account to check it.

## Dependabot coverage

The default branch's file tree, read in one call, is compared with
`.github/dependabot.yml`: every manifest needs an entry of its ecosystem for its
directory, and workflows need a `github-actions` entry for `/` or
`/.github/workflows`. A known entry needs a matching manifest, and YAML with a
top-level `apiVersion:` also satisfies a `docker` entry for its directory. A
truncated tree ends the run with exit 2.

No entry is asked for where there is nothing to maintain:

- a workspace member whose npm, pnpm or Cargo workspace root is covered
- a manifest declaring nothing Dependabot updates, such as a `package.json` with
  only peer dependencies or a compose file that only builds
- files under the directories `UNMAINTAINED` names in `drift/dependabot.py`, and in
  submodules

`MANIFESTS` lists the ecosystems and file names known. An entry of any other
ecosystem is reported as unchecked. Kubernetes and Helm files are not themselves
asked for a `docker` entry, and `exclude-paths` is not read.

## Absence is reported, not skipped

A gate nobody added reads exactly like one that passed, so presence is checked
separately from content.

Language presence comes from `repos/{r}/languages` rather than from a file glob:
most of the shell scripts here carry no extension, and linguist reads the shebang.
A repository GitHub reports as holding Shell is expected to run ShellCheck in CI,
through the canonical action or a native command followed from its workflow and
Make check files. `SHELL_EXEMPT` in `drift/workflows.py` names additional
repositories that lint shell some other way, each with the reason. Go and Python
are checked the same way, from the same languages endpoint: the config is skipped
where the language is absent and reported where the language is present and the
config is not.

Markdown has no exemption list. Every repository here carries at least a
`README.md`, so both `.markdownlint-cli2.yaml` and the step are expected everywhere.
A real `markdownlint-cli2-action` step satisfies the legacy missing-action check,
but direct lint actions produce a `CI command route` finding under the Make
standard. Without one, the checker requires native command evidence and a
markdownlint-cli2 pin in the manifest used by that route. A pin in an unrelated
manifest does not count.

The required command route and its exceptions are summarized in
[Verification standard](#verification-standard) and detailed in the
[container check contract](./docs/container-checks.md). The lint action files
under `configs/` remain only as legacy comparison inputs during migration.

Root and container pins together are reported as duplicates even when only one
route is used. An action plus a manifest pin or native command is also reported
as duplicate tool use. The action bundles a second copy whose tag is bumped
through github-actions while the lockfile is bumped through npm, so the two can
drift and a local run can check against a version the gate does not use.

CI in every repository must run `prettier --check .` through the Make isolation
route. `CHECK_FILES` in `drift/workflows.py` lists the files read for native
evidence; comments and string contents do not establish a route. A commit hook
does not count, because it formats staged files only and can be skipped. Older
direct forms may still be discovered as native evidence, but their standard
findings remain until they migrate. Unsupported parser variants are not credited
by the standard route evaluator.

A query that failed is neither presence nor absence, and the two are easy to
confuse: `gh` exits non-zero for a file a repository does not carry and for a call
that never reached an answer. Treating the second as absence would let a
rate-limited run go quiet where it should speak, because the language lookup that
decides whether a config is expected would report the language missing. Only an
HTTP 404 counts as a missing-file answer. Any other failure in these lookups is
attempted at most three times, with 1- and 2-second backoff and a 60-second
subprocess timeout per attempt. A third timeout or other exhausted failure raises
`GhError`, ending the run with exit 2 and no partial report.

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
workflow, in one repository, reading all the others through the API. By default,
local checkouts determine scope; `--all-remote` uses the public owner listings.
The comparison uses GitHub's published files.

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
workflow runs it on Mondays at 07:00 UTC, on manual dispatch, and on a push to
`main` touching `configs/`, `check-drift.py`, `drift/`, or the workflow itself.

The audit exits 0 when clean, 1 when it finds drift, and 2 when it cannot finish.
Repository-authored malformed documents produce a finding naming the repository,
path and cause, and the sweep continues; findings exit 1. Wrong-shaped repository
documents are handled at their owning content boundary. Malformed API or protocol
envelopes raise `GhError`, exiting 2 with no partial report. Other unexpected
ordinary exceptions print a traceback and exit 2; `KeyboardInterrupt` and
`SystemExit` propagate.

## Developing

`check-drift.py` is the entry point: the command line, and `check()`, which reads
one repository. The rest is the [`drift/`](./drift) package:

| Module           | Owns                                                                             |
| ---------------- | -------------------------------------------------------------------------------- |
| `github.py`      | reading GitHub through `gh`, and what counts as absent, unreadable or incomplete |
| `inventory.py`   | which repositories a sweep reads                                                 |
| `isolation.py`   | the Make isolation standard and compliant ecosystem command routes               |
| `ownership.py`   | root-owned files in the local checkouts                                          |
| `configs.py`     | the canonical files and how a copy is compared with them                         |
| `workflows.py`   | workflow shape, action pins, canonical steps and token settings                  |
| `attribution.py` | the attribution workflow contract                                                |
| `dependabot.py`  | Dependabot coverage                                                              |

The [container check contract](./docs/container-checks.md) defines the standard
`CI -> Make -> isolation -> ecosystem command` chain, image choice and ownership.
Make owns isolation and orchestration; each ecosystem's manifest, lockfile and
native commands own dependency resolution and execution. CI runs `make test` and
`make lint` here rather than invoking those tools directly.

Checks require Make, Bash, Git, awk, GNU coreutils/findutils and Docker. CI uses
Docker 29.10.2. Checks run in the stock images selected by `Makefile` and
`.python-version`, with a read-only public source view. Each check dependency
graph is installed once in its container.

```bash
make check
```

The full gate runs shell syntax checks, Ruff lint and format checks, the unit
suite, Python compilation, Prettier and Markdownlint checks, and ShellCheck.
Additional Make targets are project-owned.
