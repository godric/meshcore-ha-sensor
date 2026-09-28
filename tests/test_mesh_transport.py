"""Local verification of the B-raw mesh transport WITHOUT a radio.

Drives the testable core (`_handle_raw`, `build_advert`) with real openhop_core
packets: a simulated sender learns our node via an ADVERT, sends a GET_TELEMETRY
REQ, and we assert the decrypted RESPONSE carries our CayenneLPP. Also covers
replay rejection, advert shape, and identity persistence.

The on-air loop (real modem RF) is out of scope here — see AGENT.md §4.
"""

import asyncio
import contextlib
import struct
import time

import pytest
from openhop_core.companion.constants import (
    CMD_APP_START,
    CMD_SEND_RAW_PACKET,
    FRAME_INBOUND_PREFIX,
    FRAME_OUTBOUND_PREFIX,
    MAX_PAYLOAD_SIZE,
    PUSH_CODE_LOG_RX_DATA,
    RESP_CODE_ERR,
    RESP_CODE_OK,
    RESP_CODE_SELF_INFO,
)
from openhop_core.protocol.constants import (
    ADVERT_FLAG_HAS_NAME,
    ADVERT_FLAG_IS_CHAT_NODE,
    ADVERT_FLAG_IS_SENSOR,
    PAYLOAD_TYPE_ADVERT,
    PAYLOAD_TYPE_REQ,
    PAYLOAD_TYPE_RESPONSE,
)
from openhop_core.protocol.crypto import CryptoUtils
from openhop_core.protocol.identity import Identity, LocalIdentity
from openhop_core.protocol.packet import Packet
from openhop_core.protocol.packet_builder import PacketBuilder
from openhop_core.protocol.utils import parse_advert_payload

from openhop_sensor_node import cayenne_lpp, main, mesh_transport
from openhop_sensor_node.config import ConfigError, Settings
from openhop_sensor_node.mesh_transport import CompanionRawTransport, MeshProtocolError
from openhop_sensor_node.node import SensorNode

ITEMS = [
    {"name": "temperature", "lpp_type": "temperature", "min": 20.0, "max": 20.0},
    {"name": "humidity", "lpp_type": "relative_humidity", "min": 40.0, "max": 40.0},
]


def _make(tmp_path):
    transport = CompanionRawTransport(
        host="127.0.0.1", port=0, data_dir=str(tmp_path), node_name="sens",
        advert_interval_seconds=3600.0, response_delay_seconds=0.0,
    )
    settings = Settings.load(
        {"battery_voltage": 4.1, "telemetry_permissions": 7, "transport": {"mode": "none"},
         "items": ITEMS}
    )
    node = SensorNode(settings, transport)
    transport._setup(node)
    return transport


def _telemetry_req(sender: LocalIdentity, sensor_pub: bytes, ts: int, perm: int = 0x07) -> bytes:
    shared = Identity(sensor_pub).calc_shared_secret(sender.get_private_key())
    inverse = (~perm) & 0xFF
    plaintext = struct.pack("<I", ts) + bytes([0x03, inverse, 0, 0, 0])
    req = PacketBuilder.create_datagram(
        PAYLOAD_TYPE_REQ, Identity(sensor_pub), sender, shared, plaintext, route_type="direct"
    )
    return bytes(req.write_to())


async def test_learns_sender_then_answers_telemetry(tmp_path):
    transport = _make(tmp_path)
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()

    # 1. Learn the sender from its ADVERT.
    adv = PacketBuilder.create_advert(
        sender, "sender", flags=ADVERT_FLAG_IS_CHAT_NODE | ADVERT_FLAG_HAS_NAME, route_type="flood"
    )
    assert await transport._handle_raw(bytes(adv.write_to())) is None
    assert sender.get_public_key() in transport._clients

    # 2. Answer a telemetry REQ; decrypt the RESPONSE and check the LPP.
    ts = int(time.time())
    resp_raw = await transport._handle_raw(_telemetry_req(sender, sensor_pub, ts))
    assert resp_raw is not None

    rp = Packet()
    rp.read_from(resp_raw)
    assert rp.get_payload_type() == PAYLOAD_TYPE_RESPONSE
    shared = Identity(sensor_pub).calc_shared_secret(sender.get_private_key())
    plaintext = CryptoUtils.mac_then_decrypt(shared[:16], shared, bytes(rp.payload[2:]))
    assert struct.unpack("<I", plaintext[:4])[0] == ts  # reflected tag
    decoded = cayenne_lpp.decode(plaintext[4:])
    assert decoded[0]["type"] == "voltage"
    assert decoded[0]["value"] == pytest.approx(4.1, abs=0.01)
    assert {d["type"] for d in decoded} >= {"voltage", "temperature", "relative_humidity"}


