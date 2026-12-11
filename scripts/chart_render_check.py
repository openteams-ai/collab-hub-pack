#!/usr/bin/env python3
"""Assertions over a rendered collab-hub release for the Cog registry block.

    helm template t helm/collab-hub -f <values> | scripts/chart_render_check.py <case>

Driven by scripts/chart_render_tests.sh. Each case parses the API Deployment
and checks the actual attributes — secretKeyRef name and key, readOnly on the
mount, the JSON's per-source content — rather than grepping for a line that
happens to contain the right name. Needs PyYAML.
"""

from __future__ import annotations

import json
import re
import sys

import yaml

CA_MOUNT = "/etc/collab-hub/cogs-ca"
SOURCES_VAR = "COLLAB_HUB_API__COGS__REGISTRY_SOURCES"


def env_id(source_id: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in source_id.upper())


COMPONENT_LABEL = "app.kubernetes.io/component"
INDEX_VARS = (
    "COLLAB_HUB_API__COGS__INDEX__ENABLED",
    "COLLAB_HUB_API__COGS__INDEX__INTERVAL_SECONDS",
    "COLLAB_HUB_API__COGS__INDEX__RUN_ON_STARTUP",
    "COLLAB_HUB_API__COGS__INDEX__REMOVED_SOURCE_RETENTION_HOURS",
)
# The browser pages' settings render on the API only; the indexer serves no pages.
WEB_PAGE_VARS = (
    "COLLAB_HUB_API__WEB__ACCOUNT_PAGE_URL",
    "COLLAB_HUB_API__WEB__HUB_DOMAIN",
    "COLLAB_HUB_API__WEB__DESKTOP_DOWNLOAD_URL",
    "COLLAB_HUB_API__WEB__DOCS_URL",
    "COLLAB_HUB_API__WEB__WEB_CLIENT",
)


class Workload:
    """One rendered Deployment: its pod spec and first container, indexed for assertions."""

    def __init__(self, deployment: dict) -> None:
        self.deployment = deployment
        self.spec = deployment["spec"]
        self.pod = self.spec["template"]["spec"]
        self.container = self.pod["containers"][0]
        self.containers = {c["name"]: c for c in self.pod["containers"]}
        self.annotations = self.spec["template"]["metadata"].get("annotations") or {}
        self.env = {e["name"]: e for e in self.container["env"]}
        self.mounts = {m["name"]: m for m in self.container.get("volumeMounts", [])}
        self.volumes = {v["name"]: v for v in self.pod.get("volumes", [])}
        self.selector = self.spec["selector"]["matchLabels"]

    def value(self, name: str) -> str:
        return self.env[name]["value"]


def secret_ref(env: dict, name: str, secret: str, key: str) -> None:
    entry = env.get(name)
    assert entry is not None, f"{name} not rendered"
    assert "value" not in entry, f"{name} rendered as a literal value"
    ref = entry["valueFrom"]["secretKeyRef"]
    assert ref == {"name": secret, "key": key}, f"{name} -> {ref}, expected {secret}/{key}"


