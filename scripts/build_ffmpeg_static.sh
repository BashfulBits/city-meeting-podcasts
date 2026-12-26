#!/usr/bin/env bash
# Build a static ffmpeg/ffprobe from the official upstream source (github.com/FFmpeg/FFmpeg),
# not a third-party redistributor -- see review/22 and CHANGELOG.md for why: both prior pins
# (BtbN/FFmpeg-Builds' dated release tags, then johnvansickle.com) turned out to be unreliable
# hosts, and re-pinning to yet another mirror only moves the same problem. Building from the
# canonical source removes that dependency entirely; the resulting archive is meant to be
# vendored into B2 once per version via vendor_pinned_binary.py --local-file, not fetched by this
# script's caller on every run.
#
# LGPL only -- no --enable-gpl, ever. That keeps the binary under LGPLv2.1+ (no GPLv3 distribution
# notice/source-offer obligations for the published Docker image) while still covering decode
# broadly: FFmpeg's own native decoders (h264, hevc, vp8/vp9, av1, aac, mp3, opus, vorbis, ac3,
# flac, ...) are compiled in by default with a plain `./configure`, no external library needed.
# The four external libraries below are enabled purely to widen/improve *decode* coverage for
# codecs providers might serve (we don't control Granicus/Swagit/CivicPlus's encoding) and are
# all permissively licensed (BSD/LGPL, not GPL), so enabling them never requires --enable-gpl:
#   - libopus    (BSD)  -- better Opus decode/encode than FFmpeg's native decoder
#   - libvpx     (BSD)  -- VP8/VP9
#   - libdav1d   (BSD)  -- AV1 (FFmpeg's native AV1 decoder exists but dav1d is the reference one)
#   - libmp3lame (LGPL) -- real MP3 *encode* (decode is already native), built from the pinned
#                          FLAME commit (constraints/ffmpeg.env FLAME_COMMIT) rather than the
#                          system libmp3lame-dev package. FLAME is LAME plus Forecast's
#                          podcast-tuned CBR encoder; scripts/patches/ffmpeg-libmp3lame-flame.patch
#                          sizes ffmpeg's flush buffer for FLAME and adds the opt-in `-flame`
#                          encoder flag used by the chaptered-MP3 pre-validation switch.
#                          FLAME is compiled with Clang: its portable x86 vector quantizer
#                          path is gated on __clang__, so a GCC x86 build silently falls back
#                          to scalar rounding and makes different rate-distortion choices.
#
# citypods' own encode usage (media.py) is `-c:a aac` and `-c:a flac` -- both native to FFmpeg,
# no external library at all. Adding a new *encode* codec to citypods means adding a line to
# ENABLED_EXTERNAL_LIBS below, which is a normal, reviewable diff in this file -- that's the
# "register the dependency" contract for this build:
#   * the matching `-dev` apt package goes into constraints/ubuntu-noble-apt.txt (pinned and
#     Renovate-tracked);
#   * the runtime shared-library closure is derived automatically from ldd below, so adding an
#     external library never needs a separate hand-maintained runtime package list.
#
# Runtime libraries are bundled in the archive under lib/ with an $ORIGIN-relative RPATH
# (`$ORIGIN/../lib` on bin/ffmpeg and bin/ffprobe, `$ORIGIN` on each bundled library), so consumers
# need no apt FFmpeg runtime packages at all. glibc/loader libraries stay host-provided (the
# noble ABI contract in review/22). Third-party copyright notices for bundled libraries are
# included under licenses/.
#
# Usage:
#   scripts/build_ffmpeg_static.sh <ffmpeg-version e.g. 7.1.5> <output tar.xz path> [bundle-version]
#
# <bundle-version> names the archive's package directory and defaults to <ffmpeg-version>. Pass a
# distinct value (e.g. 7.1.6-flame1) to build a FLAME-enabled bundle without colliding with the
# existing upstream bundle identity in B2.
#
# Must run on a Debian/Ubuntu host (uses apt-get) with build tools available; ~15-30 minutes.

set -euo pipefail

VERSION="${1:?usage: build_ffmpeg_static.sh <ffmpeg-version> <output-path> [bundle-version]}"
OUTPUT_PATH="${2:?usage: build_ffmpeg_static.sh <ffmpeg-version> <output-path> [bundle-version]}"
BUNDLE_VERSION="${3:-$VERSION}"
GIT_TAG="n${VERSION}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
APT_PIN_HELPER="${REPO_ROOT}/scripts/ci/apt_pinned.sh"