async def test_replay_is_rejected(tmp_path):
    transport = _make(tmp_path)
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()
    adv = PacketBuilder.create_advert(
        sender, "s", flags=ADVERT_FLAG_IS_CHAT_NODE | ADVERT_FLAG_HAS_NAME, route_type="flood"
    )
    await transport._handle_raw(bytes(adv.write_to()))

    ts = int(time.time())
    req = _telemetry_req(sender, sensor_pub, ts)
    assert await transport._handle_raw(req) is not None
    # Same timestamp replay: watermark must reject (persistent client), no response.
    assert await transport._handle_raw(req) is None


async def test_unknown_sender_not_answered(tmp_path):
    transport = _make(tmp_path)
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()  # never advertised
    assert await transport._handle_raw(_telemetry_req(sender, sensor_pub, int(time.time()))) is None


def _advert(sender: LocalIdentity) -> bytes:
    adv = PacketBuilder.create_advert(
        sender, "s", flags=ADVERT_FLAG_IS_CHAT_NODE | ADVERT_FLAG_HAS_NAME, route_type="flood"
    )
    return bytes(adv.write_to())


async def test_restart_keeps_senders_and_replay_watermark(tmp_path):
    first = _make(tmp_path)
    sensor_pub = bytes.fromhex(first.public_key_hex)
    sender = LocalIdentity()
    await first._handle_raw(_advert(sender))
    ts = int(time.time())
    req = _telemetry_req(sender, sensor_pub, ts)
    assert await first._handle_raw(req) is not None

    # Restart (same data dir); the sender does NOT re-advertise.
    second = _make(tmp_path)
    assert await second._handle_raw(req) is None  # captured REQ still a replay
    assert await second._handle_raw(_telemetry_req(sender, sensor_pub, ts + 1)) is not None


async def test_unreadable_senders_file_is_ignored_then_rewritten(tmp_path):
    path = tmp_path / mesh_transport.SENDERS_FILE
    path.write_text("{not json")
    transport = _make(tmp_path)  # must not raise: senders are re-learnable
    assert transport._clients == {}
    sender = LocalIdentity()
    await transport._handle_raw(_advert(sender))
    restarted = _make(tmp_path)
    assert sender.get_public_key() in restarted._clients


async def test_sender_table_evicts_least_recently_heard(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh_transport, "MAX_KNOWN_SENDERS", 2)
    transport = _make(tmp_path)
    old, recent, new = LocalIdentity(), LocalIdentity(), LocalIdentity()
    await transport._handle_raw(_advert(old))
    await transport._handle_raw(_advert(recent))
    transport._clients[old.get_public_key()].last_seen -= 3600  # heard an hour ago
    await transport._handle_raw(_advert(new))

    kept = set(_make(tmp_path)._clients)  # after restart, from disk
    assert kept == {recent.get_public_key(), new.get_public_key()}


def test_build_advert_is_sensor_type(tmp_path):
    transport = _make(tmp_path)
    pkt = Packet()
    pkt.read_from(transport.build_advert())
    assert pkt.get_payload_type() == PAYLOAD_TYPE_ADVERT
    parsed = parse_advert_payload(pkt.get_payload())
    assert bytes.fromhex(parsed["pubkey"]) == bytes.fromhex(transport.public_key_hex)
    appdata = parsed["appdata"]
    if isinstance(appdata, str):
        appdata = bytes.fromhex(appdata)
    assert appdata[0] & 0x0F == ADVERT_FLAG_IS_SENSOR  # node-type nibble = SENSOR (4)
    assert appdata[0] & ADVERT_FLAG_HAS_NAME  # name present


def test_identity_persists_across_instances(tmp_path):
    first = _make(tmp_path).public_key_hex
    second = CompanionRawTransport(
        host="x", port=0, data_dir=str(tmp_path), node_name="sens"
    ).public_key_hex
    assert first == second