class Rendered:
    """The release: the API Deployment (always), the indexer Deployment (when indexing is on), the Services."""

    def __init__(self, docs: list[dict]) -> None:
        self.docs = docs
        deployments = {d["metadata"]["labels"][COMPONENT_LABEL]: d for d in docs if d.get("kind") == "Deployment"}
        assert set(deployments) <= {"api", "indexer", "run-controller"}, sorted(deployments)
        self.api = Workload(deployments["api"])
        self.release_namespace = deployments["api"]["metadata"]["namespace"]
        self.indexer = Workload(deployments["indexer"]) if "indexer" in deployments else None
        self.controller = Workload(deployments["run-controller"]) if "run-controller" in deployments else None
        self.roles = {d["metadata"]["name"]: d for d in docs if d.get("kind") == "Role"}
        self.bindings = [d for d in docs if d.get("kind") == "RoleBinding"]
        self.cluster_grants = [d for d in docs if d.get("kind") in ("ClusterRole", "ClusterRoleBinding")]
        self.namespaces = {d["metadata"]["name"]: d for d in docs if d.get("kind") == "Namespace"}
        self.service_accounts = {d["metadata"]["name"]: d for d in docs if d.get("kind") == "ServiceAccount"}
        self.services = [d for d in docs if d.get("kind") == "Service"]
        self.configmaps = {d["metadata"]["name"]: d for d in docs if d.get("kind") == "ConfigMap"}
        # The API container is what the source/credential assertions read;
        # the indexer's env is asserted equal to it where it must be.
        self.env = self.api.env
        self.mounts = self.api.mounts
        self.volumes = self.api.volumes
        self.containers = self.api.containers
        self.annotations = self.api.annotations
        self.cogs_env = sorted(n for n in self.env if "COGS" in n)
        self.sources_json = self.env[SOURCES_VAR]["value"] if SOURCES_VAR in self.env else None
        self.sources = {s["id"]: s for s in json.loads(self.sources_json)} if self.sources_json else {}
        self.source_order = [s["id"] for s in json.loads(self.sources_json)] if self.sources_json else []

    def api_does_not_sweep(self) -> None:
        # Issue #148: whatever the values say, the API replicas render the
        # index switch off and none of its tuning -- sweeping is the indexer
        # workload's alone.
        assert self.value("COLLAB_HUB_API__COGS__INDEX__ENABLED") == "false", "an API replica must never sweep"
        for name in INDEX_VARS[1:]:
            assert name not in self.env, f"{name} rendered on the API deployment"

    def no_indexer(self) -> None:
        assert self.indexer is None, "an indexer Deployment rendered with cogs.index.enabled=false"

    def indexer_is_the_one_sweeper(self, *, interval: str, run_on_startup: str, retention_hours: str = "168") -> None:
        """The indexer Deployment: one replica, Recreate, the API's image and settings, index on."""

        indexer = self.indexer
        assert indexer is not None, "cogs.index.enabled=true must render the indexer Deployment"
        assert indexer.spec["replicas"] == 1, indexer.spec.get("replicas")
        assert indexer.spec["strategy"] == {"type": "Recreate"}, indexer.spec.get("strategy")
        assert indexer.value("COLLAB_HUB_API__COGS__INDEX__ENABLED") == "true"
        assert indexer.value("COLLAB_HUB_API__COGS__INDEX__INTERVAL_SECONDS") == interval
        assert indexer.value("COLLAB_HUB_API__COGS__INDEX__RUN_ON_STARTUP") == run_on_startup
        assert indexer.value("COLLAB_HUB_API__COGS__INDEX__REMOVED_SOURCE_RETENTION_HOURS") == retention_hours
        # Same process image and settings as the API: everything but the
        # index switch and its tuning is identical, Secret refs included.
        api = self.api
        assert indexer.container["image"] == api.container["image"]
        assert indexer.pod["serviceAccountName"] == api.pod["serviceAccountName"]
        assert indexer.pod.get("securityContext") == api.pod.get("securityContext")
        assert indexer.container.get("securityContext") == api.container.get("securityContext")
        api_env = {name: entry for name, entry in api.env.items() if name not in INDEX_VARS + WEB_PAGE_VARS}
        indexer_env = {name: entry for name, entry in indexer.env.items() if name not in INDEX_VARS}
        assert indexer_env == api_env, "the indexer's environment differs from the API's beyond the index switch"
        # Nothing routes to it: its component label is its own, and no
        # Service selects it.
        assert indexer.selector[COMPONENT_LABEL] == "indexer"
        assert api.selector[COMPONENT_LABEL] == "api"
        for service in self.services:
            assert service["spec"]["selector"][COMPONENT_LABEL] != "indexer", service["metadata"]["name"]
        # Its frames-storage mount is an emptyDir: the API's claim stays the
        # API's, and the process only needs the path to start.
        assert indexer.mounts["frames-storage"]["mountPath"] == api.mounts["frames-storage"]["mountPath"]
        assert indexer.volumes["frames-storage"] == {"name": "frames-storage", "emptyDir": {}}
        assert indexer.container["resources"] == api.container["resources"], "empty indexer resources follow the API"

    def value(self, name: str) -> str:
        return self.env[name]["value"]

    def secret_ref(self, name: str, secret: str, key: str) -> None:
        secret_ref(self.env, name, secret, key)

    def credentials_attached(self, source_id: str, secret: str, *, username_key="username", password_key="password"):
        source = self.sources[source_id]
        user_var, pw_var = (f"COLLAB_HUB_COGS_SOURCE_{env_id(source_id)}_{s}" for s in ("USERNAME", "PASSWORD"))
        assert source["credentials"] == {"username_env": user_var, "password_env": pw_var}, source
        self.secret_ref(user_var, secret, username_key)
        self.secret_ref(pw_var, secret, password_key)
        assert secret not in self.sources_json, f"Secret name {secret} leaked into the JSON"

    def webhook_attached(self, source_id: str, secret: str, *, key="secret") -> None:
        var = f"COLLAB_HUB_COGS_SOURCE_{env_id(source_id)}_WEBHOOK_SECRET"
        assert self.sources[source_id]["webhook_secret_env"] == var
        self.secret_ref(var, secret, key)
        assert secret not in self.sources_json, f"Secret name {secret} leaked into the JSON"

    def no_credentials(self, source_id: str) -> None:
        assert "credentials" not in self.sources[source_id]
        assert "webhook_secret_env" not in self.sources[source_id]
        prefix = f"COLLAB_HUB_COGS_SOURCE_{env_id(source_id)}_"
        assert not [n for n in self.env if n.startswith(prefix)], f"{source_id} has Secret env vars but no Secret"

    def no_source_vars_for(self, source_id: str) -> None:
        prefix = f"COLLAB_HUB_COGS_SOURCE_{env_id(source_id)}_"
        assert not [n for n in self.env if n.startswith(prefix)], f"stale env vars for removed source {source_id}"
        assert source_id not in self.sources


def case_default(r: Rendered) -> None:
    assert r.cogs_env == ["COLLAB_HUB_API__COGS__INDEX__ENABLED"], r.cogs_env
    assert not [n for n in r.env if n.startswith("COLLAB_HUB_API__FEATURES__")], "flag vars rendered with no flags set"
    r.api_does_not_sweep()
    r.no_indexer()
    assert "cogs-ca-bundle" not in r.mounts and "cogs-ca-bundle" not in r.volumes


