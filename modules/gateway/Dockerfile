# Build context is the repository root (the gateway needs the shared common/ package):
#   docker build -f modules/gateway/Dockerfile .
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --system --uid 10001 --user-group --no-create-home tectum

COPY common/pyproject.toml /src/common/pyproject.toml
COPY common/tectum_common /src/common/tectum_common
COPY modules/gateway/pyproject.toml /src/gateway/pyproject.toml
COPY modules/gateway/tectum_gateway /src/gateway/tectum_gateway
RUN pip install /src/common /src/gateway && rm -rf /src

WORKDIR /app
USER 10001:10001
EXPOSE 4710
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=3 \
    CMD ["python", "-m", "tectum_common.healthcheck", "--url", "http://127.0.0.1:4710/health"]

CMD ["python", "-m", "tectum_gateway"]
