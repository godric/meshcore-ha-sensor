"""Dependency-free CayenneLPP telemetry encoder/decoder.

Byte-compatible with the ``openhop_core`` library's encoder
(`openhop_core/protocol/cayenne_lpp.py`), which itself reproduces MeshCore's
vendored electroniccats/CayenneLPP library. The scaling is done in **single
precision float**, applied to the value and the multiplier, then **truncated
toward zero** — e.g. `4.2 V -> _f32(_f32(4.2) * _f32(100)) = 419.99998 -> 419`
(0x01A3). This float rounding is reproduced here so encoded bytes match the
firmware/core exactly for in-range values. Values are MSB-first (big-endian).

Types: the six that encoder defines (temperature … power) are verified
byte-for-byte against `openhop_core/protocol/cayenne_lpp.py:15-36` by
`scripts/check_lpp_parity.py`. The rest are further standard CayenneLPP types
MeshCore firmware defines (`MeshCore/src/helpers/sensors/LPPDataHelpers.h:5-60`,
sizes/signedness cross-checked with its `LPPReader`), encoded by the same
generic scale/truncate rule. GPS (0x88, the node's own location) follows
firmware ``LPPWriter::writeGPS`` (`LPPDataHelpers.h:199-216`): three signed
24-bit fields, latitude/longitude ×10000 and altitude ×100. Out-of-range values
are **rejected** (the firmware silently wraps low bytes; a virtual sensor should
not emit corrupt telemetry), and configured item ranges are checked at startup.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

# Max CayenneLPP bytes in a telemetry RESPONSE (self GPS entry + items). A flood
# REQ is answered with a path-return carrying the REQ's path (up to 64 bytes),
# and CMD_SEND_RAW_PACKET adds 2 bytes against the companion's 176-byte frame.
# Measured with openhop_core: 88 LPP bytes is the most that still yields a
# sendable reply (168-byte frame) for every path length; 92+ does not.
MAX_TELEMETRY_LPP_BYTES = 88

# LPP_GPS (LPPDataHelpers.h:29,56-57): lat/lon/alt as signed 24-bit big-endian.
LPP_GPS_TYPE_ID = 0x88
_GPS_FIELDS = ((10000, "latitude"), (10000, "longitude"), (100, "altitude"))
GPS_ENTRY_SIZE = 2 + 3 * len(_GPS_FIELDS)


@dataclass(frozen=True)
class LppType:
    type_id: int
    size: int
    multiplier: int
    signed: bool


# name -> LppType. Wire unit per type: temperature °C, relative_humidity %,
# barometric_pressure hPa, voltage V, current A, power W, luminosity lx,
# percentage %, concentration ppm, direction °, distance m, energy kWh,
# frequency Hz, altitude m; analog_input / generic_sensor are unitless.
LPP_TYPES: dict[str, LppType] = {
    # openhop_core/protocol/cayenne_lpp.py:15-36 (parity-checked)
    "temperature": LppType(0x67, 2, 10, True),
    "relative_humidity": LppType(0x68, 1, 2, False),
    "barometric_pressure": LppType(0x73, 2, 10, False),
    "voltage": LppType(0x74, 2, 100, False),
    "current": LppType(0x75, 2, 1000, True),
    "power": LppType(0x80, 2, 1, False),
    # MeshCore LPPDataHelpers.h
    "analog_input": LppType(0x02, 2, 100, True),  # 0.01, ±327.67
    "generic_sensor": LppType(0x64, 4, 1, False),  # integer
    "luminosity": LppType(0x65, 2, 1, False),  # 1 lx
    "frequency": LppType(0x76, 4, 1, False),  # 1 Hz
    "percentage": LppType(0x78, 1, 1, False),  # 1 %
    "altitude": LppType(0x79, 2, 1, True),  # 1 m
    "concentration": LppType(0x7D, 2, 1, False),  # 1 ppm
    "distance": LppType(0x82, 4, 1000, False),  # 1 mm
    "energy": LppType(0x83, 4, 1000, False),  # 1 Wh
    "direction": LppType(0x84, 2, 1, False),  # 1 °
}

# Largest encoded entry (header + value); budget bound for items whose type is
# only known after the first Home Assistant fetch.
MAX_ENTRY_SIZE = 2 + max(t.size for t in LPP_TYPES.values())

_TYPE_BY_ID: dict[int, tuple[str, LppType]] = {t.type_id: (n, t) for n, t in LPP_TYPES.items()}


class CayenneLPPError(ValueError):
    """Raised for an unknown type or an out-of-range value/channel."""


def _f32(value: float) -> float:
    """Round a Python double to IEEE-754 single precision (a C ``float``)."""
    return struct.unpack("<f", struct.pack("<f", value))[0]


def encode_item(channel: int, lpp_type: str, value: float) -> bytes:
    """Encode one CayenneLPP entry, byte-identical to openhop_core/firmware.

    Raises ``CayenneLPPError`` if the scaled value does not fit the type's
    range, rather than emitting the firmware's silent low-byte wrap.
    """
    if not 0 <= channel <= 0xFF:
        raise CayenneLPPError(f"channel out of range: {channel}")
    try:
        spec = LPP_TYPES[lpp_type]
    except KeyError as exc:
        raise CayenneLPPError(f"unknown lpp_type: {lpp_type!r}") from exc

    sign = value < 0
    magnitude = -value if sign else value
    # Two-step single-precision scale + truncate toward zero (matches core).
    scaled = int(_f32(_f32(magnitude) * _f32(spec.multiplier)))
    signed_value = -scaled if sign else scaled

    if spec.signed:
        lo, hi = -(1 << (spec.size * 8 - 1)), (1 << (spec.size * 8 - 1)) - 1
    else:
        lo, hi = 0, (1 << (spec.size * 8)) - 1
    if not lo <= signed_value <= hi:
        raise CayenneLPPError(
            f"{lpp_type} value {value} scales to {signed_value}, out of range [{lo}, {hi}]"
        )

    body = signed_value.to_bytes(spec.size, byteorder="big", signed=spec.signed)
    return bytes([channel, spec.type_id]) + body


def encode_gps(channel: int, latitude: float, longitude: float, altitude: float = 0.0) -> bytes:
    """Encode an LPP_GPS entry exactly like firmware ``writeGPS``.

    Each field is ``int32_t(value * mult)`` in single precision (truncated toward
    zero), sent as its low 24 bits; values that don't fit 24 bits are rejected.
    """
    if not 0 <= channel <= 0xFF:
        raise CayenneLPPError(f"channel out of range: {channel}")
    body = bytearray([channel, LPP_GPS_TYPE_ID])
    for (multiplier, field), value in zip(_GPS_FIELDS, (latitude, longitude, altitude)):
        magnitude = int(_f32(_f32(abs(value)) * _f32(multiplier)))
        scaled = -magnitude if value < 0 else magnitude
        if not -(1 << 23) <= scaled < (1 << 23):
            raise CayenneLPPError(f"gps {field} {value} scales to {scaled}, beyond 24 bits")
        body += scaled.to_bytes(3, byteorder="big", signed=True)
    return bytes(body)


def encode(items: list[tuple[int, str, float]]) -> bytes:
    """Encode a list of (channel, lpp_type, value) items into one LPP buffer."""
    out = bytearray()
    for channel, lpp_type, value in items:
        out.extend(encode_item(channel, lpp_type, value))
    return bytes(out)


def entry_size(lpp_type: str) -> int:
    """Encoded byte length of one entry (2-byte header + value)."""
    try:
        return 2 + LPP_TYPES[lpp_type].size
    except KeyError as exc:
        raise CayenneLPPError(f"unknown lpp_type: {lpp_type!r}") from exc


def decode(buffer: bytes) -> list[dict]:
    """Decode a CayenneLPP buffer to a list of dicts.

    For tests, the smoke script, and phase-2 HA mapping. Stops at a
    ``channel == 0`` byte (AES zero-padding in a decrypted response).
    """
    out: list[dict] = []
    i = 0
    n = len(buffer)
    while i + 2 <= n:
        channel = buffer[i]
        if channel == 0:
            break
        type_id = buffer[i + 1]
        if type_id == LPP_GPS_TYPE_ID:
            start, end = i + 2, i + GPS_ENTRY_SIZE
            if end > n:
                raise CayenneLPPError(f"truncated value for type gps at offset {start}")
            value = tuple(
                int.from_bytes(buffer[start + 3 * k : start + 3 * k + 3], "big", signed=True)
                / multiplier
                for k, (multiplier, _) in enumerate(_GPS_FIELDS)
            )
            out.append({"channel": channel, "type": "gps", "type_id": type_id, "value": value})
            i = end
            continue
        entry = _TYPE_BY_ID.get(type_id)
        if entry is None:
            raise CayenneLPPError(f"unknown type id {type_id} at offset {i}")
        name, spec = entry
        start, end = i + 2, i + 2 + spec.size
        if end > n:
            raise CayenneLPPError(f"truncated value for type {name} at offset {start}")
        raw = int.from_bytes(buffer[start:end], byteorder="big", signed=spec.signed)
        out.append(
            {"channel": channel, "type": name, "type_id": type_id, "value": raw / spec.multiplier}
        )
        i = end
    return out


def format_value(entry: dict) -> str:
    """Human-readable value of a :func:`decode` entry (GPS as ``lat, lon, alt m``)."""
    if entry["type"] == "gps":
        lat, lon, alt = entry["value"]
        return f"{lat:.4f}, {lon:.4f}, {alt:.2f} m"
    return f"{entry['value']:.3f}"
