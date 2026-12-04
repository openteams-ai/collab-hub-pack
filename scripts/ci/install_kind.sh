#!/usr/bin/env bash
# Installs the kind the E2E workflow runs: one pinned version, one pinned sha256.
#
# The version AND its sha256 live here, rather than a checksum fetched beside
# the binary from the same server, so a changed download is a CI failure and
# not a changed CI (as install_helm.sh does, #205). To upgrade, change the two
# lines below: take the sha256 from kind-linux-amd64.sha256sum on the release
# at https://github.com/kubernetes-sigs/kind/releases.
#
# kind v0.30.0's default node image is Kubernetes 1.34, three minors behind the
# kubectl install_kubectl.sh pins, outside kubectl's supported skew of one;
# it works today. Revisit the two together at the next kind bump.
#
#   scripts/ci/install_kind.sh            # into /usr/local/bin (sudo if needed)
#   scripts/ci/install_kind.sh ~/.local/bin
set -euo pipefail

version=v0.30.0
sha256=517ab7fc89ddeed5fa65abf71530d90648d9638ef0c4cde22c2c11f8097b8889

dest="${1:-/usr/local/bin}"
# install does not create the directory; make it first, with sudo if the parent needs it.
mkdir -p "$dest" 2>/dev/null || sudo mkdir -p "$dest"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

curl -sSfLo "$tmp/kind" "https://kind.sigs.k8s.io/dl/${version}/kind-linux-amd64"
echo "${sha256}  $tmp/kind" | sha256sum -c -

if [ -w "$dest" ]; then
  install -m 0755 "$tmp/kind" "$dest/kind"
else
  sudo install -m 0755 "$tmp/kind" "$dest/kind"
fi
"$dest/kind" version
