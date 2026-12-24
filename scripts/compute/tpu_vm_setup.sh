#!/usr/bin/env bash
# One-time setup of a fresh TPU v5e VM (review/72 §14.3 "VM dependency pin").
# Run by `gcp_tpu.py provision`; safe to run again.
#   usage: tpu_vm_setup.sh SOURCE_TARBALL REPO_DIR
set -euo pipefail

SOURCE_TARBALL=$1
REPO_DIR=$2
WHISPER_JAX_REPO=https://github.com/engineerbharath12/whisper-tpu-google
# Reviewed commit. Git verifies the content against this hash; setup.py is never run.
WHISPER_JAX_COMMIT=e2bf707deb8c54af1ed8f17238142aadd3cfb2a3

sudo apt-get update -qq >/dev/null
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ffmpeg git python3.11 python3.11-venv >/dev/null

/usr/bin/python3.11 -m venv "$HOME/venv"
pip() { "$HOME/venv/bin/pip" -q "$@"; }
pip install -U pip
pip install "jax[tpu]==0.7.2" -f https://storage.googleapis.com/jax-releases/libtpu_releases.html
pip install torch==2.8.0 --index-url https://download.pytorch.org/whl/cpu
pip install "flax==0.12.0" "transformers==4.57.0" "librosa==0.11.0" "cached-property==2.0.1" \
    pyyaml huggingface_hub faster-whisper numba absl-py boto3 onnx scipy

mkdir -p "$REPO_DIR"
tar -xzf "$SOURCE_TARBALL" -C "$REPO_DIR"
pip install "$REPO_DIR[storage,diarize]"

fetch=$(mktemp -d)
git -C "$fetch" init -q
git -C "$fetch" fetch -q --depth 1 "$WHISPER_JAX_REPO" "$WHISPER_JAX_COMMIT"
git -C "$fetch" checkout -q FETCH_HEAD -- whisper_jax config.yml LICENSE
rm -rf "$HOME/wj"
mkdir -p "$HOME/wj"
cp -R "$fetch/whisper_jax" "$fetch/config.yml" "$fetch/LICENSE" "$HOME/wj/"
rm -rf "$fetch"

cd "$REPO_DIR"
PYTHONPATH="$HOME/wj" "$HOME/venv/bin/python" -c \
    'import jax, whisper_jax, citypods; d = jax.devices("tpu"); print("[gcp-tpu] ready:", d)'
