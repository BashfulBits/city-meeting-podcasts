# syntax=docker/dockerfile:1.7

# Ubuntu 24.04 (noble) -- deliberately NOT the official python:3.12-slim (Debian bookworm) image.
# ffmpeg/ffprobe are self-built (scripts/build_ffmpeg_static.sh) on GH Actions' pinned ubuntu-24.04
# (noble) with the runtime shared-library closure bundled under lib/ and an $ORIGIN-relative
# RPATH. glibc stays host-provided, so the base image still has to match the build host's noble
# ABI rather than Debian bookworm. Apt packages here are pinned via
# constraints/ubuntu-noble-apt.txt (Renovate-tracked); no apt FFmpeg runtime libraries are needed.
# Digest resolved from a real audio-runner-image.yml dispatch's build provenance (run 30064762550)
# -- Docker Hub isn't reachable from the sandbox this was authored in to look it up ahead of time.
FROM ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90

ARG FFMPEG_URL
ARG FFMPEG_SHA256

ENV PATH="/opt/citypods-ffmpeg/bin:${PATH}" \
    PYTHONPATH="/workspace" \
    PYTHONUNBUFFERED="1" \
    PIP_NO_CACHE_DIR="1" \
    DEBIAN_FRONTEND="noninteractive"

# install_static_ffmpeg.py imports scripts._pinned_fetch as a sibling module (it derives its repo
# root as its own parent's parent, then imports `scripts.*` from there) -- copy the whole
# directory, not just the one file, so that import resolves inside the image the same way it does
# when this script runs from a real checkout (e.g. the GH Actions host path).
COPY scripts /opt/citypods-src/scripts
COPY constraints/ubuntu-noble-apt.txt /opt/citypods-src/constraints/ubuntu-noble-apt.txt

# python3.12 (noble's default python3), python-is-python3 (so `python` resolves, matching the
# ENTRYPOINT below), ca-certificates for FFmpeg's GnuTLS trust store, and the OCR host tools --
# every package pinned through constraints/ubuntu-noble-apt.txt (Renovate-tracked).
RUN set -eu; \
    apt-get update; \
    bash /opt/citypods-src/scripts/ci/apt_pinned.sh \
      python3.12 python3-pip python-is-python3 ca-certificates poppler-utils tesseract-ocr \
      > /tmp/apt-packages.txt; \
    xargs apt-get install -y --no-install-recommends < /tmp/apt-packages.txt; \
    rm -rf /var/lib/apt/lists/* /tmp/apt-packages.txt

RUN python /opt/citypods-src/scripts/install_static_ffmpeg.py \
      --url "${FFMPEG_URL}" \
      --sha256 "${FFMPEG_SHA256}" \
      --install-dir /opt/citypods-ffmpeg \
    && ffmpeg -version \
    && ffmpeg -hide_banner -encoders | grep -q libmp3lame \
    && ffprobe -version \
    && if ldd /opt/citypods-ffmpeg/bin/ffmpeg | grep -q 'not found'; then \
         ldd /opt/citypods-ffmpeg/bin/ffmpeg >&2; exit 1; \
       fi \
    && pdftocairo -v \
    && tesseract --version

# Install the audio lane's Python dependencies into the image. At runtime /workspace is the current
# checkout and PYTHONPATH points there, so application code comes from the exact workflow SHA while
# dependency and native-tool setup comes from this prebuilt runtime.
COPY pyproject.toml README.md /opt/citypods-src/
COPY constraints /opt/citypods-src/constraints
COPY citypods /opt/citypods-src/citypods
# Pin transitive deps to the compiled version-pinned constraints (review/22). A future
# hardening step can switch to a hash-verified install here (see constraints/README.md).
# --break-system-packages: Ubuntu's system python3-pip refuses a bare `pip install` (PEP 668) --
# fine here, this image has no other Python workload to protect from an unmanaged pip install.
RUN pip install --no-cache-dir --break-system-packages \
      -c /opt/citypods-src/constraints/prod.txt "/opt/citypods-src[storage]"

WORKDIR /workspace
ENTRYPOINT ["python", "-m", "citypods.cli"]
