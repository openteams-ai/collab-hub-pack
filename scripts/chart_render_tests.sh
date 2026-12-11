#!/usr/bin/env sh
# Render tests for the collab-hub chart's Cog registry block (issue #87).
#
# The validations templates fail the render on purpose; helm lint alone never
# exercises those branches, and a values fixture that renders proves only the
# happy path. This script renders the positive cases and asserts on their
# output, then hands every negative case (one fixture, shared with the API's
# tests) to chart_rules_parity.py. Run from anywhere; needs `helm` on PATH (or
# HELM=... to point at a wrapper, e.g. a docker alias).
#
#   scripts/chart_render_tests.sh
#   HELM="docker run --rm -v $PWD:$PWD -w $PWD alpine/helm" PYTHON="uv run --project api python" scripts/chart_render_tests.sh
set -eu

HELM="${HELM:-helm}"
PYTHON="${PYTHON:-python3}"   # needs PyYAML; the assertions live in chart_render_check.py
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CHART="${CHART:-$ROOT/helm/collab-hub}"
CI_VALUES="$CHART/ci/cogs-values.yaml"
TESTDATA="$ROOT/scripts/testdata/chart"
failures=0

pass() { printf 'ok   %s\n' "$1"; }
fail() { printf 'FAIL %s\n     %s\n' "$1" "$2"; failures=$((failures + 1)); }

# check <name> <case in chart_render_check.py> [helm args...]
check() {
  name="$1"; case="$2"; shift 2
  if out="$($HELM template t "$CHART" "$@" 2>&1)"; then
    if err="$(printf '%s' "$out" | $PYTHON "$ROOT/scripts/chart_render_check.py" "$case" 2>&1)"; then
      pass "$name"
    else
      fail "$name" "$err"
    fi
  else
    fail "$name" "render failed: $(printf '%s' "$out" | head -3)"
  fi
}

STATIC='--set cogs.registry.sources[0].id=public --set cogs.registry.sources[0].kind=static --set cogs.registry.sources[0].url=https://registry.example.com --set cogs.registry.sources[0].repositories[0]=cogs/alpha'

# --- positive -----------------------------------------------------------------
check "default values: only the enabled flag, no CA mount" default
check "sharepoint defaults: the byte caps render as integers" sharepoint
check "ci fixture: harbor + static, Secrets attached, CA mounted read-only" fixture -f "$CI_VALUES"
check "sources with the indexer off: JSON renders, tuning vars do not" static-only $STATIC
check "three sources: each credential attached to its own source" three-sources -f "$TESTDATA/cogs-three-sources.yaml"
check "middle source removed and order reversed: attachments follow the id" reordered -f "$TESTDATA/cogs-reordered.yaml"
NEBARIAPP='--set api.nebariapp.enabled=true --set api.nebariapp.hostname=hub.example.com'
HTTPROUTE='--set api.ingress.enabled=true --set api.ingress.kind=HTTPRoute --set api.ingress.host=hub.example.com --set api.ingress.parentRefs[0].name=gateway --set server.forwardedAllowIps[0]=10.0.0.0/8'
check "serving off: no serve variables, the gateway's public routes untouched" serve-off $STATIC $NEBARIAPP
ENVOY_CRDS='--api-versions gateway.envoyproxy.io/v1alpha1/BackendTrafficPolicy'
check "serving on behind the Nebari gateway: URL derived, /v2 made a public route with a timeout policy" serve-nebariapp $STATIC $NEBARIAPP $ENVOY_CRDS --set cogs.serve.enabled=true
check "serving on behind the Nebari gateway with routeTimeout off: no policy" serve-nebariapp-no-timeout $STATIC $NEBARIAPP --set cogs.serve.enabled=true --set cogs.serve.routeTimeout=false
check "publishing and sweeping on: who may publish reaches the API replicas, not the indexer" publish-with-indexer $STATIC --set cogs.index.enabled=true --set cogs.publish.allowedRoles[0]=owner --set cogs.publish.maxPendingRepositories=5
check "serving and sweeping on: the indexer carries the same serve settings as the API replicas" serve-with-indexer $STATIC $HTTPROUTE --set cogs.serve.enabled=true --set cogs.index.enabled=true
check "serving on behind an HTTPRoute: explicit URL, integer limits, /v2 rule with a timeout" serve-httproute $STATIC $HTTPROUTE --set cogs.serve.enabled=true --set cogs.serve.publicUrl=https://hub.example.com:8443 --set cogs.serve.maxBlobBytes=5368709120 --set cogs.serve.maxBlobSeconds=1800 --set cogs.serve.credentialTtlSeconds=600
check "serving on with routeTimeout off: no /v2 rule, no timeout" serve-httproute-no-timeout $STATIC $HTTPROUTE --set cogs.serve.enabled=true --set cogs.serve.routeTimeout=false
check "indexer on with its own resources: one Recreate replica, the API's env, the API does not sweep" indexer-resources $STATIC --set cogs.index.enabled=true --set cogs.indexer.resources.requests.memory=1Gi --set cogs.indexer.resources.limits.memory=2Gi
check "feature flags: each entry renders as its variable" features --set features.cogs_ui=true --set features.new_thing=false
check "account link: the API carries it, the indexer serves no pages" account-link-with-indexer $STATIC --set cogs.index.enabled=true --set web.accountPageUrl=https://billing.example.com/account
MEMBERSHIP='--set frames.auth.orgSource=membership --set frames.auth.identityClaim=sub --set frames.postgres.url=postgresql://db.example.com/hub --set frames.auth.bearer.jwksUrl=https://id.example.com/certs --set frames.auth.bearer.issuer=https://id.example.com'
check "membership API off by default: no settings rendered" membership-api-off $MEMBERSHIP
check "membership API on: client ids and audience reach the API, not the indexer" membership-api $STATIC $MEMBERSHIP --set cogs.index.enabled=true --set 'frames.membershipApi.clientIds={usage-control,subscription-manager}' --set frames.membershipApi.audience=collab-hub-membership
check "home page: its domain and links reach the API" home-page --set home.hubDomain=example.org \
  --set home.desktopDownloadUrl=https://downloads.example.com/collab --set home.docsUrl=https://docs.example.com/collab
