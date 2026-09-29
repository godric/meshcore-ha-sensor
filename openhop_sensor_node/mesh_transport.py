"""Mesh transport: a dedicated MeshCore SENSOR node through a companion radio.

The app holds its OWN sensor keypair and uses a MeshCore companion's TCP frame
interface (stock ``companion_radio`` WiFi firmware) purely as a radio:
- inbound OTA arrives as ``PUSH_CODE_LOG_RX_DATA`` (0x88) frames — we parse each
  packet, learn sender pubkeys from ADVERTs, and answer ``GET_TELEMETRY_DATA``
  REQs addressed to our hash;
- outbound packets (our SENSOR self-adverts and telemetry RESPONSEs) are injected
  verbatim via ``CMD_SEND_RAW_PACKET`` (65), which needs a recent firmware.

All MeshCore codec work (identity, packet parse/build, crypto, REQ->RESPONSE) is
reused from ``openhop_core``; this module only bridges frames and wires the
telemetry values in from :class:`SensorNode`.

Learned senders (pubkey + replay watermark) persist in
``<data_dir>/known_senders.json`` so a restart doesn't make requesters
re-advertise before they are answered — firmware likewise keeps its
contacts/ACL in flash.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import stat
import struct
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from openhop_core.companion.constants import (
    CMD_APP_START,
    CMD_SEND_RAW_PACKET,
    ERR_CODE_UNSUPPORTED_CMD,
    FRAME_INBOUND_PREFIX,
    FRAME_OUTBOUND_PREFIX,
    MAX_PAYLOAD_SIZE,
    PUSH_CODE_LOG_RX_DATA,
    RESP_CODE_CURR_TIME,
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
    PAYLOAD_TYPE_ADVERT,
    PAYLOAD_TYPE_REQ,
)
from openhop_core.protocol.identity import Identity, LocalIdentity
from openhop_core.protocol.packet import Packet
from openhop_core.protocol.packet_builder import PacketBuilder
from openhop_core.protocol.utils import parse_advert_payload

from .config import ConfigError
from .transport import MeshTransport

if TYPE_CHECKING:
    from .node import SensorNode

logger = logging.getLogger(__name__)

IDENTITY_FILE = "sensor_identity.hex"
SENDERS_FILE = "known_senders.json"
# Every verified advert on the mesh is learned (a REQ only carries a 1-byte
# sender hash), so bound the table; least-recently-heard senders are evicted.
MAX_KNOWN_SENDERS = 1024
# Refreshing last_seen on repeated adverts is batched to at most one write per
# interval; new senders and answered REQs (watermark moves) are written at once.
SENDERS_SAVE_INTERVAL = 60.0
_BACKOFF = [1, 2, 4, 8, 15, 30]
RX_QUEUE_MAX = 256  # bounded inbound OTA backlog


class MeshProtocolError(RuntimeError):
    """Raised on companion frame framing violations."""


class SensorClient:
    """Minimal permissive client for ``ProtocolRequestHandler``.

    Carries a sender's Ed25519 pubkey so the handler can derive the ECDH shared
    secret; floods replies (no known return path). Accepts any sender that has
    been heard adverting.
    """

    def __init__(self, pubkey: bytes, last_seen: int = 0, last_timestamp: int = 0) -> None:
        self.id = Identity(pubkey)
        self.public_key = pubkey
        self.out_path = b""
        self.out_path_len = -1
        self.last_timestamp = last_timestamp  # replay watermark (handler updates it)
        self.last_seen = last_seen  # unix time of the last verified advert

    def is_guest(self) -> bool:
        # Base telemetry only unless the request's permission mask grants more;
        # the node also intersects with its configured ceiling.
        return False


class CompanionRawTransport(MeshTransport):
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
        response_delay_seconds: float = 0.5,
        priority: int = 0,
    ) -> None:
        self._host = host
        self._port = port
        self._data_dir = data_dir
        self._identity_key = (identity_key or "").strip()
        self._node_name = node_name
        self._location = location
        self._advert_interval = advert_interval_seconds
        self._response_delay = response_delay_seconds
        self._priority = priority

        self._local = self._load_or_create_identity()
        self.our_hash = self._local.get_public_key()[0]
        # Persistent per-pubkey clients so the replay watermark survives across
        # REQs; indexed by 1-byte hash (a list, since hashes can collide).
        self._clients: dict[bytes, SensorClient] = {}
        self._by_hash: dict[int, list[bytes]] = {}
        self._senders_path = Path(data_dir) / SENDERS_FILE if data_dir else None
        self._senders_dirty = False
        self._senders_saved_at = 0.0  # monotonic
        self._load_senders()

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
            self._write_seed(path, local.get_signing_key_bytes())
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

    # ------------------------------------------------------------------ senders
    def _load_senders(self) -> None:
        """Restore learned senders; a bad file is logged and ignored (recoverable:
        senders are re-learned from their next advert), never fatal."""
        path = self._senders_path
        if path is None or not path.is_file():
            return
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            entries = doc["senders"]
            if not isinstance(entries, list):
                raise TypeError("'senders' is not a list")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("ignoring unreadable %s: %s", path, exc)
            return
        own = self._local.get_public_key()
        loaded: list[SensorClient] = []
        for entry in entries:
            try:
                pubkey = bytes.fromhex(entry["pubkey"])
                last_seen = int(entry.get("last_seen", 0))
                last_ts = int(entry.get("last_timestamp", 0))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if len(pubkey) != 32 or pubkey[0] in (0x00, 0xFF) or pubkey == own:
                continue
            if pubkey in self._clients:
                continue
            client = SensorClient(pubkey, last_seen, last_ts & 0xFFFFFFFF)
            self._clients[pubkey] = client
            loaded.append(client)
        for client in sorted(loaded, key=lambda c: c.last_seen)[:-MAX_KNOWN_SENDERS]:
            del self._clients[client.public_key]  # file over the cap: keep newest
        for pubkey in self._clients:
            self._by_hash.setdefault(pubkey[0], []).append(pubkey)
        logger.info("restored %d known sender(s) from %s", len(self._clients), path)

    def _save_senders(self, *, force: bool = False) -> None:
        """Write the sender table if dirty; unforced writes are rate-limited."""
        if self._senders_path is None or not self._senders_dirty:
            return
        if not force and time.monotonic() - self._senders_saved_at < SENDERS_SAVE_INTERVAL:
            return
        doc = {
            "version": 1,
            "senders": [
                {"pubkey": pk.hex(), "last_seen": c.last_seen, "last_timestamp": c.last_timestamp}
                for pk, c in self._clients.items()
            ],
        }
        try:
            self._atomic_write(self._senders_path, json.dumps(doc).encode("utf-8"))
        except OSError as exc:
            logger.warning("could not save %s: %s", self._senders_path, exc)
            return
        self._senders_dirty = False
        self._senders_saved_at = time.monotonic()

    def _evict_oldest_sender(self) -> None:
        oldest = min(self._clients.values(), key=lambda c: c.last_seen).public_key
        del self._clients[oldest]
        bucket = self._by_hash[oldest[0]]
        bucket.remove(oldest)
        if not bucket:
            del self._by_hash[oldest[0]]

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
        self._save_senders(force=True)  # flush batched last_seen refreshes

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

        Testable core: no I/O. Learns pubkeys from ADVERTs and answers telemetry
        REQs addressed to our hash.
        """
        pkt = Packet()
        try:
            if not pkt.read_from(raw):
                return None
        except Exception:  # noqa: BLE001 - untrusted RF bytes; never crash the reader
            return None

        ptype = pkt.get_payload_type()
        if ptype == PAYLOAD_TYPE_ADVERT:
            self._learn_advert(pkt)
            return None
        if ptype == PAYLOAD_TYPE_REQ and pkt.payload and pkt.payload[0] == self.our_hash:
            if self._handler is None:
                return None
            result = await self._handler(pkt)
            if result.authenticated and result.response is not None:
                # The handler advanced this sender's replay watermark: persist it so
                # a restart can't reopen a replay window.
                self._senders_dirty = True
                self._save_senders(force=True)
                return bytes(result.response.write_to())
        return None

    def _learn_advert(self, pkt: Packet) -> None:
        try:
            parsed = parse_advert_payload(pkt.get_payload())
            pubkey = bytes.fromhex(parsed["pubkey"])
        except Exception:  # noqa: BLE001 - untrusted advert payload
            return
        if len(pubkey) != 32 or pubkey[0] in (0x00, 0xFF):
            return
        if pubkey == self._local.get_public_key():
            return  # our own re-flooded advert
        now = int(time.time())
        known = self._clients.get(pubkey)
        if known is not None and now - known.last_seen < SENDERS_SAVE_INTERVAL:
            return  # flood repeat of a just-seen advert; skip re-verifying
        # Reject unsigned/spoofed adverts so an attacker cannot poison hash->client
        # resolution (mirrors firmware AdvertHandler self-signed verification).
        if not self._advert_signature_ok(parsed, pubkey):
            logger.debug("dropping advert with bad signature (hash 0x%02X)", pubkey[0])
            return
        self._senders_dirty = True
        if known is not None:
            known.last_seen = now
            self._save_senders()  # rate-limited; stop() flushes the rest
            return
        if len(self._clients) >= MAX_KNOWN_SENDERS:
            self._evict_oldest_sender()
        self._clients[pubkey] = SensorClient(pubkey, last_seen=now)
        self._by_hash.setdefault(pubkey[0], []).append(pubkey)
        self._save_senders(force=True)
        logger.info("learned sender 0x%02X (%s…)", pubkey[0], pubkey.hex()[:12])

    @staticmethod
    def _advert_signature_ok(parsed: dict, pubkey: bytes) -> bool:
        try:
            appdata = parsed["appdata"]
            if isinstance(appdata, str):
                appdata = bytes.fromhex(appdata)
            signature = parsed["signature"]
            if isinstance(signature, str):
                signature = bytes.fromhex(signature)
            message = pubkey + struct.pack("<I", int(parsed["timestamp"])) + appdata
            return bool(Identity(pubkey).verify(message, signature))
        except Exception:  # noqa: BLE001 - malformed signature fields
            return False

    def build_advert(self) -> bytes:
        """Serialize a SENSOR self-advert (testable; no I/O)."""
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
        Unexpected frames (e.g. a late handshake reply) are skipped, bounded, so a
        stale frame is never mistaken for this command's result.
        """
        async with self._cmd_lock:
            if self._writer is None:
                raise ConnectionError("not connected")
            self._writer.write(self._frame(payload))
            await self._writer.drain()
            unexpected = 0
            while True:
                try:
                    frame = await asyncio.wait_for(self._resp_queue.get(), timeout=timeout)
                except asyncio.TimeoutError:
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
        except (asyncio.TimeoutError, ConnectionError, MeshProtocolError) as exc:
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
            try:
                await self._connect_and_serve()
                index = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - any connection error -> reconnect
                logger.warning("companion connection lost: %s", exc)
            if self._stop.is_set():
                break
            delay = _BACKOFF[min(index, len(_BACKOFF) - 1)]
            index += 1
            logger.info("reconnecting to %s:%s in %ss", self._host, self._port, delay)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=delay)

    async def _connect_and_serve(self) -> None:
        reader, writer = await asyncio.open_connection(self._host, self._port)
        self._writer = writer
        self._resp_queue = asyncio.Queue()
        self._rx_queue = asyncio.Queue(maxsize=RX_QUEUE_MAX)
        self._reader_task = asyncio.create_task(self._reader_loop(reader), name="mesh-reader")
        self._rx_worker = asyncio.create_task(self._rx_worker_loop(), name="mesh-rx")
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
            for task in (advert_task, stop_task, self._rx_worker, self._reader_task):
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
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
                continue
            if code == RESP_CODE_CURR_TIME:
                continue  # heartbeat, not a command response
            await self._resp_queue.put(payload)

    async def _rx_worker_loop(self) -> None:
        # Single consumer: preserves ADVERT-before-REQ ordering and serializes the
        # per-sender replay-watermark update (no concurrent read-modify-write).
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
