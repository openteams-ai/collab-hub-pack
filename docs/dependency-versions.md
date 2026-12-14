# Dependency versions

For contributors who bump a dependency, review a Dependabot PR, or wonder why
CI pins what it pins.

**Dependabot version updates are paused** while development is frozen: every
entry in `.github/dependabot.yml` sets `open-pull-requests-limit: 0`, so no
version update PR opens, though security updates still do for the `uv`, `npm`
and `github-actions` entries. To resume, remove each entry's
`open-pull-requests-limit: 0` line and the pause paragraph in its header, then
this note, the pause caveat below and the pause sentence in
[`CONTRIBUTING.md`](../CONTRIBUTING.md); merging that runs Dependabot at once.
The rest of this page describes Dependabot as it runs once resumed.

## The rule

Every version has exactly one home, or a CI check that proves its copies
agree. CI never restates a version that lives somewhere else; it reads it from
its home:

- **The toolchain.** CI installs the uv, Node and pixi that
  [`api/Dockerfile`](../api/Dockerfile) ships, and its Python minor (uv's
  newest managed patch of it). It tests `api`, `cli` and `worker` on that
  minor and also at their `requires-python` floor, and `execution` on the
  image's minor only. It reads all of these through
  [`scripts/versions.py`](../scripts/versions.py) and the local
  [`tool-versions`](../.github/actions/tool-versions/action.yml) action, so CI
  tests what ships, and a Dependabot bump of the image moves CI with it.
- **Images that scripts and workflows start.** They live in a compose file
  ([`dev/compose.yaml`](../dev/compose.yaml),
  [`.github/compose.ci.yaml`](../.github/compose.ci.yaml),
  [`scripts/cog-serve-e2e/compose.images.yaml`](../scripts/cog-serve-e2e/compose.images.yaml)),
  which Dependabot's `docker-compose` ecosystem reads, and are read back with
  [`scripts/service_image.sh`](../scripts/service_image.sh). No Dependabot
  ecosystem reads a shell script or a workflow's `services:`. The Cog-execution
  E2E's scripts start only images built from its own Dockerfile, whose `FROM`
  lines hold the pins (its pixi stage by `docker build --target`); its
  in-cluster registry is pinned in its `k8s.yaml`, which Dependabot's `docker`
  ecosystem reads.
- **Python packages CI needs** come from a uv lockfile: `uv run --project api
  --frozen`, or execution's `op` dependency group.
- **Tools CI downloads** come from one `scripts/ci/install_*.sh` each, which
  holds the version and its sha256.

