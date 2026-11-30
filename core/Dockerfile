# Build context is the repository root (core needs the shared common/ package):
#   docker build -f core/Dockerfile .
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --system --uid 10001 --user-group --no-create-home tectum

COPY common/pyproject.toml /src/common/pyproject.toml
COPY common/tectum_common /src/common/tectum_common
COPY core/pyproject.toml /src/core/pyproject.toml
COPY core/tectum_core /src/core/tectum_core
RUN pip install /src/common /src/core && rm -rf /src

# Migrations are baked in with explicit modes, independent of the host checkout.
# The directory is made first: --chmod on COPY would otherwise also apply 0644 to
# a directory it creates, leaving it untraversable for the non-root user.
RUN mkdir -p /app/db
COPY --chmod=0644 core/db/*.sql /app/db/
ENV TECTUM_MIGRATIONS_DIR=/app/db

WORKDIR /app
USER 10001:10001
EXPOSE 4700
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4700/health', timeout=2)"]

CMD ["python", "-m", "tectum_core"]
