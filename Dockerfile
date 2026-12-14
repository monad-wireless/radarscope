# syntax=docker/dockerfile:1
# radarscope: one image for the service, the offline analyzer and the recorder.
# The venv is built from uv.lock in a build stage and copied into a slim runtime stage.

FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
# Dependencies first: this layer changes only when uv.lock changes.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable


FROM python:3.13-slim-bookworm
ARG VERSION=0.0.0
ARG REVISION=unknown
LABEL org.opencontainers.image.title="radarscope" \
      org.opencontainers.image.description="Realtime viewer, presence classifier and recorder for the TI IWR6843 out-of-box demo" \
      org.opencontainers.image.source="https://github.com/monad-wireless/radarscope" \
      org.opencontainers.image.licenses="GPL-2.0-only" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"

# uid 1000 with group dialout (gid 20 on Debian and Ubuntu): the group that owns /dev/ttyUSB*.
RUN useradd --uid 1000 --create-home --groups dialout radarscope \
    && mkdir -p /data/recordings /etc/radarscope \
    && chown -R radarscope:radarscope /data
COPY --from=build /app/.venv /app/.venv
COPY deploy/radarscope.docker.toml /etc/radarscope/radarscope.toml
ENV PATH="/app/.venv/bin:${PATH}" PYTHONUNBUFFERED=1

USER radarscope
WORKDIR /data
VOLUME /data
EXPOSE 8765
# /healthz answers 200 only while radar frames arrive.
HEALTHCHECK --interval=15s --timeout=4s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=3).status == 200 else 1)"]
# SIGTERM closes the reader, and the reader sends sensorStop to the radar before it exits.
STOPSIGNAL SIGTERM
ENTRYPOINT ["radarscope"]
CMD ["serve", "--config", "/etc/radarscope/radarscope.toml"]
