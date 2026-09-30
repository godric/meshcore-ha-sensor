"""Command-line entrypoint: ``meshcore-ha-sensor [--config PATH]``.

Loads the YAML config, builds the dedicated sensor node (items sourced from
random ranges or Home Assistant entities), and serves it on the mesh as a
distinct SENSOR node through a MeshCore companion's TCP interface.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
from collections.abc import Sequence
from pathlib import Path

from . import __version__, cayenne_lpp
from .config import DEFAULT_CONFIG_PATH, ConfigError, Settings
from .mesh_transport import CompanionRawTransport
from .node import SensorNode

logger = logging.getLogger("meshcore_ha_sensor")


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _build_transport(settings: Settings) -> CompanionRawTransport:
    return CompanionRawTransport(
        host=settings.companion.host,
        port=settings.companion.port,
        data_dir=str(settings.data_dir) if settings.data_dir else None,
        identity_key=settings.identity_key,
        node_name=settings.node_name,
        location=settings.location,
        advert_interval_seconds=settings.advert_interval_seconds,
        path_hash_mode=settings.path_hash_mode,
        allowed_requesters=settings.allowed_requesters,
    )


async def _async_main(config_path: Path) -> int:
    settings = Settings.from_file(config_path)
    _configure_logging(settings.log_level)
    logger.info(
        "starting virtual sensor node %r with %d item(s); companion %s:%d; data_dir=%s",
        settings.node_name,
        len(settings.items),
        settings.companion.host,
        settings.companion.port,
        settings.data_dir,
    )

    node = SensorNode(settings)
    transport = _build_transport(settings)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - Windows
            pass

    await node.start()
    try:
        await transport.start(node)
        await stop.wait()  # the transport serves telemetry in the background
    finally:
        try:
            await transport.stop()
        finally:
            await node.stop()
    return 0


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="meshcore-ha-sensor",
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
        logging.getLogger("meshcore_ha_sensor").error("configuration error: %s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
