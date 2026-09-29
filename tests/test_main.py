"""Entrypoint smoke tests: the demo loop must actually emit decodable telemetry.

Guards against regressions like a missing telemetry.build_request (which would
crash the service on its first loop iteration).
"""

import asyncio
import logging

from openhop_sensor_node import cayenne_lpp, main
from openhop_sensor_node.config import Settings
from openhop_sensor_node.node import SensorNode

DEMO_SETTINGS = {
    "node_name": "smoke",
    "latitude": 51.5074,
    "longitude": -0.1278,
    "telemetry_permissions": 7,
    "poll_interval_seconds": 0.01,
    "advert_interval_seconds": 1.0,
    "transport": {"mode": "none"},
    "items": [{"name": "temperature", "lpp_type": "temperature", "min": 20.0, "max": 20.0}],
    "log_level": "INFO",
}


async def test_demo_loop_emits_decodable_payload(caplog):
    node = SensorNode(Settings.load(DEMO_SETTINGS), main._build_transport(Settings.load(DEMO_SETTINGS)))
    await node.start()
    stop = asyncio.Event()

    async def stopper():
        await asyncio.sleep(0.05)
        stop.set()

    with caplog.at_level(logging.INFO, logger="openhop_sensor_node"):
        await asyncio.gather(main._demo_loop(node, stop), stopper())
    await node.stop()

    payloads = [r.message for r in caplog.records if "telemetry payload" in r.message]
    assert payloads, "demo loop emitted no telemetry payload"
    hexpayload = payloads[0].split(": ", 1)[1]
    decoded = cayenne_lpp.decode(bytes.fromhex(hexpayload)[4:])
    assert decoded[0]["type"] == "gps"
    assert any(d["type"] == "temperature" for d in decoded)


def test_main_exits_2_on_bad_location(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("latitude: 91.0\nlongitude: 0.0\n")
    assert main.main(["--config", str(path)]) == 2  # ConfigError path


def test_main_exits_2_on_out_of_range_item(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "items:\n  - {name: h, lpp_type: relative_humidity, min: 0, max: 900}\n"
    )
    assert main.main(["-c", str(path)]) == 2  # CayenneLPPError path (caught in main)


def test_main_exits_2_on_missing_config(tmp_path):
    assert main.main(["--config", str(tmp_path / "missing.yaml")]) == 2
