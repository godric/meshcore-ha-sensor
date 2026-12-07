"""Local verification of the companion mesh transport WITHOUT a radio.

Drives the testable core (`_on_push`, `_handle_raw`, `build_advert`) with real
openhop_core packets: the companion tells us about a sender (stored contact or
pushed advert), the sender sends a GET_TELEMETRY REQ, and we assert the
decrypted RESPONSE carries our CayenneLPP. Also covers replay rejection, the
bounded peer table, advert shape, identity persistence, and the frame loop
against a fake companion.

The on-air loop (real modem RF) is out of scope here — see AGENT.md §4.
"""

import asyncio
import contextlib
import logging
import os
import struct
import time
from types import SimpleNamespace

import pytest
from openhop_core.companion.constants import (
    CMD_APP_START,
    CMD_GET_CONTACTS,
    CMD_SEND_RAW_PACKET,
    FRAME_INBOUND_PREFIX,
    FRAME_OUTBOUND_PREFIX,
    MAX_PAYLOAD_SIZE,
    PUSH_CODE_ADVERT,
    PUSH_CODE_LOG_RX_DATA,
    PUSH_CODE_NEW_ADVERT,
    RESP_CODE_CONTACT,
    RESP_CODE_CONTACTS_START,
    RESP_CODE_CURR_TIME,
    RESP_CODE_END_OF_CONTACTS,
    RESP_CODE_ERR,
    RESP_CODE_OK,
    RESP_CODE_SELF_INFO,
)
from openhop_core.protocol.constants import (
    ADVERT_FLAG_HAS_NAME,
    ADVERT_FLAG_IS_CHAT_NODE,
    ADVERT_FLAG_IS_SENSOR,
    PAYLOAD_TYPE_ADVERT,
    PAYLOAD_TYPE_PATH,
    PAYLOAD_TYPE_REQ,
    PAYLOAD_TYPE_RESPONSE,
)
from openhop_core.protocol.crypto import CryptoUtils
from openhop_core.protocol.identity import Identity, LocalIdentity
from openhop_core.protocol.packet import Packet
from openhop_core.protocol.packet_builder import PacketBuilder
from openhop_core.protocol.utils import parse_advert_payload

from meshcore_ha_sensor import cayenne_lpp, main, mesh_transport
from meshcore_ha_sensor.config import ConfigError, Settings
from meshcore_ha_sensor.mesh_transport import CompanionRawTransport, MeshProtocolError
from meshcore_ha_sensor.node import SensorNode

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
        {"latitude": 51.5074, "longitude": -0.1278, "telemetry_permissions": 7,
         "companion": {"host": "127.0.0.1"}, "items": ITEMS}
    )
    transport._setup(SensorNode(settings))
    return transport


def _telemetry_req(sender: LocalIdentity, sensor_pub: bytes, ts: int, perm: int = 0x07) -> bytes:
    shared = Identity(sensor_pub).calc_shared_secret(sender.get_private_key())
    inverse = (~perm) & 0xFF
    plaintext = struct.pack("<I", ts) + bytes([0x03, inverse, 0, 0, 0])
    req = PacketBuilder.create_datagram(
        PAYLOAD_TYPE_REQ, Identity(sensor_pub), sender, shared, plaintext, route_type="direct"
    )
    return bytes(req.write_to())


def _contact_frame(code: int, pubkey: bytes, name: str = "s", node_type: int = 1) -> bytes:
    """A firmware contact frame (``MyMesh::writeContactRespFrame`` layout)."""
    return (
        bytes([code])
        + pubkey
        + bytes([node_type, 0, 0xFF])  # type (1 chat, 2 repeater), flags, out_path_len
        + bytes(64)  # out_path
        + name.encode().ljust(32, b"\0")
        + struct.pack("<IiiI", 0, 0, 0, 0)  # last_advert, lat, lon, lastmod
    )


def _heard(transport: CompanionRawTransport, sender: LocalIdentity) -> None:
    """The companion pushes a verified advert from ``sender``."""
    pubkey = sender.get_public_key()
    transport._on_push(PUSH_CODE_NEW_ADVERT, _contact_frame(PUSH_CODE_NEW_ADVERT, pubkey))