def case_fixture(r: Rendered) -> None:
    r.api_does_not_sweep()
    r.indexer_is_the_one_sweeper(interval="120", run_on_startup="false", retention_hours="48")
    assert r.source_order == ["harbor-main", "public.mirror"]
    harbor = r.sources["harbor-main"]
    assert harbor["kind"] == "harbor"
    assert harbor["api_url"] == "http://harbor-core.harbor.svc.cluster.local:80"
    assert harbor["token_url"] == "http://harbor-core.harbor.svc.cluster.local:80/service/token"
    assert harbor["projects"] == ["cogs"]
    assert harbor["ca_bundle_path"] == f"{CA_MOUNT}/ca.crt", "shared CA bundle applies to a source without its own"
    assert "request_timeout_seconds" not in harbor, "unset timeout is omitted, not defaulted, in the JSON"
    r.credentials_attached("harbor-main", "collab-hub-harbor-robot")
    r.webhook_attached("harbor-main", "collab-hub-harbor-webhook")
    static = r.sources["public.mirror"]
    assert static["kind"] == "static"
    assert static["index_url"] == "https://registry.example.com/catalog.v1.json"
    assert static["repositories"] == ["cogs/alpha"]
    assert static["ca_bundle_path"] == "/etc/ssl/certs/ca-certificates.crt", "per-source caBundlePath wins"
    assert static["request_timeout_seconds"] == 20
    r.no_credentials("public.mirror")
    mount = r.mounts["cogs-ca-bundle"]
    assert mount["mountPath"] == CA_MOUNT and mount["readOnly"] is True, mount
    volume = r.volumes["cogs-ca-bundle"]["configMap"]
    assert volume["name"] == "collab-hub-cogs-ca"
    assert volume["items"] == [{"key": "ca.crt", "path": "ca.crt"}]
    # The indexer is the process that talks to the registries, so the CA
    # bundle is mounted there the same way.
    assert r.indexer is not None
    assert r.indexer.mounts["cogs-ca-bundle"] == mount
    assert r.indexer.volumes["cogs-ca-bundle"] == r.volumes["cogs-ca-bundle"]


def case_static_only(r: Rendered) -> None:
    # Sources with the indexer off: the source JSON still renders (the read
    # API needs it), the two tuning vars do not, and no indexer Deployment
    # does either.
    r.api_does_not_sweep()
    r.no_indexer()
    assert r.source_order == ["public"]
    assert "ca_bundle_path" not in r.sources["public"], "no CA bundle configured, none passed"
    assert "cogs-ca-bundle" not in r.mounts


def case_three_sources(r: Rendered) -> None:
    assert r.source_order == ["harbor-main", "mid.one", "tail-two"]
    r.credentials_attached("harbor-main", "robot-a")
    assert "webhook_secret_env" not in r.sources["harbor-main"]
    r.credentials_attached("mid.one", "robot-b", username_key="user", password_key="pass")
    r.webhook_attached("tail-two", "hook-c", key="token")
    assert "credentials" not in r.sources["tail-two"]


def case_reordered(r: Rendered) -> None:
    assert r.source_order == ["tail-two", "harbor-main"]
    r.webhook_attached("tail-two", "hook-c", key="token")
    assert "credentials" not in r.sources["tail-two"]
    r.credentials_attached("harbor-main", "robot-a")
    assert "webhook_secret_env" not in r.sources["harbor-main"]
    r.no_source_vars_for("mid.one")


def case_indexer_resources(r: Rendered) -> None:
    # cogs.indexer.resources set: the indexer container carries them and the
    # API keeps its own; everything else about the two stays identical.
    r.api_does_not_sweep()
    indexer = r.indexer
    assert indexer is not None
    assert indexer.spec["replicas"] == 1 and indexer.spec["strategy"] == {"type": "Recreate"}
    assert indexer.value("COLLAB_HUB_API__COGS__INDEX__ENABLED") == "true"
    assert indexer.container["resources"] == {"requests": {"memory": "1Gi"}, "limits": {"memory": "2Gi"}}
    assert r.api.container["resources"] != indexer.container["resources"]
    assert indexer.container["image"] == r.api.container["image"]


def case_features(r: Rendered) -> None:
    flags = {n: r.value(n) for n in r.env if n.startswith("COLLAB_HUB_API__FEATURES__")}
    assert flags == {
        "COLLAB_HUB_API__FEATURES__COGS_UI": "true",
        "COLLAB_HUB_API__FEATURES__NEW_THING": "false",
    }, flags


def case_sharepoint(r: Rendered) -> None:
    # values.yaml numbers reach templates as floats: without `| int64` the caps
    # render as 2.62144e+07, which the API's config refuses at startup.
    for name, want in (
        ("COLLAB_HUB_API__CONNECTORS__SHAREPOINT__MAX_DOWNLOAD_BYTES", "26214400"),
        ("COLLAB_HUB_API__CONNECTORS__SHAREPOINT__EXTRACTION_MEMORY_LIMIT_BYTES", "268435456"),
    ):
        value = r.value(name)
        assert value == want, f"{name}: {value}"


SERVE_PREFIX = "COLLAB_HUB_API__COGS__SERVE__"


def serve_env(r: Rendered) -> dict[str, str]:
    return {n[len(SERVE_PREFIX) :]: r.value(n) for n in r.env if n.startswith(SERVE_PREFIX)}


def kind(r: Rendered, name: str) -> dict | None:
    return next((d for d in r.docs if d.get("kind") == name), None)


def case_publish_with_indexer(r: Rendered) -> None:
    # Who may publish (issue #180) governs push requests, which reach the API
    # replicas only: they carry it, the indexer carries none of it.
    publish = {n: r.value(n) for n in r.env if n.startswith("COLLAB_HUB_API__COGS__PUBLISH__")}
    assert publish == {
        "COLLAB_HUB_API__COGS__PUBLISH__ALLOWED_ROLES": '["owner"]',
        "COLLAB_HUB_API__COGS__PUBLISH__MAX_PENDING_REPOSITORIES": "5",
    }, publish
    assert r.indexer is not None
    assert not [n for n in r.indexer.env if n.startswith("COLLAB_HUB_API__COGS__PUBLISH__")], sorted(r.indexer.env)


def case_account_link_with_indexer(r: Rendered) -> None:
    # The account link (issue #275) is a page footer, and only the API serves
    # pages: the API replicas carry it, the indexer carries nothing.
    name = "COLLAB_HUB_API__WEB__ACCOUNT_PAGE_URL"
    assert r.value(name) == "https://billing.example.com/account", r.value(name)
    assert r.indexer is not None
    assert name not in r.indexer.env, sorted(r.indexer.env)