async def test_forged_advert_rejected(tmp_path):
    transport = _make(tmp_path)
    sender = LocalIdentity()
    adv = PacketBuilder.create_advert(
        sender, "spoof", flags=ADVERT_FLAG_IS_CHAT_NODE | ADVERT_FLAG_HAS_NAME, route_type="flood"
    )
    raw = bytearray(adv.write_to())
    raw[-1] ^= 0xFF  # corrupt appdata -> self-signature no longer verifies
    await transport._handle_raw(bytes(raw))
    assert sender.get_public_key() not in transport._clients


async def test_raw_transport_serves_and_stops(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENHOP_PLUGIN_DATA", raising=False)
    settings = Settings.load(
        {
            "transport": {"mode": "companion_raw", "companion_host": "127.0.0.1", "companion_port": 0},
            "items": ITEMS,
        }
    )
    transport = main._build_transport(settings)
    assert isinstance(transport, CompanionRawTransport)  # not the loopback demo path
    node = SensorNode(settings, transport)
    await node.start()
    await asyncio.sleep(0.05)  # let _run attempt (and fail) to connect
    await node.stop()  # must tear down cleanly


class _FakeBridge:
    """Minimal Companion frame server: SELF_INFO handshake, records CMD65 injects,
    replies OK/ERR, and can push 0x88 raw-RX frames to the client."""

    def __init__(self, ok: bool = True) -> None:
        self.injected: list[bytes] = []
        self.ok = ok
        self._server = None
        self._writer = None
        self.port = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer) -> None:
        self._writer = writer
        try:
            while True:
                prefix = await reader.readexactly(1)
                if prefix[0] != FRAME_INBOUND_PREFIX:
                    return
                ln = struct.unpack("<H", await reader.readexactly(2))[0]
                payload = await reader.readexactly(ln)
                await self._on_cmd(payload, writer)
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            return

    async def _on_cmd(self, payload: bytes, writer) -> None:
        code = payload[0]
        if code == CMD_APP_START:
            await self._reply(writer, bytes([RESP_CODE_SELF_INFO]) + b"\x00" * 20)
        elif code == CMD_SEND_RAW_PACKET:
            self.injected.append(bytes(payload[2:]))
            reply = bytes([RESP_CODE_OK]) if self.ok else bytes([RESP_CODE_ERR, 3])
            await self._reply(writer, reply)

    async def _reply(self, writer, payload: bytes) -> None:
        writer.write(bytes([FRAME_OUTBOUND_PREFIX]) + struct.pack("<H", len(payload)) + payload)
        await writer.drain()

    async def push_raw(self, raw: bytes, snr: int = 10, rssi: int = -50) -> None:
        payload = bytes([PUSH_CODE_LOG_RX_DATA, snr & 0xFF, rssi & 0xFF]) + raw
        await self._reply(self._writer, payload)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 0.5)


async def _until(pred, timeout: float = 2.0) -> bool:
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return False


async def test_frame_loop_handshake_advert_and_reply(tmp_path):
    bridge = _FakeBridge()
    await bridge.start()
    transport = CompanionRawTransport(
        host="127.0.0.1", port=bridge.port, data_dir=str(tmp_path), node_name="sens",
        advert_interval_seconds=3600.0, response_delay_seconds=0.0,
    )
    node = SensorNode(
        Settings.load({"battery_voltage": 4.1, "telemetry_permissions": 7, "items": ITEMS}),
        transport,
    )
    await node.start()
    try:
        # Handshake completed + first SENSOR advert injected via CMD65.
        assert await _until(lambda: len(bridge.injected) >= 1)
        adv = Packet()
        adv.read_from(bridge.injected[0])
        assert adv.get_payload_type() == PAYLOAD_TYPE_ADVERT

        # Learn a sender, then push a telemetry REQ; expect a RESPONSE inject.
        sensor_pub = bytes.fromhex(transport.public_key_hex)
        sender = LocalIdentity()
        sadv = PacketBuilder.create_advert(
            sender, "s", flags=ADVERT_FLAG_IS_CHAT_NODE | ADVERT_FLAG_HAS_NAME, route_type="flood"
        )
        await bridge.push_raw(bytes(sadv.write_to()))
        ts = int(time.time())
        await bridge.push_raw(_telemetry_req(sender, sensor_pub, ts))
        assert await _until(lambda: len(bridge.injected) >= 2)

        resp = Packet()
        resp.read_from(bridge.injected[-1])
        assert resp.get_payload_type() == PAYLOAD_TYPE_RESPONSE
        shared = Identity(sensor_pub).calc_shared_secret(sender.get_private_key())
        plaintext = CryptoUtils.mac_then_decrypt(shared[:16], shared, bytes(resp.payload[2:]))
        assert struct.unpack("<I", plaintext[:4])[0] == ts
        assert {d["type"] for d in cayenne_lpp.decode(plaintext[4:])} >= {"voltage", "temperature"}
    finally:
        await node.stop()
        await bridge.close()


