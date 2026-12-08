# syntax=docker/dockerfile:1.7
FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72 AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_NO_PROGRESS=1

WORKDIR /build
COPY pyproject.toml uv.lock README.md ./
COPY packages ./packages
COPY services ./services
COPY workers ./workers
RUN python -m pip install "uv==0.13.4" \
    && python -m uv sync --locked --no-dev --no-editable \
    && python -m uv pip check --python /build/.venv/bin/python

FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72 AS runtime
# The pinned base digest predates the current bookworm-security point releases
# (zlib1g, libzstd1, libpam-modules), so upgrade installed packages before
# adding the runtime tooling.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade --yes \
        -o Dpkg::Options::=--force-confold \
    && apt-get install --yes --no-install-recommends apt libpcre2-8-0 \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall --yes --root-user-action ignore pip

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH=/app/.venv/bin:$PATH \
    AKC_DATA_DIR=/var/lib/akc

RUN groupadd --gid 10001 akc \
    && useradd --uid 10001 --gid akc --create-home --shell /usr/sbin/nologin akc \
    && install -d -o akc -g akc /app /var/lib/akc

WORKDIR /app
COPY --from=builder /build/.venv /app/.venv
COPY --chown=akc:akc alembic.ini ./
COPY --chown=akc:akc migrations ./migrations

USER 10001:10001
EXPOSE 8000
STOPSIGNAL SIGTERM
CMD ["python", "-m", "uvicorn", "akc_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
