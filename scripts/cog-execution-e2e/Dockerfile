# E2E image for the Cog-execution kind test. Runs the real package under test —
# collab_hub_execution is copied verbatim from its source. Serves as both the Cog
# worker runner (default CMD) and the Op driver (the Job overrides the command).
# Build context is the repo root.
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
# The real package under test.
COPY execution/src/collab_hub_execution /app/collab_hub_execution
COPY scripts/cog-execution-e2e/runner.py scripts/cog-execution-e2e/driver.py /app/e2e/
ENV PYTHONPATH=/app
# Worker pods run with the executor's default securityContext (runAsNonRoot), as the hub's image does.
RUN useradd --uid 65532 --user-group --no-create-home nonroot
USER 65532
CMD ["python", "-m", "e2e.runner"]
