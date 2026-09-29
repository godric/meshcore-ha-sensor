#!/usr/bin/env python3
"""Loopback smoke test: build the sensor node from config.default.json, issue a
full-permission GET_TELEMETRY_DATA over the loopback transport, and print the
decoded CayenneLPP telemetry. No Repeater or modem required.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from openhop_sensor_node import cayenne_lpp, telemetry
from openhop_sensor_node.config import Settings
from openhop_sensor_node.node import SensorNode
from openhop_sensor_node.transport import LoopbackTransport


async def main() -> int:
    defaults = json.loads((Path(__file__).resolve().parents[1] / "config.default.json").read_text())
    settings = Settings.load(defaults)
    node = SensorNode(settings, LoopbackTransport())
    await node.start()

    request = telemetry.build_request(0xCAFEBABE, perm_mask=settings.telemetry_permissions)
    response = await node.transport.inject(request)
    await node.stop()

    if not response:
        print("no response (node stayed silent)")
        return 1

    print(f"node: {settings.node_name!r}  items: {len(settings.items)}")
    print(f"response plaintext: {response.hex()}")
    print("decoded telemetry:")
    for entry in cayenne_lpp.decode(response[4:]):
        print(f"  ch{entry['channel']:<2} {entry['type']:<20} = {cayenne_lpp.format_value(entry)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
