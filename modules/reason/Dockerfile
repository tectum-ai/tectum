# Build context is the repository root (reason needs the shared common/ package):
#   docker build -f modules/reason/Dockerfile .
FROM python:3.13-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --system --uid 10001 --user-group --no-create-home tectum

COPY common/pyproject.toml /src/common/pyproject.toml
COPY common/tectum_common /src/common/tectum_common
COPY modules/reason/pyproject.toml /src/modules/reason/pyproject.toml
COPY modules/reason/tectum_reason /src/modules/reason/tectum_reason
RUN pip install "/src/common[db]" /src/modules/reason

# Migrations are baked in with explicit modes, independent of the host checkout.
RUN mkdir -p /app/migrations
COPY --chmod=0644 modules/reason/migrations/*.sql /app/migrations/
ENV TECTUM_MIGRATIONS_DIR=/app/migrations


FROM base AS runtime
RUN rm -rf /src
WORKDIR /app
USER 10001:10001
EXPOSE 4720
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-m", "tectum_reason", "healthcheck", "api"]

ENTRYPOINT ["python", "-m", "tectum_reason"]
CMD ["api"]
