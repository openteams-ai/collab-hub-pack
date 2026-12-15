#!/usr/bin/env bash
# Installs the kubectl the E2E workflow runs: one pinned version, one pinned sha256.
#
# It used to follow https://dl.k8s.io/release/stable.txt, so it changed under
# CI with every Kubernetes release. The version AND its sha256 live here,
# rather than a checksum fetched beside the binary from the same server, so a
# changed download is a CI failure and not a changed CI (as install_helm.sh
# does, #205). To upgrade, change the two lines below: take the sha256 from
# https://dl.k8s.io/release/<version>/bin/linux/amd64/kubectl.sha256. Keep it
# within kubectl's supported skew of the kind node image (see install_kind.sh).
#
#   scripts/ci/install_kubectl.sh            # into /usr/local/bin (sudo if needed)
#   scripts/ci/install_kubectl.sh ~/.local/bin
set -euo pipefail

version=v1.37.3
sha256=9a1b55af2795b25dd288dbef62387db9b5530087ab918d28c6ad067f2e3cb07c

dest="${1:-/usr/local/bin}"
# install does not create the directory; make it first, with sudo if the parent needs it.
mkdir -p "$dest" 2>/dev/null || sudo mkdir -p "$dest"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

curl -sSfLo "$tmp/kubectl" "https://dl.k8s.io/release/${version}/bin/linux/amd64/kubectl"
echo "${sha256}  $tmp/kubectl" | sha256sum -c -

if [ -w "$dest" ]; then
  install -m 0755 "$tmp/kubectl" "$dest/kubectl"
else
  sudo install -m 0755 "$tmp/kubectl" "$dest/kubectl"
fi
"$dest/kubectl" version --client=true
