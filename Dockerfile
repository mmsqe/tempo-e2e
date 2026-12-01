# Image for the anchoring replay (integration_tests.replay).
# Build context is the repo root with the contracts submodule checked out:
#   git submodule update --init contracts && docker build -t nvnm-replay .

# Builder and runtime must be the same CPython build on the same Debian release: the venv's bin/python is a
# symlink to /usr/local/bin/python3.14, which must exist at the same path in the runtime stage.
# BUILDER_IMAGE is the full (non-slim) variant: it ships git, which uv needs to clone tempo-py (a git
# dependency, commit pinned in uv.lock), and ca-certificates, so the builder runs no apt-get.
# 3.14: every compiled dependency in uv.lock (aiohttp, ckzg, cytoolz, bitarray, pyyaml, pydantic-core) ships a
# cp314 manylinux wheel; on 3.15 they build from source and pydantic-core needs a Rust toolchain.
ARG BUILDER_IMAGE=python:3.14.10-trixie@sha256:8a6b0a0ed63fb9d4ea59ee320591109f14205bbe7a787c51d9f72ad2a2f7e89c
ARG PYTHON_IMAGE=python:3.14.10-slim-trixie@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f
ARG UV_IMAGE=docker.io/astral/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d

# hadolint DL3006: the tag and digest are in the ARG values above, which hadolint does not expand.
# hadolint ignore=DL3006
FROM ${UV_IMAGE} AS uv

# hadolint ignore=DL3006
FROM ${BUILDER_IMAGE} AS builder

COPY --from=uv /uv /usr/local/bin/uv

# UV_PYTHON_DOWNLOADS=never: the venv must use the base image's interpreter, not a uv-managed one under
# /root/.local, which the runtime stage does not have.
# UV_LINK_MODE=copy: the cache is a separate mount, so hardlinks into it fail.
ENV UV_PYTHON=/usr/local/bin/python3.14 \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# --locked fails the build if uv.lock no longer matches pyproject.toml.
# The dev group is kept (uv sync's default): replay imports anchoring -> utils -> pytest.
# --no-install-project: the project has no build-system (uv.lock source = virtual), so nothing is installed for it.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --locked --no-install-project


# hadolint ignore=DL3006
FROM ${PYTHON_IMAGE} AS runtime

ARG VCS_REF=unknown
LABEL org.opencontainers.image.title="nvnm-replay" \
      org.opencontainers.image.description="L2 -> L1 anchoring replay (integration_tests.replay)" \
      org.opencontainers.image.source="https://github.com/NVNM-Chain/nvnm-next-e2e" \
      org.opencontainers.image.revision="${VCS_REF}"

# tini as PID 1: python as PID 1 ignores SIGTERM (no handler installed), so a pod delete would wait out
# terminationGracePeriodSeconds; tini also reaps the replay's multiprocessing workers.
# tini=0.19.0-3+b8 is trixie's (madison: stable, amd64 and arm64); written as a literal so IaC scanners see
# the pin. apt-get fails with "Version ... was not found" once Debian supersedes it; bump it then.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini=0.19.0-3+b8 \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 replay \
 && useradd --system --uid 10001 --gid replay --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin replay

WORKDIR /app

# Code and venv stay root-owned and read-only to uid 10001.
COPY --from=builder /app/.venv /app/.venv
COPY integration_tests/ /app/integration_tests/
# anchoring.py raises at import if contracts/layout/ is missing; COPY fails the build first when the
# submodule is not checked out.
COPY contracts/layout/ /app/contracts/layout/

# Precompiled here because the code dir is not writable at runtime and PYTHONDONTWRITEBYTECODE is set.
# tempo_vs_export.reader_code() runs `forge build` only when this artifact is missing; the image has no forge.
RUN /app/.venv/bin/python -m compileall -q /app/integration_tests \
 && test -s /app/integration_tests/reader/out/Reader.sol/Reader.json \
 && test -s /app/contracts/layout/deployment.json

# PYTHONPATH=/app: `python -m integration_tests.replay` resolves the package from any workingDir.
# VCS_REF: replay prints it at start, so a pod's log names the commit it runs.
ENV PATH=/app/.venv/bin:${PATH} \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    VCS_REF=${VCS_REF}

USER 10001:10001

ENTRYPOINT ["/usr/bin/tini", "--", "python", "-m", "integration_tests.replay"]
CMD ["--help"]