def _decrypt_response(raw: bytes, sensor_pub: bytes, sender: LocalIdentity) -> bytes:
    rp = Packet()
    rp.read_from(raw)
    assert rp.get_payload_type() == PAYLOAD_TYPE_RESPONSE
    shared = Identity(sensor_pub).calc_shared_secret(sender.get_private_key())
    return CryptoUtils.mac_then_decrypt(shared[:16], shared, bytes(rp.payload[2:]))


async def test_pushed_advert_then_answers_telemetry(tmp_path):
    transport = _make(tmp_path)
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()
    _heard(transport, sender)

    ts = int(time.time())
    resp_raw = await transport._handle_raw(_telemetry_req(sender, sensor_pub, ts))
    assert resp_raw is not None
    plaintext = _decrypt_response(resp_raw, sensor_pub, sender)
    assert struct.unpack("<I", plaintext[:4])[0] == ts  # reflected tag
    decoded = cayenne_lpp.decode(plaintext[4:])
    assert decoded[0]["type"] == "gps"
    assert decoded[0]["value"][:2] == pytest.approx((51.5074, -0.1278))
    assert {d["type"] for d in decoded} >= {"gps", "temperature", "relative_humidity"}


async def test_replay_is_rejected(tmp_path):
    transport = _make(tmp_path)
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()
    _heard(transport, sender)

    req = _telemetry_req(sender, sensor_pub, int(time.time()))
    assert await transport._handle_raw(req) is not None
    # Same timestamp replay: watermark must reject (persistent client), no response.
    assert await transport._handle_raw(req) is None


async def test_unknown_sender_not_answered(tmp_path):
    transport = _make(tmp_path)
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()  # never heard by the companion
    assert await transport._handle_raw(_telemetry_req(sender, sensor_pub, int(time.time()))) is None


async def test_raw_advert_alone_does_not_make_sender_known(tmp_path):
    # Only adverts the companion verified and pushed count; a raw advert frame
    # (which could carry a forged signature) teaches nothing.
    transport = _make(tmp_path)
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()
    adv = PacketBuilder.create_advert(
        sender, "s", flags=ADVERT_FLAG_IS_CHAT_NODE | ADVERT_FLAG_HAS_NAME, route_type="flood"
    )
    await transport._handle_raw(bytes(adv.write_to()))
    assert await transport._handle_raw(_telemetry_req(sender, sensor_pub, int(time.time()))) is None


@pytest.mark.parametrize(
    ("path_len_byte", "path_bytes"),
    [
        (63, 63),  # 63 hops of 1-byte hashes
        ((1 << 6) | 32, 64),  # 32 hops of 2-byte hashes: MAX_PATH_SIZE
    ],
)
async def test_reply_to_the_longest_path_fits_one_command_frame(
    tmp_path, path_len_byte, path_bytes
):
    # A flood REQ is answered with a path-return that carries the REQ's path back.
    # At the full LPP budget it must still be built and fit CMD_SEND_RAW_PACKET.
    transport = _make(tmp_path)

    class FullBudgetNode:
        def telemetry_lpp(self, perm_mask: int) -> bytes:
            return bytes(cayenne_lpp.MAX_TELEMETRY_LPP_BYTES)

    transport._setup(FullBudgetNode())
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()
    _heard(transport, sender)
    shared = Identity(sensor_pub).calc_shared_secret(sender.get_private_key())
    plaintext = struct.pack("<I", int(time.time())) + bytes([0x03, 0xF8, 0, 0, 0])
    req = PacketBuilder.create_datagram(
        PAYLOAD_TYPE_REQ, Identity(sensor_pub), sender, shared, plaintext, route_type="flood"
    )
    req.path = bytearray(range(1, path_bytes + 1))
    req.path_len = path_len_byte
    reply = await transport._handle_raw(bytes(req.write_to()))
    assert reply is not None
    assert 2 + len(reply) <= MAX_PAYLOAD_SIZE  # CMD65 header + packet


def test_peer_table_forgets_least_recently_heard(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh_transport, "MAX_KNOWN_SENDERS", 2)
    transport = _make(tmp_path)
    old, recent, new = LocalIdentity(), LocalIdentity(), LocalIdentity()
    _heard(transport, old)
    _heard(transport, recent)
    # An existing contact advertised again: pubkey-only push.
    transport._on_push(PUSH_CODE_ADVERT, bytes([PUSH_CODE_ADVERT]) + old.get_public_key())
    _heard(transport, new)
    assert set(transport._clients) == {old.get_public_key(), new.get_public_key()}


