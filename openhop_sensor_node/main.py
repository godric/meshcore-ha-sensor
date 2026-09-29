"""Command-line entrypoint: ``openhop-sensor-node [--config PATH]``.

Loads the YAML config, builds the dedicated sensor node (items sourced from
random ranges or Home Assistant entities), and serves it over the configured
transport: ``companion_raw`` puts it on the mesh as a distinct SENSOR node via a
MeshCore companion's TCP interface; ``none`` (default) is a demo loop that
samples, encodes, and logs the telemetry the node would return.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
from collections.abc import Sequence
from pathlib import Path

from . import __version__, cayenne_lpp, telemetry
from .config import DEFAULT_CONFIG_PATH, TRANSPORT_NONE, ConfigError, Settings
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
    t = settings.transport
    if t["mode"] == TRANSPORT_NONE:
        return LoopbackTransport()
    return CompanionRawTransport(
        host=t["companion_host"],
        port=t["companion_port"],
        data_dir=str(settings.data_dir) if settings.data_dir else None,
        identity_key=settings.identity_key,
        node_name=settings.node_name,
        location=settings.location,
        advert_interval_seconds=settings.advert_interval_seconds,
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


async def _async_main(config_path: Path) -> int:
    settings = Settings.from_file(config_path)
    _configure_logging(settings.log_level)
    logger.info(
        "starting virtual sensor node %r with %d item(s); transport.mode=%s; data_dir=%s",
        settings.node_name,
        len(settings.items),
        settings.transport["mode"],
        settings.data_dir,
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


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="openhop-sensor-node",
        description="Dedicated MeshCore sensor node served through a companion radio.",
    )
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=Path(DEFAULT_CONFIG_PATH),
        help=f"YAML config file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_async_main(args.config))
    except (ConfigError, cayenne_lpp.CayenneLPPError) as exc:
        logging.getLogger("openhop_sensor_node").error("configuration error: %s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
