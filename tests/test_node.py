"""Node telemetry: what a requester gets for its permission mask."""

import pytest

from openhop_sensor_node import cayenne_lpp as lpp
from openhop_sensor_node import telemetry
from openhop_sensor_node.config import Settings
from openhop_sensor_node.node import SensorNode

ITEMS = [
    {"name": "temperature", "lpp_type": "temperature", "min": 20.0, "max": 20.0},
    {"name": "humidity", "lpp_type": "relative_humidity", "min": 40.0, "max": 40.0},
]


def _node(**over) -> SensorNode:
    base = {
        "latitude": 51.5074,
        "longitude": -0.1278,
        "telemetry_permissions": 7,
        "companion": {"host": "127.0.0.1"},
        "items": ITEMS,
    }
    base.update(over)
    return SensorNode(Settings.load(base))


def test_full_permission_query_gets_location_and_items():
    decoded = lpp.decode(_node().telemetry_lpp(0x07))
    # Own GPS on ch1 + two fixed-range items bundled on the default ch2.
    assert [(d["channel"], d["type"]) for d in decoded] == [
        (1, "gps"),
        (2, "temperature"),
        (2, "relative_humidity"),
    ]
    assert decoded[0]["value"][:2] == pytest.approx((51.5074, -0.1278))
    assert decoded[1]["value"] == pytest.approx(20.0, abs=0.1)
    assert decoded[2]["value"] == pytest.approx(40.0, abs=0.5)


def test_configured_permission_ceiling_wins():
    # Node exposes base only; a full-permission request gets an empty body.
    node = _node(telemetry_permissions=telemetry.TELEM_PERM_BASE)
    assert node.telemetry_lpp(0x07) == b""


@pytest.mark.parametrize("latlon", [(None, None), (0.0, 0.0)])  # null, or legacy 0/0 default
def test_without_location_sends_no_channel_1(latlon):
    node = _node(latitude=latlon[0], longitude=latlon[1])
    assert [d["channel"] for d in lpp.decode(node.telemetry_lpp(0x07))] == [2, 2]