def _make_allowlisted(tmp_path, allowed: list[LocalIdentity]) -> CompanionRawTransport:
    settings = Settings.load(
        {
            "companion": {"host": "127.0.0.1"},
            "data_dir": str(tmp_path),
            "allowed_requesters": [i.get_public_key().hex() for i in allowed],
            "items": ITEMS,
        }
    )
    transport = main._build_transport(settings)
    transport._setup(SensorNode(settings))
    return transport


async def test_allowlisted_requester_is_answered_without_any_advert(tmp_path):
    friend = LocalIdentity()
    transport = _make_allowlisted(tmp_path, [friend])
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    ts = int(time.time())
    reply = await transport._handle_raw(_telemetry_req(friend, sensor_pub, ts))
    assert reply is not None
    assert struct.unpack("<I", _decrypt_response(reply, sensor_pub, friend)[:4])[0] == ts


async def test_unlisted_requester_is_refused_even_when_heard(tmp_path):
    friend, stranger = LocalIdentity(), LocalIdentity()
    transport = _make_allowlisted(tmp_path, [friend])
    _heard(transport, stranger)  # the companion verified and pushed its advert
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    assert await transport._handle_raw(_telemetry_req(stranger, sensor_pub, int(time.time()))) is None


def test_own_advert_is_not_a_sender(tmp_path):
    transport = _make(tmp_path)
    own = bytes.fromhex(transport.public_key_hex)
    transport._on_push(PUSH_CODE_NEW_ADVERT, _contact_frame(PUSH_CODE_NEW_ADVERT, own))
    assert own not in transport._clients


@pytest.mark.parametrize(("mode", "hash_bytes"), [(0, 1), (1, 2), (2, 3)])
def test_advert_floods_with_the_configured_path_hash_size(tmp_path, mode, hash_bytes):
    settings = Settings.load(
        {
            "companion": {"host": "127.0.0.1"},
            "data_dir": str(tmp_path),
            "path_hash_mode": mode,
            "items": ITEMS,
        }
    )
    pkt = Packet()
    pkt.read_from(main._build_transport(settings).build_advert())
    assert pkt.get_path_hash_count() == 0  # freshly originated
    assert pkt.get_path_hash_size() == hash_bytes  # bytes each repeater will append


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


async def test_transport_stops_cleanly_while_companion_unreachable(tmp_path):
    settings = Settings.load(
        {
            "companion": {"host": "127.0.0.1", "port": 1},  # nothing listens there
            "data_dir": str(tmp_path),
            "items": ITEMS,
        }
    )
    transport = main._build_transport(settings)
    await transport.start(SensorNode(settings))
    await asyncio.sleep(0.05)  # let _run attempt (and fail) to connect
    await transport.stop()  # must tear down cleanly


