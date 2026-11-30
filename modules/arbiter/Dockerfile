# Build context is the repository root (the arbiter needs the shared common/ package):
#   docker build -f modules/arbiter/Dockerfile .
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --system --uid 10001 --user-group --no-create-home tectum \
    && mkdir -p /state && chown 10001:10001 /state

COPY common/pyproject.toml /src/common/pyproject.toml
COPY common/tectum_common /src/common/tectum_common
COPY modules/arbiter/pyproject.toml /src/modules/arbiter/pyproject.toml
COPY modules/arbiter/tectum_arbiter /src/modules/arbiter/tectum_arbiter
RUN pip install /src/common /src/modules/arbiter && rm -rf /src

# Remembers that the image service was stopped, so a restart still starts it again.
ENV TECTUM_ARBITER_STATE_FILE=/state/arbiter.json
VOLUME /state

WORKDIR /app
USER 10001:10001
EXPOSE 4770
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-m", "tectum_arbiter", "healthcheck"]

ENTRYPOINT ["python", "-m", "tectum_arbiter"]
CMD ["serve"]
