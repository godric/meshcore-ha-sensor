"""Telemetry request/response codec tests."""

import struct

import pytest

from openhop_sensor_node import cayenne_lpp as lpp
from openhop_sensor_node import telemetry


def test_build_and_parse_request_roundtrip():
    req = telemetry.build_request(0xDEADBEEF, perm_mask=telemetry.TELEM_PERM_BASE
                                 | telemetry.TELEM_PERM_ENVIRONMENT)
    parsed = telemetry.parse_request(req)
    assert parsed.tag == 0xDEADBEEF
    assert parsed.req_type == telemetry.REQ_TYPE_GET_TELEMETRY_DATA
    assert parsed.perm_mask == (telemetry.TELEM_PERM_BASE | telemetry.TELEM_PERM_ENVIRONMENT)


def test_parse_request_too_short():
    with pytest.raises(telemetry.TelemetryError):
        telemetry.parse_request(b"\x00\x01")


def test_response_reflects_tag_and_starts_with_self_voltage():
    readings = [(2, "temperature", 22.0), (3, "relative_humidity", 50.0)]
    resp = telemetry.build_telemetry_response(
        tag=0x11223344,
        battery_voltage=4.1,
        item_readings=readings,
        perm_mask=telemetry.TELEM_PERM_BASE | telemetry.TELEM_PERM_ENVIRONMENT,
    )
    assert struct.unpack_from("<I", resp, 0)[0] == 0x11223344
    decoded = lpp.decode(resp[4:])
    assert decoded[0]["channel"] == telemetry.TELEM_CHANNEL_SELF
    assert decoded[0]["type"] == "voltage"
    # Self voltage + two environment items.
    assert [d["channel"] for d in decoded] == [1, 2, 3]


def test_environment_items_gated_by_permission():
    readings = [(2, "temperature", 22.0)]
    resp = telemetry.build_telemetry_response(
        tag=1, battery_voltage=4.1, item_readings=readings, perm_mask=telemetry.TELEM_PERM_BASE
    )
    decoded = lpp.decode(resp[4:])
    # Base-only: just the self voltage, no environment items.
    assert [d["channel"] for d in decoded] == [telemetry.TELEM_CHANNEL_SELF]