class _FakeBridge:
    """Minimal companion frame server: SELF_INFO handshake, a stored contact list
    for CMD_GET_CONTACTS, records CMD65 injects (OK/ERR), and pushes frames."""

    def __init__(self, ok: bool = True, contacts: list[bytes] = ()) -> None:
        self.injected: list[bytes] = []
        self.ok = ok
        self.contacts = list(contacts)  # stored contact pubkeys
        self._server = None
        self._writer = None
        self.port = 0
        self.connections = 0
        self.setups = 0  # connections that loaded the contacts (client setup done)
        self.eofs = 0  # connections the client closed

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer) -> None:
        self._writer = writer
        self.connections += 1
        try:
            while True:
                prefix = await reader.readexactly(1)
                if prefix[0] != FRAME_INBOUND_PREFIX:
                    return
                ln = struct.unpack("<H", await reader.readexactly(2))[0]
                payload = await reader.readexactly(ln)
                await self._on_cmd(payload, writer)
        except asyncio.IncompleteReadError:
            self.eofs += 1
        except (ConnectionError, asyncio.CancelledError):
            return

    async def _on_cmd(self, payload: bytes, writer) -> None:
        code = payload[0]
        if code == CMD_APP_START:
            await self._reply(writer, bytes([RESP_CODE_SELF_INFO]) + b"\x00" * 20)
        elif code == CMD_GET_CONTACTS:
            await self._reply(
                writer, bytes([RESP_CODE_CONTACTS_START]) + struct.pack("<I", len(self.contacts))
            )
            for pubkey in self.contacts:
                await self._reply(writer, _contact_frame(RESP_CODE_CONTACT, pubkey))
            await self._reply(writer, bytes([RESP_CODE_END_OF_CONTACTS]) + struct.pack("<I", 0))
            self.setups += 1
        elif code == CMD_SEND_RAW_PACKET:
            self.injected.append(bytes(payload[2:]))
            reply = bytes([RESP_CODE_OK]) if self.ok else bytes([RESP_CODE_ERR, 3])
            await self._reply(writer, reply)

    async def _reply(self, writer, payload: bytes) -> None:
        writer.write(bytes([FRAME_OUTBOUND_PREFIX]) + struct.pack("<H", len(payload)) + payload)
        await writer.drain()

    async def push(self, payload: bytes) -> None:
        await self._reply(self._writer, payload)

    async def push_raw(self, raw: bytes, snr: int = 10, rssi: int = -50) -> None:
        await self.push(bytes([PUSH_CODE_LOG_RX_DATA, snr & 0xFF, rssi & 0xFF]) + raw)

    async def send_bytes(self, data: bytes) -> None:
        """Write unframed bytes (e.g. garbage) to the current client."""
        self._writer.write(data)
        await self._writer.drain()

    def drop(self) -> None:
        """Close the current client connection (companion rebooting)."""
        self._writer.close()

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


async def test_frame_loop_answers_stored_contacts_and_pushed_adverts(tmp_path):
    stored, newcomer = LocalIdentity(), LocalIdentity()
    bridge = _FakeBridge(contacts=[stored.get_public_key()])
    await bridge.start()
    transport = CompanionRawTransport(
        host="127.0.0.1", port=bridge.port, data_dir=str(tmp_path), node_name="sens",
        advert_interval_seconds=3600.0, response_delay_seconds=0.0,
    )
    await transport.start(
        SensorNode(
            Settings.load(
                {"telemetry_permissions": 7, "companion": {"host": "127.0.0.1"}, "items": ITEMS}
            )
        )
    )
    try:
        # Handshake + contact sync completed, first SENSOR advert injected via CMD65.
        assert await _until(lambda: len(bridge.injected) >= 1)
        adv = Packet()
        adv.read_from(bridge.injected[0])
        assert adv.get_payload_type() == PAYLOAD_TYPE_ADVERT

        # A contact the companion had stored before we connected: answered as is.
        sensor_pub = bytes.fromhex(transport.public_key_hex)
        ts = int(time.time())
        await bridge.push_raw(_telemetry_req(stored, sensor_pub, ts))
        assert await _until(lambda: len(bridge.injected) >= 2)
        plaintext = _decrypt_response(bridge.injected[-1], sensor_pub, stored)
        assert struct.unpack("<I", plaintext[:4])[0] == ts
        assert {d["type"] for d in cayenne_lpp.decode(plaintext[4:])} >= {"temperature"}

        # A node first heard now: the companion pushes its verified advert.
        await bridge.push(
            _contact_frame(PUSH_CODE_NEW_ADVERT, newcomer.get_public_key(), name="new")
        )
        await bridge.push_raw(_telemetry_req(newcomer, sensor_pub, ts))
        assert await _until(lambda: len(bridge.injected) >= 3)
        plaintext = _decrypt_response(bridge.injected[-1], sensor_pub, newcomer)
        assert struct.unpack("<I", plaintext[:4])[0] == ts
    finally:
        await transport.stop()
        await bridge.close()