MEMBERSHIP_API_PREFIX = "COLLAB_HUB_API__FRAMES__MEMBERSHIP_API__"


def case_membership_api(r: Rendered) -> None:
    # The membership API for add-on services (issue #270): the client ids as
    # JSON and the audience reach the API replicas; the indexer serves no
    # requests and carries neither.
    settings = {n: r.value(n) for n in r.env if n.startswith(MEMBERSHIP_API_PREFIX)}
    assert settings == {
        MEMBERSHIP_API_PREFIX + "CLIENT_IDS": '["usage-control","subscription-manager"]',
        MEMBERSHIP_API_PREFIX + "AUDIENCE": "collab-hub-membership",
    }, settings
    assert r.indexer is not None
    assert not [n for n in r.indexer.env if n.startswith(MEMBERSHIP_API_PREFIX)], sorted(r.indexer.env)


def case_membership_api_off(r: Rendered) -> None:
    # Off by default: nothing rendered, so an upgrade changes nothing.
    assert not [n for n in r.env if n.startswith(MEMBERSHIP_API_PREFIX)], sorted(r.env)


def case_home_page(r: Rendered) -> None:
    # The home page's links: the domain and the two named links reach the API
    # replicas as the settings the API reads.
    assert r.value("COLLAB_HUB_API__WEB__HUB_DOMAIN") == "example.org"
    assert r.value("COLLAB_HUB_API__WEB__DESKTOP_DOWNLOAD_URL") == "https://downloads.example.com/collab"
    assert r.value("COLLAB_HUB_API__WEB__DOCS_URL") == "https://docs.example.com/collab"
    # No web client unless a hub says it runs one (issue #332): nothing renders.
    assert "COLLAB_HUB_API__WEB__WEB_CLIENT" not in r.env, sorted(r.env)


def case_web_client(r: Rendered) -> None:
    # A hub that runs the web client tells the API so, which then links to it.
    assert r.value("COLLAB_HUB_API__WEB__WEB_CLIENT") == "true"
    assert r.indexer is not None
    assert "COLLAB_HUB_API__WEB__WEB_CLIENT" not in r.indexer.env, sorted(r.indexer.env)


GATEWAY_REF = {"group": "gateway.networking.k8s.io", "kind": "Gateway"}
WEB_PREFIXES = ("/web", "/invite", "/admin")


def root_host_rules(backend: dict) -> list:
    """The root host's rules: "/" opens the home page on the same host, and
    the browser pages' prefixes go to the API. Nothing else is routed there,
    so /v1 and /mcp stay on the API's own host."""

    return [
        {
            "matches": [{"path": {"type": "Exact", "value": "/"}}],
            "filters": [
                {
                    "type": "RequestRedirect",
                    "requestRedirect": {
                        "path": {"type": "ReplaceFullPath", "replaceFullPath": "/web/home"},
                        "statusCode": 302,
                    },
                }
            ],
        },
        {
            "matches": [{"path": {"type": "PathPrefix", "value": prefix}} for prefix in WEB_PREFIXES],
            "backendRefs": [backend],
        },
    ]


def case_root_host(r: Rendered) -> None:
    # The hub's pages on the root host, from a route in the release namespace:
    # the API Service is reached directly and no ReferenceGrant is needed.
    routes = [d for d in r.docs if d.get("kind") == "HTTPRoute"]
    assert len(routes) == 1, routes
    route = routes[0]
    assert route["metadata"]["namespace"] == "nebari-nexus", route["metadata"]
    spec = route["spec"]
    assert spec["hostnames"] == ["example.org"], spec["hostnames"]
    # group and kind are written out: the API server fills them in anyway, and
    # leaving them to it makes ArgoCD report the route as drifted forever.
    assert spec["parentRefs"] == [
        {**GATEWAY_REF, "name": "nebari-gateway", "namespace": "envoy-gateway-system"}
    ], spec["parentRefs"]
    api = {"group": "", "kind": "Service", "name": "t-collab-hub-api", "port": 80, "weight": 1}
    assert spec["rules"] == root_host_rules(api), spec["rules"]
    assert kind(r, "ReferenceGrant") is None


def case_root_host_listener(r: Rendered) -> None:
    # On a cluster where another app owns a listener for the root host (the
    # Nebari operator gives nebari-landing one, open to its namespace only),
    # the route is created in that namespace, attaches to that listener, and
    # reaches the API across namespaces through a ReferenceGrant beside it.
    route = kind(r, "HTTPRoute")
    assert route["metadata"]["namespace"] == "nebari-system", route["metadata"]
    assert route["spec"]["parentRefs"] == [
        {**GATEWAY_REF, "name": "nebari-gateway", "namespace": "envoy-gateway-system", "sectionName": "tls-landing"}
    ], route["spec"]["parentRefs"]
    api = {"group": "", "kind": "Service", "name": "t-collab-hub-api", "namespace": "nebari-nexus", "port": 80, "weight": 1}
    assert route["spec"]["rules"] == root_host_rules(api), route["spec"]["rules"]
    grant = kind(r, "ReferenceGrant")
    assert grant is not None, "a cross-namespace backend needs a ReferenceGrant"
    assert grant["metadata"]["namespace"] == "nebari-nexus", grant["metadata"]
    assert grant["spec"] == {
        "from": [{"group": "gateway.networking.k8s.io", "kind": "HTTPRoute", "namespace": "nebari-system"}],
        "to": [{"group": "", "kind": "Service", "name": "t-collab-hub-api"}],
    }, grant["spec"]


def case_no_root_host(r: Rendered) -> None:
    assert kind(r, "HTTPRoute") is None


