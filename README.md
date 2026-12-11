# Collab Hub

![Status: Beta](https://img.shields.io/badge/status-beta-orange)
[![Lint](https://github.com/openteams-ai/collab-hub-pack/actions/workflows/lint.yaml/badge.svg)](https://github.com/openteams-ai/collab-hub-pack/actions/workflows/lint.yaml)
[![Test](https://github.com/openteams-ai/collab-hub-pack/actions/workflows/test.yaml/badge.svg)](https://github.com/openteams-ai/collab-hub-pack/actions/workflows/test.yaml)
[![Dev Environment](https://github.com/openteams-ai/collab-hub-pack/actions/workflows/dev-env.yaml/badge.svg)](https://github.com/openteams-ai/collab-hub-pack/actions/workflows/dev-env.yaml)

> **Beta** — stable enough to deploy in your own environment with engineering
> support. APIs and chart values may still change between releases. See the
> [maturity levels](docs/release-readiness-checklist.md).

The intelligence and integration backend for AI-assisted collaboration on
[Nebari](https://nebari.dev). Collab Hub is a [Nebari software
pack](https://github.com/nebari-dev/software-pack-template): a Kubernetes
application that installs on a Nebari cluster with routing, TLS, and OIDC
authentication.

The API is a FastAPI service exposing:

- **Frames** — workspace-scoped saved Markdown context, suggestions, and
  active-frame selection.
- **Connectors** — read access to workspace tools: Slack, Gmail, Google
  Calendar, Google Drive, GitHub, Notion, and SharePoint.
- **User directory** — org/workspace identity resolved from Keycloak.
- **Scheduled tasks**, **usage**, and an **MCP server** exposing the above to
  MCP-speaking clients.
- **Admin panel**: a browser app at `/admin` where operators manage model
  access, operator roles, connectors and invitations, and read hub usage and
  the audit log.

## Prerequisites

- A [Nebari](https://nebari.dev) cluster with the
  [nebari-operator](https://github.com/nebari-dev/nebari-operator) (for the
  `NebariApp` routing/TLS/OIDC integration), or a plain Kubernetes cluster if
  you wire routing yourself.
- [Helm 3](https://helm.sh/docs/intro/install/) and `kubectl`.
- A Keycloak realm for OIDC auth.
- Optional, for persistence: Frame content storage defaults to the local
  filesystem but can use an S3-compatible object store; state/history/tasks
  default to in-memory and can be backed by a Postgres database.

## Quickstart

Install a versioned chart (pinned to an immutable image) from GHCR; the
[releases](../../releases) list the versions and attach the same chart:

```sh
helm install collab-hub-pack \
  oci://ghcr.io/openteams-ai/charts/collab-hub --version <version> \
  --namespace nebari-nexus --create-namespace \
  --values values-example.yaml
```

Or track `main` from a checkout: `helm install collab-hub-pack ./helm/collab-hub …`.

Start from [`values-example.yaml`](values-example.yaml); the full value
reference is [`helm/collab-hub/values.yaml`](helm/collab-hub/values.yaml) and
setup guides are in [`docs/`](docs/) (connectors, standalone deployment, the
web surface).

## Architecture

```mermaid
flowchart LR
  client[Apollo desktop / MCP client] -->|OIDC bearer| api[Collab Hub API]
  api --> frames[Frames store<br/>S3 / Postgres]
  api --> conn[Connectors<br/>Slack / Google]
  api --> dir[User directory<br/>Keycloak]
  api -->|records intent,<br/>reads status| track[(Track<br/>Postgres / SQLite)]
  controller[Run controllers<br/>one or more] -->|picks up runs,<br/>records progress| track
  controller -->|starts and tears down| workers[Cog workers<br/>local processes]
```

The API never calls a run controller and never starts a worker: it records what
a client asked for on the Track, and the controllers act on it. Of several
controllers, one picks up each run
([`docs/cog-execution/runs.md`](docs/cog-execution/runs.md#the-run-controller-and-the-run-api)).

## Known limitations

- **The `none` durability backend does not survive a restart.** Cog execution
  runs Ops on `none`: nothing is checkpointed, so a run in flight — or
  waiting at a Gate — when its host stops is recorded `interrupted` when a host
  starts again, and continues only when someone retries it. The retry never
  repeats a step's side effect: a worker reserves its step's key on the hub
  before it acts and commits its result after (the keyed claim), so the retry
  is answered with that result, or ends `outcome-unknown` for a person to
  settle. `dbos` (#104) is the backend that resumes runs; see
  [`docs/cog-execution/runs.md`](docs/cog-execution/runs.md).
- **Cogs on a deployed hub run from their artifacts, bound once at install.**
  Every hub serves the run API (`/v1/runs`) on its own database. With
  `runs.controller.enabled` and `location: remote`, a run controller of its
  own installs each Cog by digest from the catalog (`POST /v1/cogs/installs`:
  fetched, bound by the Cog's own `resolve`, checked) and runs it as a pod
  pulled from its artifact; with `location: local`, for a development hub,
  the controller runs the Cogs the image ships as processes of the API's pod,
  not isolated from the hub. A Cog bound at install keeps that binding until
  it is installed again. See
  [`docs/standalone-deployment.md`](docs/standalone-deployment.md#running-cogs-beside-the-api)
  and [`examples/cog-local`](examples/cog-local/README.md).

## Local development

To see a Cog run before anything else, [`examples/cog-local`](examples/cog-local/README.md)
launches one from the `collab-hub` CLI on your own machine, with no container.

Everything is driven from [`dev/`](dev/), which runs the pack on your machine
in four levels — from a bare process with no dependencies, up to real
datastores, a real identity provider, and the chart on a kind cluster:

```sh
cd dev
make help
make api      # the API alone: no containers, no token needed
```

The full walkthrough, including the Keycloak setup each connector needs, is
[`dev/README.md`](dev/README.md).

The dev-auth shortcut needs **all three** of `FRAMES_UNSAFE_AUTH_ENABLED`,
`DEV_AUTH_ENABLED` and `DEV_AUTH_USER`; setting only the last authenticates
nothing and every route answers 401. `make api` sets them for you.

To run the test suites:

```sh
cd api
uv sync --group test
uv run pytest                                # the API (Python)

cd admin-ui
npm ci --ignore-scripts && npm test          # the admin panel (Vitest)
```

CI runs both: the `test` job runs pytest against a real Postgres service, and
the `admin-ui` job runs `npm ci`, the typecheck, Vitest and the production
build.

A separate workflow,
[`security-npm.yaml`](.github/workflows/security-npm.yaml), runs `npm audit`
on the committed lockfile of every npm project: today the admin panel and the
release tooling in
[`scripts/release/semantic-release/`](scripts/release/semantic-release/). It
runs on every PR, on pushes to `main`, and weekly. Each audit goes through
[`scripts/security/check_npm_audit.py`](scripts/security/check_npm_audit.py),
which fails on any advisory at or above the project's level that
[`scripts/security/npm-audit-exceptions.json`](scripts/security/npm-audit-exceptions.json)
doesn't list. That file's `projects` names every npm project and its level,
and CI fails unless they match the committed `package-lock.json` files, so a
new npm project needs an entry there, and a `.node-version` beside its
lockfile. Every exception expires, at most 367 days out. An entry that expires
within 7 days warns on every run. One that has expired, or whose advisory (or
a package it names) is no longer reported, warns on PRs and pushes and fails
the weekly run (and a manual one), so it is reviewed or removed. A failed
weekly run opens an issue titled "Weekly npm audit failed", with the date,
labeled `security` and assigned to the weekly run's owner, @CAM-Gerlach; while
that issue is open, each later failure comments on it instead. It lists what
the check reported and how to fix it, and is closed by the PR that fixes it,
or by hand. A manual run of the
[workflow](https://github.com/openteams-ai/collab-hub-pack/actions/workflows/security-npm.yaml)
confirms the fix. The check pins the npm settings that decide what is
audited, so neither an `.npmrc` nor the environment (`NODE_ENV=production`,
offline mode) can narrow it, and it refuses an audit report that isn't
internally consistent, an allowlist that repeats a key, and an `--allowlist`
path that doesn't exist. The release itself never audits, so an advisory in
the release tooling fails PRs but never blocks a release.

To audit every npm project locally, as CI does, run this from the repository
root (it needs Python 3.9 or later, npm and Git):

```sh
python3 scripts/security/check_npm_audit.py --all --allowlist scripts/security/npm-audit-exceptions.json
```

Give it a project's directory, such as `api/admin-ui`, instead of `--all` to
audit only that one.

## Documentation

Setup and reference docs — connector setup, [connector discovery](docs/connector-discovery.md), Frames, operations, the
[Cog registry](docs/cog-registry.md), [feature flags](docs/feature-flags.md), the
[organization membership API for add-on services](docs/membership-api.md) — live in [`docs/`](docs/).

The basis for Cog and Op execution — vocabulary, the Op–Cog seam, the
result envelope, the sensitivity model — is in
[`docs/cog-execution/`](docs/cog-execution/); the decisions behind it are
recorded in [`docs/adr/`](docs/adr/).

The [`collab-hub` CLI](cli/README.md) is a terminal client for the hub's REST
API: it signs in the way the Collab desktop does, and lists the Cogs the hub
offers.

The [worker SDK](worker/README.md), `collab-hub-cog-worker`, is how a Cog is
written against the hub's seam: it serves `/invoke` and the envelope, and
drives the Cog's harness through an adapter — any ACP agent, or a direct
model call. [`cogs/hermes`](cogs/README.md) is the reference harness Cog on
it. The hub itself never imports the SDK.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Contributions are accepted under the
[Apache-2.0 license](LICENSE). Report
security issues privately via GitHub's
[Report a vulnerability](https://github.com/openteams-ai/collab-hub-pack/security/advisories/new).
