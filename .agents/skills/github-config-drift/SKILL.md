---
name: github-config-drift
description: Audit and fix routine drift in active, non-fork GitHub repositories from andornaut and biniambekele under ~/src. Use for repository configuration drift, settings, rulesets, CI/CD, Dependabot coverage, and releases.
context: fork
agent: general-purpose
---

# GitHub Config Drift

This skill holds no versions, counts or repository state: derive them on each run.

## Modes

- **Full run**, the default when the user names no mode: sweep, check, fix and verify.
- **Audit**, when the user asks for a read-only run: sweep, check and report. Fix nothing unless
  the user then asks.

## Sweep

From this repository:

```bash
python3 check-drift.py --list-repos   # the repositories every check below covers
python3 check-drift.py
```

Exit 0 is clean, 1 is drift, 2 is incomplete: re-run, and report it as unknown if it persists.
[README.md](../../../README.md) states what the sweep compares, what may differ per repository,
and the `--source-dir`, `--repo` and `--exclude` options. Do not repeat its checks by hand. An
exemption goes in the `drift/` module that applies it, with its reason, not in this file.

The checks below are what the script does not read. It also lists the repositories whose default
token permissions it could not read: report those as unknown. Use an explicitly requested scope in place of
the default list, and report repositories whose status or data could not be read.

## Gather

Fetch once to one file per repository and dimension, then analyze offline.

| Dimension                    | Endpoint under `repos/{r}`                              |
| ---------------------------- | ------------------------------------------------------- |
| Settings, features, security | `.`                                                     |
| Files and workflow bodies    | `git/trees/{branch}?recursive=1`, `git/blobs/{sha}`     |
| Rulesets                     | `rulesets`, then `rulesets/{id}` (the list omits rules) |
| Legacy branch protection     | `branches/{branch}/protection`                          |
| Runs                         | `actions/runs` with `--paginate`                        |
| Tags and releases            | `tags`, `releases/tags/{tag}`                           |

A short or empty result is not a finding until the query is shown to have worked:

- Record each request's exit status and check that every expected file exists. Silence and a
  `--jq` result of `null` can both come from a failed request.
- Count before truncating output.
- `actions/runs` can serve a stale page: compare its newest `created_at` with `pushed_at`.
  Filtering by `branch={tag}` can return nothing, so filter `head_branch` locally.
- A submodule appears in a tree as one `commit` entry, not as its files.

## Checks

### Required status checks

Compare each ruleset's required contexts with the job names reachable from `pull_request` or a
branch `push`. A required context that no job produces blocks every PR. A default-branch job that
is not required is advisory. Contexts are whole job names, matrix legs included; require a stable
aggregator job for a matrix.

### Dependabot update jobs

Update jobs can fail while CI stays green:

```bash
gh api --paginate "repos/$r/actions/runs?event=dynamic&per_page=100" \
  --jq '.workflow_runs[]|select(.conclusion=="failure")|.name'
```

### CI health

Take the latest default-branch run per workflow `path`, not `name`, which changes. Exclude
`dynamic` events and workflows no longer in the tree.

### Releases

A passing default-branch run does not show that a tag released. Every `v*.*.*` tag made after the
release workflow was added has a release. A release job reaches its checks through `needs:`, since
a workflow running beside it gates nothing.

### Runtime pins

Dependabot does not update `.nvmrc`, `.ruby-version`, `.python-version` or `go.mod`. Report pins
past `eol` on `https://endoflife.date/api/{product}.json`. A declared floor such as Rust's
`rust-version` is not a pin. Moving a pin also means the lockfile, the package's own floor and any
linter target version.

### Workflow wiring

- Every path in `uses: ./`, `*-version-file`, `working-directory` and `paths:` exists.
- The test matrix covers the platforms the release ships.
- A callable (`workflow_call`) workflow prefixes its concurrency group, so caller and push runs do
  not cancel each other.
- Comments describe what the workflow does.
- Go lint runs `golangci-lint config verify`, the only check that rejects a misspelled setting.
  It fetches a schema: a network failure there is a re-run, not a reason to remove it.

## Fix or ask

In a full run, and in follow-up work, write only where authorized. Fix without asking
what an established convention determines and preserves behavior: action versions, comments,
canonical lint configuration, missing Dependabot entries. Ask about enforcement, security
settings, runtime floors and compatibility policy, with the peer configurations and a
recommendation; in a subagent, return the question to the caller.

Commit only the files changed for the fix.

## Rulesets

`PUT rulesets/{id}` replaces the ruleset: send `name`, `target`, `enforcement`, `conditions`, all
`rules` and `bypass_actors`, then read it back. `GET` can omit `bypass_actors`; check
`current_user_can_bypass`.

Branch rulesets let the admin role (`actor_id` 5, `RepositoryRole`, `always`) bypass, because
required checks otherwise refuse direct pushes. Tag rulesets have no bypass. Removing or moving a
release tag is the operator's decision: add the bypass, act, restore `bypass_actors: []`, and diff
against the saved original.

## Verify

Read back each settings change. For each pushed change, wait for CI on that commit, and read the
log before attributing a failure.