def case_serve_with_indexer(r: Rendered) -> None:
    # Serving and sweeping both on: /v2 routes to the API replicas only, but
    # the indexer carries the same serve settings. A sweep is held to the
    # serving redirect policy when the deployment serves pulls
    # (docs/cog-registry.md), and a process without cogs.serve.enabled
    # follows redirects unchecked.
    assert serve_env(r)["ENABLED"] == "true", serve_env(r)
    r.indexer_is_the_one_sweeper(interval="300", run_on_startup="true")  # env equal to the API's, serve included
    assert r.indexer.value(SERVE_PREFIX + "ENABLED") == "true"


def case_serve_off(r: Rendered) -> None:
    # Sources configured, serving left off: no trace of it anywhere.
    assert serve_env(r) == {}, serve_env(r)
    app = kind(r, "NebariApp")
    assert app is not None
    assert [route["pathPrefix"] for route in app["spec"]["routing"]["publicRoutes"]] == ["/v1", "/mcp", "/health"]
    assert kind(r, "BackendTrafficPolicy") is None


def case_serve_nebariapp(r: Rendered) -> None:
    # The public URL is derived from the NebariApp hostname, and /v2 joins the
    # routes the gateway leaves to the app's own authentication.
    assert serve_env(r) == {
        "ENABLED": "true",
        "PUBLIC_URL": "https://hub.example.com",
        "CREDENTIAL_TTL_SECONDS": "900",
        "TOKEN_TTL_SECONDS": "300",
        "MAX_BLOB_BYTES": "1073741824",
        "MAX_BLOB_SECONDS": "900",
    }, serve_env(r)
    public = kind(r, "NebariApp")["spec"]["routing"]["publicRoutes"]
    assert public[-1] == {"pathPrefix": "/v2", "pathType": "PathPrefix"}, public
    assert [route["pathPrefix"] for route in public] == ["/v1", "/mcp", "/health", "/v2"]
    assert kind(r, "HTTPRoute") is None
    # The route is the operator's and NebariApp carries no timeout, so the
    # blob time limit reaches the gateway as a policy on the public route,
    # named the way the operator names it: "<NebariApp name>-public-route".
    app = kind(r, "NebariApp")
    policy = kind(r, "BackendTrafficPolicy")
    assert policy is not None, "no request timeout reaches the route that carries /v2"
    assert policy["apiVersion"] == "gateway.envoyproxy.io/v1alpha1"
    assert policy["metadata"]["namespace"] == app["metadata"]["namespace"]
    assert policy["spec"] == {
        "targetRefs": [
            {
                "group": "gateway.networking.k8s.io",
                "kind": "HTTPRoute",
                "name": app["metadata"]["name"] + "-public-route",
            }
        ],
        "timeout": {"http": {"requestTimeout": "930s"}},
    }, policy["spec"]


def case_serve_nebariapp_no_timeout(r: Rendered) -> None:
    # routeTimeout=false: /v2 is still a public route, and the chart attaches no policy.
    public = kind(r, "NebariApp")["spec"]["routing"]["publicRoutes"]
    assert public[-1] == {"pathPrefix": "/v2", "pathType": "PathPrefix"}, public
    assert kind(r, "BackendTrafficPolicy") is None


def case_serve_httproute(r: Rendered) -> None:
    # An explicit public URL adds a port to the ingress host, a 5 GiB limit renders
    # as an integer (not 5.36870912e+09), and /v2 gets its own rule, first,
    # with a request timeout that outlasts the blob time limit.
    env = serve_env(r)
    assert env["PUBLIC_URL"] == "https://hub.example.com:8443", env
    assert env["MAX_BLOB_BYTES"] == "5368709120", env
    assert env["MAX_BLOB_SECONDS"] == "1800" and env["CREDENTIAL_TTL_SECONDS"] == "600", env
    rules = kind(r, "HTTPRoute")["spec"]["rules"]
    assert rules[0]["matches"] == [{"path": {"type": "PathPrefix", "value": "/v2"}}], rules[0]
    assert rules[0]["timeouts"] == {"request": "1830s"}, rules[0]
    assert rules[0]["backendRefs"] == rules[1]["backendRefs"]
    assert rules[1]["matches"] == [{"path": {"type": "PathPrefix", "value": "/"}}] and "timeouts" not in rules[1]
    # The chart's own route carries the timeout; the Envoy Gateway policy is for the operator's.
    assert kind(r, "BackendTrafficPolicy") is None


def case_serve_httproute_no_timeout(r: Rendered) -> None:
    # routeTimeout=false (Gateway API CRDs without HTTPRoute timeouts): the
    # host's own "/" rule carries /v2, and no rule sets a timeout.
    assert serve_env(r)["PUBLIC_URL"] == "https://hub.example.com"
    rules = kind(r, "HTTPRoute")["spec"]["rules"]
    assert len(rules) == 1 and "timeouts" not in rules[0], rules