async def test_idle_heartbeats_do_not_desync_the_next_reply(tmp_path, caplog):
    # openHop's frame server sends RESP_CODE_CURR_TIME every 15 s while idle
    # (openhop_core frame_server/transport.py). Hours of them must not be taken
    # for the reply to the next CMD_SEND_RAW_PACKET.
    stored = LocalIdentity()
    bridge = _FakeBridge(contacts=[stored.get_public_key()])
    await bridge.start()
    transport = CompanionRawTransport(
        host="127.0.0.1", port=bridge.port, data_dir=str(tmp_path), node_name="s",
        advert_interval_seconds=3600.0, response_delay_seconds=0.0,
        reconnect_delays=(0.01,),
    )
    caplog.set_level(logging.INFO, logger="meshcore_ha_sensor")
    await transport.start(
        SensorNode(Settings.load({"companion": {"host": "127.0.0.1"}, "items": ITEMS}))
    )
    try:
        assert await _until(lambda: len(bridge.injected) >= 1)  # connected, advert sent
        for _ in range(10):  # ~2.5 idle minutes of heartbeats
            await bridge.push(bytes([RESP_CODE_CURR_TIME]) + struct.pack("<I", int(time.time())))
        sensor_pub = bytes.fromhex(transport.public_key_hex)
        await bridge.push_raw(_telemetry_req(stored, sensor_pub, int(time.time())))
        # The reply's OK was matched to it (not lost among heartbeats) ...
        assert await _until(lambda: "answered telemetry REQ" in caplog.text)
        await asyncio.sleep(0.1)
        assert bridge.connections == 1  # ... and the connection was never dropped
    finally:
        await transport.stop()
        await bridge.close()


async def test_frame_loop_survives_inject_err(tmp_path):
    bridge = _FakeBridge(ok=False)
    await bridge.start()
    transport = CompanionRawTransport(
        host="127.0.0.1", port=bridge.port, data_dir=str(tmp_path), node_name="s",
        advert_interval_seconds=0.1, response_delay_seconds=0.0,
    )
    await transport.start(
        SensorNode(Settings.load({"companion": {"host": "127.0.0.1"}, "items": ITEMS}))
    )
    try:
        assert await _until(lambda: len(bridge.injected) >= 1)  # advert attempted, got ERR
        await asyncio.sleep(0.15)  # loop keeps running despite ERR
        assert len(bridge.injected) >= 2  # retried on the next interval
    finally:
        await transport.stop()
        await bridge.close()


async def test_protocol_error_closes_the_connection_before_reconnecting(tmp_path):
    # The stock companion takes one TCP client: a broken connection must be
    # closed right away, not left open while we back off and reconnect.
    bridge = _FakeBridge()
    await bridge.start()
    transport = CompanionRawTransport(
        host="127.0.0.1", port=bridge.port, data_dir=str(tmp_path), node_name="s",
        advert_interval_seconds=3600.0, response_delay_seconds=0.0,
    )
    await transport.start(
        SensorNode(Settings.load({"companion": {"host": "127.0.0.1"}, "items": ITEMS}))
    )
    try:
        assert await _until(lambda: len(bridge.injected) >= 1)  # connected and serving
        await bridge.send_bytes(b"\x00")  # not a frame prefix -> protocol error
        assert await _until(lambda: bridge.eofs >= 1, timeout=0.5)
        assert bridge.connections == 1  # closed during the backoff, not replaced
    finally:
        await transport.stop()
        await bridge.close()


async def test_reconnect_delay_resets_after_a_working_connection(tmp_path):
    # Short first delay, long second one: once a connection worked, every loss
    # must restart from the first delay instead of climbing towards the maximum.
    bridge = _FakeBridge()
    await bridge.start()
    transport = CompanionRawTransport(
        host="127.0.0.1", port=bridge.port, data_dir=str(tmp_path), node_name="s",
        advert_interval_seconds=3600.0, response_delay_seconds=0.0,
        reconnect_delays=(0.01, 30.0),
    )
    await transport.start(
        SensorNode(Settings.load({"companion": {"host": "127.0.0.1"}, "items": ITEMS}))
    )
    try:
        for expected in (1, 2, 3):
            assert await _until(lambda n=expected: bridge.setups >= n)  # connected + set up
            bridge.drop()
    finally:
        await transport.stop()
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


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_unwritable_data_dir_is_a_config_error(tmp_path):
    # e.g. a Docker bind mount not owned by the container user
    data_dir = tmp_path / "state"
    data_dir.mkdir(mode=0o500)
    try:
        with pytest.raises(ConfigError, match="cannot write"):
            CompanionRawTransport(host="x", port=0, data_dir=str(data_dir), node_name="s")
    finally:
        data_dir.chmod(0o700)


