"""Entrypoint smoke tests: the demo loop must actually emit decodable telemetry.

Guards against regressions like a missing telemetry.build_request (which would
crash the service on its first loop iteration).
"""

import asyncio
import json
import logging

import pytest

from openhop_sensor_node import cayenne_lpp, main
from openhop_sensor_node.config import ConfigError, Settings
from openhop_sensor_node.node import SensorNode
from openhop_sensor_node.transport import LoopbackTransport

DEMO_SETTINGS = {
    "node_name": "smoke",
    "latitude": 0.0,
    "longitude": 0.0,
    "battery_voltage": 4.1,
    "telemetry_permissions": 7,
    "poll_interval_seconds": 0.01,
    "advert_interval_seconds": 1.0,
    "transport": {"mode": "none"},
    "items": [{"name": "temperature", "lpp_type": "temperature", "min": 20.0, "max": 20.0}],
    "log_level": "INFO",
}


def test_build_transport_modes():
    assert isinstance(main._build_transport(Settings.load(DEMO_SETTINGS)), LoopbackTransport)
    bad = dict(DEMO_SETTINGS, transport={"mode": "modem_tcp"})
    with pytest.raises(ConfigError):
        main._build_transport(Settings.load(bad))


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
    assert decoded[0]["type"] == "voltage"
    assert any(d["type"] == "temperature" for d in decoded)


def test_main_exits_2_on_bad_battery(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text(json.dumps({"battery_voltage": 99999.0, "items": []}))
    monkeypatch.setenv("OPENHOP_PLUGIN_DATA", str(tmp_path))
    assert main.main() == 2  # ConfigError path


def test_main_exits_2_on_out_of_range_item(tmp_path, monkeypatch):
    cfg = {
        "battery_voltage": 4.1,
        "items": [{"name": "h", "lpp_type": "relative_humidity", "min": 0, "max": 900}],
    }
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    monkeypatch.setenv("OPENHOP_PLUGIN_DATA", str(tmp_path))
    assert main.main() == 2  # CayenneLPPError path (caught in main)
