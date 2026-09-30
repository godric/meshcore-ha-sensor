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
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
RUN python -m venv /opt/venv
WORKDIR /src
COPY pyproject.toml ./
COPY meshcore_ha_sensor ./meshcore_ha_sensor
RUN /opt/venv/bin/pip install .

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
