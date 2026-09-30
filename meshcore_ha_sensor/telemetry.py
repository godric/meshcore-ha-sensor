"""MeshCore telemetry body: what a sensor returns for GET_TELEMETRY_DATA.

The request itself (decryption, the reflected tag, the inverse permission mask)
is handled by ``openhop_core``'s request handler in the mesh transport; this
module builds the CayenneLPP body that goes after the tag.

Verified against MeshCore simple_sensor/SensorMesh.cpp:173-197 and
EnvironmentSensorManager.cpp:670-679.
"""

from __future__ import annotations

from . import cayenne_lpp

# Telemetry permission bits (protocol/constants.py:119-121).
TELEM_PERM_BASE = 0x01
TELEM_PERM_LOCATION = 0x02
TELEM_PERM_ENVIRONMENT = 0x04

# LPP channel of the node's own self-telemetry (its GPS location).
TELEM_CHANNEL_SELF = 1

Location = tuple[float, float]  # (latitude, longitude) in degrees


def build_telemetry_lpp(
    location: Location | None,
    item_readings: list[tuple[int, str, float]],
    perm_mask: int,
) -> bytes:
    """Build the CayenneLPP telemetry body (no tag prefix).

    Mirrors firmware ordering: the node's GPS on ``TELEM_CHANNEL_SELF`` when it
    has a ``location`` and the requester holds ``TELEM_PERM_LOCATION`` (altitude
    0: none is configured), then the configured items when it holds
    ``TELEM_PERM_ENVIRONMENT``. Unlike firmware there is no battery-voltage
    entry — a virtual node has no battery — so a base-only request gets an
    empty body.
    """
    out = bytearray()
    if location is not None and perm_mask & TELEM_PERM_LOCATION:
        out.extend(cayenne_lpp.encode_gps(TELEM_CHANNEL_SELF, *location))
    if perm_mask & TELEM_PERM_ENVIRONMENT:
        out.extend(cayenne_lpp.encode(item_readings))
    return bytes(out)
