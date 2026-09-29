"""Service entrypoint: ``openhop-sensor-node``.

Loads config, builds the dedicated sensor node (items sourced from random ranges
or Home Assistant entities), and serves it over the configured transport:
``companion_raw`` puts it on the mesh as a distinct SENSOR node via the
Repeater's Companion bridge (AGENT.md §4); ``none`` (default) is a demo loop that
samples, encodes, and logs the telemetry the node would return.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal

from . import cayenne_lpp, telemetry
from .config import ConfigError, Settings
from .mesh_transport import CompanionRawTransport
from .node import SensorNode
from .transport import LoopbackTransport, MeshTransport

logger = logging.getLogger("openhop_sensor_node")


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _build_transport(settings: Settings) -> MeshTransport:
    mode = str(settings.transport.get("mode", "none")).lower()
    if mode in ("none", "loopback", "demo"):
        return LoopbackTransport()
    if mode in ("companion_raw", "raw", "companion"):
        t = settings.transport
        return CompanionRawTransport(
            host=str(t.get("companion_host", "127.0.0.1")),
            port=int(t.get("companion_port", 5001)),
            data_dir=os.getenv("OPENHOP_PLUGIN_DATA") or None,
            identity_key=settings.identity_key,
            node_name=settings.node_name,
            location=settings.location,
            advert_interval_seconds=settings.advert_interval_seconds,
        )
    raise ConfigError(
        f"unknown transport.mode={mode!r}; use 'none' (demo) or 'companion_raw' "
        "(dedicated sensor node over the Repeater's Companion bridge, AGENT.md §4)."
    )


async def _demo_loop(node: SensorNode, stop: asyncio.Event) -> None:
    """Sample + encode + log telemetry on the configured interval.

    Uses the same code path a real query would (full-permission self-request via
    the loopback transport), so what is logged is exactly what the node would
    return on the mesh.
    """
    transport = node.transport
    assert isinstance(transport, LoopbackTransport)
    tag = 0
    while not stop.is_set():
        tag = (tag + 1) & 0xFFFFFFFF
        request = telemetry.build_request(tag, perm_mask=node.settings.telemetry_permissions)
        response = await transport.inject(request)
        if response:
            decoded = cayenne_lpp.decode(response[4:])
            logger.info("telemetry payload: %s", response.hex())
            for entry in decoded:
                logger.info(
                    "  ch%d %-20s = %s",
                    entry["channel"],
                    entry["type"],
                    cayenne_lpp.format_value(entry),
                )
        try:
            await asyncio.wait_for(stop.wait(), timeout=node.settings.poll_interval_seconds)
        except asyncio.TimeoutError:
            pass


async def _async_main() -> int:
    settings = Settings.load()
    _configure_logging(settings.log_level)
    logger.info(
        "starting virtual sensor node %r with %d item(s); transport.mode=%s",
        settings.node_name,
        len(settings.items),
        settings.transport.get("mode", "none"),
    )

    node = SensorNode(settings, _build_transport(settings))
    await node.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - Windows
            pass

    try:
        if isinstance(node.transport, LoopbackTransport):
            await _demo_loop(node, stop)  # demo mode: sample + log locally
        else:
            await stop.wait()  # real transport serves telemetry in the background
    finally:
        await node.stop()
    return 0


def main() -> int:
    try:
        return asyncio.run(_async_main())
    except (ConfigError, cayenne_lpp.CayenneLPPError) as exc:
        logging.getLogger("openhop_sensor_node").error("configuration error: %s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