# FLAME's commit pin lives beside the FFmpeg bundle pin in constraints/ffmpeg.env (the single
# source of truth for the bundle recipe, and part of every workflow cache key).
# shellcheck disable=SC1091
. "${REPO_ROOT}/constraints/ffmpeg.env"
FLAME_COMMIT="${FLAME_COMMIT:?FLAME_COMMIT missing from constraints/ffmpeg.env}"
FLAME_REPO="${FLAME_REPO:?FLAME_REPO missing from constraints/ffmpeg.env}"
FFMPEG_PATCH="${REPO_ROOT}/scripts/patches/ffmpeg-libmp3lame-flame.patch"
# FLAME selects its portable vector quantizer only under Clang on little-endian x86. Keeping
# this separate from FFmpeg's GCC build lets the quantizer use the intended vector path.
FLAME_CC="${FLAME_CC:-clang}"

# The dependency declaration referenced above: edit this list (and add the matching pinned apt
# packages) to change what's built in. Every entry here must be permissively licensed (not GPL).
ENABLED_EXTERNAL_LIBS=(libopus libvpx libdav1d libmp3lame)
BUILD_PACKAGES=(
  build-essential clang yasm nasm pkg-config git git-man ca-certificates zlib1g-dev
  libgnutls28-dev libopus-dev libvpx-dev libdav1d-dev patchelf
)

# glibc and the dynamic loader stay host-provided; everything else resolved by ldd is bundled.
SYSTEM_LIB_RE='^(linux-vdso\.so\.[0-9]+|ld-linux-x86-64\.so\.[0-9]+|libc\.so\.[0-9]+|libm\.so\.[0-9]+|libpthread\.so\.[0-9]+|libdl\.so\.[0-9]+|librt\.so\.[0-9]+|libresolv\.so\.[0-9]+|libutil\.so\.[0-9]+|libanl\.so\.[0-9]+)$'

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

echo "== Installing build dependencies (pinned) =="
export DEBIAN_FRONTEND=noninteractive
SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"
BUILD_SPEC_OUTPUT="$(bash "${APT_PIN_HELPER}" "${BUILD_PACKAGES[@]}")"
BUILD_SPECS=()
while IFS= read -r spec; do
  [[ -n "${spec}" ]] && BUILD_SPECS+=("$spec")
