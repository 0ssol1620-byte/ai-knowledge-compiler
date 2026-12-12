# syntax=docker/dockerfile:1.7
ARG MODEL_REVISION=1111111111111111111111111111111111111111

FROM python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df AS local
# The pinned base digest predates the current bookworm-security point releases
# (zlib1g CVE-2026-85091, libzstd1 CVE-2026-124851, libpam-modules
# CVE-2025-6020), so upgrade installed packages too.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade --yes \
        -o Dpkg::Options::=--force-confold \
    && apt-get install --yes --no-install-recommends apt libpcre2-8-0 \
    && rm -rf /var/lib/apt/lists/*
ARG MODEL_REVISION
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PATH=/app/.venv/bin:$PATH UV_LINK_MODE=copy UV_NO_CACHE=1 \
    UV_NO_PROGRESS=1 UV_PYTHON_DOWNLOADS=never \
    MODEL_REVISION=${MODEL_REVISION} AKC_ADAPTER_MODE=mock ALLOW_INLINE_INPUT=true \
    KNOWLEDGE_BUNDLE_SCHEMA=/app/knowledge-bundle.schema.json \
    KNOWLEDGE_PIPELINE_SCHEMA=/app/knowledge-pipeline-result.schema.json
WORKDIR /app
COPY workers/gpu-common/pyproject.toml workers/gpu-common/uv.lock ./
RUN python -m pip install "uv==0.13.4" \
    && uv sync --locked --no-dev \
    && uv pip check --python /app/.venv/bin/python
COPY workers/gpu-common/runtime.py ./runtime.py
COPY workers/gpu-knowledge/qwen_adapter.py ./qwen_adapter.py
COPY workers/gpu-knowledge/handler.py ./handler.py
COPY packages/contracts/schemas/knowledge-bundle.schema.json ./knowledge-bundle.schema.json
COPY packages/contracts/schemas/knowledge-pipeline-result.schema.json ./knowledge-pipeline-result.schema.json
RUN useradd --system --uid 10001 --home /nonexistent --shell /usr/sbin/nologin akc
USER 10001
ENTRYPOINT ["python", "handler.py"]

FROM nvidia/cuda:13.5.0-cudnn-runtime-ubuntu24.04@sha256:0490edd1b0d88388497dfbe3762d0deab0ded3baf4828616636c17cbd44723e3 AS production
ARG MODEL_REVISION
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PATH=/app/.venv/bin:$PATH UV_LINK_MODE=copy UV_NO_CACHE=1 \
    UV_NO_PROGRESS=1 UV_PYTHON_DOWNLOADS=never \
    MODEL_REVISION=${MODEL_REVISION} AKC_ADAPTER_MODE=production \
    MODEL_ADAPTER_MODULE=qwen_adapter \
    KNOWLEDGE_BUNDLE_SCHEMA=/app/knowledge-bundle.schema.json \
    KNOWLEDGE_PIPELINE_SCHEMA=/app/knowledge-pipeline-result.schema.json
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-pip ca-certificates libglib2.0-0 libgl1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY workers/gpu-common/pyproject.toml workers/gpu-common/uv.lock ./
RUN python3 -m pip install --break-system-packages "uv==0.13.4" \
    && uv sync --locked --no-dev \
    && uv pip check --python /app/.venv/bin/python
COPY workers/gpu-common/runtime.py ./runtime.py
COPY workers/gpu-knowledge/qwen_adapter.py ./qwen_adapter.py
COPY workers/gpu-knowledge/handler.py ./handler.py
COPY packages/contracts/schemas/knowledge-bundle.schema.json ./knowledge-bundle.schema.json
COPY packages/contracts/schemas/knowledge-pipeline-result.schema.json ./knowledge-pipeline-result.schema.json
RUN useradd --system --uid 10001 --home /nonexistent --shell /usr/sbin/nologin akc \
    && chown -R 10001:10001 /app
USER 10001
ENTRYPOINT ["python", "handler.py"]