def test_identity_loose_permissions_tightened(tmp_path):
    import stat

    key = tmp_path / "sensor_identity.hex"
    expected = LocalIdentity(bytes.fromhex(seed := LocalIdentity().get_signing_key_bytes().hex()))
    key.write_text(seed)
    key.chmod(0o644)
    transport = CompanionRawTransport(host="x", port=0, data_dir=str(tmp_path), node_name="s")
    assert stat.S_IMODE(key.stat().st_mode) == 0o600  # tightened on load
    assert transport.public_key_hex == expected.get_public_key().hex()  # loaded, not rotated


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


def _login_req(sender: LocalIdentity, sensor_pub: bytes, password: str = "") -> bytes:
    """A MeshCore app login (ANON_REQ), as sent before requesting telemetry."""
    contact = SimpleNamespace(public_key=sensor_pub.hex(), type=4, out_path_len=-1)
    return bytes(PacketBuilder.create_login_packet(contact, sender, password).write_to())


async def test_guest_login_is_accepted_and_teaches_the_sender(tmp_path):
    transport = _make(tmp_path)
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()  # never heard by the companion

    reply = await transport._handle_raw(_login_req(sender, sensor_pub))
    assert reply is not None
    rp = Packet()
    rp.read_from(reply)
    assert rp.get_payload_type() == PAYLOAD_TYPE_PATH  # flood login -> path return
    # The login carried the full pubkey, so the follow-up telemetry REQ resolves.
    assert await transport._handle_raw(_telemetry_req(sender, sensor_pub, int(time.time()) + 1))


async def test_login_for_another_node_is_ignored(tmp_path):
    transport = _make(tmp_path)
    other = LocalIdentity()
    assert await transport._handle_raw(_login_req(LocalIdentity(), other.get_public_key())) is None


async def test_allowlist_refuses_a_strangers_login(tmp_path):
    friend, stranger = LocalIdentity(), LocalIdentity()
    transport = _make_allowlisted(tmp_path, [friend])
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    assert await transport._handle_raw(_login_req(stranger, sensor_pub)) is None
    assert await transport._handle_raw(_login_req(friend, sensor_pub)) is not None


async def test_reply_summary_names_the_requester_and_both_routes(tmp_path):
    transport = _make(tmp_path)
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()
    pubkey = sender.get_public_key()
    transport._on_push(PUSH_CODE_NEW_ADVERT, _contact_frame(PUSH_CODE_NEW_ADVERT, pubkey, "Phone"))

    login = Packet()
    login.read_from(_login_req(sender, sensor_pub))
    login.set_path(bytes([0x27, 0x93]))  # relayed by two repeaters
    _raw, summary = await transport._handle_rx(bytes(login.write_to()))
    me = sensor_pub[:1].hex().upper()
    caller = pubkey[:1].hex().upper()
    assert summary.startswith(f"login from 'Phone' key={pubkey.hex()} (")
    assert f"  in:  flood, 2 hops, 1-byte hashes: {caller} -> 27 -> 93 -> {me}\n" in summary
    assert f"\n    {caller}  Phone\n    27\n    93\n    {me}  sens (this sensor)\n" in summary
    assert "  out: flood (relayed by every repeater; no fixed route), as a PATH return" in summary

    _raw, summary = await transport._handle_rx(_telemetry_req(sender, sensor_pub, int(time.time())))
    assert summary.startswith(f"telemetry REQ from 'Phone' key={pubkey.hex()}")
    assert "  in:  direct (the route is consumed on the way" in summary


async def test_reconnect_does_not_advertise_again(tmp_path):
    bridge = _FakeBridge()
    await bridge.start()
    transport = CompanionRawTransport(
        host="127.0.0.1", port=bridge.port, data_dir=str(tmp_path), node_name="s",
        advert_interval_seconds=3600.0, response_delay_seconds=0.0, reconnect_delays=(0.01,),
    )
    await transport.start(
        SensorNode(Settings.load({"companion": {"host": "127.0.0.1"}, "items": ITEMS}))
    )
    try:
        assert await _until(lambda: len(bridge.injected) == 1)  # startup advert
        bridge.drop()
        assert await _until(lambda: bridge.setups == 2)
        await asyncio.sleep(0.1)
        assert len(bridge.injected) == 1  # the advert schedule survived the reconnect
    finally:
        await transport.stop()
        await bridge.close()


