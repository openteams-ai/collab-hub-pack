# Contributing to Collab Hub API

Thanks for your interest in contributing. This pack is developed in the open
under the [Apache-2.0 license](LICENSE).

## Development setup

Run the pack from [`dev/`](dev/), which starts whatever a given level needs and
sets the environment for you:

```sh
cd dev
make help
make api      # the API alone: no containers, no token needed
make test     # the API test suite
make lint     # helm lint + kubeconform on the rendered manifests
```

There are four levels, from a bare process up to the chart on a kind cluster;
[`dev/README.md`](dev/README.md) walks through them and through the Keycloak
setup each connector needs. CI exercises all four —
[`.github/workflows/dev-env.yaml`](.github/workflows/dev-env.yaml).

The API itself lives in [`api/`](api/) and uses
[uv](https://docs.astral.sh/uv/), if you would rather drive it directly. Use
uv 0.13.6 or later: 0.13.5 is the first to reject the compromised eMudhra
intermediates itself, and 0.13.6 the first to install CPython builds (3.11.18,
3.12.16, 3.13.18, 3.14.10, 3.15.2) whose `ssl` module refuses them too (#285).
Upgrade with `uv self update` (standalone installer) or your package manager,
then move uv's managed Pythons to those builds, before running anything that
reaches the network:

```sh
uv python upgrade           # move managed Pythons to the latest patch release
uv run --directory api python -V   # expect 3.14.10 or later
```

A virtual environment uv created on a managed Python follows the upgrade on
its own. One on a system Python (Homebrew, python.org, a distro), or created
before uv could upgrade, keeps the interpreter it was made with, and
`uv python upgrade` leaves a system Python alone. If `python -V` reports an
older version, recreate the environment on a uv-managed build of the minor
`api/.python-version` names:

```sh
uv venv --directory api --clear --managed-python
```

Then:

```sh
cd api
uv sync --group test        # install runtime + test deps
uv run pytest               # run the test suite
```

Tests that need a live Postgres skip unless `COLLAB_HUB_TEST_POSTGRES_URL`
points at a throwaway database (they drop and recreate every `collab_`
table). CI's `test` job starts a Postgres service and sets it, so those tests
run there.

The Cog packages ([`cogs/`](cogs/), [`dev/cogs/`](dev/cogs/) and the
[`examples/`](examples/)) are [pixi](https://pixi.sh/) projects and need pixi
0.82.1 or later, which their manifests state with `requires-pixi`; earlier
releases trust the same compromised CA chain. Update via `pixi self-update` or
the package manager you installed it with.

CI installs the uv, Node and pixi that [`api/Dockerfile`](api/Dockerfile)
ships and its Python minor (uv's newest managed patch), so a Dependabot bump of
the image moves CI with it. It tests the API, CLI and worker on that minor and
at their `requires-python` floor, and execution on the image's minor only. For
local Node work, `api/admin-ui/.nvmrc` names the image's Node major; nvm and
fnm read it by default, mise only with
`idiomatic_version_file_enable_tools = ["node"]`. Where every dependency
version lives, what updates it, how to bump the ones Dependabot can't, and
what the `Version consistency` check (`make -C dev versions`) enforces is in
[`docs/dependency-versions.md`](docs/dependency-versions.md). Dependabot's
version updates are paused for now (see that page).

The admin panel is a Vite and React app in [`api/admin-ui/`](api/admin-ui/)
with its own Vitest suite:

```sh
cd api/admin-ui
npm ci --ignore-scripts     # install exactly what package-lock.json pins
npm test                    # run the Vitest suite
npm run typecheck           # tsc, as CI runs it
```

The API supports **Python 3.13 and later**. `api/.python-version` names the
Python minor the image runs, and CI runs the suite on 3.13 as well
(`Test (Python 3.13)`, the floor of `requires-python`). To reproduce that
job, prefix the commands with `UV_PYTHON=3.13`. Keep code valid on 3.13: Ruff
takes its target from `requires-python` and reports newer syntax.

Running the API by hand needs **all three** dev-auth switches —
`FRAMES_UNSAFE_AUTH_ENABLED=true`, `DEV_AUTH_ENABLED=true` and
`DEV_AUTH_USER=<name>`. Setting only `DEV_AUTH_USER` authenticates nothing and
every route answers 401, which is why `make api` is the easier path.

The Python packages ([`api/`](api/), [`cli/`](cli/),
[`execution/`](execution/) and [`worker/`](worker/)) are linted with Ruff, and
the API is also formatted with it.
[`.pre-commit-config.yaml`](.pre-commit-config.yaml) runs both as Git hooks on
the files you commit, which fix what they can. The `prek` CI check runs the
same hooks on every file they cover. The hook's `rev` is the only place the
Ruff version is pinned, and Dependabot bumps it; if you bump it by hand,
update its `# frozen:` comment to match. Install
[prek](https://prek.j178.dev/) (or pre-commit) and the hooks once in your
clone:

```sh
uv tool install prek
prek install                # run the hooks on every git commit
```

If a hook fixes or reformats a file, the commit stops; review the changes,
stage them and commit again. To run the hooks yourself:

```sh
prek run                    # on staged files
prek run --all-files        # on every file the hooks cover, as CI does
prek run ruff-format --all-files    # one hook only
prek run --files api/src/collab_hub_api/core.py   # given files only
```

Bulk reformatting commits like the one that introduced `ruff format` are listed
in [`.git-blame-ignore-revs`](.git-blame-ignore-revs). GitHub's blame view skips
them automatically; to have `git blame` do the same locally, run once in your
clone:

```sh
git config blame.ignoreRevsFile .git-blame-ignore-revs
```

The Helm chart is in [`helm/collab-hub/`](helm/collab-hub/):

```sh
helm lint helm/collab-hub
helm template helm/collab-hub | kubeconform -strict -ignore-missing-schemas -
```

## Pull requests

Follow [the PR style guide](docs/pr-style-guide.md) for descriptions and squash
commit messages. Include applicable validation and review evidence below the
reviewer-context marker. Complete the applicable template checklist items
and explain any that do not apply.

- Open an issue first for anything non-trivial, and link it from the PR with a
  closing keyword (`Fixes #123`).
- CI (`lint`, `test`, including the `admin-ui` job, `prek` and
  `Version consistency`) must pass. Add tests with your change: unit tests for
  new functionality, regression tests for bug fixes.
- A [code owner](.github/CODEOWNERS) must approve before merge. Take PRs out of
  draft before requesting code-owner review.
- User-facing UI changes include useful before/after screenshots.
- Keep the change focused; describe *how* it addresses the issue.
- Work that lands on `main` before it's ready to expose goes behind a feature
  flag: declare the flag, gate the code on it, and retire it once the feature
  ships. [Feature flags](docs/feature-flags.md) covers how.
- Cog execution changes follow two same-PR rules from
  [ADR-0002](docs/adr/0002-lifecycle-runner-durability-and-placement.md):
  make what you add runnable from [`dev/`](dev/README.md#running-cogs-and-ops)
  at the lowest level that can host it, with a CI assertion at that level
  (D9); and update every document the change makes stale, naming them in the
  PR description (D10).

## PR titles and releases

PRs are squash-merged. Keep the Conventional Commits PR title as the subject
in the merge dialog. The merger must drop the reviewer context: in the GitHub
UI, delete `<!-- reviewer-context -->` and below (and any Dependabot
`<details>`) directly in the dialog; on the CLI, run
`python3 scripts/strip_pr_body.py` on the PR description and pass its output
with `--body-file`.
Preserve issue references, `BREAKING CHANGE:` footers, and revert metadata
as described in the [PR style guide](docs/pr-style-guide.md).

The squash commit is what the release reads. Every merge to
`main` whose title calls for a release is released automatically, so the
title decides the version.

Titles follow [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/):
`type(scope): description`, for example `fix(connectors): retry a Slack
token refresh once`. The `PR Title/Description` check
([`scripts/check_pr_title.py`](scripts/check_pr_title.py)) enforces the
format, and also checks the summary above `<!-- reviewer-context -->` in the
PR description, as described in the
[PR style guide](docs/pr-style-guide.md#reviewer-context). The scope is
optional and names the area the change touches, such as `connectors`,
`config` or `deps`.

| Type | Release |
| --- | --- |
| `feat` | minor (0.2.0 to 0.3.0) |
| `fix`, `perf` | patch (0.2.0 to 0.2.1) |
| `refactor`, `docs`, `test`, `build`, `ci`, `chore`, `style` | none |
| `revert` | none, unless the title has no scope (`revert: ...`) and the description keeps git's `This reverts commit <sha>.` line, which is a patch |

A `!` after the type or scope (`feat!: ...`), or a line in the PR description
that starts with `BREAKING CHANGE:`, marks a breaking change. Before 1.0 it is
a minor release, so neither can move the pack to 1.0.0 by accident; that step
is a deliberate change to `.releaserc.json`. A title the check would reject
releases nothing, so a fix merged under one waits for the next releasing merge.

Fix forward rather than reverting. GitHub's Revert button titles its PR
`Revert "<original title>"`, which the check rejects.

Versions follow [Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html).
The chart, the API and the CLI share one version. On `main`, it's a
development placeholder in `helm/collab-hub/Chart.yaml` (`0.0.0-dev`) and in
`api/pyproject.toml`, `cli/pyproject.toml` and the CLI's `__version__`
(`0.0.0.dev0`, as Python spells it), and a build from `main` reports it. A release never writes to `main`:
[`semantic-release.yml`](.github/workflows/semantic-release.yml) tags the
merged commit `v<version>`, pins the version into those files in a commit
that exists only under the tag `collab-hub-<version>`, and builds the image
and the chart from that tag. To work with a released version, check out
its `collab-hub-<version>` tag.

## Reporting security issues

Do not open a public issue for vulnerabilities. Use GitHub's
[Report a vulnerability](https://github.com/openteams-ai/collab-hub-pack/security/advisories/new)
to open a private advisory with the maintainers.
