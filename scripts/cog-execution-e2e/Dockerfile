# E2E image for the Cog-execution kind test: the real package under test, collab_hub_execution, copied
# verbatim from its source, with pixi beside it. It is both the worker pod's image (its init container pulls
# the Cog's artifact with the package's puller, its container serves the package with pixi) and the Op
# driver's (the Job overrides the command). Build context is the repo root.
# The hub image's pixi, api/Dockerfile's tag and index digest: this image stands in for the hub's as the
# worker pod's, so the E2E runs each Cog with the pixi production runs it with. Both sit in the docker
# entry's minor-and-patch group, so Dependabot moves them in one PR.
FROM ghcr.io/prefix-dev/pixi:0.85.0-bookworm-slim@sha256:28ca2b238160f7fc3d693c4711b5c0286dec45e8d78321c7853209cfe6762bee AS pixi
# At least 3.14.10: the first 3.14 whose ssl module refuses the compromised
# eMudhra intermediates whatever trust store it is handed (#285).
# Pinned by tag and index digest, which Dependabot moves together.
FROM python:3.14.10-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604
WORKDIR /app
# pip verifies PyPI against the image's Debian trust store (its truststore
# feature, default since pip 24.2); the trixie base now ships the
# ca-certificates update that drops the compromised eMudhra roots, and
# Python 3.14.10 refuses their intermediates either way. What is installed,
# and why the certifi floor, is in requirements.in; requirements.txt pins it
# with a sha256 per package, which --require-hashes enforces.
COPY scripts/cog-execution-e2e/requirements.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt
# The real package under test, and pixi, which runs a pulled Cog's serve task in the environment its lock pins.
COPY --from=pixi /usr/local/bin/pixi /usr/local/bin/pixi
COPY execution/src/collab_hub_execution /app/collab_hub_execution
COPY scripts/cog-execution-e2e/driver.py /app/e2e/
ENV PYTHONPATH=/app
# pixi keeps the environments it builds, and its downloads, on the worker's cache volume, beside the package.
RUN mkdir -p /opt/pixi && printf 'detached-environments = "/var/cache/collab-hub/pixi-envs"\n' > /opt/pixi/config.toml
ENV PIXI_HOME=/opt/pixi PIXI_CACHE_DIR=/var/cache/collab-hub/pixi-cache
# Worker pods run with the executor's default securityContext (runAsNonRoot), as the hub's image does.
RUN useradd --uid 65532 --user-group --no-create-home nonroot
USER 65532
CMD ["python", "-m", "e2e.driver"]