async def test_late_inject_reply_is_skipped_without_reconnecting(tmp_path):
    transport = _make(tmp_path)
    closed = []
    transport._writer = SimpleNamespace(close=lambda: closed.append(True))
    transport._resp_queue = asyncio.Queue()
    ok = {RESP_CODE_OK, RESP_CODE_ERR}

    with pytest.raises(TimeoutError):
        await transport._await_response("send_raw_packet", ok, 0.01, tolerate_late=True)
    assert not closed and transport._late_acks == 1

    # The overdue OK arrives first (the companion answers in order), then ours.
    transport._resp_queue.put_nowait(bytes([RESP_CODE_ERR, 3]))
    transport._resp_queue.put_nowait(bytes([RESP_CODE_OK]))
    frame = await transport._await_response("send_raw_packet", ok, 0.01, tolerate_late=True)
    assert frame == bytes([RESP_CODE_OK]) and transport._late_acks == 0


async def test_too_many_unconfirmed_injects_drop_the_connection(tmp_path):
    transport = _make(tmp_path)
    closed = []
    transport._writer = SimpleNamespace(close=lambda: closed.append(True))
    transport._resp_queue = asyncio.Queue()
    for _ in range(mesh_transport.MAX_LATE_ACKS + 1):
        with pytest.raises(TimeoutError):
            await transport._await_response(
                "send_raw_packet", {RESP_CODE_OK}, 0.01, tolerate_late=True
            )
    assert closed == [True]


async def test_path_from_requester_makes_replies_direct(tmp_path):
    transport = _make(tmp_path)
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()
    _heard(transport, sender)
    shared = Identity(sensor_pub).calc_shared_secret(sender.get_private_key())
    path_pkt = PacketBuilder.create_path_return(
        dest_hash=sensor_pub[0], src_hash=sender.get_public_key()[0], secret=shared,
        path=[0x27, 0x93], extra_type=0x03, extra=bytes(4), path_len_encoded=2,
    )
    assert await transport._handle_raw(bytes(path_pkt.write_to())) is None
    client = transport._clients[sender.get_public_key()]
    assert (client.out_path, client.out_path_len) == (bytes([0x27, 0x93]), 2)

    raw, summary = await transport._handle_rx(_telemetry_req(sender, sensor_pub, int(time.time())))
    reply = Packet()
    reply.read_from(raw)
    assert reply.is_route_direct() and bytes(reply.path) == bytes([0x27, 0x93])
    me = sensor_pub[:1].hex().upper()
    caller = sender.get_public_key()[:1].hex().upper()
    assert f"  out: direct, 2 hops, 1-byte hashes: {me} -> 27 -> 93 -> {caller}" in summary
    assert _decrypt_response(raw, sensor_pub, sender)  # still readable by the requester


async def test_route_hops_name_the_repeaters_at_the_packets_hash_width(tmp_path):
    transport = _make(tmp_path)
    sensor_pub = bytes.fromhex(transport.public_key_hex)
    sender = LocalIdentity()
    _heard(transport, sender)

    def repeater(prefix: bytes, name: str) -> None:
        pubkey = prefix + bytes(32 - len(prefix))
        frame = _contact_frame(RESP_CODE_CONTACT, pubkey, name, node_type=2)
        transport._note_name(frame)

    repeater(bytes([0x27, 0xA1]), "Balcony")
    repeater(bytes([0x93, 0xB2]), "Tower")
    repeater(bytes([0x93, 0xB3]), "Tower-2")  # same first byte, other 2-byte hash
    transport._note_name(_contact_frame(RESP_CODE_CONTACT, bytes([0x27, 0xA1]) + bytes(30), "Bob"))

    login = Packet()
    login.read_from(_login_req(sender, sensor_pub))
    login.set_path(bytes([0x27, 0xA1, 0x93, 0xB2]), (1 << 6) | 2)  # 2 hops, 2-byte hashes
    _raw, summary = await transport._handle_rx(bytes(login.write_to()))
    assert "-> 27A1 -> 93B2 ->" in summary  # 2-byte hashes, as the packet carries them
    assert "\n    27A1  Balcony\n    93B2  Tower\n" in summary

    login.set_path(bytes([0x93]), 1)  # 1-byte hash: both Tower repeaters match
    _raw, summary = await transport._handle_rx(bytes(login.write_to()))
    assert "1 hop, 1-byte hashes" in summary
    assert "\n    93\n" in summary  # collision: no name rather than a guess
