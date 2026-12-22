#!/usr/bin/env bash
# Source this helper to load the single pinned FFmpeg bundle identity (constraints/ffmpeg.env).
# It exports FFMPEG_VERSION, FFMPEG_BUNDLE_VERSION, FFMPEG_SHA256, and the B2-backed FFMPEG_URL
# derived from FFMPEG_BUNDLE_VERSION (falling back to FFMPEG_VERSION when unset) plus
# B2_PUBLIC_BASE_URL (the caller must supply that secret in its step env).
#
# Usage (from the repo root):
#   . scripts/ci/ffmpeg_pin.sh
#   python scripts/install_static_ffmpeg.py --url "${FFMPEG_URL}" --sha256 "${FFMPEG_SHA256}" ...

FFMPEG_PIN_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
set -a
# shellcheck disable=SC1091
. "${FFMPEG_PIN_ROOT}/constraints/ffmpeg.env"
set +a
: "${B2_PUBLIC_BASE_URL:?B2_PUBLIC_BASE_URL must be set before sourcing ffmpeg_pin.sh}"
: "${FFMPEG_VERSION:?FFMPEG_VERSION is missing from constraints/ffmpeg.env}"
: "${FFMPEG_SHA256:?FFMPEG_SHA256 is missing from constraints/ffmpeg.env}"
FFMPEG_BUNDLE_VERSION="${FFMPEG_BUNDLE_VERSION:-${FFMPEG_VERSION}}"
FFMPEG_URL="${B2_PUBLIC_BASE_URL}/deps/ffmpeg/${FFMPEG_BUNDLE_VERSION}/ffmpeg-${FFMPEG_BUNDLE_VERSION}-linux64-static-bundled.tar.xz"
export FFMPEG_VERSION FFMPEG_BUNDLE_VERSION FFMPEG_SHA256 FFMPEG_URL
