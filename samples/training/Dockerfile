# Training image for samples/training/rayjob.yaml.tmpl. Build from the repository root:
#   az acr build --registry <acr> --platform linux/amd64 -f samples/training/Dockerfile -t ai-platform/training:<tag> .
# The base digest must match config/versions.json trainingBaseImage (enforced by tests).
ARG BASE_IMAGE=mcr.microsoft.com/aks/ai-runtime/ray@sha256:34af29dc0eeccb05269241c1753c48d4aa41eb5d5f67e9865c550e2a6c1889bc
FROM ${BASE_IMAGE}

ARG PIP_INDEX_URL=https://pypi.org/simple

USER root
COPY samples/training/requirements.txt /tmp/requirements.txt
RUN PIP_INDEX_URL="${PIP_INDEX_URL}" pip install --no-cache-dir --only-binary=:all: -r /tmp/requirements.txt \
    && pip check \
    && rm /tmp/requirements.txt

COPY samples/common/ /opt/ai-platform/samples/common/
COPY samples/training/ /opt/ai-platform/samples/training/

ENV PYTHONPATH=/opt/ai-platform \
    PYTHONDONTWRITEBYTECODE=1 \
    HF_HOME=/tmp/ai-platform/hf \
    HF_HUB_DISABLE_TELEMETRY=1 \
    RAY_TRAIN_V2_ENABLED=0

WORKDIR /opt/ai-platform
USER 65532:65532
