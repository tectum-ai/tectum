# Build context is the repository root (sense needs the shared common/ package):
#   docker build -f modules/sense/Dockerfile .
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --system --uid 10001 --user-group --no-create-home tectum

COPY common/pyproject.toml /src/common/pyproject.toml
COPY common/tectum_common /src/common/tectum_common
COPY modules/sense/pyproject.toml /src/modules/sense/pyproject.toml
COPY modules/sense/tectum_sense /src/modules/sense/tectum_sense
RUN pip install "/src/common[db]" /src/modules/sense && rm -rf /src

# Migrations are baked in with explicit modes, independent of the host checkout.
RUN mkdir -p /app/migrations
COPY --chmod=0644 modules/sense/migrations/*.sql /app/migrations/
ENV TECTUM_MIGRATIONS_DIR=/app/migrations

WORKDIR /app
USER 10001:10001
EXPOSE 4750 5140/udp
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-m", "tectum_sense", "healthcheck"]

ENTRYPOINT ["python", "-m", "tectum_sense"]
CMD ["serve"]
