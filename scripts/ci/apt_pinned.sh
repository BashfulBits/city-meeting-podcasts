#!/usr/bin/env bash
# Resolve Ubuntu 24.04 apt package names to pinned `name=version` specs from the manifest in
# constraints/ubuntu-noble-apt.txt (instructions: one spec per line on stdout). Fails closed when
# any requested package has no pin, so adding an apt dependency without a Renovate-tracked pin is
# an explicit, testable error instead of an unpinned install.
#
# Usage: scripts/ci/apt_pinned.sh <package> [...]
# Test hook: APT_PIN_FILE (defaults to the repo manifest).
set -euo pipefail

PIN_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PIN_FILE="${APT_PIN_FILE:-${PIN_ROOT}/constraints/ubuntu-noble-apt.txt}"

if [[ $# -eq 0 ]]; then
  echo "::error::apt_pinned.sh needs at least one package name" >&2
  exit 1
fi

for pkg in "$@"; do
  version="$(awk -v pkg="$pkg" '
    /^[[:space:]]*#/ { next }
    { sub(/[[:space:]]*#.*$/, "") }
    index($0, "=") > 0 {
      split($0, parts, "=")
      if (parts[1] == pkg) { print parts[2]; exit }
    }
  ' "${PIN_FILE}")"
  if [[ -z "${version}" ]]; then
    echo "::error::no pinned apt version for '${pkg}' in constraints/ubuntu-noble-apt.txt" >&2
    exit 1
  fi
  printf '%s=%s\n' "${pkg}" "${version}"
done
