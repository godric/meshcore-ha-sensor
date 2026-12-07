"""Mesh transport: a dedicated MeshCore SENSOR node through a companion radio.

The app holds its OWN sensor keypair and uses a MeshCore companion's TCP frame
interface (stock ``companion_radio`` WiFi firmware) purely as a radio:
- inbound OTA arrives as ``PUSH_CODE_LOG_RX_DATA`` (0x88) frames — we answer
  ``GET_TELEMETRY_DATA`` REQs addressed to our hash from senders the companion
  knows (see below), and guest logins (``ANON_REQ``) from allowed requesters;
  other packets, raw adverts included, are ignored;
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
    ADV_TYPE_REPEATER,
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
from openhop_core.node.handlers.login_server import LoginServerHandler
from openhop_core.node.handlers.protocol_request import (
    REQ_TYPE_GET_TELEMETRY_DATA,
    ProtocolRequestHandler,
)
from openhop_core.protocol import PathUtils
from openhop_core.protocol.constants import (
    ADVERT_FLAG_HAS_LOCATION,
    ADVERT_FLAG_HAS_NAME,
    ADVERT_FLAG_IS_SENSOR,
    PAYLOAD_TYPE_ANON_REQ,
    PAYLOAD_TYPE_PATH,
    PAYLOAD_TYPE_REQ,
    PERM_ACL_GUEST,
)
from openhop_core.protocol.crypto import CryptoUtils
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
# An openHop bridge acknowledges CMD_SEND_RAW_PACKET only once the packet went
# out on air, behind the repeater's own traffic and duty-cycle budget (observed
# 1.5 s to > 30 s). Past INJECT_TIMEOUT we stop waiting but keep the connection:
# the companion answers commands in order, so the late OK/ERR is recognised and
# skipped. Only after MAX_LATE_ACKS unanswered injects is the link declared stuck.
INJECT_TIMEOUT = 30.0
MAX_LATE_ACKS = 3
# A failed advert is retried after this long instead of the full advert interval.
ADVERT_RETRY_SECONDS = 300.0


# Contact frame layout (firmware writeContactRespFrame, also PUSH_CODE_NEW_ADVERT):
# [code][pubkey 32][type][flags][out_path_len][out_path 64][name 32]...
_CONTACT_NAME = slice(1 + PUB_KEY_SIZE + 3 + 64, 1 + PUB_KEY_SIZE + 3 + 64 + 32)


def _indent(lines: list[str]) -> str:
    return "\n".join(f"  {line}" for line in lines)


def _path_hops(path: bytes, path_len: int) -> list[bytes]:
    """Per-hop hashes of an encoded ``path_len`` + path bytes (1-3 bytes each,
    per path_len bits 6-7: the width the packet's originator chose)."""
    size = PathUtils.get_path_hash_size(path_len)
    count = PathUtils.get_path_hash_count(path_len)
    return [bytes(path[i * size : (i + 1) * size]) for i in range(count)]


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
        self.out_path = b""  # route to the requester, learned from its PATH packets
        self.out_path_len = -1  # -1: unknown -> replies flood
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
        self._late_acks = 0  # injects whose OK/ERR is still to come (this connection)
        # Monotonic time of the next advert; kept across reconnects so a flapping
        # link does not re-advertise (and spend airtime) on every connect.
        self._next_advert_at = 0.0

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
        self._login: LoginServerHandler | None = None
        self._names: dict[bytes, str] = {}  # display names from the companion (log only)
        self._repeaters: dict[bytes, str] = {}  # repeater key -> name, to label route hops
        self._peer: bytes | None = None  # requester of the packet being handled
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

    def _note_name(self, frame: bytes) -> None:
        """Keep the display name from a companion contact frame (for the log)."""
        if len(frame) < _CONTACT_NAME.stop:
            return
        pubkey = bytes(frame[1 : 1 + PUB_KEY_SIZE])
        name = bytes(frame[_CONTACT_NAME]).split(b"\0", 1)[0].decode("utf-8", "replace")
        if not name:
            return
        self._names.pop(pubkey, None)
        if len(self._names) >= MAX_KNOWN_SENDERS:
            del self._names[next(iter(self._names))]
        self._names[pubkey] = name
        if frame[1 + PUB_KEY_SIZE] == ADV_TYPE_REPEATER:  # hops are repeaters
            self._repeaters.pop(pubkey, None)
            if len(self._repeaters) >= MAX_KNOWN_SENDERS:
                del self._repeaters[next(iter(self._repeaters))]
            self._repeaters[pubkey] = name

    def _hop_name(self, hop: bytes) -> str:
        """Name of the repeater whose key starts with ``hop`` (same width), or ""
        when none is known or several match (a short hash collides)."""
        names = [n for pk, n in self._repeaters.items() if pk.startswith(hop)]
        return names[0] if len(names) == 1 else ""

    def _path_lines(
        self, kind: str, hops: list[bytes], size: int, first: bytes, last: bytes
    ) -> list[str]:
        """A route as indented lines, one node per line: ``first``, each hop
        (with its repeater name when unambiguous), then ``last``."""
        n = len(hops)
        chain = " -> ".join(h[:size].hex().upper() for h in (first, *hops, last))
        lines = [f"{kind}, {n} hop{'' if n == 1 else 's'}, {size}-byte hashes: {chain}"]
        width = 2 * size
        lines.append(f"  {first[:size].hex().upper():<{width}}  {self._node_label(first)}")
        for hop in hops:
            lines.append(f"  {hop.hex().upper():<{width}}  {self._hop_name(hop)}".rstrip())
        lines.append(f"  {last[:size].hex().upper():<{width}}  {self._node_label(last)}")
        return lines

    def _node_label(self, pubkey: bytes) -> str:
        if pubkey == self._local.get_public_key():
            return f"{self._node_name} (this sensor)"
        return self._names.get(pubkey, "(requester)")

    def _route_lines(self, pkt: Packet, peer: bytes, inbound: bool) -> list[str]:
        """Route a packet takes between ``peer`` and us, one node per line."""
        me = bytes(self._local.get_public_key())
        hops = _path_hops(bytes(pkt.path or b""), pkt.path_len)
        size = pkt.get_path_hash_size()
        if pkt.is_route_flood():
            if inbound:  # a flood collects the hops it went through, in order
                return self._path_lines("flood", hops, size, peer, me)
            return ["flood (relayed by every repeater; no fixed route)"]
        if inbound:  # a direct packet consumes its route on the way
            return ["direct (the route is consumed on the way, not visible here)"]
        return self._path_lines("direct", hops, size, me, peer)

    def _peer_label(self, pubkey: bytes) -> str:
        name = self._names.get(pubkey)
        return f"{name!r} key={pubkey.hex()}" if name else f"(unnamed) key={pubkey.hex()}"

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
            if code == PUSH_CODE_NEW_ADVERT:
                self._note_name(payload)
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
        self._login = LoginServerHandler(
            local_identity=self._local,
            log_fn=logger.debug,
            authenticate_callback=self._authenticate_login,
            get_out_path=self._login_out_path,
            clear_out_path=self._clear_out_path,
        )

    def _login_out_path(self, ident: Identity) -> tuple[bytes, int] | None:
        client = self._clients.get(bytes(ident.get_public_key()))
        if client is None or client.out_path_len < 0:
            return None
        return client.out_path, client.out_path_len

    def _clear_out_path(self, ident: Identity) -> None:
        # Firmware handleLoginReq: a flood login means the route must be rediscovered.
        client = self._clients.get(bytes(ident.get_public_key()))
        if client is not None:
            client.out_path, client.out_path_len = b"", -1

    def _learn_path(self, pkt: Packet) -> None:
        """Store the route a requester sent us in a PATH packet (firmware
        ``onPeerPathRecv``): later replies to it go direct instead of flooding."""
        payload = bytes(pkt.payload)
        if len(payload) < 4:
            return
        for client in self._get_clients(payload[1]):
            secret = client.id.calc_shared_secret(self._local.get_private_key())
            try:
                data = CryptoUtils.mac_then_decrypt(secret[:16], secret, payload[2:])
            except Exception:  # noqa: BLE001, S112 - wrong candidate (hash collision)
                continue
            if not data or not PathUtils.is_valid_path_len(data[0]):
                return
            path_len = data[0]
            path = bytes(data[1 : 1 + PathUtils.get_path_byte_len(path_len)])
            client.out_path, client.out_path_len = path, path_len
            peer = bytes(client.public_key)
            lines = self._path_lines(
                "direct", _path_hops(path, path_len), PathUtils.get_path_hash_size(path_len),
                bytes(self._local.get_public_key()), peer,
            )
            logger.info(
                "learned route to %s:\n%s", self._peer_label(peer), _indent(lines)
            )
            return

    def _authenticate_login(
        self, client: Identity, _secret: bytes, _password: str, _timestamp: int
    ) -> tuple[bool, int]:
        """Grant a guest login to any requester the access policy allows.

        The MeshCore app logs in to a sensor (``ANON_REQ``) before asking for
        telemetry. There is no admin role here, so the password is ignored: public
        mode accepts everyone, an ``allowed_requesters`` list only its keys. The
        login carries the full pubkey, so the follow-up REQ (1-byte sender hash)
        resolves even if the companion never stored this peer.
        """
        pubkey = bytes(client.get_public_key())
        if self._allowlist:
            ok = pubkey in self._allowlist
        else:
            self._remember(pubkey)
            ok = pubkey in self._clients
        if ok:
            self._peer = pubkey
        else:
            logger.info("refused login from %s", self._peer_label(pubkey))
        return ok, PERM_ACL_GUEST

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
        self._peer = bytes(client.public_key)
        assert self._node is not None
        return self._node.telemetry_lpp(perm_mask)

    async def _handle_raw(self, raw: bytes) -> bytes | None:
        """Process one raw OTA packet; return raw RESPONSE bytes to inject, or None.

        Testable core: no I/O. Answers telemetry REQs addressed to our hash from
        senders the companion knows, and guest logins.
        """
        handled = await self._handle_rx(raw)
        return handled[0] if handled else None

    async def _handle_rx(self, raw: bytes) -> tuple[bytes, str] | None:
        """Like :meth:`_handle_raw`, plus a log summary of the reply: what it
        answers, the requester (name, key) and the route both ways."""
        self._peer = None
        pkt = Packet()
        try:
            if not pkt.read_from(raw):
                return None
        except Exception:  # noqa: BLE001 - untrusted RF bytes; never crash the reader
            logger.debug("rx %d bytes: unparseable", len(raw))
            return None
        if logger.isEnabledFor(logging.DEBUG):
            dest = f"0x{pkt.payload[0]:02X}" if pkt.payload else "-"
            logger.debug(
                "rx type=0x%02X dest=%s %d bytes%s",
                pkt.get_payload_type(),
                dest,
                len(raw),
                " (ours)" if pkt.payload and pkt.payload[0] == self.our_hash else "",
            )
        ptype = pkt.get_payload_type()
        if ptype not in (PAYLOAD_TYPE_REQ, PAYLOAD_TYPE_ANON_REQ, PAYLOAD_TYPE_PATH):
            return None
        if not pkt.payload or pkt.payload[0] != self.our_hash or self._handler is None:
            return None
        if ptype == PAYLOAD_TYPE_PATH:
            self._learn_path(pkt)
            return None
        if ptype == PAYLOAD_TYPE_ANON_REQ:
            reply = await self._handle_login(pkt)
        else:
            result = await self._handler(pkt)
            ok = result.authenticated and result.response is not None
            reply = result.response if ok else None
        if reply is None:
            return None
        raw_reply = bytes(reply.write_to())
        what = "login" if ptype == PAYLOAD_TYPE_ANON_REQ else "telemetry REQ"
        peer = self._peer or bytes(PUB_KEY_SIZE)
        inbound = self._route_lines(pkt, peer, inbound=True)
        outbound = self._route_lines(reply, peer, inbound=False)
        if reply.get_payload_type() == PAYLOAD_TYPE_PATH:
            outbound[0] += ", as a PATH return (tells the requester the route to us)"
        summary = "\n".join(
            [
                f"{what} from {self._peer_label(peer)} ({len(raw_reply)}-byte reply)",
                "  in:  " + inbound[0], *(f"  {line}" for line in inbound[1:]),
                "  out: " + outbound[0], *(f"  {line}" for line in outbound[1:]),
            ]
        )
        return raw_reply, summary

    async def _handle_login(self, pkt: Packet) -> Packet | None:
        """Run an ANON_REQ login through openhop_core; return the reply to inject."""
        sent: list[Packet] = []
        self._login.set_send_packet_callback(lambda reply, _delay_ms: sent.append(reply))
        await self._login(pkt)
        return sent[0] if sent else None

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
        self,
        payload: bytes,
        *,
        label: str,
        expected: set[int],
        timeout: float = 10.0,
        tolerate_late: bool = False,
    ) -> bytes:
        """Send one command frame; return the first response frame whose code is
        in ``expected``.

        Serialized by ``_cmd_lock`` so the advert loop and reply injection never
        interleave frames on the socket; the reader task feeds ``_resp_queue``.
        """
        async with self._cmd_lock:
            await self._send(payload)
            return await self._await_response(label, expected, timeout, tolerate_late)

    async def _send(self, payload: bytes) -> None:
        """Write one command frame (caller holds ``_cmd_lock``)."""
        if self._writer is None:
            raise ConnectionError("not connected")
        self._writer.write(self._frame(payload))
        await self._writer.drain()

    async def _await_response(
        self, label: str, expected: set[int], timeout: float, tolerate_late: bool = False
    ) -> bytes:
        """Next response frame whose code is in ``expected`` (caller holds the lock).

        Unexpected frames (e.g. a late handshake reply) are skipped, bounded, so a
        stale frame is never mistaken for this command's result. With
        ``tolerate_late`` (injects), a timeout keeps the connection and the
        command's OK/ERR is skipped when it arrives later.
        """
        unexpected = 0
        while True:
            try:
                frame = await asyncio.wait_for(self._resp_queue.get(), timeout=timeout)
            except TimeoutError:
                if tolerate_late and self._late_acks < MAX_LATE_ACKS:
                    self._late_acks += 1
                    raise
                # No request IDs: a late OK would poison the next command. Drop
                # the connection so _run reconnects with a fresh queue.
                self._close_writer()
                raise
            code = frame[0] if frame else -1
            if self._late_acks and code in (RESP_CODE_OK, RESP_CODE_ERR):
                # The companion answers in order: this is the overdue reply to an
                # earlier inject, not to the command being awaited.
                self._late_acks -= 1
                logger.debug("late resp 0x%02X to an earlier inject; skipped", code)
                continue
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
                self._note_name(frame)
                count += 1

    async def _inject_raw(self, raw: bytes) -> bool:
        """Inject a wire packet via CMD_SEND_RAW_PACKET; True only on RESP_CODE_OK."""
        payload = bytes([CMD_SEND_RAW_PACKET, self._priority]) + raw
        if len(payload) > MAX_PAYLOAD_SIZE:
            logger.warning("packet too large to inject (%d raw bytes); dropping", len(raw))
            return False
        try:
            frame = await self._command(
                payload,
                label="send_raw_packet",
                expected={RESP_CODE_OK, RESP_CODE_ERR},
                timeout=INJECT_TIMEOUT,
                tolerate_late=True,
            )
        except TimeoutError:
            if self._writer is None:
                logger.warning(
                    "raw inject failed: %d sends unconfirmed by the companion; reconnecting",
                    MAX_LATE_ACKS + 1,
                )
            else:
                logger.warning(
                    "raw inject unconfirmed after %ss (the companion may still send it)",
                    INJECT_TIMEOUT,
                )
            return False
        except (ConnectionError, MeshProtocolError) as exc:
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
        self._late_acks = 0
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
                handled = await self._handle_rx(raw)
            except Exception as exc:  # noqa: BLE001 - isolate a bad packet from the worker
                logger.warning("request handling failed: %s", exc)
                continue
            if not handled:
                continue
            response, summary = handled
            if self._response_delay:
                await asyncio.sleep(self._response_delay)
            if await self._inject_raw(response):
                logger.info("answered %s", summary)
            else:
                logger.warning("could not send the reply to %s", summary)

    async def _advert_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            wait = self._next_advert_at - loop.time()
            if wait > 0:
                # Not due yet (e.g. after a reconnect): the schedule survives the
                # connection, so a flapping link does not advertise every time.
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=wait)
                continue
            sent = False
            try:
                sent = await self._inject_raw(self.build_advert())
                if sent:
                    logger.info("sent SENSOR advert %r", self._node_name)
            except Exception as exc:  # noqa: BLE001 - advert build/inject best-effort
                logger.warning("advert injection failed: %s", exc)
            delay = self._advert_interval if sent else min(self._advert_interval, ADVERT_RETRY_SECONDS)
            self._next_advert_at = loop.time() + delay