check "home page with the web client: the API is told so, the indexer is not" web-client $STATIC --set cogs.index.enabled=true --set home.webClient=true
ROOT_HOST='--namespace nebari-nexus --set api.nebariapp.enabled=true --set api.nebariapp.hostname=frames.example.org --set home.hubDomain=example.org'
check "root host off by default: nothing routed on the root host" no-root-host $ROOT_HOST
check "root host on: / opens the home page, the browser pages go to the API" root-host $ROOT_HOST --set home.rootHost.enabled=true
check "root host on another app's listener: its namespace and section, and a ReferenceGrant" root-host-listener $ROOT_HOST \
  --set home.rootHost.enabled=true --set home.rootHost.namespace=nebari-system --set home.rootHost.parentRefs[0].name=nebari-gateway \
  --set home.rootHost.parentRefs[0].namespace=envoy-gateway-system --set home.rootHost.parentRefs[0].sectionName=tls-landing
NOTION_PROXY='--namespace nebari-nexus --set connectors.notion.userinfoProxy.enabled=true --set connectors.notion.userinfoProxy.host=keycloak.example.com --set connectors.notion.userinfoProxy.namespace=keycloak --set connectors.notion.notionVersion=2021-08-16'
NOTION_CRDS='--api-versions gateway.envoyproxy.io/v1alpha1/Backend --api-versions gateway.envoyproxy.io/v1alpha1/EnvoyExtensionPolicy --api-versions gateway.networking.k8s.io/v1alpha3/BackendTLSPolicy'
check "notion userinfo proxy off by default: no route to api.notion.com" no-notion-proxy
check "notion userinfo proxy on: Backend, TLS, Lua rewrite and route, the connector's Notion-Version" notion-proxy $NOTION_PROXY $NOTION_CRDS
check "notion userinfo proxy on Gateway API 1.4+: BackendTLSPolicy at v1" notion-proxy-tls-v1 $NOTION_PROXY $NOTION_CRDS --api-versions gateway.networking.k8s.io/v1/BackendTLSPolicy
check "notion userinfo proxy: a parentRef can pin the listener port" notion-proxy-port $NOTION_PROXY $NOTION_CRDS \
  --set connectors.notion.userinfoProxy.parentRefs[0].name=gw --set connectors.notion.userinfoProxy.parentRefs[0].port=8443
