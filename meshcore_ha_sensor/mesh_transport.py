"""Mesh transport: a dedicated MeshCore SENSOR node through a companion radio.

The app holds its OWN sensor keypair and uses a MeshCore companion's TCP frame
interface (stock ``companion_radio`` WiFi firmware) purely as a radio:
- inbound OTA arrives as ``PUSH_CODE_LOG_RX_DATA`` (0x88) frames — we answer
  ``GET_TELEMETRY_DATA`` REQs addressed to our hash from senders the companion
  knows (see below); other packets, raw adverts included, are ignored;
- outbound packets (our SENSOR self-adverts and telemetry RESPONSEs) are injected
  verbatim via ``CMD_SEND_RAW_PACKET`` (65), which needs a recent firmware.

All MeshCore codec work (identity, packet parse/build, crypto, REQ->RESPONSE) is
reused from ``openhop_core``; this module only bridges frames and wires the
telemetry values in from :class:`SensorNode`.

Requesters are known from the companion itself: its stored contacts are loaded
on connect (``CMD_GET_CONTACTS``), and every signature-verified advert it hears
afterwards is pushed to us (``PUSH_CODE_NEW_ADVERT``, even when the companion
does not store it). Nothing about peers is persisted here; replay watermarks
live in memory, like firmware sensors (``ClientACL`` does not save them).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import stat
import struct
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from openhop_core.companion.constants import (
    CMD_APP_START,
    CMD_GET_CONTACTS,
    CMD_SEND_RAW_PACKET,
    ERR_CODE_UNSUPPORTED_CMD,
    FRAME_INBOUND_PREFIX,
    FRAME_OUTBOUND_PREFIX,
    MAX_PAYLOAD_SIZE,
    PUB_KEY_SIZE,
    PUSH_CODE_ADVERT,
    PUSH_CODE_CONTACTS_FULL,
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
from openhop_core.node.handlers.protocol_request import (
    REQ_TYPE_GET_TELEMETRY_DATA,
    ProtocolRequestHandler,
)
from openhop_core.protocol.constants import (
    ADVERT_FLAG_HAS_LOCATION,
    ADVERT_FLAG_HAS_NAME,
    ADVERT_FLAG_IS_SENSOR,
    PAYLOAD_TYPE_REQ,
)
from openhop_core.protocol.identity import Identity, LocalIdentity
from openhop_core.protocol.packet import Packet
from openhop_core.protocol.packet_builder import PacketBuilder

from .config import ConfigError

if TYPE_CHECKING:
    from .node import SensorNode

logger = logging.getLogger(__name__)

IDENTITY_FILE = "sensor_identity.hex"
# A REQ only carries a 1-byte sender hash, resolved against the peers the
# companion told us about. Bounded; the least recently heard are forgotten.
MAX_KNOWN_SENDERS = 1024
# Delay before each companion reconnect attempt; the last one repeats. Starts
# over once a connection worked (handshake + contacts loaded).
RECONNECT_DELAYS = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
RX_QUEUE_MAX = 256  # bounded inbound OTA backlog


class MeshProtocolError(RuntimeError):
    """Raised on companion frame framing violations."""


class SensorClient:
    """Minimal permissive client for ``ProtocolRequestHandler``.

    Carries a sender's Ed25519 pubkey so the handler can derive the ECDH shared
    secret; floods replies (no known return path). Accepts any sender the
    companion knows.
    """

    def __init__(self, pubkey: bytes) -> None:
        self.id = Identity(pubkey)
        self.public_key = pubkey
        self.out_path = b""
        self.out_path_len = -1
        self.last_timestamp = 0  # replay watermark (handler updates it)


class CompanionRawTransport:
    """Serves a :class:`SensorNode` on the mesh through a companion (see module doc)."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        data_dir: str | None,
        identity_key: str = "",
        node_name: str,
        location: tuple[float, float] | None = None,
        advert_interval_seconds: float = 3600.0,
        path_hash_mode: int = 0,
        allowed_requesters: tuple[bytes, ...] = (),
        response_delay_seconds: float = 0.5,
        priority: int = 0,
        reconnect_delays: tuple[float, ...] = RECONNECT_DELAYS,
    ) -> None:
        self._host = host
        self._port = port
        self._data_dir = data_dir
        self._identity_key = (identity_key or "").strip()
        self._node_name = node_name
        self._location = location
        self._advert_interval = advert_interval_seconds
        self._path_hash_mode = path_hash_mode
        self._response_delay = response_delay_seconds
        self._priority = priority
        self._reconnect_delays = reconnect_delays
        self._established = False  # the current connection finished its setup

        self._local = self._load_or_create_identity()
        self.our_hash = self._local.get_public_key()[0]
        # Per-pubkey clients so the replay watermark survives across REQs, in
        # least-recently-heard order; indexed by 1-byte hash (hashes can collide).
        self._clients: dict[bytes, SensorClient] = {}
        self._by_hash: dict[int, list[bytes]] = {}
        self._contacts_full_reported = False
        # Non-empty: answer only these keys (known up front, so no advert or
        # companion contact is needed). Empty: anyone the companion tells us about.
        self._allowlist = tuple(allowed_requesters)
        for pubkey in self._allowlist:
            self._clients[pubkey] = SensorClient(pubkey)
            self._by_hash.setdefault(pubkey[0], []).append(pubkey)

        self._node: SensorNode | None = None
        self._handler: ProtocolRequestHandler | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._reader_task: asyncio.Task | None = None
        self._rx_worker: asyncio.Task | None = None
        self._cmd_lock = asyncio.Lock()
        self._resp_queue: asyncio.Queue[bytes] = asyncio.Queue()
        # Inbound OTA packets are processed by a single worker so ADVERT/REQ order
        # and per-sender replay watermarks can't race under RF traffic; bounded so
        # a burst can't grow memory without limit.
        self._rx_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=RX_QUEUE_MAX)

    # ------------------------------------------------------------------ identity
    def _load_or_create_identity(self) -> LocalIdentity:
        # A configured identity_key is authoritative and never touches the file:
        # it makes the sensor identity portable + stable across data wipes.
        if self._identity_key:
            seed = self._seed_from_hex(self._identity_key)
            if seed is None:
                raise ConfigError("configured identity_key is not a valid MeshCore key")
            logger.info("using configured sensor identity_key")
            return LocalIdentity(seed)
        path = Path(self._data_dir) / IDENTITY_FILE if self._data_dir else None
        if path and path.is_file():
            seed = self._read_seed(path)
            if seed is None:
                raise ConfigError(
                    f"invalid sensor identity file {path}; refusing to silently rotate "
                    "the mesh identity. Fix or remove it to regenerate a new node."
                )
            self._ensure_private_mode(path)
            logger.info("loaded sensor identity from %s", path)
            return LocalIdentity(seed)
        local = LocalIdentity()
        if path:
            try:
                self._write_seed(path, local.get_signing_key_bytes())
            except OSError as exc:
                raise ConfigError(
                    f"cannot write the sensor identity to {path}: {exc.strerror or exc}. "
                    "Make data_dir writable by this user (in Docker: the /config "
                    "volume, uid 1000), or set identity_key."
                ) from exc
            logger.info("generated new sensor identity -> %s", path)
        return local

    @staticmethod
    def _seed_from_hex(text: str) -> bytes | None:
        """Validate a hex seed: 32/64 bytes and a usable, non-reserved pubkey."""
        try:
            seed = bytes.fromhex(text.strip())
        except ValueError:
            return None
        if len(seed) not in (32, 64):
            return None
        try:
            pub = LocalIdentity(seed).get_public_key()
        except Exception:  # noqa: BLE001 - reject any unusable seed
            return None
        if len(pub) != 32 or pub[0] in (0x00, 0xFF):
            return None
        return seed

    @classmethod
    def _read_seed(cls, path: Path) -> bytes | None:
        try:
            return cls._seed_from_hex(path.read_text())
        except OSError:
            return None

    @classmethod
    def _write_seed(cls, path: Path, seed: bytes) -> None:
        cls._atomic_write(path, seed.hex().encode("ascii"))

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # mkstemp creates 0600 in the target dir; fsync + atomic replace.
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    @staticmethod
    def _ensure_private_mode(path: Path) -> None:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError as exc:
            raise ConfigError(f"cannot stat identity file {path}: {exc}") from exc
        if mode == 0o600:
            return
        try:
            path.chmod(0o600)
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError as exc:
            raise ConfigError(
                f"cannot secure identity file {path} (mode {mode:o}): {exc}"
            ) from exc
        if mode != 0o600:
            raise ConfigError(f"identity file {path} still has insecure mode {mode:o}")

    @property
    def public_key_hex(self) -> str:
        return self._local.get_public_key().hex()

    # ------------------------------------------------------------------ peers
    def _remember(self, pubkey: bytes) -> bool:
        """Know ``pubkey`` as a possible requester (most recently heard).

        Returns True if it was not known before.
        """
        if self._allowlist:
            return False  # only the configured requesters are answered
        if len(pubkey) != PUB_KEY_SIZE or pubkey[0] in (0x00, 0xFF):
            return False
        if pubkey == self._local.get_public_key():
            return False  # our own advert, heard back by the companion
        client = self._clients.pop(pubkey, None)
        is_new = client is None
        if is_new:
            if len(self._clients) >= MAX_KNOWN_SENDERS:
                self._forget(next(iter(self._clients)))
            client = SensorClient(pubkey)
            self._by_hash.setdefault(pubkey[0], []).append(pubkey)
        self._clients[pubkey] = client
        return is_new

    def _forget(self, pubkey: bytes) -> None:
        del self._clients[pubkey]
        bucket = self._by_hash[pubkey[0]]
        bucket.remove(pubkey)
        if not bucket:
            del self._by_hash[pubkey[0]]

    def _on_push(self, code: int, payload: bytes) -> None:
        """Handle a companion push other than raw RX (testable; no I/O)."""
        if code in (PUSH_CODE_NEW_ADVERT, PUSH_CODE_ADVERT):
            # Both start with the advertiser's pubkey; the firmware has verified
            # the advert's signature before pushing either.
            pubkey = bytes(payload[1 : 1 + PUB_KEY_SIZE])
            if self._remember(pubkey):
                logger.info("learned sender 0x%02X (%s…)", pubkey[0], pubkey.hex()[:12])
        elif code == PUSH_CODE_CONTACTS_FULL and not self._contacts_full_reported:
            self._contacts_full_reported = True
            logger.warning(
                "companion contact table is full: requesters it cannot store are only "
                "known until this app restarts"
            )

    # ------------------------------------------------------------------ lifecycle
    async def start(self, node: SensorNode) -> None:
        self._setup(node)
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="mesh-bridge")
        logger.info(
            "SENSOR node %r hash=0x%02X pubkey=%s… bridging %s:%s",
            self._node_name,
            self.our_hash,
            self.public_key_hex[:12],
            self._host,
            self._port,
        )

    def _setup(self, node: SensorNode) -> None:
        """Wire the reused request handler (no I/O; used by tests too)."""
        self._node = node
        self._handler = ProtocolRequestHandler(
            local_identity=self._local,
            contacts=None,
            get_clients_fn=self._get_clients,
            get_client_fn=lambda h: next(iter(self._get_clients(h)), None),
            request_handlers={REQ_TYPE_GET_TELEMETRY_DATA: self._on_get_telemetry},
            log_fn=logger.debug,
        )

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._close_writer()

    # ------------------------------------------------------------------ handlers
    def _get_clients(self, src_hash: int) -> list[SensorClient]:
        return [self._clients[pk] for pk in self._by_hash.get(src_hash, ())]

    def _on_get_telemetry(self, client: SensorClient, timestamp: int, req_data: bytes) -> bytes:
        # req_data[0] is the firmware inverse permission mask.
        perm_mask = (~req_data[0]) & 0xFF if req_data else 0x00
        assert self._node is not None
        return self._node.telemetry_lpp(perm_mask)

    async def _handle_raw(self, raw: bytes) -> bytes | None:
        """Process one raw OTA packet; return raw RESPONSE bytes to inject, or None.

        Testable core: no I/O. Answers telemetry REQs addressed to our hash from
        senders the companion knows.
        """
        pkt = Packet()
        try:
            if not pkt.read_from(raw):
                return None
        except Exception:  # noqa: BLE001 - untrusted RF bytes; never crash the reader
            return None
        if pkt.get_payload_type() != PAYLOAD_TYPE_REQ:
            return None
        if not pkt.payload or pkt.payload[0] != self.our_hash or self._handler is None:
            return None
        result = await self._handler(pkt)
        if result.authenticated and result.response is not None:
            return bytes(result.response.write_to())
        return None

    def build_advert(self) -> bytes:
        """Serialize a SENSOR self-advert (testable; no I/O).

        Flooded with the configured path hash size, like firmware's
        ``sendFlood(advert, ..., path_hash_mode + 1)``. Stock companions send it
        verbatim; an openHop companion re-applies its Repeater's
        ``mesh.path_hash_mode`` to injected 0-hop floods.
        """
        flags = ADVERT_FLAG_IS_SENSOR | ADVERT_FLAG_HAS_NAME
        latitude, longitude = self._location or (0.0, 0.0)
        if self._location is not None:
            flags |= ADVERT_FLAG_HAS_LOCATION
        adv = PacketBuilder.create_advert(
            self._local,
            self._node_name,
            latitude,
            longitude,
            flags=flags,
            route_type="flood",
        )
        adv.apply_path_hash_mode(self._path_hash_mode)
        return bytes(adv.write_to())

    # ------------------------------------------------------------------ framing
    @staticmethod
    def _frame(payload: bytes) -> bytes:
        if len(payload) > MAX_PAYLOAD_SIZE:
            raise MeshProtocolError(f"frame payload {len(payload)} > {MAX_PAYLOAD_SIZE}")
        return bytes([FRAME_INBOUND_PREFIX]) + struct.pack("<H", len(payload)) + payload

    async def _command(
        self, payload: bytes, *, label: str, expected: set[int], timeout: float = 10.0
    ) -> bytes:
        """Send one command frame; return the first response frame whose code is
        in ``expected``.

        Serialized by ``_cmd_lock`` so the advert loop and reply injection never
        interleave frames on the socket; the reader task feeds ``_resp_queue``.
        """
        async with self._cmd_lock:
            await self._send(payload)
            return await self._await_response(label, expected, timeout)

    async def _send(self, payload: bytes) -> None:
        """Write one command frame (caller holds ``_cmd_lock``)."""
        if self._writer is None:
            raise ConnectionError("not connected")
        self._writer.write(self._frame(payload))
        await self._writer.drain()

    async def _await_response(self, label: str, expected: set[int], timeout: float) -> bytes:
        """Next response frame whose code is in ``expected`` (caller holds the lock).

        Unexpected frames (e.g. a late handshake reply) are skipped, bounded, so a
        stale frame is never mistaken for this command's result.
        """
        unexpected = 0
        while True:
            try:
                frame = await asyncio.wait_for(self._resp_queue.get(), timeout=timeout)
            except TimeoutError:
                # No request IDs: a late OK would poison the next command. Drop
                # the connection so _run reconnects with a fresh queue.
                self._close_writer()
                raise
            code = frame[0] if frame else -1
            if code in expected:
                logger.debug("cmd %s -> resp 0x%02X", label, code)
                return frame
            unexpected += 1
            logger.warning("unexpected resp 0x%02X while awaiting %s", code, label)
            if unexpected >= 4:
                self._close_writer()
                raise MeshProtocolError(f"{label}: response stream desynced")

    async def _load_contacts(self, timeout: float = 10.0) -> int:
        """Learn every contact the companion has stored; return how many.

        ``CMD_GET_CONTACTS`` answers ``CONTACTS_START``, one ``CONTACT`` frame per
        contact (pubkey at bytes 1..32), then ``END_OF_CONTACTS``.
        """
        label = "get_contacts"
        count = 0
        async with self._cmd_lock:
            await self._send(bytes([CMD_GET_CONTACTS]))
            start = await self._await_response(
                label, {RESP_CODE_CONTACTS_START, RESP_CODE_ERR}, timeout
            )
            if start[0] == RESP_CODE_ERR:
                err = start[1] if len(start) > 1 else -1
                raise MeshProtocolError(f"{label} rejected: err={err}")
            while True:
                frame = await self._await_response(
                    label, {RESP_CODE_CONTACT, RESP_CODE_END_OF_CONTACTS}, timeout
                )
                if frame[0] == RESP_CODE_END_OF_CONTACTS:
                    return count
                self._remember(bytes(frame[1 : 1 + PUB_KEY_SIZE]))
                count += 1

    async def _inject_raw(self, raw: bytes) -> bool:
        """Inject a wire packet via CMD_SEND_RAW_PACKET; True only on RESP_CODE_OK."""
        payload = bytes([CMD_SEND_RAW_PACKET, self._priority]) + raw
        if len(payload) > MAX_PAYLOAD_SIZE:
            logger.warning("packet too large to inject (%d raw bytes); dropping", len(raw))
            return False
        try:
            frame = await self._command(
                payload, label="send_raw_packet", expected={RESP_CODE_OK, RESP_CODE_ERR}
            )
        except (TimeoutError, ConnectionError, MeshProtocolError) as exc:
            logger.warning("raw inject failed: %s", exc)
            return False
        if frame[0] != RESP_CODE_OK:
            err = frame[1] if len(frame) > 1 else -1
            if err == ERR_CODE_UNSUPPORTED_CMD:
                logger.warning(
                    "companion firmware does not support CMD_SEND_RAW_PACKET (65); "
                    "update it to a current MeshCore companion release"
                )
            else:
                logger.warning("raw inject rejected: resp 0x%02X err=%s", frame[0], err)
            return False
        return True

    def _close_writer(self) -> None:
        writer = self._writer
        self._writer = None
        if writer is not None:
            writer.close()

    # ------------------------------------------------------------------ TCP loop
    async def _run(self) -> None:
        index = 0
        while not self._stop.is_set():
            self._established = False
            try:
                await self._connect_and_serve()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - any connection error -> reconnect
                logger.warning("companion connection lost: %s", exc)
            if self._stop.is_set():
                break
            if self._established:
                index = 0  # it worked: start over from the shortest delay
            delay = self._reconnect_delays[min(index, len(self._reconnect_delays) - 1)]
            index += 1
            logger.info("reconnecting to %s:%s in %ss", self._host, self._port, delay)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=delay)

    async def _connect_and_serve(self) -> None:
        reader, writer = await asyncio.open_connection(self._host, self._port)
        self._writer = writer
        self._resp_queue = asyncio.Queue()
        self._rx_queue = asyncio.Queue(maxsize=RX_QUEUE_MAX)
        self._reader_task = asyncio.create_task(self._reader_loop(reader), name="mesh-reader")
        advert_task: asyncio.Task | None = None
        stop_task: asyncio.Task | None = None
        try:
            # App-start handshake; the companion must reply with SELF_INFO before we serve.
            await self._command(
                bytes([CMD_APP_START]) + b"\x00" * 7,
                label="app_start",
                expected={RESP_CODE_SELF_INFO},
            )
            logger.info("connected to companion %s:%s", self._host, self._port)
            if self._allowlist:
                logger.info(
                    "answering only %d allowed requester(s); companion contacts not used",
                    len(self._allowlist),
                )
            else:
                # Know the stored requesters before answering: REQs received
                # meanwhile wait in the bounded RX queue.
                count = await self._load_contacts()
                logger.info("loaded %d contact(s) from the companion", count)
            self._established = True
            self._rx_worker = asyncio.create_task(self._rx_worker_loop(), name="mesh-rx")
            advert_task = asyncio.create_task(self._advert_loop(), name="mesh-advert")
            stop_task = asyncio.create_task(self._stop.wait())
            done, _ = await asyncio.wait(
                {self._reader_task, self._rx_worker, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for worker in (self._reader_task, self._rx_worker):
                if worker in done:
                    exc = worker.exception()
                    if exc is not None:
                        raise exc
                    raise MeshProtocolError("mesh worker exited unexpectedly")
        finally:
            # Cancel everything, then collect results without re-raising: a worker
            # that already failed must not skip closing this connection's socket.
            tasks = [t for t in (advert_task, stop_task, self._rx_worker, self._reader_task) if t]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._rx_worker = None
            self._reader_task = None
            self._close_writer()

    async def _reader_loop(self, reader: asyncio.StreamReader) -> None:
        while True:
            prefix = await reader.readexactly(1)
            if prefix[0] != FRAME_OUTBOUND_PREFIX:
                raise MeshProtocolError(f"unexpected frame prefix {prefix[0]:#x}")
            length = struct.unpack("<H", await reader.readexactly(2))[0]
            if length > MAX_PAYLOAD_SIZE:
                raise MeshProtocolError(f"frame length {length} > {MAX_PAYLOAD_SIZE}")
            payload = await reader.readexactly(length)
            if not payload:
                continue
            code = payload[0]
            if code >= 0x80:
                if code == PUSH_CODE_LOG_RX_DATA and len(payload) > 3:
                    try:
                        self._rx_queue.put_nowait(bytes(payload[3:]))  # strip code/snr/rssi
                    except asyncio.QueueFull:
                        logger.warning("RX backlog full; dropping OTA packet")
                else:
                    self._on_push(code, payload)
                continue
            if code == RESP_CODE_CURR_TIME:
                # openHop's frame server sends this every 15 s while idle as a
                # heartbeat (openhop_core frame_server/transport.py); we never send
                # CMD_GET_DEVICE_TIME, so it is never a reply to our commands.
                continue
            await self._resp_queue.put(payload)

    async def _rx_worker_loop(self) -> None:
        # Single consumer: serializes the per-sender replay-watermark update (no
        # concurrent read-modify-write).
        while True:
            raw = await self._rx_queue.get()
            try:
                response = await self._handle_raw(raw)
            except Exception as exc:  # noqa: BLE001 - isolate a bad packet from the worker
                logger.warning("request handling failed: %s", exc)
                continue
            if not response:
                continue
            if self._response_delay:
                await asyncio.sleep(self._response_delay)
            if await self._inject_raw(response):
                logger.info("answered telemetry REQ (%d-byte response)", len(response))

    async def _advert_loop(self) -> None:
        while not self._stop.is_set():
            try:
                if await self._inject_raw(self.build_advert()):
                    logger.info("sent SENSOR advert %r", self._node_name)
            except Exception as exc:  # noqa: BLE001 - advert build/inject best-effort
                logger.warning("advert injection failed: %s", exc)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._advert_interval)
