#!/usr/bin/env bash
# Kind end-to-end for Cog execution: publish a fake Cog to a registry in the cluster, install it by digest
# (fetch, bind through its own resolve, check), run it once from its artifact with its delivered binding,
# run it again and assert the environment was found in the cache, then run a gated two-step Op on it, all
# through the KubernetesCogExecutor. Separate from the app code (api/); it builds the execution package into
# an image and runs it.
#
#   scripts/cog-execution-e2e/run.sh          # create/reuse kind, build, run, assert
#   KEEP=1 scripts/cog-execution-e2e/run.sh   # leave the cluster up afterward
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"   # repo root = docker build context
CLUSTER="${KIND_CLUSTER:-cog-e2e}"
CTX="kind-${CLUSTER}"
IMAGE="collab-hub/cog-e2e:test"
PIXI_IMAGE="collab-hub/cog-e2e-pixi:test"   # the Dockerfile's pixi stage, to lock the fake Cog

echo "== ensure kind cluster '${CLUSTER}'"
kind get clusters 2>/dev/null | grep -qx "$CLUSTER" || kind create cluster --name "$CLUSTER"

echo "== build + load the E2E image (context: repo root)"
# The Dockerfile pins its base by digest, which decides the base; a republished
# image arrives as a Dependabot digest PR. With the base pinned, --pull changes
# nothing; it stays so the build doesn't depend on that.
docker build --pull -t "$IMAGE" -f "$HERE/Dockerfile" "$ROOT"
kind load docker-image "$IMAGE" --name "$CLUSTER"

echo "== lock the fake Cog's environment (pixi.lock is what the cache is keyed by)"
if [ ! -f "$HERE/cog/pixi.lock" ]; then
  # The Dockerfile's own pixi stage, so the image and its digest stay where Dependabot updates them. Tagged
  # with a local name, as the E2E image is, rather than run by its ID.
  docker build -q --target pixi -t "$PIXI_IMAGE" -f "$HERE/Dockerfile" "$ROOT" >/dev/null
  docker run --rm -v "$HERE/cog:/cog" -w /cog "$PIXI_IMAGE" pixi lock
fi

echo "== apply the namespaces (the driver's and the workers'), RBAC, the registry, the cache, the fake Cog's files, and the driver Job"
# One driver at a time: the Job is applied once, after the files it mounts exist, and a Job left by an earlier
# run is deleted with its pod first. A driver pod deleted while it runs keeps running through its grace period
# (Python as PID 1 ignores SIGTERM), and two drivers on the same run ids delete each other's workers.
kubectl --context "$CTX" create namespace cogs-e2e --dry-run=client -o yaml | kubectl --context "$CTX" apply -f -
kubectl --context "$CTX" -n cogs-e2e create configmap e2e-cog \
  --from-file=pixi.toml="$HERE/cog/pixi.toml" --from-file=pixi.lock="$HERE/cog/pixi.lock" \
  --from-file=COG.md="$HERE/cog/COG.md" --from-file=serve.py="$HERE/cog/serve.py" \
  --dry-run=client -o yaml | kubectl --context "$CTX" apply -f -
kubectl --context "$CTX" delete job op-driver -n cogs-e2e --ignore-not-found --cascade=foreground --wait=true \
  >/dev/null 2>&1 || true
kubectl --context "$CTX" apply -f "$HERE/k8s.yaml"

echo "== wait for the driver Job (publishes, installs, materializes cog pods by digest, runs the Ops)"
deadline=$(( SECONDS + 900 ))
status=""
while [ $SECONDS -lt $deadline ]; do
  if kubectl --context "$CTX" -n cogs-e2e get job op-driver -o jsonpath='{.status.succeeded}' | grep -q 1; then status=PASSED; break; fi
  if kubectl --context "$CTX" -n cogs-e2e get job op-driver -o jsonpath='{.status.failed}' | grep -q 1; then status=FAILED; break; fi
  sleep 3
done

echo "== driver logs"
kubectl --context "$CTX" -n cogs-e2e logs job/op-driver || true

[ "${KEEP:-0}" = "1" ] || { echo "== tearing down kind cluster (KEEP=1 to keep it)"; kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true; }

echo "== result: ${status:-TIMEOUT}"
[ "$status" = "PASSED" ]