def case_run_controller(r: Rendered) -> None:
    # The API is told where the Cogs are; the controller is a second container of the same pod.
    assert r.value("COLLAB_HUB_API__RUNS__PACKAGES") == "/opt/collab-hub/cogs"
    controller = r.containers.get("run-controller")
    assert controller is not None, f"no run-controller container: {sorted(r.containers)}"
    assert controller["command"] == ["collab-hub-run-controller"]
    assert controller["image"] == r.containers["api"]["image"], "the controller runs another image"
    env = {e["name"]: e for e in controller["env"]}
    assert env["COLLAB_CONTROLLER_TRACK"]["valueFrom"]["secretKeyRef"] == {"name": "hub-db", "key": "url"}
    assert env["COLLAB_CONTROLLER_ID"]["value"] == "hub" and env["COLLAB_CONTROLLER_WAIT"]["value"] == "600"
    assert env["COLLAB_CONTROLLER_MODELS"]["value"] == "/etc/collab-hub/runs/models.toml"
    assert env["COLLAB_CONTROLLER_WORKER_START_TIMEOUT"]["value"] == "900"
    # Each worker claims against the API in this pod, with its run token.
    assert env["COLLAB_CONTROLLER_HUB_URL"]["value"] == "http://127.0.0.1:8000"
    # The pod rolls when its models block changes: the controller reads it once, at start.
    assert re.fullmatch(r"[0-9a-f]{64}", r.annotations.get("checksum/run-models", "")), r.annotations
    # No AWS web identity in the container Cogs run in.
    assert r.annotations.get("eks.amazonaws.com/skip-containers") == "run-controller", r.annotations
    assert r.volumes["run-tmp"]["emptyDir"]["sizeLimit"] == "5Gi" and r.volumes["run-cache"]["emptyDir"]["sizeLimit"]
    assert env["ANTHROPIC_API_KEY"]["valueFrom"]["secretKeyRef"]["name"] == "claude"
    # Liveness only: a readiness probe would hold the pod out while the controller waits for its id.
    assert "livenessProbe" in controller and "readinessProbe" not in controller and "startupProbe" not in controller
    assert controller["securityContext"]["readOnlyRootFilesystem"] is True
    mounts = {m["name"]: m["mountPath"] for m in controller["volumeMounts"]}
    assert mounts == {"run-cache": "/var/cache/collab-hub", "run-tmp": "/tmp", "run-models": "/etc/collab-hub/runs"}
    assert "frames-storage" not in mounts, "the controller reaches the API's frames"
    assert r.volumes["run-models"]["configMap"]["name"] == "t-collab-hub-run-models"
    assert 'auth_ref = "env:ANTHROPIC_API_KEY"' in r.configmaps["t-collab-hub-run-models"]["data"]["models.toml"]
    # At the local location the controller is the API pod's: no Deployment and no Role of its own.
    assert r.controller is None and not r.roles and not r.bindings
    assert r.value("COLLAB_HUB_API__RUNS__LOCATION") == "local"


def case_no_run_controller(r: Rendered) -> None:
    assert sorted(r.containers) == ["api"], sorted(r.containers)
    assert not r.annotations, r.annotations
    assert "COLLAB_HUB_API__RUNS__PACKAGES" not in r.env
    assert not r.configmaps.get("t-collab-hub-run-models")
    assert r.controller is None and not r.roles and not r.bindings


