# Inference image shared by samples/evaluation (merge, evaluate, export) and samples/serving (Ray Serve LLM).
# Build from the repository root:
#   az acr build --registry <acr> --platform linux/amd64 -f samples/serving/Dockerfile -t ai-platform/inference:<tag> .
# The base digest must match config/versions.json servingBaseImage (enforced by tests).
ARG BASE_IMAGE=mcr.microsoft.com/aks/ai-runtime/ray@sha256:34af29dc0eeccb05269241c1753c48d4aa41eb5d5f67e9865c550e2a6c1889bc
FROM ${BASE_IMAGE}

ARG PIP_INDEX_URL=https://pypi.org/simple

USER root
COPY samples/serving/requirements.txt /tmp/requirements.txt
RUN PIP_INDEX_URL="${PIP_INDEX_URL}" pip install --no-cache-dir --only-binary=:all: -r /tmp/requirements.txt \
    && pip check \
    && rm /tmp/requirements.txt \
    && mkdir -p /tmp/ai-platform \
    && chown 65532:65532 /tmp/ai-platform

COPY samples/common/ /opt/ai-platform/samples/common/
COPY samples/evaluation/ /opt/ai-platform/samples/evaluation/
COPY samples/serving/ /opt/ai-platform/samples/serving/

# HOME points at the work volume so vLLM, Triton and torch compile caches land on the pod's emptyDir instead of the
# container filesystem. vLLM runs inside Ray tasks, so its engine uses spawn.
ENV PYTHONPATH=/opt/ai-platform \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp/ai-platform \
    HF_HOME=/tmp/ai-platform/hf \
    HF_HUB_DISABLE_TELEMETRY=1 \
    VLLM_NO_USAGE_STATS=1 \
    VLLM_DO_NOT_TRACK=1 \
    VLLM_WORKER_MULTIPROC_METHOD=spawn

WORKDIR /opt/ai-platform
USER 65532:65532
