# Each base is pinned by tag and by the digest of its multi-arch index. Dependabot moves the two
# together, so a build always gets exactly the image the last bump reviewed, and an image
# republished under the same tag (a ca-certificates fix, say) normally arrives as a digest-only PR
# rather than silently on the next rebuild.
#
# At least 3.14.10: the first 3.14 whose ssl module refuses the compromised eMudhra intermediates
# whatever trust store it is handed (#285).
FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS python
# CI installs this uv too (scripts/versions.py), through setup-uv with require-checksums, which
# accepts only a checksum bundled in its own pinned release. Before merging a uv bump, check that
# the pinned setup-uv lists the new version in its src/download/checksum/known-checksums.json; if
# not, bump setup-uv in the same PR, or every "Install uv" step fails with "No bundled checksum".
FROM ghcr.io/astral-sh/uv:0.13.11@sha256:1ea230654c80de5037be1cee4885211349a1cbae3606d4d69c9bd975783759e1 AS uv
# At least 26.12.1: the first Node 26 whose bundled root store drops the compromised eMudhra
# roots (released 2026-10-21; 22.23.4 and 24.22.1 on the older lines).
FROM node:26.13.1-bookworm-slim@sha256:0042e17d232a87a2cd485be1da7900fca4d10a4ad11b29e9285da1d2e54798c9 AS node
# At least 0.82.1: the first pixi whose bundled roots exclude the compromised eMudhra chain, which
# cogs/hermes/pixi.toml requires (requires-pixi).
FROM ghcr.io/prefix-dev/pixi:0.85.0-bookworm-slim@sha256:28ca2b238160f7fc3d693c4711b5c0286dec45e8d78321c7853209cfe6762bee AS pixi

# The admin panel is a built bundle, so it is built here rather than committed.
# `npm ci --ignore-scripts` installs exactly what package-lock.json pins and
# runs no package lifecycle script: the panel's dependency set needs none, and
# a build stage that executes arbitrary install hooks is the step a compromised
# transitive dependency would aim at.
FROM node AS admin-ui

WORKDIR /var/admin-ui
COPY admin-ui/package.json admin-ui/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY admin-ui/ ./
RUN npm run build


FROM python AS builder

WORKDIR /var/collab-hub-api

COPY pyproject.toml uv.lock ./
# The execution package (the run API's Track and intents, and the run controller's
# entrypoint, collab-hub-run-controller) is a path dependency at ../execution: it
# comes from the repository root through the projectroot context, and is installed
# into the virtual environment as a package, not linked to this source.
COPY --from=projectroot execution/pyproject.toml /var/execution/pyproject.toml
COPY --from=projectroot execution/src /var/execution/src
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    uv sync \
    --no-progress --link-mode=copy --compile-bytecode \
    --frozen --python=$(which python) --no-default-groups --no-install-project --no-editable

COPY src ./src
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    --mount=type=bind,source=README.md,target=./README.md \
    --mount=type=bind,from=projectroot,source=LICENSE,target=./LICENSE \
    uv pip install \
    --no-progress --link-mode=copy --compile-bytecode \
    --no-deps .

FROM python AS runtime

RUN groupadd --gid 1000 nonroot && \
    useradd --shell "$(which bash)" --uid 1000 --gid 1000 nonroot

# The Cogs this hub launches when a run controller runs beside the API (runs.controller in the chart),
# and pixi, which runs each Cog's `serve` in the environment its own lock pins. The packages are read
# only: pixi keeps every environment, and its downloads, under /var/cache/collab-hub, which the chart
# mounts writable, and builds a Cog's environment the first time that Cog is launched.
COPY --from=pixi /usr/local/bin/pixi /usr/local/bin/pixi
# The worker SDK, beside the Cogs: cogs/hermes pins it by path (../../worker), so it lives at the same
# distance here as in the repository.
COPY --from=projectroot worker/pyproject.toml worker/README.md /opt/collab-hub/worker/
COPY --from=projectroot worker/src /opt/collab-hub/worker/src
COPY --from=projectroot cogs/hermes/pixi.toml cogs/hermes/pixi.lock cogs/hermes/serve.py cogs/hermes/hermes_acp.py \
     /opt/collab-hub/cogs/hermes/
COPY --from=projectroot examples/cog-local/cogs/hello/pixi.toml examples/cog-local/cogs/hello/pixi.lock \
     examples/cog-local/cogs/hello/serve.py /opt/collab-hub/cogs/hello/
RUN mkdir -p /opt/pixi && \
    printf 'detached-environments = "/var/cache/collab-hub/pixi-envs"\n' > /opt/pixi/config.toml
ENV PIXI_HOME=/opt/pixi \
    PIXI_CACHE_DIR=/var/cache/collab-hub/pixi-cache

# Numeric, not `nonroot`: Kubernetes cannot verify runAsNonRoot against a user name, and refuses to
# start a worker pod that sets it without a runAsUser.
USER 1000:1000

WORKDIR /var/collab-hub-api
COPY --from=builder --chown=nonroot:nonroot /var/collab-hub-api/.venv /var/collab-hub-api/.venv
ENV PATH="/var/collab-hub-api/.venv/bin:${PATH}"

# The built panel, and the setting that makes the app serve it. An image
# without this directory mounts no panel routes at all, which is what a
# deployment that predates the panel already does.
COPY --from=admin-ui --chown=nonroot:nonroot /var/admin-ui/dist /var/collab-hub-api/admin-ui-dist
ENV COLLAB_HUB_API__WEB__ADMIN_UI_DIST=/var/collab-hub-api/admin-ui-dist

ENV COLLAB_HUB_API__SERVER__HOSTNAME=0.0.0.0

# The image ships pre-compiled bytecode (uv --compile-bytecode above), so
# nothing needs to write more at runtime. It matters for the read-only identity
# inventory (`python -m collab_hub_api.identity_inventory`, issue #65), which
# claims to write nothing to the filesystem: without this, importing it in a
# container whose site-packages happens to be writable would create __pycache__
# directories and make that claim false.
ENV PYTHONDONTWRITEBYTECODE=1

ENTRYPOINT ["/bin/bash"]
CMD ["-c", "python -m collab_hub_api"]