done <<< "${BUILD_SPEC_OUTPUT}"
[[ ${#BUILD_SPECS[@]} -eq ${#BUILD_PACKAGES[@]} ]] || {
  echo "::error::apt pin resolution returned an unexpected package count" >&2
  exit 1
}
$SUDO apt-get update -qq
$SUDO apt-get install -y --allow-downgrades --no-install-recommends "${BUILD_SPECS[@]}"

command -v "${FLAME_CC}" >/dev/null || {
  echo "::error::FLAME compiler '${FLAME_CC}' is not installed" >&2
  exit 1
}
echo "== Building pinned FLAME libmp3lame ${FLAME_COMMIT:0:12} with ${FLAME_CC} =="
"${FLAME_CC}" --version | head -1
git init --quiet "${WORK_DIR}/flame-src"
git -C "${WORK_DIR}/flame-src" remote add origin "${FLAME_REPO}"
git -C "${WORK_DIR}/flame-src" fetch --quiet --depth 1 origin "${FLAME_COMMIT}"
git -C "${WORK_DIR}/flame-src" checkout --quiet --detach FETCH_HEAD
actual_flame_commit="$(git -C "${WORK_DIR}/flame-src" rev-parse HEAD)"
if [[ "${actual_flame_commit}" != "${FLAME_COMMIT}" ]]; then
  echo "::error::FLAME checkout is ${actual_flame_commit}, expected ${FLAME_COMMIT}" >&2
  exit 1
fi
(
  cd "${WORK_DIR}/flame-src/lame"
  CC="${FLAME_CC}" sh configure \
    --prefix="${WORK_DIR}/flame" \
    --disable-shared --enable-static --disable-frontend --disable-decoder \
    --disable-dependency-tracking
  make -j"$(nproc)"
  make install
)
FLAME_PREFIX="${WORK_DIR}/flame"
test -f "${FLAME_PREFIX}/include/lame/lame.h"
test -f "${FLAME_PREFIX}/lib/libmp3lame.a"

# A successful compile is not enough: GCC on x86_64 skips FLAME's __clang__-gated vector
# quantizer and silently uses the scalar fallback. Preprocess the real quantizer translation
# unit with the configured build headers and fail if the vector path was not selected.
echo "== Checking FLAME vector quantizer path =="
FLAME_MACROS="$("${FLAME_CC}" -E -dM -DHAVE_CONFIG_H \
  -I"${WORK_DIR}/flame-src/lame" \
  -I"${WORK_DIR}/flame-src/lame/include" \
  -I"${WORK_DIR}/flame-src/lame/libmp3lame" \
  "${WORK_DIR}/flame-src/lame/libmp3lame/quantize.c")"
if ! grep -qxF '#define FQ_NEON 1' <<< "${FLAME_MACROS}"; then
  echo "::error::FLAME vector quantizer path is NOT active with '${FLAME_CC}' (FQ_NEON is undefined); expected Clang on x86_64 or NEON on arm64" >&2
  exit 1
fi
echo "FLAME vector quantizer path check passed: FQ_NEON=1"
FLAME_PATH_STATUS="FQ_NEON=1 (vector path checked at build time)"

echo "== Cloning FFmpeg ${GIT_TAG} =="
git clone --branch "$GIT_TAG" --depth 1 https://github.com/FFmpeg/FFmpeg.git "$WORK_DIR/ffmpeg-src"
cd "$WORK_DIR/ffmpeg-src"

echo "== Applying FLAME flush-buffer and opt-in patch =="
git apply --check "${FFMPEG_PATCH}"
git apply "${FFMPEG_PATCH}"

# CI runners (actions/setup-python in particular) can point PKG_CONFIG_PATH at a
# toolchain-specific directory; pkg-config still falls back to its compiled-in default search
# path, but make the actual apt package install location explicit so this doesn't depend on that.
export PKG_CONFIG_PATH="/usr/lib/x86_64-linux-gnu/pkgconfig:/usr/lib/pkgconfig:/usr/share/pkgconfig:${PKG_CONFIG_PATH:-}"
echo "== pkg-config sanity check =="
pkg-config --exists gnutls && echo "gnutls: found ($(pkg-config --modversion gnutls))" || {
  echo "gnutls: NOT found by pkg-config"
  echo "PKG_CONFIG_PATH=$PKG_CONFIG_PATH"
  find / -xdev -name 'gnutls.pc' 2>/dev/null || true
}

CONFIGURE_ARGS=(
  --enable-static
  --disable-shared
  --disable-doc
  --disable-debug
  --disable-ffplay
  # Link the pinned FLAME static libmp3lame instead of an apt libmp3lame-dev install.
  --extra-cflags="-I${FLAME_PREFIX}/include"
  --extra-ldflags="-L${FLAME_PREFIX}/lib"
  # get_or_fetch() (media.py) feeds ffmpeg remote URLs directly via -i with an
  # http,https,tcp,tls protocol whitelist -- network protocol support (and TLS for https) is
  # load-bearing, not optional. GnuTLS, not OpenSSL: FFmpeg's configure requires
  # --enable-version3 (LGPLv3+, not the LGPLv2.1+ this script packages) to link OpenSSL >=3.0,
  # which is what Debian/Ubuntu ship -- GnuTLS's core library is LGPLv2.1+, no version bump needed.
  --enable-gnutls
)
for lib in "${ENABLED_EXTERNAL_LIBS[@]}"; do
  CONFIGURE_ARGS+=("--enable-${lib}")
done

echo "== Configuring (LGPL only -- no --enable-gpl) =="
./configure "${CONFIGURE_ARGS[@]}"

echo "== Building (this is the slow part) =="
make -j"$(nproc)"

echo "== Bundling runtime shared libraries =="
PACKAGE_NAME="ffmpeg-${BUNDLE_VERSION}-linux64-static"
PACKAGE_DIR="$WORK_DIR/${PACKAGE_NAME}"
mkdir -p "$PACKAGE_DIR/bin" "$PACKAGE_DIR/lib" "$PACKAGE_DIR/licenses"
cp ffmpeg "$PACKAGE_DIR/bin/ffmpeg"
cp ffprobe "$PACKAGE_DIR/bin/ffprobe"
# install_static_ffmpeg.py matches this by basename ("LICENSE.txt"), not path.
cp COPYING.LGPLv2.1 "$PACKAGE_DIR/LICENSE.txt"
# FLAME is LGPLv2+ and statically linked into ffmpeg; ship its licence and exact source pin.
cp "${WORK_DIR}/flame-src/COPYING" "${PACKAGE_DIR}/licenses/flame.txt"
{
  echo "FLAME source: https://github.com/marcoarment/flame commit ${FLAME_COMMIT}"
  echo "FLAME compiler: ${FLAME_CC} ($("${FLAME_CC}" --version | head -1))"
  echo "FLAME quantizer path: ${FLAME_PATH_STATUS}"
  echo "citypods ffmpeg patch: scripts/patches/ffmpeg-libmp3lame-flame.patch"
} > "${PACKAGE_DIR}/licenses/flame-source.txt"

for binary in ffmpeg ffprobe; do
  while IFS= read -r resolved; do
    [[ -n "${resolved}" ]] || continue
    base="$(basename "${resolved}")"
    if [[ "${base}" =~ ${SYSTEM_LIB_RE} ]]; then
      continue
    fi
    if [[ ! -f "${PACKAGE_DIR}/lib/${base}" ]]; then
      cp -L "${resolved}" "${PACKAGE_DIR}/lib/${base}"
      chmod 0644 "${PACKAGE_DIR}/lib/${base}"
    fi
    owner="$(dpkg-query -S "$(readlink -f "${resolved}")" 2>/dev/null | head -1 | cut -d: -f1 || true)"
    if [[ -n "${owner}" && -f "/usr/share/doc/${owner}/copyright" ]]; then
      license_target="${PACKAGE_DIR}/licenses/${owner}.txt"
      if [[ ! -f "${license_target}" ]]; then
        cp "/usr/share/doc/${owner}/copyright" "${license_target}"
      fi
    fi
  done < <(ldd "${binary}" | awk '$2 == "=>" && $3 ~ /^\// {print $3}' | sort -u)
done

echo '== Patching $ORIGIN-relative RPATHs =='
patchelf --force-rpath --set-rpath '$ORIGIN/../lib' \
  "${PACKAGE_DIR}/bin/ffmpeg" "${PACKAGE_DIR}/bin/ffprobe"
for lib in "${PACKAGE_DIR}"/lib/*.so*; do
  [[ -e "${lib}" ]] || continue
  patchelf --force-rpath --set-rpath '$ORIGIN' "${lib}"
done

echo "== Verifying bundled runtime closure =="
PACKAGE_REAL="$(cd "${PACKAGE_DIR}" && pwd)"
for binary in "${PACKAGE_DIR}/bin/ffmpeg" "${PACKAGE_DIR}/bin/ffprobe"; do
  if ldd "${binary}" | grep -q 'not found'; then
    echo "::error::${binary##*/} has unresolved shared libraries" >&2
    ldd "${binary}" >&2
    exit 1
  fi
  while IFS= read -r resolved; do
    [[ -n "${resolved}" ]] || continue
    base="$(basename "${resolved}")"
    if [[ "${base}" =~ ${SYSTEM_LIB_RE} ]]; then
      continue
    fi
    resolved_real="$(readlink -f "${resolved}")"
    case "${resolved_real}" in
      "${PACKAGE_REAL}/lib/"*) ;;
      *)
        echo "::error::${binary##*/} loads ${base} outside bundled lib/: ${resolved}" >&2
        exit 1
        ;;
    esac
  done < <(ldd "${binary}" | awk '$2 == "=>" && $3 ~ /^\// {print $3}')
