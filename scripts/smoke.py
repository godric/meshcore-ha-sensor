#!/usr/bin/env python3
"""Offline check: build the sensor node from a config (default config.example.yaml)
and print the decoded CayenneLPP telemetry a full-permission request would get.
No companion radio is contacted, and neither is Home Assistant: HA items have no
value yet, so they are left out of the output.
"""

from __future__ import annotations

import sys
from pathlib import Path

from openhop_sensor_node import cayenne_lpp
from openhop_sensor_node.config import Settings
from openhop_sensor_node.node import SensorNode


def main() -> int:
    default = Path(__file__).resolve().parents[1] / "config.example.yaml"
    settings = Settings.from_file(sys.argv[1] if len(sys.argv) > 1 else default)
    body = SensorNode(settings).telemetry_lpp(0xFF)
    print(f"node: {settings.node_name!r}  items: {len(settings.items)}")
    print(f"telemetry LPP: {body.hex()}")
    print("decoded telemetry:")
    for entry in cayenne_lpp.decode(body):
        print(f"  ch{entry['channel']:<2} {entry['type']:<20} = {cayenne_lpp.format_value(entry)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
