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


LONDON = (51.5074, -0.1278)
ALL = telemetry.TELEM_PERM_BASE | telemetry.TELEM_PERM_LOCATION | telemetry.TELEM_PERM_ENVIRONMENT


def test_response_reflects_tag_and_starts_with_self_gps():
    readings = [(2, "temperature", 22.0), (3, "relative_humidity", 50.0)]
    resp = telemetry.build_telemetry_response(
        tag=0x11223344, location=LONDON, item_readings=readings, perm_mask=ALL
    )
    assert struct.unpack_from("<I", resp, 0)[0] == 0x11223344
    decoded = lpp.decode(resp[4:])
    assert [(d["channel"], d["type"]) for d in decoded] == [
        (telemetry.TELEM_CHANNEL_SELF, "gps"),
        (2, "temperature"),
        (3, "relative_humidity"),
    ]
    assert decoded[0]["value"][:2] == pytest.approx(LONDON)


@pytest.mark.parametrize(
    ("location", "perm_mask", "expected"),
    [
        (LONDON, telemetry.TELEM_PERM_BASE, []),  # no battery entry any more
        (LONDON, telemetry.TELEM_PERM_LOCATION, ["gps"]),
        (LONDON, telemetry.TELEM_PERM_ENVIRONMENT, ["temperature"]),
        (None, ALL, ["temperature"]),  # no location configured
    ],
)
def test_entries_gated_by_permission_and_location(location, perm_mask, expected):
    resp = telemetry.build_telemetry_response(
        tag=1, location=location, item_readings=[(2, "temperature", 22.0)], perm_mask=perm_mask
    )
    assert [d["type"] for d in lpp.decode(resp[4:])] == expected
