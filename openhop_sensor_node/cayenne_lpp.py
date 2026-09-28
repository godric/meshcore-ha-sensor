"""Dependency-free CayenneLPP telemetry encoder/decoder.

Byte-compatible with openHop's authoritative encoder
(`openhop_core/protocol/cayenne_lpp.py`), which itself reproduces MeshCore's
vendored electroniccats/CayenneLPP library. The scaling is done in **single
precision float**, applied to the value and the multiplier, then **truncated
toward zero** — e.g. `4.2 V -> _f32(_f32(4.2) * _f32(100)) = 419.99998 -> 419`
(0x01A3). This float rounding is reproduced here so encoded bytes match the
firmware/core exactly for in-range values. Values are MSB-first (big-endian).

Only the six types openHop's encoder defines are supported; each is verified
against `openhop_core/protocol/cayenne_lpp.py:15-36`. Out-of-range values are
**rejected** (the firmware silently wraps low bytes; a virtual sensor should not
emit corrupt telemetry), and configured item ranges are checked at startup.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

# Max CayenneLPP bytes in a telemetry RESPONSE (battery entry + items), leaving
# headroom under MeshCore's per-packet payload budget (AGENT.md §3.3).
MAX_TELEMETRY_LPP_BYTES = 128


@dataclass(frozen=True)
class LppType:
    type_id: int
    size: int
    multiplier: int
    signed: bool


# name -> LppType (openhop_core/protocol/cayenne_lpp.py:15-36).
LPP_TYPES: dict[str, LppType] = {
    "temperature": LppType(0x67, 2, 10, True),
    "relative_humidity": LppType(0x68, 1, 2, False),
    "barometric_pressure": LppType(0x73, 2, 10, False),
    "voltage": LppType(0x74, 2, 100, False),
    "current": LppType(0x75, 2, 1000, True),
    "power": LppType(0x80, 2, 1, False),
}

_TYPE_BY_ID: dict[int, tuple[str, LppType]] = {t.type_id: (n, t) for n, t in LPP_TYPES.items()}


class CayenneLPPError(ValueError):
    """Raised for an unknown type or an out-of-range value/channel."""


def _f32(value: float) -> float:
    """Round a Python double to IEEE-754 single precision (a C ``float``)."""
    return struct.unpack("<f", struct.pack("<f", value))[0]


def encode_item(channel: int, lpp_type: str, value: float) -> bytes:
    """Encode one CayenneLPP entry, byte-identical to openHop/firmware.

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
