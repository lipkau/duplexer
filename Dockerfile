# Stage 1: Runtime image (the only published image)
FROM python:3.15-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd AS runtime

# OCI image labels
LABEL org.opencontainers.image.title="Duplexer" \
  org.opencontainers.image.description="PDF interleaving service for manual duplex scanning" \
  org.opencontainers.image.url="https://github.com/lipkau/duplexer" \
  org.opencontainers.image.source="https://github.com/lipkau/duplexer" \
  org.opencontainers.image.documentation="https://github.com/lipkau/duplexer/blob/main/README.md" \
  org.opencontainers.image.licenses="MIT" \
  org.opencontainers.image.vendor="Oliver Lipkau"

# Python environment configuration
ENV PYTHONUNBUFFERED=1 \
  PYTHONDONTWRITEBYTECODE=1 \
  PIP_NO_CACHE_DIR=1 \
  PIP_DISABLE_PIP_VERSION_CHECK=1

# The release this image is built for, such as v1.2.3. CI plans it before the release tag
# exists; without it, --version reports 0.0.0+unknown.
ARG VERSION=

# Install the package into site-packages from a bind mount of the build context, so no copy of
# the sources stays in the image. `rw` lets setuptools write its build files; they are discarded.
# The runtime dependencies come only from the hashed lock, so every build of a commit ships the
# same libraries; `--no-deps` keeps pip from resolving the ranges in pyproject.toml again.
# pip is only needed for this step, so remove it afterwards to keep pip and the packages it
# vendors out of the image.
RUN --mount=type=bind,target=/tmp/duplexer-src,rw \
  if [ -n "$VERSION" ]; then export SETUPTOOLS_SCM_PRETEND_VERSION="${VERSION#v}"; fi \
  && pip install --no-cache-dir --disable-pip-version-check --no-compile \
    --require-hashes -r /tmp/duplexer-src/requirements.lock \
  && pip install --no-cache-dir --disable-pip-version-check --no-compile --no-deps /tmp/duplexer-src \
  && pip uninstall -y pip

# Create non-root user and volume mount points
RUN addgroup -S -g 1000 appuser && \
  adduser -S -D -H -u 1000 -G appuser -s /sbin/nologin appuser && \
  mkdir -p /ingest /completed && \
  chown appuser:appuser /ingest /completed

# Switch to non-root user
USER appuser

# Set environment defaults
ENV SCAN_GLOB=*.pdf \
  FILE_STABILITY_SECONDS=5.0 \
  LOG_LEVEL=INFO \
  REVERSE_BACKS=true \
  INSERT_BLANK_LASTBACK=false \
  OUTPUT_SUFFIX=.duplex \
  REQUIRE_READY_FILE=false

# Health check
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import sys; import os; from pathlib import Path; sys.exit(0 if Path('/ingest').is_dir() and Path('/completed').is_dir() else 1)"

# Run watcher by default
ENTRYPOINT ["python", "-m", "duplexer"]
CMD ["watch"]

# Stage 2: Testing image for CI (never published)
FROM runtime AS testing

# Check the image as it ships: the CLI starts as appuser, who can't write to any directory Python
# imports from (including the working directory), so the service can't replace its own code.
RUN python -m duplexer --help \
  && python -c 'import os, sys; w = [p for p in sys.path if os.access(p or ".", os.W_OK)]; sys.exit(f"appuser can write to {w}" if w else 0)'

USER root
WORKDIR /app

# The runtime stage has no pip, so bootstrap it from the standard library. `pip check` runs
# before the dev install could add what's missing: it fails when the lock lacks a dependency
# from pyproject.toml or pins a version outside its range.
COPY . ./
RUN python -m ensurepip \
  && python -m pip check \
  && python -m pip install --no-cache-dir .[dev]

RUN python -m pytest -m "not slow"

# Default to runtime stage
FROM runtime