refused() { # <label> <needle> <helm args...>: the chart must refuse to render, naming <needle>
  local label="$1" needle="$2" out
  shift 2
  if out="$($HELM template t "$CHART" "$@" 2>&1)"; then
    fail "$label" "rendered"
  elif printf '%s' "$out" | grep -qF -- "$needle"; then
    pass "$label"
  else
    fail "$label" "failed for another reason: $(printf '%s' "$out" | head -3)"
  fi
}
refused "feature flags: a non-boolean value is refused" "/features/cogs_ui" --set-string features.cogs_ui=maybe
# The membership API (issue #270): the same preconditions make_app enforces, and the schema's shape.
refused "membership API: refused under claims-sourced organizations" "frames.membershipApi.clientIds requires frames.auth.orgSource" --set 'frames.membershipApi.clientIds={usage-control}'
refused "membership API: refused without a bearer JWKS URL" "requires frames.auth.bearer.jwksUrl" $MEMBERSHIP --set frames.auth.bearer.jwksUrl= --set 'frames.membershipApi.clientIds={usage-control}'
refused "membership API: a client id with whitespace is refused" "/frames/membershipApi/clientIds/0" $MEMBERSHIP --set 'frames.membershipApi.clientIds={usage control}'
refused "membership API: a repeated client id is refused" "/frames/membershipApi/clientIds" $MEMBERSHIP --set 'frames.membershipApi.clientIds={a,a}'
refused "membership API: an unknown key is refused" "clientIdz" $MEMBERSHIP --set 'frames.membershipApi.clientIdz={a}'
# The account link's coarse schema shape (docs/web-surface.md); the API's check
# at startup is the authoritative one (api/tests/test_web_surface.py).
refused "root host: refused without the root host's name" "home.rootHost needs home.hubDomain" \
  --set api.nebariapp.enabled=true --set api.nebariapp.hostname=frames.example.org --set home.rootHost.enabled=true
refused "home page: a hub domain that is not a bare host is refused" "/home/hubDomain" --set home.hubDomain=https://example.org
refused "home page: a javascript: docs link is refused" "/home/docsUrl" --set home.docsUrl='javascript:alert(1)'
refused "account link: plain http to a remote host is refused" "/web/accountPageUrl" --set web.accountPageUrl=http://billing.example.com/account
refused "account link: credentials are refused" "/web/accountPageUrl" --set web.accountPageUrl=https://user:pw@billing.example.com/
refused "account link: javascript: is refused" "/web/accountPageUrl" --set web.accountPageUrl='javascript:alert(1)'
refused "account link: a bare path is refused" "/web/accountPageUrl" --set web.accountPageUrl=/account

# The run controller beside the API (runs.controller): off by default, a second container when on.
check "run controller off: one container, no Cog packages for the API" no-run-controller
check "run controller on: a sidecar on the hub's database, liveness only, its models from a ConfigMap" run-controller \
  -f "$TESTDATA/run-controller.yaml"
# A changed models block rolls the pod: the controller reads it once, at start.
checksum() { $HELM template t "$CHART" -f "$TESTDATA/run-controller.yaml" "$@" | grep 'checksum/run-models' ; }
if [ "$(checksum)" != "$(checksum --set-string runs.controller.models='[models.other]')" ] && [ -n "$(checksum)" ]; then
  pass "run controller: a new models block changes the pod template"
else
  fail "run controller: a new models block changes the pod template" "the checksum did not change"
fi
# Workers in a namespace of their own (issue #253): the Role there, nothing in the release namespace.
check "run controller remote: a Deployment of its own with the only workload Role, in the workers' namespace, the API with none" \
  run-controller-remote -f "$TESTDATA/run-controller-remote.yaml" --namespace hub
check "run controller remote: a workers' namespace that exists is used, not made" \
  run-controller-remote-existing-namespace -f "$TESTDATA/run-controller-remote.yaml" --namespace hub \
  --set runs.controller.workerNamespace.name=cog-workers --set runs.controller.workerNamespace.create=false
refused "run controller remote: the release namespace as the workers' is refused" "namespace of their own" \
  -f "$TESTDATA/run-controller-remote.yaml" --namespace hub --set runs.controller.workerNamespace.name=hub
refused "run controller remote: a workers' namespace that is no DNS label is refused" "workerNamespace" \
  -f "$TESTDATA/run-controller-remote.yaml" --set runs.controller.workerNamespace.name=Cog_Workers
check "run controller remote: the artifact cache claim and the registry credential reach the controller" \
  run-controller-remote-artifacts -f "$TESTDATA/run-controller-remote-artifacts.yaml"
# The worker a remote controller makes: from the chart's rendered controller, the Deployment the executor
# would make for an installed Cog pulls its artifact at a pinned digest in an init container.
# Needs PyYAML and httpx (the execution package's one dependency) on python3.
if helm_render="$($HELM template t "$CHART" -f "$TESTDATA/run-controller-remote-artifacts.yaml")" \
    && printf '%s' "$helm_render" | PYTHONPATH="$ROOT/execution/src" python3 "$ROOT/scripts/worker_pod_render_check.py"; then
  pass "run controller remote: a worker pod pulls its Cog's artifact by digest in an init container"
else
  fail "run controller remote: a worker pod pulls its Cog's artifact by digest in an init container" "see above"
fi
refused "run controller: refused without the hub's database" "needs frames.postgres" --set runs.controller.enabled=true
# Frames on S3, so the chart's own storage rules allow more than one API pod and it is this rule that refuses.
SHARED_FRAMES='--set frames.storage.backend=s3 --set frames.s3.bucket=frames --set frames.activeState.backend=postgres'
refused "run controller local: refused with two API pods" "needs exactly one API pod" -f "$TESTDATA/run-controller.yaml" \
  $SHARED_FRAMES --set api.deployment.replicaCount=2