async def test_frame_loop_survives_inject_err(tmp_path):
    bridge = _FakeBridge(ok=False)
    await bridge.start()
    transport = CompanionRawTransport(
        host="127.0.0.1", port=bridge.port, data_dir=str(tmp_path), node_name="s",
        advert_interval_seconds=0.1, response_delay_seconds=0.0,
    )
    node = SensorNode(Settings.load({"items": ITEMS}), transport)
    await node.start()
    try:
        assert await _until(lambda: len(bridge.injected) >= 1)  # advert attempted, got ERR
        await asyncio.sleep(0.15)  # loop keeps running despite ERR
        assert len(bridge.injected) >= 2  # retried on the next interval
    finally:
        await node.stop()
        await bridge.close()


async def test_reader_rejects_oversized_frame(tmp_path):
    transport = _make(tmp_path)
    reader = asyncio.StreamReader()
    reader.feed_data(bytes([FRAME_OUTBOUND_PREFIX]) + struct.pack("<H", MAX_PAYLOAD_SIZE + 1))
    reader.feed_eof()
    with pytest.raises(MeshProtocolError):
        await transport._reader_loop(reader)


def test_identity_file_is_private(tmp_path):
    import stat

    _make(tmp_path)
    key = tmp_path / "sensor_identity.hex"
    assert key.is_file()
    assert stat.S_IMODE(key.stat().st_mode) == 0o600


def test_invalid_identity_file_refuses_to_rotate(tmp_path):
    key = tmp_path / "sensor_identity.hex"
    key.write_text("not-a-valid-seed")
    with pytest.raises(ConfigError):
        CompanionRawTransport(host="x", port=0, data_dir=str(tmp_path), node_name="s")
    assert key.read_text() == "not-a-valid-seed"  # never silently overwritten


def test_identity_loose_permissions_tightened(tmp_path):
    import stat

    key = tmp_path / "sensor_identity.hex"
    expected = LocalIdentity(bytes.fromhex(seed := LocalIdentity().get_signing_key_bytes().hex()))
    key.write_text(seed)
    key.chmod(0o644)
    transport = CompanionRawTransport(host="x", port=0, data_dir=str(tmp_path), node_name="s")
    assert stat.S_IMODE(key.stat().st_mode) == 0o600  # tightened on load
    assert transport.public_key_hex == expected.get_public_key().hex()  # loaded, not rotated


async def test_self_advert_not_learned(tmp_path):
    # A re-flooded copy of our own advert must not enter the client map.
    transport = _make(tmp_path)
    await transport._handle_raw(transport.build_advert())
    assert bytes.fromhex(transport.public_key_hex) not in transport._clients


def test_configured_identity_key_takes_precedence(tmp_path):
    seed = LocalIdentity().get_signing_key_bytes().hex()
    expected = LocalIdentity(bytes.fromhex(seed)).get_public_key().hex()
    t = CompanionRawTransport(
        host="x", port=0, data_dir=str(tmp_path), identity_key=seed, node_name="s"
    )
    assert t.public_key_hex == expected
    # Configured key is authoritative — no on-disk seed file is written.
    assert not (tmp_path / "sensor_identity.hex").exists()


def test_invalid_configured_identity_key_raises(tmp_path):
    with pytest.raises(ConfigError):
        CompanionRawTransport(
            host="x", port=0, data_dir=str(tmp_path), identity_key="not-hex", node_name="s"
        )
