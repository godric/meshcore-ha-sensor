"""CayenneLPP encoder/decoder tests.

Wire vectors are byte-identical to the openhop_core library's encoder
(openhop_core/protocol/cayenne_lpp.py), which mirrors MeshCore firmware. See
scripts/check_lpp_parity.py for the full cross-check against that module.
"""

import pytest

from meshcore_ha_sensor import cayenne_lpp as lpp


def test_temperature_vectors():
    assert lpp.encode_item(3, "temperature", 27.2) == bytes.fromhex("036701 10".replace(" ", ""))
    assert lpp.encode_item(1, "temperature", 21.0) == bytes.fromhex("016700d2")
    # Negative -> two's complement (matches firmware).
    assert lpp.encode_item(4, "temperature", -5.0) == bytes.fromhex("0467ffce")


def test_voltage_and_humidity_vectors():
    assert lpp.encode_item(1, "voltage", 3.30) == bytes.fromhex("0174014a")
    assert lpp.encode_item(2, "relative_humidity", 55.5) == bytes.fromhex("02686f")


def test_float32_quantization_matches_core():
    # Two-step single-precision scale + truncate: decimal-config values encode
    # exactly like openhop_core/firmware (NOT Python double arithmetic).
    assert lpp.encode_item(1, "voltage", 4.1) == bytes.fromhex("0174019a")  # 410
    assert lpp.encode_item(1, "voltage", 4.2) == bytes.fromhex("017401a3")  # 419, not 420
    assert lpp.decode(lpp.encode_item(1, "voltage", 4.1))[0]["value"] == 4.10


def test_current_is_signed():
    assert lpp.encode_item(1, "current", 1.5) == bytes.fromhex("017505dc")
    assert lpp.encode_item(1, "current", -1.0) == bytes.fromhex("0175fc18")


def test_truncates_toward_zero():
    # 22.57 C -> 225 (0x00E1), not 226; -22.57 C -> -225 (toward zero).
    assert lpp.encode_item(1, "temperature", 22.57) == bytes.fromhex("016700e1")
    assert lpp.encode_item(1, "temperature", -22.57) == bytes.fromhex("0167ff1f")


def test_roundtrip_multiple_items():
    items = [(1, "voltage", 4.10), (2, "temperature", 21.3), (3, "relative_humidity", 48.0)]
    decoded = lpp.decode(lpp.encode(items))
    assert [(d["channel"], d["type"]) for d in decoded] == [
        (1, "voltage"),
        (2, "temperature"),
        (3, "relative_humidity"),
    ]
    assert decoded[0]["value"] == pytest.approx(4.10, abs=0.01)
    assert decoded[1]["value"] == pytest.approx(21.3, abs=0.1)
    assert decoded[2]["value"] == pytest.approx(48.0, abs=0.5)


def test_out_of_range_value_raises():
    # We reject rather than emit the firmware's silent low-byte wrap.
    with pytest.raises(lpp.CayenneLPPError):
        lpp.encode_item(1, "voltage", 10_000.0)  # 0.01 V/LSB overflows u16
    with pytest.raises(lpp.CayenneLPPError):
        lpp.encode_item(1, "voltage", -1.0)  # negative into an unsigned type


def test_unknown_type_raises():
    with pytest.raises(lpp.CayenneLPPError):
        lpp.encode_item(1, "does_not_exist", 1.0)


def test_decode_stops_on_zero_padding():
    buf = lpp.encode([(1, "voltage", 4.1)]) + b"\x00\x00\x00"
    assert len(lpp.decode(buf)) == 1


def test_gps_matches_firmware_write_gps():
    # int32_t(float(lat) * 10000) etc., low 24 bits big-endian (LPPDataHelpers.h:199-216):
    # 51.5074 -> 515074 = 0x07DC02; -0.1278 -> -1278 = 0xFFFB02; alt 0.
    buf = lpp.encode_gps(1, 51.5074, -0.1278)
    assert buf == bytes.fromhex("018807dc02fffb02000000")
    (entry,) = lpp.decode(buf + lpp.encode_item(2, "temperature", 21.3))[:1]
    assert entry["type"] == "gps"
    assert entry["value"] == pytest.approx((51.5074, -0.1278, 0.0))
    assert lpp.format_value(entry) == "51.5074, -0.1278, 0.00 m"


def test_gps_beyond_24_bits_raises():
    with pytest.raises(lpp.CayenneLPPError):
        lpp.encode_gps(1, 0.0, 0.0, altitude=90_000.0)  # 9,000,000 > 2**23 - 1
