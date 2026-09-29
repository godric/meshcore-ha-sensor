"""MeshCore telemetry application layer: GET_TELEMETRY_DATA request/response.

This is the plaintext that lives *inside* the encrypted REQ/RESPONSE datagram.
Encryption, packet framing, and routing belong to the mesh transport (Path A/B,
see AGENT.md §4) and are intentionally not handled here.

Request  plaintext: [tag u32 LE][req_type u8][inverse_perm_mask u8][3 reserved]...
Response plaintext: [reflected tag u32 LE][CayenneLPP bytes]

Verified against MeshCore simple_sensor/SensorMesh.cpp:49-54,173-197,527-551 and
openhop_core node/handlers/protocol_request.py:20-25.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from . import cayenne_lpp

# Request opcodes (SensorMesh.cpp:49-54).
REQ_TYPE_LOGIN = 0x00
REQ_TYPE_GET_STATUS = 0x01
REQ_TYPE_KEEP_ALIVE = 0x02
REQ_TYPE_GET_TELEMETRY_DATA = 0x03
REQ_TYPE_GET_AVG_MIN_MAX = 0x04
REQ_TYPE_GET_ACCESS_LIST = 0x05

# Telemetry permission bits (protocol/constants.py:119-121).
TELEM_PERM_BASE = 0x01
TELEM_PERM_LOCATION = 0x02
TELEM_PERM_ENVIRONMENT = 0x04

# LPP channel of the node's own self-telemetry (its GPS location).
TELEM_CHANNEL_SELF = 1

Location = tuple[float, float]  # (latitude, longitude) in degrees


class TelemetryError(ValueError):
    """Raised for malformed telemetry request plaintext."""


@dataclass(frozen=True)
class TelemetryRequest:
    tag: int
    req_type: int
    perm_mask: int
    payload: bytes


def parse_request(plaintext: bytes) -> TelemetryRequest:
    """Parse a decrypted REQ plaintext.

    ``perm_mask`` is derived as ``~payload[0]`` (the firmware's inverse mask);
    absent payload means base-only access (mask 0).
    """
    if len(plaintext) < 5:
        raise TelemetryError(f"request too short: {len(plaintext)} bytes")
    tag = struct.unpack_from("<I", plaintext, 0)[0]
    req_type = plaintext[4]
    body = plaintext[5:]
    perm_mask = (~body[0]) & 0xFF if body else 0x00
    return TelemetryRequest(tag=tag, req_type=req_type, perm_mask=perm_mask, payload=body)


def build_request(tag: int, perm_mask: int = 0xFF, reserved: bytes = b"\x00\x00\x00") -> bytes:
    """Build a decrypted GET_TELEMETRY_DATA REQ plaintext.

    The payload byte after ``req_type`` is the firmware's *inverse* permission
    mask (``~perm_mask``); a receiver recovers ``perm_mask`` via ``~payload[0]``.
    """
    inverse_mask = (~perm_mask) & 0xFF
    return struct.pack("<IBB", tag & 0xFFFFFFFF, REQ_TYPE_GET_TELEMETRY_DATA, inverse_mask) + reserved


def build_telemetry_lpp(
    location: Location | None,
    item_readings: list[tuple[int, str, float]],
    perm_mask: int,
) -> bytes:
    """Build the CayenneLPP telemetry body (no tag/timestamp prefix).

    Mirrors firmware ordering (EnvironmentSensorManager.cpp:670-679): the node's
    GPS on ``TELEM_CHANNEL_SELF`` when it has a ``location`` and the requester
    holds ``TELEM_PERM_LOCATION`` (altitude 0: none is configured), then the
    configured items when it holds ``TELEM_PERM_ENVIRONMENT``. Unlike firmware
    there is no battery-voltage entry — a virtual node has no battery — so a
    base-only request gets an empty body.

    This is what a MeshCore sensor returns as the RESPONSE body; the
    ``openhop_core`` request handler prepends the reflected 4-byte tag itself, so
    the raw mesh transport calls this directly.
    """
    out = bytearray()
    if location is not None and perm_mask & TELEM_PERM_LOCATION:
        out.extend(cayenne_lpp.encode_gps(TELEM_CHANNEL_SELF, *location))
    if perm_mask & TELEM_PERM_ENVIRONMENT:
        out.extend(cayenne_lpp.encode(item_readings))
    return bytes(out)


def build_telemetry_response(
    tag: int,
    location: Location | None,
    item_readings: list[tuple[int, str, float]],
    perm_mask: int,
) -> bytes:
    """Build a decrypted RESPONSE plaintext (4-byte reflected tag + LPP body).

    Used by the in-process/loopback path; the raw mesh transport instead calls
    :func:`build_telemetry_lpp` because the handler adds the tag.
    """
    return struct.pack("<I", tag & 0xFFFFFFFF) + build_telemetry_lpp(
        location, item_readings, perm_mask
    )