def case_run_controller_remote(r: Rendered) -> None:
    # The API pod runs the API alone, told where its runs' workers are; it may create nothing. It is given no
    # package directory: at the remote location a run names a Cog installed by digest, not a package of the image.
    assert "COLLAB_HUB_API__RUNS__PACKAGES" not in r.env
    assert sorted(r.containers) == ["api"], sorted(r.containers)
    assert r.value("COLLAB_HUB_API__RUNS__LOCATION") == "remote"
    assert r.api.spec["replicas"] == 2  # more than one API pod is fine: the controller is not in it
    api_sa = r.api.pod["serviceAccountName"]
    assert not [b for b in r.bindings if any(s["name"] == api_sa for s in b["subjects"])], "the API holds a Role"
    # The controller: its own Deployment, one replica under one id, its own ServiceAccount and Role.
    controller = r.controller
    assert controller is not None, "no run-controller Deployment"
    assert controller.spec["replicas"] == 1 and controller.spec["strategy"] == {"type": "Recreate"}
    assert controller.container["command"] == ["collab-hub-run-controller"]
    assert controller.container["image"] == r.api.container["image"]
    assert controller.value("COLLAB_CONTROLLER_LOCATION") == "remote"
    assert controller.value("COLLAB_CONTROLLER_IMAGE") == r.api.container["image"]
    assert controller.value("COLLAB_CONTROLLER_ID") == "hub"
    assert controller.env["COLLAB_CONTROLLER_TRACK"]["valueFrom"]["secretKeyRef"] == {"name": "hub-db", "key": "url"}
    assert controller.value("COLLAB_CONTROLLER_MODELS") == "/etc/collab-hub/runs/models.toml"
    # Each worker pod claims against the API's Service, inside the cluster, with its run token.
    assert re.fullmatch(r"http://[a-z0-9-]+\.[a-z0-9-]+\.svc:80", controller.value("COLLAB_CONTROLLER_HUB_URL"))
    assert "livenessProbe" in controller.container and "readinessProbe" not in controller.container
    assert re.fullmatch(r"[0-9a-f]{64}", controller.annotations.get("checksum/run-models", "")), controller.annotations
    role, workers = workers_namespace_of_their_own(r, workers=f"{r.release_namespace}-workers")
    assert workers in r.namespaces, "the chart did not make the workers' namespace"
    # The chart's own default, not a value the test adds: the namespace it makes refuses a privileged pod.
    assert r.namespaces[workers]["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"
    rules = {(rule["apiGroups"][0], rule["resources"][0]): sorted(rule["verbs"]) for rule in role["rules"]}
    assert rules == {
        ("apps", "deployments"): ["create", "delete", "deletecollection", "get", "list", "patch", "watch"],
        ("", "services"): ["create", "delete", "deletecollection", "get", "list"],
        ("networking.k8s.io", "networkpolicies"): ["create", "delete", "deletecollection", "get", "list", "patch"],
        ("", "secrets"): ["create", "delete"],  # made, owned by the worker's Deployment; never read or swept
    }, rules
    # A worker pod's resources and volume limits reach the controller from the chart.
    assert json.loads(controller.value("COLLAB_CONTROLLER_WORKER_RESOURCES")) == {
        "requests": {"cpu": "100m", "memory": "512Mi"}, "limits": {"cpu": "2", "memory": "4Gi"}}
    assert controller.value("COLLAB_CONTROLLER_WORKER_CACHE_SIZE_LIMIT") == "10Gi"
    assert controller.value("COLLAB_CONTROLLER_WORKER_TMP_SIZE_LIMIT") == "2Gi"
    assert "run-cache" not in r.volumes and "run-tmp" not in r.volumes  # nothing of a worker's on the API pod
    # Without a cache claim or a registry credential, neither reaches the controller: each pod's cache is its own.
    for absent in ("COLLAB_CONTROLLER_WORKER_CACHE_CLAIM", "COLLAB_CONTROLLER_REGISTRY_CREDENTIAL",
                   "COLLAB_CONTROLLER_REGISTRY_PLAIN_HTTP"):
        assert absent not in controller.env, absent
    assert "worker-cache" not in controller.volumes
    [role] = [role for role in r.roles.values() if role["metadata"]["name"].endswith("run-controller")]
    assert not any("pods" in rule["resources"] for rule in role["rules"]), "no eviction pod without a claim"


def case_run_controller_remote_artifacts(r: Rendered) -> None:
    # The cache claim and the registry credential reach the controller, which hands them to each worker pod:
    # the claim as the cache every pod mounts, the credential to the init container that pulls the artifact, by
    # the variable's name. The claim is of the workers' namespace, so the controller's pod mounts nothing of
    # it; its Role there lets it run the eviction pod an uninstall needs.
    controller = r.controller
    assert controller is not None, "no run-controller Deployment"
    assert controller.value("COLLAB_CONTROLLER_WORKER_CACHE_CLAIM") == "cog-cache"
    assert "COLLAB_CONTROLLER_WORKER_CACHE_PATH" not in controller.env
    assert "worker-cache" not in controller.volumes and "worker-cache" not in controller.mounts
    [role] = [role for role in r.roles.values() if role["metadata"]["name"].endswith("run-controller")]
    pods = [rule for rule in role["rules"] if "pods" in rule["resources"]]
    assert pods and sorted(pods[0]["verbs"]) == ["create", "delete", "get"], role["rules"]
    secret_ref(controller.env, "COLLAB_CONTROLLER_REGISTRY_CREDENTIAL", "hub-registry-pull", "credential")
    assert controller.value("COLLAB_CONTROLLER_REGISTRY_CREDENTIAL_ENV") == "COLLAB_CONTROLLER_REGISTRY_CREDENTIAL"
    assert controller.value("COLLAB_CONTROLLER_REGISTRY_PLAIN_HTTP") == "registry.cogs.svc:5000"
    assert "COLLAB_HUB_API__RUNS__PACKAGES" not in r.env


def workers_namespace_of_their_own(r: Rendered, *, workers: str) -> tuple[dict, str]:
    """Issue #253: the controller's Role and RoleBinding are in ``workers``, the namespace its workers are made
    in, bound to its ServiceAccount in the release namespace; the identity holds nothing in the release namespace,
    and each worker's NetworkPolicy admits the controller's pods from there. Returns the Role and the namespace."""
    controller = r.controller
    hub = r.release_namespace
    assert workers != hub
    assert controller.deployment["metadata"]["namespace"] == hub
    assert controller.value("COLLAB_CONTROLLER_NAMESPACE") == workers
    sa = controller.pod["serviceAccountName"]
    assert sa == "t-collab-hub-run-controller" and r.service_accounts[sa]["metadata"]["namespace"] == hub
    [binding] = [b for b in r.bindings if any(s["name"] == sa for s in b["subjects"])]
    assert binding["metadata"]["namespace"] == workers, binding["metadata"]
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": sa, "namespace": hub}]
    role = r.roles[binding["roleRef"]["name"]]
    assert role["metadata"]["namespace"] == workers, role["metadata"]
    # Nothing in the release namespace: no Role or RoleBinding there, and no grant across the cluster.
    in_hub = [d["metadata"]["name"] for d in [*r.roles.values(), *r.bindings] if d["metadata"]["namespace"] == hub]
    assert not in_hub, f"the controller's identity holds a grant in the release namespace: {in_hub}"
    assert not r.cluster_grants, [d["metadata"]["name"] for d in r.cluster_grants]
    # The NetworkPolicy's peer: the controller's pods, in the release namespace, by the label Kubernetes sets.
    allow = json.loads(controller.value("COLLAB_CONTROLLER_ALLOW_INGRESS_FROM"))
    assert allow == controller.selector, (allow, controller.selector)
    peer_namespace = json.loads(controller.value("COLLAB_CONTROLLER_ALLOW_INGRESS_FROM_NAMESPACE"))
    assert peer_namespace == {"kubernetes.io/metadata.name": hub}, peer_namespace
    return role, workers


def case_run_controller_remote_existing_namespace(r: Rendered) -> None:
    # A workers' namespace the operator named and owns: the chart uses it and makes no Namespace for it.
    role, workers = workers_namespace_of_their_own(r, workers="cog-workers")
    assert workers not in r.namespaces, "the chart made a Namespace it was told exists"
    assert role["rules"], role


NOTION_PROXY_KINDS = ["Backend", "BackendTLSPolicy", "EnvoyExtensionPolicy", "HTTPRoute"]


def notion_proxy(r: Rendered) -> dict[str, dict]:
    docs = {
        d["kind"]: d
        for d in r.docs
        if d.get("metadata", {}).get("labels", {}).get(COMPONENT_LABEL) == "notion-userinfo"
    }
    return docs


def case_no_notion_proxy(r: Rendered) -> None:
    # Off by default: a hub that never set up the `notion` identity provider
    # gets no route to api.notion.com.
    assert notion_proxy(r) == {}, sorted(notion_proxy(r))


def case_notion_proxy(r: Rendered) -> None:
    docs = notion_proxy(r)
    assert sorted(docs) == NOTION_PROXY_KINDS, sorted(docs)
    namespaces = {d["metadata"]["namespace"] for d in docs.values()}
    assert namespaces == {"keycloak"}, namespaces
    backend = docs["Backend"]["spec"]
    assert backend["endpoints"] == [{"fqdn": {"hostname": "api.notion.com", "port": 443}}], backend
    tls = docs["BackendTLSPolicy"]
    assert tls["apiVersion"] == "gateway.networking.k8s.io/v1alpha3", tls["apiVersion"]
    assert tls["spec"]["validation"] == {"wellKnownCACertificates": "System", "hostname": "api.notion.com"}
    route = docs["HTTPRoute"]
    name = route["metadata"]["name"]
    assert route["spec"]["hostnames"] == ["keycloak.example.com", "api.notion.com"], route["spec"]["hostnames"]
    assert route["spec"]["parentRefs"] == [
        {
            "group": "gateway.networking.k8s.io",
            "kind": "Gateway",
            "name": "nebari-gateway",
            "namespace": "envoy-gateway-system",
            "sectionName": "https",
        }
    ], route["spec"]["parentRefs"]
    [rule] = route["spec"]["rules"]
    assert rule["matches"] == [{"path": {"type": "Exact", "value": "/notion-userinfo"}}], rule["matches"]
    filters = {f["type"]: f for f in rule["filters"]}
    # The header the connector pins (connectors.notion.notionVersion), so the
    # proxy and the connector cannot disagree.
    # `set`, not `add`: a Notion-Version the caller already sent is replaced,
    # never duplicated.
    assert filters["RequestHeaderModifier"]["requestHeaderModifier"] == {
        "set": [{"name": "Notion-Version", "value": "2021-08-16"}]
    }, filters["RequestHeaderModifier"]
    assert filters["URLRewrite"]["urlRewrite"]["path"] == {"type": "ReplaceFullPath", "replaceFullPath": "/v1/users/me"}
    # The host rewrite must NOT be a route filter: Envoy would append
    # X-Forwarded-Host and Notion refuses the request (template, quirk 3).
    assert "hostname" not in filters["URLRewrite"]["urlRewrite"], filters["URLRewrite"]
    # weight written out, as the API server stores it, so ArgoCD reports no drift.
    assert rule["backendRefs"] == [
        {"group": "gateway.envoyproxy.io", "kind": "Backend", "name": docs["Backend"]["metadata"]["name"], "weight": 1}
    ], rule["backendRefs"]
    policy = docs["EnvoyExtensionPolicy"]["spec"]
    assert policy["targetRefs"] == [{"group": "gateway.networking.k8s.io", "kind": "HTTPRoute", "name": name}]
    [lua] = policy["lua"]
    assert 'headers:replace(":method", "GET")' in lua["inline"], lua
    assert 'headers:replace(":authority", "api.notion.com")' in lua["inline"], lua


def case_notion_proxy_port(r: Rendered) -> None:
    # A parentRef may pin the listener by port, as the hub's other routes allow.
    [ref] = notion_proxy(r)["HTTPRoute"]["spec"]["parentRefs"]
    assert ref["port"] == 8443, ref


def case_notion_proxy_tls_v1(r: Rendered) -> None:
    # Gateway API 1.4+ serves BackendTLSPolicy at v1; the chart prefers it.
    tls = notion_proxy(r).get("BackendTLSPolicy")
    assert tls is not None, "no BackendTLSPolicy rendered"
    assert tls["apiVersion"] == "gateway.networking.k8s.io/v1", tls["apiVersion"]


CASES = {
    "membership-api": case_membership_api,
    "membership-api-off": case_membership_api_off,
    "home-page": case_home_page,
    "web-client": case_web_client,
    "root-host": case_root_host,
    "root-host-listener": case_root_host_listener,
    "no-root-host": case_no_root_host,
    "no-notion-proxy": case_no_notion_proxy,
    "notion-proxy": case_notion_proxy,
    "notion-proxy-tls-v1": case_notion_proxy_tls_v1,
    "notion-proxy-port": case_notion_proxy_port,
    "sharepoint": case_sharepoint,
    "serve-off": case_serve_off,
    "serve-with-indexer": case_serve_with_indexer,
    "account-link-with-indexer": case_account_link_with_indexer,
    "publish-with-indexer": case_publish_with_indexer,
    "serve-nebariapp": case_serve_nebariapp,
    "serve-nebariapp-no-timeout": case_serve_nebariapp_no_timeout,
    "serve-httproute": case_serve_httproute,
    "serve-httproute-no-timeout": case_serve_httproute_no_timeout,
    "run-controller": case_run_controller,
    "run-controller-remote": case_run_controller_remote,
    "run-controller-remote-artifacts": case_run_controller_remote_artifacts,
    "run-controller-remote-existing-namespace": case_run_controller_remote_existing_namespace,
    "no-run-controller": case_no_run_controller,
    "features": case_features,
    "default": case_default,
    "fixture": case_fixture,
    "static-only": case_static_only,
    "three-sources": case_three_sources,
    "reordered": case_reordered,
    "indexer-resources": case_indexer_resources,
}


def main() -> int:
    case = sys.argv[1]
    rendered = Rendered([d for d in yaml.safe_load_all(sys.stdin) if d])
    try:
        CASES[case](rendered)
    except AssertionError as exc:
        print(f"{case}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