Dependabot updates everything it can read
([`.github/dependabot.yml`](../.github/dependabot.yml)). Every entry runs
monthly, and again right after any change to that file lands on `main`. Minor
and patch updates arrive grouped: one PR per entry and group, spanning the
entry's directories. Majors and security updates come on their own, one PR per
directory, and so does a digest-only refresh, which never joins a group with
`update-types`. The exception is a group whose members must move together,
which says why and sets no `update-types`: the `zot` group keeps zot's amd64
and arm64 images in one PR, and the `pixi` group moves the hub image's pixi and
the Cog-execution E2E image's together, which the check holds equal; majors and
digest-only refreshes included. The entry's minor-and-patch group excludes
their members: a group with no `patterns` never yields a dependency to a more
specific group, so it would take them too. uv is kept out of the `docker` group
(`exclude-patterns: ["astral-sh/uv"]`), so every uv bump is its own PR: it may
need setup-uv bumped for its checksum and, for a new 0.x minor, the four
`uv_build` ranges moved, which mustn't hold the other images' patches back.
Version updates wait out a 3-day cooldown, except on the Docker entries (see
[Known caveats](#known-caveats)). What Dependabot can't read is bumped by hand,
with the [recipes](#bump-recipes) below.

This page says where each version lives, how it is pinned, what updates it and
what guards it. It lists no current versions, only security floors and a few
caveats tied to a release: the files below hold the versions, and a number here
would be one more copy to drift.

## Where each version lives

"Dependabot" means a monthly entry in `.github/dependabot.yml`; "check" means
`scripts/versions.py check` (see [below](#what-versionspy-check-enforces)).

### Python packages

| Location | Covers | Pin style | Updated by | Guarded by |
|---|---|---|---|---|
| `api/`, `cli/`, `execution/`, `worker/`: `pyproject.toml` and `uv.lock` | Each package's dependencies and groups. `api/uv.lock` also pins the PyYAML CI uses (chart render tests, `release.yaml`'s tag pinning, `versions.py check`); execution's non-default `op` group pins the PyYAML `make op` and `make submit` use | `>=` floors; sha256 per artifact in the lock | Dependabot `uv` | The guard against `uv run --with` and inline `pip install` |
| `uv_build` in each `[build-system]` | The build backend | One range, the same in all four | By hand | Check: the four agree, and the image's uv falls inside |
| `scripts/cog-execution-e2e/requirements.in`, `requirements.txt` | The Cog-execution E2E image's `pip install` | Generated by `uv pip compile --generate-hashes`, installed with `--require-hashes` | Dependabot `uv`, which re-runs the command in `requirements.txt`'s header (keep the header) | Check: its certifi floor equals the Hermes Cog's, and its httpx floor `execution/pyproject.toml`'s |
| `scripts/smoke_*.py` | The smoke clients' `httpx` and `mcp` | `api/uv.lock`, when run from the API virtualenv, which `resolve_python()` in `scripts/smoke_frames_common.sh` and `PYTHON` in `dev/Makefile` prefer; otherwise whatever `python3` has | Follows the lock | — |

### npm

| Location | Covers | Pin style | Updated by | Guarded by |
|---|---|---|---|---|
| `api/admin-ui/package.json` and lock | The admin panel, built into the image | Exact versions; sha512 integrity in the lock | Dependabot `npm` | `test.yaml`'s `admin-ui` job (`npm ci --ignore-scripts`); the npm audit below |
| `scripts/release/semantic-release/package.json` and lock | The release tooling | Exact versions; lock integrity | Dependabot `npm` | `test.yaml`'s `release-tooling` job installs it with the image's Node and loads every plugin `.releaserc.json` names, on every PR; the npm audit below |

Both build, test and audit with the image's Node and its bundled npm.
[`security-npm.yaml`](../.github/workflows/security-npm.yaml) audits every
committed `package-lock.json` on PRs, pushes to `main` and weekly, through
[`scripts/security/check_npm_audit.py`](../scripts/security/check_npm_audit.py).
It accepts only the advisories
[`scripts/security/npm-audit-exceptions.json`](../scripts/security/npm-audit-exceptions.json)
lists, each with a reason and an expiry; that file's `projects` must name
every npm project, or its `npm projects` job fails.

### Cog environments (pixi)

| Location | Covers | Pin style | Updated by | Guarded by |
|---|---|---|---|---|
| `cogs/hermes/`, `dev/cogs/*/`, `examples/cog-local/cogs/hello/`, `scripts/cog-execution-e2e/cog/` (the Cog-execution E2E's fake Cog): `pixi.toml` and `pixi.lock` | Each Cog's environment: Python, conda and PyPI packages | sha256 per package in the lock (md5 too for conda) | By hand (`pixi update`, `pixi lock`) | The two lock checks in [Cog environments](#cog-environments-the-pixi-that-runs-them) |
| `requires-pixi` in each locked `pixi.toml` | The oldest pixi that may install the Cog: the eMudhra floor | `>=` floor, the same in every Cog | By hand | Check: identical in every manifest beside a `pixi.lock`, and the image's pixi meets it |
| `python` in each `pixi.toml` | The Cog's Python | A range whose floor is the minor's eMudhra fix | By hand | — (each Cog pins its own environment) |
| `cogs/hermes/pixi.toml` `[pypi-options.dependency-overrides]` | certifi and pyjwt floors over hermes-agent's exact pins | `>=` floors | By hand; both go once the Cog gets Hermes from outside PyPI (#320) | Check: certifi equals the E2E `requirements.in` floor |
| `api/tests/fixtures/cogs/*/pixi.toml` | Parser test fixtures, not environments: no lock | — | — | Every check skips a manifest without a `pixi.lock` |

### Container images

| Location | Covers | Pin style | Updated by | Guarded by |
|---|---|---|---|---|
| `api/Dockerfile` | The hub image's Python (its runtime), uv, Node (the admin-panel build) and pixi (runs every Cog in production); also CI's toolchain | Exact tag and multi-arch index digest | Dependabot `docker` (`/api`); pixi in the `pixi` group; Node majors held back by the `node` ignore until LTS | Check: Python and Node eMudhra floors; image-pin guard. `build-images.yaml` builds it, checks its trust store, and runs its pixi against the Cog locks it ships |
| `scripts/cog-execution-e2e/Dockerfile` | The Cog-execution E2E image's Python, and its pixi stage, the hub image's (the image stands in for the hub's as the worker pod's); `run.sh` locks the fake Cog with that stage when its `pixi.lock` is missing | Exact tag and digest | Dependabot `docker`: Python in the same group PR as `/api`, pixi in the `pixi` group with `/api`'s | Image-pin guard; check: its pixi stage equals `api/Dockerfile`'s, tag and digest |
| `scripts/cog-execution-e2e/k8s.yaml` | The E2E's in-cluster OCI registry | Exact tag and digest | Dependabot `docker` (`/scripts/cog-execution-e2e`), which reads Kubernetes manifests | Image-pin guard |
| `scripts/cog-serve-e2e/Dockerfile` | The oras client image: `debian:bookworm-slim`, and oras | Codename tag and digest; oras as version and per-architecture sha256 ARGs | Dependabot `docker` (digest); oras by hand | Image-pin guard; the build's `sha256sum -c` |
| `dev/compose.yaml` | The dev stack's services (the fake model and the OCI registry Cogs are published to among them); also the images the kind smoke scripts start, through `compose_image` in `scripts/smoke_frames_common.sh` | Exact tag and digest | Dependabot `docker-compose` (`/dev`); Postgres majors by hand (#300) | Image-pin guard; the script-image guard |
| `.github/compose.ci.yaml` | CI's service containers (Postgres for `test.yaml` and `test-execution.yaml`), read by each workflow's `ci-images` job and passed to `services:` through `needs` | Exact tag and digest | Dependabot `docker-compose` (`/.github`); Postgres majors by hand | Image-pin guard; no literal `services:` image |
| `scripts/cog-serve-e2e/compose.images.yaml` | The images `run.sh` and `conformance.sh` start, read with `image_for` (`images.sh`) | Exact tag and digest (the manifest digest for the single-platform zot and conformance images) | Dependabot `docker-compose`; zot's two architectures in one PR, majors included | Image-pin guard; the script-image guard |
| `helm/collab-hub/values.yaml`, `dev/values/kind.yaml` | The pack's own image | `sha-<short>`, set at release by `release.yaml` | The release | — |

### GitHub Actions and Git hooks

| Location | Covers | Pin style | Updated by | Guarded by |
|---|---|---|---|---|
| Workflow `uses:` lines | Third-party actions | Full commit SHA, `# vX.Y.Z` comment | Dependabot `github-actions` | The repository's "Require actions to be pinned to a full-length commit SHA" setting, turned on when this layout lands; not `versions.py`. If the setting is ever off (an organization policy can override it), nothing else checks action pins |
| [`.github/actions/tool-versions`](../.github/actions/tool-versions/action.yml) | The local action CI reads the toolchain through | — (composite, no `uses:`) | — | The keys guard |
| [`.pre-commit-config.yaml`](../.pre-commit-config.yaml) `rev:` | The Ruff hooks: the repo's only Ruff version, for all four packages | 40-hex SHA with `# frozen: vX.Y.Z` | Dependabot `pre-commit` | Check: SHA and `# frozen:` on every remote hook; no `pyproject.toml` or `uv.lock` pins Ruff |
| [`prek.yaml`](../.github/workflows/prek.yaml) `prek-version: latest-known` | CI's prek: the newest in prek-action's bundled checksum table, verified against it | Moves with prek-action's SHA | Dependabot `github-actions` | Check: `latest-known` |

In `prek.yaml`, setup-uv puts the image's uv on PATH, and `PREK_UV_SOURCE:
none` makes prek fail rather than download a uv of its own. prek installs Ruff
from PyPI without a hash check. Contributors install prek themselves (`uv tool
install prek`), unpinned.

### CI-installed tools

| Location | Covers | Pin style | Updated by | Guarded by |
|---|---|---|---|---|
| `api/Dockerfile`, through `tool-versions` | uv for every setup-uv step; Node for every setup-node (`test.yaml`'s `admin-ui` and `release-tooling`, `semantic-release.yml`, `security-npm.yaml`'s audit); pixi for setup-pixi (`dev-env.yaml`, `examples.yaml`, and `publish-cogs.yaml`, which locks each published Cog with it); the Python minor for `uv run -p` (`test-execution.yaml`, `publish-cogs.yaml`) and for setup-python (`pr-title.yml`, `pr-message-tests.yml`) | Exact versions | Follow the image | Check: the toolchain-literal and keys guards; `require-checksums: true` on every setup-uv step |
| `scripts/ci/install_helm.sh`, `install_kubeconform.sh`, `install_kind.sh`, `install_kubectl.sh` | helm (`lint.yaml`, `dev-env.yaml`, `release.yaml`), kubeconform (`lint.yaml`), kind and kubectl (`test-execution-e2e.yaml`) | Version and sha256, checked with `sha256sum -c` | By hand | Check: each sets a version and a 64-hex sha256; no versioned download inline in a workflow |
| Downloads with no checksum this repo controls | setup-pixi's pixi (the action has no checksum input), setup-node's Node and setup-python's Python (from GitHub's manifests), prek's Ruff | Version only | — | — |

### Language floors and CI matrices

| Location | Covers | Pin style | Updated by | Guarded by |
|---|---|---|---|---|
| `requires-python` in each `pyproject.toml` | Supported Pythons. CI tests the floor: `Test (Python X.Y)` for the API (a required check, named after the floor), and the `test-cli.yaml` and `test-worker.yaml` matrices (the floor and the image's minor). Ruff infers its target from it | `>=X.Y` | By hand | Check: no literal toolchain Python or matrix in a workflow, no `target-version`, and the API floor job's name matches the API's floor |
| `api/.python-version` | The API's local Python (uv reads it) | `X.Y` | By hand | Check: equals the image's Python minor |
| `api/admin-ui/.nvmrc` | The local Node major: nvm and fnm read it by default, mise only with `idiomatic_version_file_enable_tools = ["node"]`; CI ignores it | A bare major | By hand, in the yearly Node PR | Check: equals the image's Node major |
| `api/Dockerfile` `FROM` comments; `NODE_SECURITY_FLOORS` and `PYTHON_SECURITY_FLOORS` in `scripts/versions.py` | The oldest Python and Node the image may run (eMudhra, #285) | One floor per Node major and Python minor | By hand | Check: the image meets them |
| The `node` ignore on the `docker` entry in `.github/dependabot.yml` | The newest Node major Dependabot may propose | `versions: [">= N"]` | By hand, each October | Check: exactly one, above the image's major; the [Node LTS reminder](../.github/workflows/node-lts-reminder.yaml) |

### Deliberately not pinned

- **Toad**: `uv tool install -U batrachian-toad --python 3.14` in
  `examples/cog-local/Makefile` and [`cog-execution.md`](cog-execution.md), a
  third-party app in its own environment. Also `CLAUDE_MODEL`'s default in
  `examples/cog-local/Makefile`.
- **`--with watchfiles`** in `dev/Makefile`'s `api-watch` target, a local
  reload helper.
- **The Kubernetes schemas** kubeconform validates against: `lint.yaml` passes
  no `-kubernetes-version`, so it uses the newest it knows.
- **Contributors' local tools**: pixi, helm, kubeconform, kind (and the node
  image `make kind-up` creates, since `kind create cluster` gets no `--image`),
  Node and prek. `examples/cog-local/Makefile` installs the image's pixi with
  `pixi.sh/install.sh`, without a checksum, when none is on PATH or it is below
  the floor; `dev/Makefile`'s `op LOCATION=local` and `controller` check only
  that pixi exists. `requires-pixi` enforces the floor either way.
- **The `alpine/helm` image** that `scripts/chart_render_tests.sh` suggests for
  local runs. CI uses `install_helm.sh`.
- **apt packages** in `scripts/cog-serve-e2e/Dockerfile`: whatever the pinned
  base's Debian release serves at build time.
- **Runner images**: `ubuntu-latest`, `macos-latest` and `windows-latest`,
  and their preinstalled Python, which runs `tool-versions` before any Python
  is set up (3.11+, for `tomllib`) and `security-npm.yaml`'s
  `scripts/security/check_npm_audit.py` (3.9+; 3.10+ for its tests), among
  others.

## What Dependabot can't see

- **Pixi environments.** Dependabot has no pixi ecosystem; its `conda`
  ecosystem reads only `environment.yml` (pixi support is proposed in
  dependabot/dependabot-core#16870). Cog locks are refreshed by hand, and
  nothing alerts on the Cogs' PyPI packages.
- **The `scripts/ci/install_*.sh` versions and the oras ARGs**, which carry
  sha256s Dependabot can't supply.
- **Floors, ranges and bounds**: `requires-pixi`, `requires-python`,
  `uv_build`, `api/.python-version`, `api/admin-ui/.nvmrc`, the eMudhra floor
  tables and the `node` ignore.
- **The setup-uv coupling.** Dependabot bumps the image's uv without knowing
  that the pinned setup-uv must list it (see the
  [recipe](#a-uv-bump-fails-no-bundled-checksum)).

A Dependabot PR that needs one of these hand edits gets a commit added to
Dependabot's branch. Dependabot stops rebasing a branch once someone else has
pushed to it, so finish and merge such PRs promptly.

## Cog environments: the pixi that runs them

The image copies its pixi into the runtime stage, beside the Cogs it ships
(hermes and hello) under `/opt/collab-hub/cogs`, read only. Both locations,
`local` (`execution/src/collab_hub_execution/locations/local.py`) and `remote`
(`execution/src/collab_hub_execution/kubernetes.py`), run a Cog as
`pixi run --locked --manifest-path …/pixi.toml serve`, from a package the image
ships or from a Cog installed by digest, whose published artifact is first
pulled into a cache (at `remote`, by an init container of the hub's image, into
the worker pod's cache volume). `--locked` refuses a lock that pixi does not
consider current, and the read-only packages rule out relocking at launch. So
the image's pixi decides whether every lock is usable, committed or published:
a pixi release that stops accepting older locks would break every Cog launch in
production, and pixi 0.84.0's release notes warn of exactly that.

[`publish-cogs.yaml`](../.github/workflows/publish-cogs.yaml) relocks each Cog
under `cogs/` at publish time (pinning the worker SDK at the commit) with that
same pixi, read from the Dockerfile, so a published lock is one the hub
accepts. The Cog-execution E2E image copies the same pixi, tag and digest, and
the check holds the two equal.

CI therefore uses the same pixi version, read from the Dockerfile, and checks
every lock with it twice:

- `build-images.yaml`, "The image's pixi accepts the Cog locks it ships", runs
  `pixi lock --check` with the built image's own pixi on every Cog under
  `/opt/collab-hub/cogs`.
- `examples.yaml`, "Cog locks match their manifests", runs `pixi lock --check`
  on every tracked manifest beside a `pixi.lock`, so a new Cog is covered
  without editing the workflow.

Both run on a Dependabot PR that moves the image's pixi, and on any lock
change. pixi comes in a PR of its own (the `pixi` group, which moves both
Dockerfiles), and so does uv; review either, and a grouped `/api` PR that
moves Python and Node, as a toolchain change, not a routine bump. Nothing
checks a lock that is already published: if the lock checks fail, relock and
republish (see the [recipe](#a-pixi-bump-that-fails-the-lock-checks)).

## Bump recipes

### A uv bump fails "No bundled checksum"

CI's setup-uv steps set `require-checksums: true`, so setup-uv accepts only a
uv version listed in its own `src/download/checksum/known-checksums.json`.
When Dependabot's uv PR (uv always comes on its own, outside the `docker`
group) moves the image's uv past what the pinned setup-uv knows, every
"Install uv" step fails. In that PR, move every `astral-sh/setup-uv` line
(SHA and comment) to a release that lists the new uv. The comment on the uv
`FROM` in `api/Dockerfile` says the same. A new uv 0.x minor also needs the
four `uv_build` ranges moved, in the same PR; the check fails until they are.

### A pixi bump that fails the lock checks

1. Install that pixi locally: `pixi self-update --version <X.Y.Z>` if pixi
   came from its standalone installer; otherwise through the package manager
   that installed it, or by running the commands below in
   `ghcr.io/prefix-dev/pixi:<tag>`.
2. Relock every Cog:

   ```sh
   for lock in $(git ls-files -- '*pixi.lock'); do
     pixi lock --manifest-path "$(dirname "$lock")/pixi.toml"
   done
   ```

3. If the new pixi writes a lock format that older pixi can't read, consider
   raising `requires-pixi` in every Cog to it, so an older pixi refuses the
   Cog with a clear message rather than failing on the lock.
4. Push the result to the Dependabot branch (see
   [above](#what-dependabot-cant-see) on rebasing). The `pixi` group's PR
   moves `api/Dockerfile` and the Cog-execution E2E Dockerfile together; if a
   hand bump moves one, move the other (the check fails until they match).
5. After merging, republish the Cogs under `cogs/` (`publish-cogs.yaml`, by
   tag or by hand), since an artifact published before the bump keeps its old
   lock, and reinstall them on hubs that pin the old digest.

### The E2E image's requirements

After editing `scripts/cog-execution-e2e/requirements.in` (say, to raise a
floor that `check` says must match), regenerate `requirements.txt` from that
directory with the `uv pip compile` command in its header, and keep the
header. The image installs `requirements.txt`, not `requirements.in`, and
Dependabot only refreshes its pins in the monthly run, so until you regenerate
it the image keeps installing the old set.

### A Cog's packages

Run `pixi update --manifest-path <cog>/pixi.toml [package]` with the image's
pixi version, so the lock is one production accepts. `ca-certificates` can
move on its own (`pixi update … ca-certificates`): it is the trust store the
Hermes Cog verifies TLS against, rather than the certifi hermes-agent pins, so
a root-store fix never waits on a hermes-agent release
([`cogs/hermes/README.md`](../cogs/hermes/README.md)). The certifi and pyjwt
overrides in `cogs/hermes/pixi.toml` go together, once the Cog gets Hermes
from outside PyPI (#320); then drop the certifi floor check in
`scripts/versions.py` with them.

### The yearly Node major

Each Node major becomes LTS in the second half of October (Node 27 on
2027-10-20; see nodejs/Release `schedule.json`). The `docker` entry's `node`
ignore holds it back until then.

1. On or after 31 October, once the major's LTS date has passed, move the
   bound up one (`>= 27` to `>= 28` in 2027). The "Node LTS reminder" workflow
   opens an issue on 31 October if it is due. If no reminder run happened that
   day (GitHub can drop scheduled runs), run it by hand (`workflow_dispatch`).
2. Merging that edit runs Dependabot at once, so the major's PR opens right
   away. Never merge it before the LTS date, or the major arrives while still
   Current.
3. In that PR, set `api/admin-ui/.nvmrc` to the new major; the check fails the
   PR until it is. The PR moves the image, the admin-panel build and
   semantic-release together, and `release-tooling` tests the last before
   merge.

### A new Python minor in the image

Set `api/.python-version` to it in the same PR; the check fails until it
matches. CI's matrices and `uv run -p` follow the Dockerfile on their own. If
the minor has an eMudhra floor (`CONTRIBUTING.md` lists the hardened builds),
make sure `PYTHON_SECURITY_FLOORS` in `scripts/versions.py` has it (see the
table): a minor newer than the table's newest passes unchecked. Also update
the `python -V` expectation in `CONTRIBUTING.md`'s uv instructions.

### Raising a `requires-python` floor

Edit the `requires-python` of the package or packages. The CLI and worker
matrices follow on their own, and so does the Python of the API's floor job.
For the API, also rename that job (`test-python-floor` in `test.yaml`) to
`Test (Python <floor>)`, which the check requires. It is a required check of
`main`'s classic branch protection rule (Settings → Branches, not the ruleset),
so swap `Test (Python <old>)` for the new name there just before merging: until
then the PR waits for the old name, and afterwards other open PRs wait for the
new one until they run again. Then update the hand copies nothing checks: the
Python support statement and the job's name in `CONTRIBUTING.md`, and in
`dev/README.md` (the supported floor and the `UV_PYTHON=<floor>` examples), and
the floor in `COG_EXECUTION.md` (its Python versions table and its
`test-python-floor` row).

### A CI tool in `scripts/ci/`

Change the two lines at the top of the script, the version and its sha256.
Each script's header says where its project publishes checksums:

| Script | Checksum source |
|---|---|
| `install_helm.sh` | The release notes on github.com/helm/helm, or `helm-<version>-linux-amd64.tar.gz.sha256sum` on get.helm.sh |
| `install_kubeconform.sh` | The `CHECKSUMS` asset on the github.com/yannh/kubeconform release |
| `install_kind.sh` | `kind-linux-amd64.sha256sum` on the github.com/kubernetes-sigs/kind release |
| `install_kubectl.sh` | `https://dl.k8s.io/release/<version>/bin/linux/amd64/kubectl.sha256` |

Move kind and kubectl together: kubectl supports one minor of skew from the
cluster, which kind's default node image sets.

### oras

Set `ORAS_VERSION` and both `ORAS_SHA256_*` ARGs in
`scripts/cog-serve-e2e/Dockerfile`, from `oras_<version>_checksums.txt` on the
github.com/oras-project/oras release. The Dockerfile's header explains what
protects oras's TLS.

### An image by hand

`docker buildx imagetools inspect <image>:<tag> --format
'{{.Manifest.Digest}}'` prints the digest to pin as `<image>:<tag>@sha256:…`:
the multi-arch index digest, or the manifest digest for a single-platform
image. A new image that a script or workflow starts goes into the matching
compose file as a service and is read with `service_image.sh`
(`compose_image`, `image_for`), never as a literal.

### An action

Resolve the tag to its commit with `gh api
repos/<owner>/<repo>/commits/<tag> --jq .sha` (which dereferences annotated
tags) or `pinact run`, and write `uses: <owner>/<repo>@<sha> # vX.Y.Z`. Under
the SHA-pinning setting, a composite action whose own `action.yml` uses
another action by tag fails every run that uses it. So when a PR adds an
action, or Dependabot moves one to a new major, read its `action.yml` at that
SHA: if `runs.using` is `composite`, every nested `uses:` must be SHA-pinned.

### Something new

- **A Python package**: add its directory to the `uv` entry in
  `.github/dependabot.yml`.
- **A new npm project**, that is, a new committed `package-lock.json`: add its
  directory to the `npm` entry's `directories` in `.github/dependabot.yml`, and
  to `projects` in `scripts/security/npm-audit-exceptions.json` with its
  failing level. Otherwise the audit's `npm projects` job fails. Its CI job
  takes Node from `tool-versions` (`keys: node`).
- **A workflow that needs the toolchain**: add the `tool-versions` step after
  checkout, with `keys:` naming what the job reads, and add
  `scripts/versions.py`, `.github/actions/tool-versions/**` and
  `api/Dockerfile` to its `paths:` filter if it has one. A sparse checkout must
  hold `/scripts/`, `/.github/actions/tool-versions/` and the files its keys
  read: `/api/Dockerfile`, and the `pyproject.toml` files for the floor and
  matrix keys (as in `pr-title.yml`).
- **A Cog**: give its `pixi.toml` the same `requires-pixi` as the others, and
  commit its `pixi.lock`; both lock checks pick it up.
- **A Dockerfile, compose file or Kubernetes manifest** outside the directories
  Dependabot already lists: add its directory to the `docker` entry
  (Dockerfiles and manifests) or the `docker-compose` entry, or Dependabot
  never updates it (the image-pin guard still requires a digest). Name a
  manifest `k8s*.yaml` (or `.yml`) under `scripts/`, or the guard doesn't find
  it.

## Where the reasons live

Each pin's rationale sits next to it, so a bump meets it: the header and entry
comments in `.github/dependabot.yml`; the `FROM` comments in each Dockerfile
(the eMudhra floors, the setup-uv coupling, oras and its trust store); the
headers of `.github/compose.ci.yaml`,
`scripts/cog-serve-e2e/compose.images.yaml` and
`scripts/cog-execution-e2e/requirements.in`; the comments in each Cog's
`pixi.toml`; each `scripts/ci/install_*.sh` header (the kind and kubectl skew
among them); `scripts/versions.py`'s docstring and floor tables; and
[`CONTRIBUTING.md`](../CONTRIBUTING.md) for the uv and pixi floors
contributors need locally.

## Copies kept and removed

Where the same version appeared in more than one place, it now has one home,
or a check, or a reason to stay apart.

| Copy | Decision | Why |
|---|---|---|
| CI's uv, pixi and Node (`.github/uv.toml`, `.github/pixi-version`, two `.node-version` files, `publish-cogs.yaml`'s pixi) ↔ `api/Dockerfile` | Removed; CI reads the Dockerfile | Dependabot owns the Dockerfile, and the hand copies drifted (#373, #342) |
| `examples/cog-local/Makefile`'s pixi install version and floor | Read from `api/Dockerfile` and `cogs/hermes/pixi.toml` | Same; the explanatory comment keeps its floor |
| CI's Python versions (the floor job, the CLI and worker matrices, `uv run -p`, setup-python in the PR workflows) | Derived from `requires-python` and the Dockerfile | Both ends are defined there already |
| Ruff `target-version` ↔ `requires-python` | Removed | Ruff infers it from the package's own `requires-python` |
| Ruff in `api/uv.lock` and floating `uv run --with ruff` ↔ the hook `rev` | Removed; the hook is the only pin | One Ruff everywhere, which Dependabot's `pre-commit` entry bumps |
| The smoke scripts' image defaults ↔ `dev/compose.yaml` | Read from compose (`compose_image`) | All six had drifted, and no CI job runs the scripts |
| cog-serve E2E images in shell | Moved to `compose.images.yaml` | Brings them under Dependabot |
| CI's Postgres in two workflows | Moved to `.github/compose.ci.yaml` | Brings it under Dependabot; was bumped by hand (#378) |
| kind and kubectl inline in `test-execution-e2e.yaml` | Moved to `scripts/ci/install_*.sh` with a sha256 | The pattern `install_helm.sh` set |
| PyYAML installed from PyPI by CI | From `api/uv.lock` and execution's `op` group | Hash-pinned and Dependabot-managed |
| `api/.python-version` ↔ the image's Python | Kept; checked (minor) | uv can't read a Dockerfile |
| The API floor job's name, `Test (Python X.Y)` ↔ `api/pyproject.toml`'s `requires-python` floor | Kept; checked | Branch protection requires the job by name; a derived name would rename the required check whenever the floor moved |
| `api/admin-ui/.nvmrc` ↔ the image's Node | Kept; checked (major) | nvm can't read a Dockerfile; a bare major changes once a year |
| `uv_build` ×4 ↔ the image's uv | Kept; checked | Four standalone packages; a build-backend range can't reference a file |
| `requires-pixi` in every Cog ↔ the image's pixi | Kept; checked | Each Cog ships on its own, and each floor carries a security reason |
| certifi floor: E2E `requirements.in` ↔ Hermes override | Kept; checked | Two artifacts, one CA incident |
| pyjwt: Hermes override ↔ `api/pyproject.toml` | Kept; not checked | The API floor may rise for other reasons; the override is temporary (#320) |
| httpx floor: E2E `requirements.in` ↔ `execution/pyproject.toml` | Kept; checked | The image installs the execution package's dependencies by hand |
| Cog `python` ranges | Kept; not checked | Each Cog pins its own environment |
| The Cog-execution E2E image's pixi stage ↔ `api/Dockerfile`'s | Kept; checked (tag and digest) | The E2E image stands in for the hub's as the worker pod's; the `pixi` group moves both in one PR |
| API vs E2E image Python patch | Both Dependabot; not checked | Different tags, moved together in the same `docker` group PR |
| The `registry` image in `dev/compose.yaml`, `compose.images.yaml` and the E2E `k8s.yaml` | All Dependabot; not checked | Three separate registries (the dev stack's and two E2Es'); a minor or patch bump of the two compose copies comes in one `docker-compose` group PR, but majors (registry 3) and digest-only refreshes come one PR per directory |
| Compose vs CI Postgres | Both Dependabot; not checked | Different tags and variants (Alpine, Debian); a patch for both normally arrives in the same `docker-compose` group PR |
| The E2E `requirements.txt` header's `--python-version` | Not checked | Pure-Python wheels: a Python move can't change what resolves |
| `scripts/smoke_frames_s3.sh`'s SeaweedFS server flags ↔ compose's `s3` command | Not checked | Server arguments, not a version |
| oras ARGs; Toad `--python` | Kept; not checked | Already single-sourced; a third-party app's own environment |
| Prose floors (`CONTRIBUTING.md`, the Hermes and cog-local READMEs, Dockerfile comments) | Kept | Each records a security floor and its reason, not a current version |
| The Python support statement in `CONTRIBUTING.md` and `dev/README.md` (the `requires-python` floor, 3.13, with `UV_PYTHON=3.13`; "expect 3.14.10 or later") | Kept; not checked | Contributors need the numbers in place; the recipes for a new minor and a raised floor list them |

## What `versions.py check` enforces

`versions.yaml`'s `Version consistency` job runs on every PR, merge-queue group
and push to `main`. It runs the tests in `scripts/tests/test_versions.py`, then
`uv run --project api --frozen python scripts/versions.py check`, then the
check again on a worktree with a drifted `api/.python-version`, which must
fail. Run it locally with `make -C dev versions`. `check` needs PyYAML, hence
`uv run`. Each check prints an `ok:` line, or an `::error file=…::` line,
which GitHub annotates on the PR. It carries `line=` where one applies (a
missing file or a missing entry is reported against the file), and an
agreement check names the expected and found values.

**Copies that must agree:**

- `api/.python-version` equals the image's Python minor, and `test.yaml`'s API
  floor job is named `Test (Python X.Y)` after `api/pyproject.toml`'s
  `requires-python` floor.
- The four `uv_build` ranges are identical, and the image's uv falls inside.
- Every `pixi.toml` beside a `pixi.lock` sets the same `requires-pixi`, and the
  image's pixi meets it.
- The image's Python and Node meet their eMudhra floors. A version in a listed
  Node major or Python minor must meet its floor; a newer one than the table's
  newest passes, on the assumption that the fix carries forward; any other
  fails (older, or an odd, end-of-life Node major). So the yearly Node PR needs
  no table edit. A new incident's floor goes into the table, and into
  apollo-desktop's `scripts/ci/pins.py` (openteams-ai/apollo-desktop#1098),
  which shares the Node table.
- `api/admin-ui/.nvmrc` is a bare major equal to the image's Node major.
- The `docker` entry has exactly one `node` ignore, `>= N`, in the shape
  `node-lts-due` reads, with `N` one above the image's Node major, or two
  between the October edit and that year's Node PR. So it never blocks the
  current major's patches. The upper cap is this repository's own:
  apollo-desktop's check sets none, since its images trail the bound until its
  first yearly Node PRs.
- The certifi floor in the E2E `requirements.in` equals the Hermes override's,
  and its httpx floor equals `execution/pyproject.toml`'s.
- The Cog-execution E2E image's pixi stage equals `api/Dockerfile`'s, tag and
  digest.

**Single-sourcing guards**, so a removed copy can't come back:

- No `.github/uv.toml`, `.github/pixi-version` or `.node-version` file, and
  `api/admin-ui/.nvmrc` is the only `.nvmrc`. No `pyproject.toml` sets
  `target-version`.
- In workflows and local actions, `python-version`, `node-version`,
  `pixi-version`, `UV_PYTHON` and `uv … -p`/`--python` take only
  `${{ steps.versions.outputs.… }}`, `${{ needs.<job>.outputs.… }}`, or a
  matrix axis built from one; no `*-version-file`, no literal Python matrix,
  and setup-uv takes `version` from `tool-versions`.
- Every `steps.<id>.outputs.<key>` a job reads names a step of that job, and a
  `tool-versions` key that step asked for; otherwise it reads as empty, with no
  error.
- No `uv run --with` or `uvx ruff` in workflows or Makefiles, except the
  `api-watch` target's `watchfiles`. No `pyproject.toml` or `uv.lock` pins
  Ruff.
- No `pip install` and no versioned `curl` or `wget` download in a workflow's
  `run:`; downloads belong in `scripts/ci/install_*.sh`.
- `examples/cog-local/Makefile`'s pixi install line and `sort -V` checks hold
  no version literal.
- The smoke and cog-serve E2E scripts take every third-party image from a
  compose file, the Cog-execution E2E's scripts start only the pack's own
  images, and no workflow `services:` image is a literal.

**Pinning guards:**

- Every setup-uv step sets `require-checksums: true`.
- Every remote hook is pinned by SHA with a `# frozen:` tag, and `prek.yaml`
  installs `prek-version: latest-known`.
- Every image in a tracked Dockerfile (`FROM`, `COPY --from`, `RUN --mount`),
  compose file or Kubernetes manifest (`scripts/**/k8s*.yaml`, every document)
  carries a digest, except `scratch`, stage aliases, named build contexts and
  the pack's own images (`OWN_IMAGES` in `scripts/versions.py`).
- Every `scripts/ci/install_*.sh` sets a `version=` and a 64-hex `sha256=`.
- Every Dependabot entry sets its cooldown: 0 for `docker` and
  `docker-compose`, 3 for the rest. Every Docker entry whose directories hold a
  Postgres image ignores Postgres majors.

**Left alone on purpose:** the copies marked "not checked" in the table above,
and action SHA pins, which the repository setting enforces once it is turned
on with this layout. If it is ever off (an organization policy can override
it), nothing else checks action pins.
`versions.py node-lts-due` is the reminder's test, not a check: a date rule
must never fail an open PR.

`versions.py`'s interface, `NODE_SECURITY_FLOORS` and the reminder's
31 October rule are shared, by hand, with apollo-desktop's
`scripts/ci/pins.py` (openteams-ai/apollo-desktop#1098, which ships alongside
this layout): nothing checks the two repositories against each other, so
change both together.

## Known caveats

- **While version updates are paused, nothing Dependabot owns moves.** Copies
  left to converge through its PRs stay where they are, and the yearly Node
  bound and its reminder issue have no effect until it's resumed. The
  reminder still opens its issue each 31 October: leave the bound alone while
  paused (or move it only with a hand bump of the image's Node), since moving
  it twice without a Node PR fails `versions.py check`, which still guards
  everything it checks. Security updates
  reach only the `uv`, `npm` and `github-actions` entries: images and hooks
  get none, not even digest refreshes, so patch a base image by hand when it
  needs a fix ([An image by hand](#an-image-by-hand)).
- **Cooldown never delays security updates.** It applies to version updates
  only.
- **Container images get no cooldown.** Dependabot can date only Docker Hub
  tags, and even this repository's Docker Hub PRs carried the "Cooldown could
  not be applied" warning (#378); ghcr.io and quay.io images never get a date.
  So both Docker entries set `default-days: 0`, at which the warning never
  shows. To restore 3, set it with an `exclude:` listing the non-Docker Hub
  images, on one entry first, and change `guard_cooldowns` in
  `scripts/versions.py` to expect 3 on that entry (it requires 0 on Docker
  entries); then check that the entry's next Docker Hub PR carries no warning.
  Until then, CI is the protection: the image build, its trust-store and lock
  checks, and `versions.py check`.
- **A rebuilt base image waits for the monthly run.** A same-tag republish (a
  base image rebuilt for a CVE) arrives as a digest PR, which is a version
  update, not a security update, so it waits up to a month. It comes on its
  own, one PR per directory, outside the minor-and-patch groups (only the `zot`
  and `pixi` groups take digest-only refreshes). Bump a pressing one by hand.
  If GitHub turns on dependabot-core's `docker_digest_only_update_suppression`
  experiment, digest-only refreshes stop altogether and arrive only with the
  next version bump.
- **`debian:bookworm-slim` keeps its codename tag** in
  `scripts/cog-serve-e2e/Dockerfile`; a `12.x` tag would invite Debian 13
  major PRs. Its digest PRs come only while digest-only refreshes do: under
  the suppression experiment above, a codename tag never gets a version bump
  to carry its refresh, so it would need a hand bump.
- **Dependabot can't fix the release tooling's `glob`, `tar` and `minimatch`
  advisories.** They are in copies bundled inside `npm`, accepted as
  `bundled_in` exceptions in `scripts/security/npm-audit-exceptions.json`
  (#324). Dependabot's security PRs for them may fail to open, as they did on
  2026-12-02. Only an `npm` release that bundles the fix reaches them.
- **A lockfile bump that clears an excepted advisory makes its exception
  stale.** Its advisory is then no longer reported, so the entry warns on PRs
  and fails the weekly (and any manual) `--strict` audit. The PR that clears
  it, Dependabot's included, removes the entry (add a commit to Dependabot's
  branch). See
  [`security-npm.yaml`](../.github/workflows/security-npm.yaml)'s header.
- **Any change to `.github/dependabot.yml` runs Dependabot at once**, not only
  on its schedule. That is why the Node bound moves only after the LTS date.
- **Open PRs are capped at Dependabot's default of 5 per entry.**
  apollo-desktop raises it for npm and Actions; here the backlog is small
  enough not to.
- **CI downloads some tools without a checksum it controls.** setup-pixi has no
  checksum input, so CI's pixi isn't verified (the pixi that runs Cogs in
  production comes from the digest-pinned image); revisit if setup-pixi adds
  one. setup-node and setup-python download Node and Python from GitHub's
  manifests, and prek installs Ruff from PyPI, without a hash this repository
  pins.
- **kubectl is ahead of kind's node**, outside kubectl's supported skew of one
  minor. It works today; `scripts/ci/install_kind.sh`'s header records the gap.
  Revisit at the next kind bump.
- **Cancelling a run while `ci-images` is running skips the required `test`
  job.** Rerun before merging. (When `ci-images` fails, `test` still runs and
  fails, so a skip can't pass for green.)
- **No CI job runs the kind smoke scripts**, so a compose bump reaches them
  untested until someone runs them (`make -C dev kind-smoke`).
- **GitHub disables scheduled workflows** in a public repository after 60 days
  without activity. If the Node LTS reminder is ever disabled, re-enable it
  from the Actions tab.

## Files apollo-desktop vendors from here

apollo-desktop copies eight of this repository's scripts byte for byte, and
the copies here are the canonical ones:

- **The PR title and description checks and the squash-message cleanup**:
  `scripts/check_pr_title.py`, `scripts/check_pr_body.py`,
  `scripts/strip_pr_body.py` and their `scripts/test_*.py` tests
  (openteams-ai/apollo-desktop#1247). The workflows that run them are each
  repository's own.
- **The npm audit checker**: `scripts/security/check_npm_audit.py` and
  `scripts/security/tests/test_check_npm_audit.py`
  (openteams-ai/apollo-desktop#1193).

apollo-desktop's `vendored-files.yml` fails a PR there whose copy of any of the
eight differs from this repository's `main`.

Keep them repository-independent: they must not read `api/Dockerfile`, the
`tool-versions` action or other paths only this repository has. A change to
them here is followed by a re-vendor PR in apollo-desktop.
