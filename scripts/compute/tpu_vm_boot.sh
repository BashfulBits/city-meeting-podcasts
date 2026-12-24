#!/usr/bin/env bash
# Startup script of a dispatcher-created TPU VM (review/72 §16). `tpu_dispatch.py` writes this run's
# settings in below the first line. It installs the dispatching commit, runs the worker until there
# is nothing left to do, and always deletes its own VM, whatever happened.
set -euo pipefail

: "${CITYPODS_SHA:?}" "${CITYPODS_REPO_URL:?}" "${CITYPODS_TPU_RUN_ID:?}"
: "${CITYPODS_TPU_VM_NAME:?}" "${CITYPODS_TPU_ZONE:?}" "${CITYPODS_GCP_PROJECT:?}"
: "${CITYPODS_TPU_DEADLINE:?}"

export HOME=/opt/citypods
export PATH="$PATH:/snap/bin"
mkdir -p "$HOME"
LOG=/var/log/citypods-boot.log
exec > >(tee -a "$LOG") 2>&1

finish() {
    status=$?
    if [ "$status" -ne 0 ]; then
        # The disk goes with the VM; keep the end of the log. Nothing here prints a secret.
        gcloud logging write citypods-tpu-boot \
            "$CITYPODS_TPU_RUN_ID exit $status: $(tail -c 20000 "$LOG")" \
            --project="$CITYPODS_GCP_PROJECT" --severity=ERROR || true
    fi
    for attempt in 1 2 3 4 5; do
        gcloud compute tpus tpu-vm delete "$CITYPODS_TPU_VM_NAME" --zone="$CITYPODS_TPU_ZONE" \
            --project="$CITYPODS_GCP_PROJECT" --quiet --async && return
        sleep $((attempt * 30))
    done
}
trap finish EXIT

# A fresh image may still be holding the apt lock.
for _ in $(seq 60); do
    fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1 || break
    sleep 5
done
apt-get update -qq >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git >/dev/null

checkout=$HOME/checkout
rm -rf "$checkout"
git init -q "$checkout"
git -C "$checkout" fetch -q --depth 1 "$CITYPODS_REPO_URL" "$CITYPODS_SHA"
git -C "$checkout" checkout -q FETCH_HEAD

export CITYPODS_REPO_DIR=$HOME/city-meeting-podcasts
rm -rf "$CITYPODS_REPO_DIR"
tar -C "$checkout" -czf "$HOME/src.tar.gz" citypods scripts config pyproject.toml README.md
bash "$checkout/scripts/compute/tpu_vm_setup.sh" "$HOME/src.tar.gz" "$CITYPODS_REPO_DIR"

cd "$CITYPODS_REPO_DIR"
PYTHONPATH="$HOME/wj" "$HOME/venv/bin/python" -m scripts.compute.tpu_vm_agent
