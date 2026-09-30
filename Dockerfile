# syntax=docker/dockerfile:1
# MeshCore HA Sensor — standalone container.
#
#   docker build -t meshcore-ha-sensor .
#   docker run -d --restart unless-stopped -v "$PWD/config:/config" meshcore-ha-sensor
#
# /config holds config.yaml and, by default, the generated sensor_identity.hex
# (data_dir defaults to the config file's directory), so it must be writable by
# the container user (uid/gid 1000 unless you run with --user).

FROM python:3.14-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.19 /uv /bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
WORKDIR /src
# Dependencies first (cached until uv.lock changes), then the app itself.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project
COPY meshcore_ha_sensor ./meshcore_ha_sensor
RUN uv sync --locked --no-dev --no-editable

FROM python:3.14-slim
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN groupadd --gid 1000 sensor \
    && useradd --uid 1000 --gid sensor --no-create-home --shell /usr/sbin/nologin sensor \
    && mkdir /config \
    && chown sensor:sensor /config
COPY --from=build /opt/venv /opt/venv
USER sensor
WORKDIR /config
VOLUME ["/config"]
# SIGTERM (docker stop) is handled: the node disconnects cleanly and exits 0.
ENTRYPOINT ["meshcore-ha-sensor"]
CMD ["--config", "/config/config.yaml"]
