#!/usr/bin/env bash
# Install requested apt packages (the OCR host tools: poppler-utils, tesseract-ocr) on a
# GitHub-hosted ubuntu-24.04 runner using the hardened apt path.
#
# FFmpeg's own runtime shared libraries are bundled inside the checksum-pinned B2 ffmpeg
# archive (scripts/build_ffmpeg_static.sh), so host jobs no longer need apt for FFmpeg at all.
# This script remains the single hardened apt path for the remaining OCR host subprocesses
# (review/58 R2-B; the original problem was seen 2026-11-11, PR #2652):
#   * every requested package must have a pinned version in constraints/ubuntu-noble-apt.txt
#     (Renovate-tracked) -- unpinned apt installs fail closed;
#   * skip apt entirely when every requested package is already installed;
#   * disable unrelated broken third-party apt sources (packages.microsoft.com returned HTTP
#     403 on 2026-12-16);
#   * drop azure.archive.ubuntu.com from the mirror list when it does not resolve;
#   * if the runner's resolver cannot see archive.ubuntu.com / security.ubuntu.com, look them
#     up on a public resolver and pin them in /etc/hosts for this job (apt still verifies
#     package signatures);
#   * bound apt with retries and timeouts, and print resolver state if it still fails.
#
# Usage: scripts/ci/install_ffmpeg_libs.sh <apt-package> [...]
# Callers must set a step `timeout-minutes` (worst case here is about 6 minutes).
#
# Test hooks (used by tests/test_ci_install_ffmpeg_libs.py, never set in workflows):
#   APT_PIN_FILE                pinned-package manifest (default constraints/ubuntu-noble-apt.txt)
#   FFMPEG_LIBS_MIRRORS_FILE    mirror list to rewrite instead of /etc/apt/apt-mirrors.txt
#   FFMPEG_LIBS_HOSTS_FILE      hosts file to append pins to instead of /etc/hosts
#   FFMPEG_LIBS_APT_SOURCES_DIR directory scanned for broken third-party apt sources
set -euo pipefail

PACKAGES=("$@")
if [[ ${#PACKAGES[@]} -eq 0 ]]; then
  echo "::error::install_ffmpeg_libs.sh requires at least one apt package name" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APT_PIN_HELPER="${SCRIPT_DIR}/apt_pinned.sh"

APT_SOURCES_DIR="${FFMPEG_LIBS_APT_SOURCES_DIR:-/etc/apt/sources.list.d}"
MIRRORS_FILE="${FFMPEG_LIBS_MIRRORS_FILE:-/etc/apt/apt-mirrors.txt}"
HOSTS_FILE="${FFMPEG_LIBS_HOSTS_FILE:-/etc/hosts}"

missing=()
for pkg in "${PACKAGES[@]}"; do
  if ! dpkg-query -W -f='${Status}' "${pkg}" 2>/dev/null | grep -q "install ok installed"; then
    missing+=("${pkg}")
  fi
done
if [[ ${#missing[@]} -eq 0 ]]; then
  echo "Requested apt packages already present; skipping apt"
  exit 0
fi

missing_specs=()
pin_output="$(bash "${APT_PIN_HELPER}" "${missing[@]}")"
while IFS= read -r spec; do
  [[ -n "${spec}" ]] && missing_specs+=("${spec}")
done <<< "${pin_output}"
echo "Missing: ${missing[*]}"

# Disable unrelated third-party apt sources that would fail the whole apt update (observed:
# packages.microsoft.com InRelease returning HTTP 403 on 2026-12-16).
if [[ -d "${APT_SOURCES_DIR}" ]]; then
  for source in "${APT_SOURCES_DIR}"/*; do
    [[ -f "${source}" ]] || continue
    if grep -q 'packages\.microsoft\.com' "${source}" 2>/dev/null; then
      echo "::warning::disabling apt source $(basename "${source}") for this run" >&2
      sudo mv "${source}" "${source}.disabled"
    fi
  done
fi

# Rewrite the mirror list when the Azure mirror does not resolve.
if ! getent hosts azure.archive.ubuntu.com >/dev/null 2>&1; then
  echo "::warning::azure.archive.ubuntu.com does not resolve; using the fallback apt mirrors"
  trimmed="$(mktemp)"
  grep -v 'azure\.archive\.ubuntu\.com' "${MIRRORS_FILE}" >"${trimmed}" || true
  sudo cp "${trimmed}" "${MIRRORS_FILE}"
  rm -f "${trimmed}"
fi

# If the runner's resolver cannot see the Ubuntu archive at all, pin public-resolver answers.
for host in archive.ubuntu.com security.ubuntu.com; do
  if ! getent hosts "${host}" >/dev/null 2>&1; then
    ip="$(dig +short +time=3 +tries=2 @1.1.1.1 A "${host}" 2>/dev/null | grep -E '^[0-9.]+$' | head -1 || true)"
    if [[ -n "${ip}" ]]; then
      echo "::warning::${host} does not resolve on the runner; pinning it to ${ip} for this job"
      echo "${ip} ${host}" | sudo tee -a "${HOSTS_FILE}" >/dev/null
    fi
  fi
done

apt_opts=(-o Acquire::Retries=2 -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15)

diagnose() {
  echo "::error::apt could not install the requested packages: ${missing[*]}" >&2
  cat "${MIRRORS_FILE}" 2>/dev/null || true
  for host in archive.ubuntu.com security.ubuntu.com pypi.org; do
    getent hosts "${host}" || echo "${host} does not resolve"
  done
  { resolvectl status 2>/dev/null | head -20; } || true
  exit 1
}

timeout 90 sudo apt-get "${apt_opts[@]}" update || diagnose
timeout 150 sudo apt-get "${apt_opts[@]}" install -y -qq --no-install-recommends \
  "${missing_specs[@]}" || diagnose
