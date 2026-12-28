# Container checks

`github-config-drift` owns the shared Make/container convention and canonical
configuration. Each repository owns its implementation and CI. `ai-maintainer`
runs the repository's checks. This does not transfer runtime or delivery control.

## Commands

`make check` is the only required Make target. It runs the complete verification
gate in isolation and fails when a check fails. Additional targets are
project-owned.

Project verification follows one direction:

```text
CI -> make target -> isolation helper -> ecosystem command
```

| Layer                      | Owns                             | Required form                                                                   |
| -------------------------- | -------------------------------- | ------------------------------------------------------------------------------- |
| CI                         | Verification entry               | `make check` or a project-owned Make target                                     |
| Make                       | Isolation and orchestration      | Stock or custom container, or the macOS sandbox                                 |
| npm                        | Dependency and script execution  | `npm ci` and `npm run` from one manifest; non-root scripts use `cd "$INIT_CWD"` |
| Cargo and other ecosystems | Dependency and command execution | Native locked commands inside the same Make route                               |

Make owns targets, images, mounts, resource limits and orchestration. The
ecosystem's manifest, lockfile and native commands own dependency resolution and
execution. Native commands may also run directly on a developer's host, but CI
verification jobs invoke Make rather than npm, Cargo, Poetry, Go, pytest or an
isolation helper directly. Tools inside the isolated environment do not invoke
Make or Docker recursively. Make may orchestrate multicontainer tasks on the
host; test execution remains isolated.

## CI

CI verification jobs call `make check` or the project-owned Make targets that
compose it. A suitable prebuilt image needs no image build. A custom image is
built and run through Make with `COPY` source. Existing macOS-only checks may
use their native sandbox, still reached through Make.

Direct lint actions, including `ludeeus/action-shellcheck` and
`DavidAnson/markdownlint-cli2-action`, are findings rather than isolation routes.
Replace them with Make targets that run the pinned native tools in the isolated
environment. Checkout, Docker setup and publishing actions remain allowed.

Make and CI use the same image references and dependency files, including the
same frozen lockfiles where applicable. An aggregate gate installs each
image/dependency combination once and runs its checks in that container. Separate
CI jobs may repeat setup. Distinct tool dependency trees may use separate
containers.

Release and Cloudflare delivery publishing, attribution scans and the Drift
control-plane sweep are not project verification gates. Publishing deploys
frozen artifacts and tools, attribution needs Git history and Drift uses the
host's `gh` authentication, all deliberately excluded from the stock source
view. Separate project verification workflows remain subject to this standard.

## Ecosystem commands

For npm, the manifest, lockfile and scripts that own a tool stay in one
directory. Installation and script execution use that same manifest in one
isolation route. Scripts invoke the local tool, not `npx`, a global binary or
another manifest's `node_modules`. Make invokes npm from the repository root.
A script in a non-root manifest returns there explicitly before a
whole-repository check:

```json
{
  "scripts": {
    "lint:node": "cd \"$INIT_CWD\" && prettier --check .",
    "lint:markdown": "cd \"$INIT_CWD\" && markdownlint-cli2"
  }
}
```

A root manifest uses `npm ci` followed by `npm run <script>`. For
`tests/container/package.json`, installation and execution are:

```sh
npm ci --prefix tests/container --ignore-scripts --no-audit --no-fund --maxsockets=1
npm --prefix tests/container run lint:node
npm --prefix tests/container run lint:markdown
```

npm preserves the caller's directory in `INIT_CWD` and puts that manifest's
`node_modules/.bin` on `PATH`. Direct binaries, `npx`, global tools, scratch
copies and cross-file install/run chains do not satisfy this route.

Other ecosystems use their native commands and lockfiles inside the same Make
isolation route; they do not need an npm-style script layer. For example, Cargo
checks are:

```sh
cargo fmt --check
cargo clippy --locked
cargo test --locked
```

## Enforcement

The sweep reports deviations from the standard with these labels:

| Label               | Meaning                                                                                                                                                      |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `Makefile`          | The repository lacks a `check` target or an isolation route.                                                                                                 |
| `CI command route`  | A verification workflow uses a direct tool, direct lint action or isolation helper instead of Make. The control-plane exceptions are listed above.           |
| `npm command route` | npm executes a tool directly, installation and execution use different manifests, the manifest prefix is unsupported, or a non-root script omits `INIT_CWD`. |

## Local implementation

For `github-config-drift`, CI runs `make test` and `make lint`. These targets
delegate to `tests/container/check-stock` and use the prebuilt images selected by
`Makefile` and `.python-version`; no image is built. Python dependencies are
installed from `requirements-dev.txt`. Markdown dependencies are installed with
`npm ci --prefix tests/container --ignore-scripts --no-audit --no-fund --maxsockets=1` using `tests/container/package.json` and its
lockfile, then executed with `npm --prefix tests/container run lint:node` and
`npm --prefix tests/container run lint:markdown`. An aggregate local `make check`
installs each check dependency graph once in its container, with Python,
Markdown and ShellCheck checks in separate containers.

## Isolation

The [shared stock helper](../configs/container/stock) supplies ordinary Docker
execution and cleanup. `stock_run` copies selected public source into a read-only
`/source` bind and a writable container copy at `/work`; `stock_readonly` mounts
that source view directly at `/work`. Git metadata and credential-shaped files are
excluded. Custom images copy their source through their Dockerfile.

Container-only checks run as fixed nonroot UID:GID `19001:19001`, including
tmpfs ownership. With `STOCK_OUTPUT_DIR` set, the helper instead uses the
caller's nonroot UID and GID for Docker and for `/work`, `/scratch` and `/tmp`
tmpfs ownership. It refuses UID 0 with status 2 before source or output
directory creation and before Docker calls. All runs retain temporary HOME and
scratch storage, a read-only root filesystem, dropped capabilities and no
privilege escalation. Defaults are four CPUs, 4 GiB memory, bounded processes
and `nofile=256:256`.
Set `CHECK_CPUS` on runners with fewer than four CPUs. Project resource settings
may also adjust memory and scratch sizes. The stock default is no network. This
repository enables bridge networking for the Python and Markdown containers,
including dependency installation and checks; ShellCheck remains read-only with
no network.

Projects write ordinary build outputs. The shared helper also permits an explicit
output-directory bind when a project needs files from a container. It creates a
missing host output with `mkdir -p` as the caller before `docker run` and never
changes the host directory's permissions. Existing macOS-only checks retain
their native sandbox route.

## References

The lint action files are legacy comparison inputs during migration, not approved
routes for new verification work.

- [Makefile](../Makefile) and [root helper](../tests/container/check-stock)
- [Docker setup](../configs/container/docker-setup-step.yml)
- [Legacy ShellCheck action](../configs/shell/shellcheck-step.yml) and [legacy Markdownlint action](../configs/markdown/markdownlint-step.yml)
- [Markdown tool manifest](../tests/container/package.json) and [lockfile](../tests/container/package-lock.json)
