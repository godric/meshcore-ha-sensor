"""End-to-end node behavior over the loopback transport."""

import pytest

from openhop_sensor_node import cayenne_lpp as lpp
from openhop_sensor_node import telemetry
from openhop_sensor_node.config import Settings
from openhop_sensor_node.node import SensorNode
from openhop_sensor_node.transport import LoopbackTransport

ITEMS = [
    {"name": "temperature", "lpp_type": "temperature", "min": 20.0, "max": 20.0},
    {"name": "humidity", "lpp_type": "relative_humidity", "min": 40.0, "max": 40.0},
]


def _settings(**over):
    base = {
        "node_name": "t",
        "latitude": 51.5074,
        "longitude": -0.1278,
        "telemetry_permissions": 7,
        "poll_interval_seconds": 1.0,
        "advert_interval_seconds": 1.0,
        "transport": {"mode": "none"},
        "items": ITEMS,
        "log_level": "INFO",
    }
    base.update(over)
    return Settings.load(base)


async def test_node_answers_full_permission_query():
    node = SensorNode(_settings(), LoopbackTransport())
    await node.start()
    transport = node.transport
    req = telemetry.build_request(0xABCDEF01, perm_mask=0x07)
    resp = await transport.inject(req)
    decoded = lpp.decode(resp[4:])
    # Own GPS on ch1 + two fixed-range items bundled on the default ch2.
    assert [(d["channel"], d["type"]) for d in decoded] == [
        (1, "gps"),
        (2, "temperature"),
        (2, "relative_humidity"),
    ]
    assert decoded[0]["value"][:2] == pytest.approx((51.5074, -0.1278))
    assert decoded[1]["value"] == pytest.approx(20.0, abs=0.1)
    assert decoded[2]["value"] == pytest.approx(40.0, abs=0.5)
    await node.stop()


async def test_node_respects_configured_permission_ceiling():
    # Node exposes base only; a full-permission request gets an empty body.
    node = SensorNode(
        _settings(telemetry_permissions=telemetry.TELEM_PERM_BASE), LoopbackTransport()
    )
    await node.start()
    resp = await node.transport.inject(telemetry.build_request(1, perm_mask=0x07))
    assert resp[4:] == b""
    await node.stop()


@pytest.mark.parametrize("latlon", [(None, None), (0.0, 0.0)])  # null, or legacy 0/0 default
async def test_node_without_location_sends_no_channel_1(latlon):
    node = SensorNode(_settings(latitude=latlon[0], longitude=latlon[1]), LoopbackTransport())
    await node.start()
    resp = await node.transport.inject(telemetry.build_request(1, perm_mask=0x07))
    assert [d["channel"] for d in lpp.decode(resp[4:])] == [2, 2]
    await node.stop()


async def test_node_ignores_non_telemetry_request():
    node = SensorNode(_settings(), LoopbackTransport())
    await node.start()
    import struct

    status_req = struct.pack("<IB", 5, telemetry.REQ_TYPE_GET_STATUS) + b"\x00\x00\x00\x00"
    assert await node.transport.inject(status_req) is None
    await node.stop()
