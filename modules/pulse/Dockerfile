# Build context is the repository root (pulse needs the shared common/ package):
#   docker build -f modules/pulse/Dockerfile .
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --system --uid 10001 --user-group --no-create-home tectum

COPY common/pyproject.toml /src/common/pyproject.toml
COPY common/tectum_common /src/common/tectum_common
COPY modules/pulse/pyproject.toml /src/modules/pulse/pyproject.toml
COPY modules/pulse/tectum_pulse /src/modules/pulse/tectum_pulse
# Templates and static files travel inside the package: explicit modes so the
# non-root user can read them whatever the host checkout looks like.
RUN chmod -R a+rX /src && pip install /src/common /src/modules/pulse && rm -rf /src

WORKDIR /app
USER 10001:10001
EXPOSE 4760
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-m", "tectum_pulse", "healthcheck"]

ENTRYPOINT ["python", "-m", "tectum_pulse"]
CMD ["serve"]