refused "run controller local: refused with autoscaling" "needs exactly one API pod" -f "$TESTDATA/run-controller.yaml" \
  $SHARED_FRAMES --set api.autoscaling.enabled=true
refused "run controller: a location it cannot run is refused" "location" \
  -f "$TESTDATA/run-controller.yaml" --set runs.controller.location=edge
refused "run controller: an environment it cannot run is refused" "environment" \
  -f "$TESTDATA/run-controller.yaml" --set runs.controller.environment=docker
refused "feature flags: a dashed name is refused" "cogs-ui" --set features.cogs-ui=true
refused "feature flags: a name with a double underscore is refused" "cogs__ui" --set features.cogs__ui=true
refused "feature flags: an uppercase name is refused" "Cogs_ui" --set features.Cogs_ui=true

# The indexer's replica count is fixed in the template (issue #148): there is
# no value to set, so the schema refuses one.
refused "indexer: a replica count is not a value" "replicas" $STATIC --set cogs.index.enabled=true --set cogs.indexer.replicas=2

# server.rootPath is a prefix with a leading and no trailing slash; config.py
# refuses the same values (api/tests/test_path_protection.py).
refused "root path: a trailing slash is refused" "/server/rootPath" --set server.rootPath=/hub/
refused "root path: a bare slash is refused" "/server/rootPath" --set server.rootPath=/
refused "root path: a missing leading slash is refused" "/server/rootPath" --set server.rootPath=hub

# Without Envoy Gateway the /v2 timeout policy cannot exist; the render says so
# rather than leaving large pulls on the gateway's 15 s default.
refused "serving on behind the Nebari gateway without Envoy Gateway's CRDs is refused, not left on the default timeout" "cogs.serve.routeTimeout" $STATIC $NEBARIAPP --set cogs.serve.enabled=true

# The Notion proxy needs the Keycloak host it serves and Envoy Gateway's
# Backend CRD; without either it would ship a route that never works.
refused "notion userinfo proxy without a host is refused" "connectors.notion.userinfoProxy.host" --set connectors.notion.userinfoProxy.enabled=true $NOTION_CRDS
refused "notion userinfo proxy without Envoy Gateway's Backend CRD is refused" "gateway.envoyproxy.io/v1alpha1 Backend" --set connectors.notion.userinfoProxy.enabled=true --set connectors.notion.userinfoProxy.host=keycloak.example.com
refused "notion userinfo proxy: an unknown setting is refused" "bogus" --set connectors.notion.userinfoProxy.bogus=1
refused "notion userinfo proxy with no parent gateway is refused" "connectors.notion.userinfoProxy.parentRefs" \
  --set connectors.notion.userinfoProxy.enabled=true --set connectors.notion.userinfoProxy.host=keycloak.example.com --set-json 'connectors.notion.userinfoProxy.parentRefs=[]' $NOTION_CRDS
refused "notion userinfo proxy without EnvoyExtensionPolicy is refused" "EnvoyExtensionPolicy" \
  --set connectors.notion.userinfoProxy.enabled=true --set connectors.notion.userinfoProxy.host=keycloak.example.com \
  --api-versions gateway.envoyproxy.io/v1alpha1/Backend --api-versions gateway.networking.k8s.io/v1alpha3/BackendTLSPolicy
refused "notion userinfo proxy without any BackendTLSPolicy is refused" "BackendTLSPolicy" \
  --set connectors.notion.userinfoProxy.enabled=true --set connectors.notion.userinfoProxy.host=keycloak.example.com \
  --api-versions gateway.envoyproxy.io/v1alpha1/Backend --api-versions gateway.envoyproxy.io/v1alpha1/EnvoyExtensionPolicy

# --- negative: every refused configuration, from one fixture ------------------
# scripts/testdata/chart/cogs-negative-cases.yaml holds each refusal once, in
# two forms: the chart values and the settings the chart renders from them.
# chart_rules_parity.py renders every case and asserts the refusal, proves the
# two forms equivalent by rendering without the rules, and checks that every
# fail() in templates/cogs-validations.yaml fired. api/tests/test_config_cogs.py
# feeds the same fixture to the API's Config, so a rule that drifts between the
# schema, the template and config.py fails one side or the other.
if ! $PYTHON "$ROOT/scripts/chart_rules_parity.py" --helm "$HELM" --chart "$CHART" "$TESTDATA/cogs-negative-cases.yaml"; then
  failures=$((failures + 1))
fi

if [ "$failures" -ne 0 ]; then
  printf '\n%d chart render test(s) failed\n' "$failures"
  exit 1
fi
printf '\nall chart render tests passed\n'
