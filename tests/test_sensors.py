"""Sensor item construction + startup guards."""

import pytest

from openhop_sensor_node import sensors
from openhop_sensor_node.cayenne_lpp import MAX_TELEMETRY_LPP_BYTES, CayenneLPPError


def test_channels_assigned_from_two():
    items = sensors.build_items(
        [
            {"name": "t", "lpp_type": "temperature", "min": 0, "max": 1},
            {"name": "h", "lpp_type": "relative_humidity", "min": 0, "max": 1},
        ]
    )
    assert [i.channel for i in items] == [2, 3]


def test_readings_within_range():
    items = sensors.build_items([{"name": "t", "lpp_type": "temperature", "min": 5.0, "max": 6.0}])
    for _ in range(50):
        _, _, value = sensors.read_all(items)[0]
        assert 5.0 <= value <= 6.0


def test_unknown_type_rejected():
    with pytest.raises(CayenneLPPError):
        sensors.build_items([{"name": "x", "lpp_type": "nope"}])


def test_out_of_range_endpoint_rejected_at_startup():
    # relative_humidity is u8 * 0.5 -> max 127.5 %; 900 overflows.
    with pytest.raises(CayenneLPPError):
        sensors.build_items([{"name": "h", "lpp_type": "relative_humidity", "min": 0, "max": 900}])


def test_payload_budget_enforced():
    # Each temperature entry is 4 bytes; enough of them exceed the 128-byte budget.
    too_many = [
        {"name": f"t{i}", "lpp_type": "temperature", "min": 0, "max": 1}
        for i in range((MAX_TELEMETRY_LPP_BYTES // 4) + 2)
    ]
    with pytest.raises(CayenneLPPError):
        sensors.build_items(too_many)
