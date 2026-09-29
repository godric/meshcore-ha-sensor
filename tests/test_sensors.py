"""Sensor item construction + startup guards."""

import pytest

from openhop_sensor_node import sensors
from openhop_sensor_node.cayenne_lpp import MAX_TELEMETRY_LPP_BYTES, CayenneLPPError


def test_channel_defaults_to_two_and_bundles_readings():
    items = sensors.build_items(
        [
            {"name": "t", "lpp_type": "temperature", "min": 20, "max": 20},
            {"name": "v", "lpp_type": "voltage", "channel": 3, "min": 3, "max": 3},
            {"name": "h", "lpp_type": "relative_humidity", "min": 40, "max": 40},
        ]
    )
    # Grouped by channel like firmware; configured order kept within a channel.
    assert [(ch, t) for ch, t, _ in sensors.read_all(items)] == [
        (2, "temperature"),
        (2, "relative_humidity"),
        (3, "voltage"),
    ]


def test_same_type_on_same_channel_sends_both_in_config_order():
    items = sensors.build_items(
        [
            {"name": "a", "lpp_type": "temperature", "min": 20, "max": 20},
            {"name": "b", "lpp_type": "temperature", "min": 30, "max": 30},
        ]
    )
    assert sensors.read_all(items) == [(2, "temperature", 20.0), (2, "temperature", 30.0)]


@pytest.mark.parametrize("channel", [0, 1, 256, 2.5, "2", True])
def test_invalid_channel_rejected(channel):
    with pytest.raises(ValueError, match="channel"):
        sensors.build_items([{"name": "t", "lpp_type": "temperature", "channel": channel}])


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
        {"name": f"t{i}", "lpp_type": "temperature", "channel": 2 + i, "min": 0, "max": 1}
        for i in range((MAX_TELEMETRY_LPP_BYTES // 4) + 2)
    ]
    with pytest.raises(CayenneLPPError):
        sensors.build_items(too_many)
