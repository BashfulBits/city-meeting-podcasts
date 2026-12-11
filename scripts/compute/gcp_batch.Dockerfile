# GPU image for the gcp-batch pull worker (review/67). Same pinned constraints as the Modal worker;
# the CUDA libraries ctranslate2 needs come from NVIDIA's pinned wheels. config/ is baked in, so a
# site_config.yml change needs a rebuild.
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
# The GPU driver is mounted by the host; these tell the container runtime to expose it.
ENV NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=compute,utility \
    LD_LIBRARY_PATH=/usr/local/lib/python3.12/site-packages/nvidia/cublas/lib:/usr/local/lib/python3.12/site-packages/nvidia/cudnn/lib \
    PYTHONPATH=/app

WORKDIR /app
COPY pyproject.toml README.md ./
COPY constraints ./constraints
COPY citypods ./citypods
RUN pip install --no-cache-dir -e '.[storage,asr-transcribe]' nvidia-cublas-cu12 nvidia-cudnn-cu12 \
    -c constraints/asr.txt

# Bake the pinned model so a task starts without a download.
ENV ASR_MODEL_PATH=/opt/models/faster-whisper-large-v3-turbo
RUN python -c "import os; from huggingface_hub import snapshot_download; from citypods.asr import HF_PREFERRED, HF_PREFERRED_REVISION; snapshot_download(HF_PREFERRED, revision=HF_PREFERRED_REVISION, local_dir=os.environ['ASR_MODEL_PATH'])"

COPY config ./config
COPY scripts/compute ./scripts/compute

CMD ["python", "-m", "scripts.compute.gcp_batch_app"]
