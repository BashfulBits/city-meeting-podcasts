# The runtime and dependencies are the same pinned Linux closure as the decision worker.
FROM python:3.12-bookworm@sha256:3c3ba8ad4c85eb63b7568f806434f14e33370056985da7fdf2673621cb1d7e93
WORKDIR /app

COPY constraints/decision-gpu.in constraints/decision-gpu.txt constraints/
RUN python -m pip install --no-cache-dir --only-binary=:all: \
    -r constraints/decision-gpu.in -c constraints/decision-gpu.txt

COPY pyproject.toml README.md ./
COPY citypods/ citypods/
COPY config/fla/ config/fla/
COPY config/gpu_profiles.json config/gpu_profiles.json
COPY scripts/download_glide_weights.py /app/scripts/download_glide_weights.py
COPY workers/decision-batch/cloud_batch.py workers/decision-batch/run_batch.py \
    workers/decision-batch/karpo_batch.py workers/decision-batch/karpo_cloud_batch.py \
    workers/decision-batch/warmup.py workers/decision-batch/
RUN python -m pip install --no-cache-dir --no-deps --no-build-isolation . && \
    python -m pip check

# The archive is verified before extraction; weights are never downloaded from the Hub at runtime.
RUN python -c 'import hashlib, urllib.request; \
    u="https://github.com/machinepulse-ai/karpo-decision/archive/6600011eb5cf46232d056ec0717dc726146d29de.tar.gz"; \
    d=urllib.request.urlopen(u, timeout=60).read(); \
    assert hashlib.sha256(d).hexdigest()=="ba81470579aaae548c579acc230542eaca3779b492d8e1db2ddfcc9b04bdefb4"; \
    open("/tmp/karpo.tar.gz", "wb").write(d)' && \
    mkdir -p /opt/karpo && tar -xzf /tmp/karpo.tar.gz -C /opt/karpo --strip-components=1 && \
    rm /tmp/karpo.tar.gz
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app:/app/workers/decision-batch:/opt/karpo/src HF_HUB_OFFLINE=1
RUN python -c 'import karpo_decision.decider, citypods.judging.karpo_stream, pybase64'

ENTRYPOINT ["python", "-c", "import json,os; from karpo_cloud_batch import _streaming_main; _streaming_main(json.loads(os.environ['CITYPODS_KARPO_DEPLOYMENT_PIN']))"]
