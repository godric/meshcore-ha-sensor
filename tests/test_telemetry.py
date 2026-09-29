"""Telemetry body tests."""

import pytest

from openhop_sensor_node import cayenne_lpp as lpp
from openhop_sensor_node import telemetry

LONDON = (51.5074, -0.1278)
ALL = telemetry.TELEM_PERM_BASE | telemetry.TELEM_PERM_LOCATION | telemetry.TELEM_PERM_ENVIRONMENT


def test_body_starts_with_self_gps_then_items():
    readings = [(2, "temperature", 22.0), (3, "relative_humidity", 50.0)]
    body = telemetry.build_telemetry_lpp(LONDON, readings, ALL)
    decoded = lpp.decode(body)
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
    body = telemetry.build_telemetry_lpp(location, [(2, "temperature", 22.0)], perm_mask)
    assert [d["type"] for d in lpp.decode(body)] == expected