done

echo "== Smoke-testing packaged binaries =="
env -u LD_LIBRARY_PATH "${PACKAGE_DIR}/bin/ffmpeg" -version
env -u LD_LIBRARY_PATH "${PACKAGE_DIR}/bin/ffmpeg" -hide_banner -encoders \
  > "${WORK_DIR}/smoke-encoders.txt"
grep -q libmp3lame "${WORK_DIR}/smoke-encoders.txt"
env -u LD_LIBRARY_PATH "${PACKAGE_DIR}/bin/ffmpeg" -hide_banner -h encoder=libmp3lame \
  > "${WORK_DIR}/smoke-encoder-help.txt"
grep -q -- '-flame' "${WORK_DIR}/smoke-encoder-help.txt"
# Issue #7 repro: 44.1 kHz stereo CBR at 128 kbps exceeds ffmpeg's old 21 KB flush buffer.
# This must finish with -flame 1 (FLAME path) and with -flame 0 (stock-LAME path).
for flame_flag in 0 1; do
  smoke_mp3="${WORK_DIR}/smoke-flame-${flame_flag}.mp3"
  env -u LD_LIBRARY_PATH "${PACKAGE_DIR}/bin/ffmpeg" -nostdin -hide_banner -loglevel error \
    -f lavfi -i anullsrc=r=44100:cl=stereo -t 5 -c:a libmp3lame -b:a 128k \
    -flame "${flame_flag}" "${smoke_mp3}"
  test -s "${smoke_mp3}"
done
env -u LD_LIBRARY_PATH "${PACKAGE_DIR}/bin/ffprobe" -version

echo "== Packaging =="
mkdir -p "$(dirname "$OUTPUT_PATH")"
tar -C "$WORK_DIR" -cJf "$OUTPUT_PATH" "${PACKAGE_NAME}"
echo "== Wrote $OUTPUT_PATH =="
