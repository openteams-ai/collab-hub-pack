#!/usr/bin/env bash
# service_image FILE SERVICE: print the `image:` of SERVICE in the compose file
# FILE (tag@digest as written), or fail naming both. Images that Dependabot
# keeps current live in compose files because its docker-compose ecosystem
# reads them; scripts and workflows read them back with this rather than
# keeping a copy. Expects the usual layout: `services:` at the top level, each
# service two spaces in, and its `image:` four spaces in.
#
# Source it for the function, or run it: scripts/service_image.sh FILE SERVICE.
# When sourcing, assign the result to a variable (IMG="$(service_image …)")
# rather than using it inline in a command's arguments, where set -e would
# not stop on its failure.

service_image() {
  local ref
  ref="$(awk -v svc="$2" '
    /^services:[[:space:]]*$/ { in_services = 1; next }
    /^[^[:space:]#]/          { in_services = 0 }
    in_services && /^  [^[:space:]#][^:]*:[[:space:]]*(#.*)?$/ {
      current = $1; sub(/:.*$/, "", current); gsub(/["\047]/, "", current); next
    }
    in_services && current == svc && /^    image:/ {
      value = $0
      sub(/^    image:[[:space:]]*/, "", value)
      sub(/[[:space:]]+#.*$/, "", value)
      sub(/[[:space:]]+$/, "", value)
      gsub(/["\047]/, "", value)
      print value
      exit
    }' "$1")"
  if [ -z "$ref" ]; then
    printf 'service_image: no image for service "%s" in %s\n' "$2" "$1" >&2
    return 1
  fi
  printf '%s\n' "$ref"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -euo pipefail
  if [ "$#" -ne 2 ]; then
    echo "usage: $0 FILE SERVICE" >&2
    exit 2
  fi
  service_image "$1" "$2"
fi
